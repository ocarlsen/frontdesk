"""`frontdesk inbox-buckets` fetch retry (issue #95): one retry on a fresh connection after a
socket timeout in a FETCH, counts in the failure detail, one WARNING on a retried success.
Offline: stub IMAP clients, no network, no Keychain."""
from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime, timedelta

import pytest
from test_inbox_buckets import NOW, OWNER, SINCE, BucketStub, at, bucket_ids, cfg, cmsg
from test_unanswered import settings_file

from frontdesk import __main__ as cli
from frontdesk.gmail import imap_buckets as ib
from frontdesk.gmail import imap_unanswered as iu

MSGS = [cmsg(1, 2501, at(0.1), "Alice <alice@example.org>"),
        cmsg(2, 2502, at(0.2), "Bob <bob@example.org>")]


class FlakyStub(BucketStub):
    """Raises `exc` on FETCH number `fail_on` (1-based, counted per client); tracks logout."""

    def __init__(self, msgs, exc=None, fail_on=None, **kw):
        super().__init__(msgs, **kw)
        self.exc, self.fail_on, self.fetches, self.logged_out = exc, fail_on, 0, False

    def _simple_command(self, name, *args):
        if name == "UID" and args and args[0] == "FETCH":
            self.fetches += 1
            if self.fail_on == self.fetches:
                raise self.exc
        return super()._simple_command(name, *args)

    def logout(self):
        self.logged_out = True
        return "BYE", [b"bye"]

    def shutdown(self):
        self.shut_down = True


class BrokenLogoutStub(FlakyStub):
    """logout() fails (as on a dead socket) before imaplib would close the socket."""

    def logout(self):
        raise OSError("socket is dead")


def find(stubs, **kw):
    it = iter(stubs)
    made = []

    def connect(h, p, t):
        made.append(t)
        return next(it)
    out = ib.find_buckets(cfg(), SINCE, now=NOW, connect=connect, **kw)
    return out, made


def test_retry_after_socket_timeout_succeeds_and_warns(caplog):
    a = FlakyStub(MSGS, TimeoutError("timed out"), fail_on=1)
    b = FlakyStub(MSGS)
    with caplog.at_level(logging.WARNING):
        classified, made = find([a, b])
    assert sorted(bucket_ids(classified, "unanswered")) == ["2501", "2502"]
    assert len(made) == 2 and all(t == ib.FETCH_SOCKET_TIMEOUT_S for t in made)
    assert a.logged_out and b.logged_out
    assert a.fetches == 1 and b.fetches >= 1
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1
    text = warns[0].getMessage()
    assert "fetched 0 of 2 uids" in text and "retry" in text and "succeeded" in text
    assert "alice" not in text.lower() and "example.org" not in text


def test_second_timeout_fails_with_counts():
    a = FlakyStub(MSGS, TimeoutError("timed out"), fail_on=1)
    b = FlakyStub(MSGS, TimeoutError("timed out"), fail_on=1)
    with pytest.raises(ib.BucketsError) as ei:
        find([a, b])
    assert ei.value.step == "imap fetch"
    assert "timed out" in str(ei.value) and "fetched 0 of 2 uids" in str(ei.value)
    assert a.logged_out and b.logged_out


def test_counts_cover_chunks_already_received(monkeypatch):
    monkeypatch.setattr(iu, "FETCH_CHUNK", 1)
    a = FlakyStub(MSGS, TimeoutError("timed out"), fail_on=2)
    b = FlakyStub(MSGS, TimeoutError("timed out"), fail_on=2)
    with pytest.raises(ib.BucketsError) as ei:
        find([a, b])
    d = str(ei.value)
    assert "fetched 1 of 2 uids" in d and " KB, " in d and d.rstrip().endswith("s")


def test_overall_timeout_is_not_retried():
    a = FlakyStub(MSGS, iu._Timeout("over 60s overall"), fail_on=1)
    made_second = FlakyStub(MSGS)
    with pytest.raises(ib.BucketsError) as ei:
        find([a, made_second])
    assert ei.value.step == "imap fetch" and "over 60s overall" in str(ei.value)
    assert made_second.calls == []


def test_non_timeout_fetch_error_is_not_retried():
    a = FlakyStub(MSGS, OSError("connection reset"), fail_on=1)
    second = FlakyStub(MSGS)
    with pytest.raises(ib.BucketsError) as ei:
        find([a, second])
    assert ei.value.step == "imap fetch" and "connection reset" in str(ei.value)
    assert second.calls == []


def test_timeout_at_non_fetch_step_is_not_retried():
    class SearchTimeout(FlakyStub):
        def _simple_command(self, name, *args):
            if name == "UID" and args and args[0] == "SEARCH":
                raise TimeoutError("timed out")
            return super()._simple_command(name, *args)
    second = FlakyStub(MSGS)
    with pytest.raises(ib.BucketsError) as ei:
        find([SearchTimeout(MSGS), second])
    assert ei.value.step == "imap search"
    assert second.calls == []


def test_socket_timeout_never_exceeds_overall_budget():
    _, made = find([FlakyStub(MSGS)], timeout=5)
    assert made == [5]


@pytest.fixture
def wired(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IMAP_ACCOUNT", OWNER)
    monkeypatch.setenv("IMAP_APP_PASSWORD", "app-pw")

    def use(stubs):
        it = iter(stubs)
        monkeypatch.setattr(iu.imaplib, "IMAP4_SSL", lambda h, p, timeout=None: next(it))
    return use


class _StderrHandler(logging.StreamHandler):
    """Writes to whatever sys.stderr is at emit time, so it lands in capsys's capture."""

    def __init__(self):
        super().__init__()

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, value):
        pass


@pytest.fixture
def prod_logging(capsys):
    """Send logging to the captured stderr the way production does (cli.configure_logging).
    pytest's own handlers make that basicConfig a no-op under test, so attach the same
    stderr handler and format by hand, for this test only."""
    root = logging.getLogger()
    handler = _StderrHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.WARNING)
    yield
    root.removeHandler(handler)
    root.setLevel(level)


def recent():
    n = datetime.now(UTC)
    return [cmsg(1, 2501, n - timedelta(hours=3), "Alice <alice@example.org>")]


def test_cli_failure_line_is_first_stderr_line(wired, prod_logging, capsys):
    settings_file()
    wired([FlakyStub(recent(), TimeoutError("timed out"), fail_on=1),
           FlakyStub(recent(), TimeoutError("timed out"), fail_on=1)])
    rc = cli.main(["inbox-buckets", "--since",
                   (datetime.now(UTC) - timedelta(days=1)).isoformat(), "--json"])
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    lines = cap.err.splitlines()
    assert lines[0].startswith("frontdesk inbox-buckets: imap fetch: timed out")
    assert "fetched 0 of 1 uids" in lines[0]


def test_cli_success_is_silent_on_stderr(wired, prod_logging, capsys):
    settings_file()
    wired([FlakyStub(recent())])
    rc = cli.main(["inbox-buckets", "--since",
                   (datetime.now(UTC) - timedelta(days=1)).isoformat(), "--json"])
    cap = capsys.readouterr()
    assert rc == 0 and cap.err == ""
    assert json.loads(cap.out)["total"] == 1


def test_no_retry_once_the_overall_deadline_has_passed(monkeypatch):
    """An overall alarm swallowed inside the old client's logout leaves no alarm armed; the
    deadline still blocks the retry, so a spent budget never buys a second, uncapped attempt."""
    clock = iter([0.0, 1000.0, 1000.0, 1000.0])
    monkeypatch.setattr(ib.time, "monotonic", lambda: next(clock))

    def fetch_socket_timeout(*a, **k):
        try:
            raise TimeoutError("timed out")
        except TimeoutError as e:
            raise ib.BucketsError("imap fetch", "timed out") from e

    monkeypatch.setattr(ib, "_run", fetch_socket_timeout)
    connects = []

    class Client:
        def logout(self):
            return ("BYE", [b""])

    def connect(h, p, t):
        connects.append(t)
        return Client()

    cfg = ib.iu.ImapConfig(host="h", account="a@b.c", password="x")
    with pytest.raises(ib.BucketsError) as ei:
        ib.find_buckets(cfg, ib.parse_since("2026-12-01T00:00:00+00:00"), connect=connect,
                        timeout=60)
    assert ei.value.step == "imap fetch"
    assert len(connects) == 1


def test_first_socket_is_shut_down_before_the_retry_connects():
    a = BrokenLogoutStub(MSGS, TimeoutError("timed out"), fail_on=1)
    b = FlakyStub(MSGS)
    order = []
    a.shutdown = lambda: order.append("shutdown-a")
    stubs = iter([a, b])

    def connect(h, p, t):
        order.append("connect")
        return next(stubs)
    classified = ib.find_buckets(cfg(), SINCE, now=NOW, connect=connect)
    assert order[:3] == ["connect", "shutdown-a", "connect"]
    assert sorted(bucket_ids(classified, "unanswered")) == ["2501", "2502"]


def test_shutdown_failure_never_masks_the_result():
    class BadShutdown(BrokenLogoutStub):
        def shutdown(self):
            raise OSError("already closed")
    classified, _ = find([BadShutdown(MSGS)])
    assert sorted(bucket_ids(classified, "unanswered")) == ["2501", "2502"]
