"""Send limits hold at confirm too (#110): many prepares then many confirms cannot all queue."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from test_sending import SEEN, FakeGmail

from frontdesk import sending
from frontdesk.actions import ActionError
from frontdesk.items import Item, Message
from frontdesk.store import Store


def clock() -> datetime:
    """Rows get created_at from the real clock, so each test reads the real clock when it starts
    (never at import: a module-level time goes stale while the rest of the suite runs)."""
    return datetime.now(UTC).replace(microsecond=0)


def store(tmp_path, threads=12):
    s = Store(tmp_path / "s.db")
    for i in range(1, threads + 1):
        s.upsert_item(Item(id=f"gmail:t{i}", source="gmail", account="owner@example.com",
                           subject="Lunch", participants=[], updated_at=SEEN,
                           messages=[Message("Ann <ann@example.com>", SEEN, "Lunch?")]))
    return s


def prep(s, g, thread, key, now):
    return sending.prepare(s, f"gmail:t{thread}", "Thursday works.", SEEN, g,
                           f"click-{key:04d}", now=now)["action_id"]


def status(s, aid):
    return sending.status(s, aid)["status"]


def test_eleventh_confirm_is_refused_after_many_prepares(tmp_path):
    s, g = store(tmp_path), FakeGmail()
    NOW = clock()
    ids = [prep(s, g, i, i, NOW) for i in range(1, 13)]   # all prepared before any confirm
    for aid in ids[:10]:
        assert sending.confirm(s, aid, now=NOW)["status"] == "queued"
    for aid in ids[10:]:
        with pytest.raises(ActionError, match="10 an hour"):
            sending.confirm(s, aid, now=NOW)
        assert status(s, aid) == "prepared"           # refused, not queued, not stale
    assert sum(status(s, a) == "queued" for a in ids) == 10


def test_interleaved_prepares_and_confirms_stop_at_ten(tmp_path):
    s, g = store(tmp_path), FakeGmail()
    NOW = clock()
    ids = [prep(s, g, 1, 1, NOW), prep(s, g, 2, 2, NOW)]
    queued, refused = 0, 0
    for i in range(3, 13):
        ids.append(prep(s, g, i, i, NOW))           # prepare ahead of the confirms
        sending.confirm(s, ids[queued], now=NOW)
        queued += 1
    for aid in ids[queued:]:
        try:
            sending.confirm(s, aid, now=NOW)
            queued += 1
        except ActionError as e:
            assert "10 an hour" in str(e)
            refused += 1
    assert (queued, refused) == (10, 2)


def test_second_send_to_one_thread_within_ten_minutes_is_refused_at_confirm(tmp_path):
    s, g = store(tmp_path), FakeGmail()
    NOW = clock()
    a, b = prep(s, g, 1, 1, NOW), prep(s, g, 1, 2, NOW)   # both prepared: nothing live yet
    sending.confirm(s, a, now=NOW)
    with pytest.raises(ActionError, match="last 10 minutes"):
        sending.confirm(s, b, now=NOW + timedelta(minutes=9))
    assert status(s, b) == "prepared"
    later = NOW + timedelta(minutes=11)               # the gap has passed: it may go now
    assert sending.confirm(s, b, now=later)["status"] == "queued"


def test_a_send_prepared_long_ago_counts_from_its_confirm(tmp_path):
    s, g = store(tmp_path), FakeGmail()
    NOW = clock()
    ids = [prep(s, g, i, i, NOW) for i in range(1, 12)]
    old = (NOW - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with s.tx() as db:                                 # prepared two hours ago
        db.execute("UPDATE actions SET created_at=?", (old,))
    for aid in ids[:10]:
        sending.confirm(s, aid, now=NOW)
    with pytest.raises(ActionError, match="10 an hour"):
        sending.confirm(s, ids[10], now=NOW)
    with pytest.raises(ActionError, match="10 an hour"):  # and prepare sees them too
        prep(s, g, 12, 12, NOW)


def test_refused_confirm_leaves_no_open_transaction(tmp_path):
    s, g = store(tmp_path), FakeGmail()
    NOW = clock()
    a, b = prep(s, g, 1, 1, NOW), prep(s, g, 1, 2, NOW)
    sending.confirm(s, a, now=NOW)
    with pytest.raises(ActionError):
        sending.confirm(s, b, now=NOW)
    assert not s.db.in_transaction
    other = Store(tmp_path / "s.db")                  # another connection can still write
    assert sending.cancel(other, a)["status"] == "cancelled"
