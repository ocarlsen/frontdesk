"""Background-thread failures in the web server go through logging at WARNING, type name only:
an exception's message can quote mail text, so it must never reach the log (#118)."""
import logging

from frontdesk.web import server


def test_sync_soon_failure_logs_type_name_only(monkeypatch, caplog, tmp_path):
    def boom(db_path, settings):
        raise ValueError("Subject: private mail text")

    monkeypatch.setattr(server, "run_sync", boom)
    monkeypatch.setattr(server.config, "settings", lambda: {})
    monkeypatch.setattr(server, "_record_sync", lambda *a, **k: None)
    with caplog.at_level(logging.WARNING, logger="frontdesk.web.server"):
        server.sync_soon(tmp_path / "x.db").join(timeout=5)
    msgs = [r.getMessage() for r in caplog.records if r.name == "frontdesk.web.server"]
    assert msgs == ["sync after connect: ValueError"]
    assert all(r.levelno == logging.WARNING and r.exc_info is None for r in caplog.records
               if r.name == "frontdesk.web.server")
    assert "private mail text" not in caplog.text


def test_configure_logging_keeps_dependency_info_quiet():
    """At INFO, google_auth_oauthlib logs the OAuth redirect line (authorization code included)
    and httpx2 logs every model request; the CLI's root level must stay at WARNING."""
    from frontdesk.__main__ import configure_logging

    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    root.handlers.clear()   # basicConfig is a no-op while pytest's handlers are attached
    try:
        configure_logging()
        # One stderr handler installed: proves basicConfig ran (root is WARNING by default anyway).
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0], logging.StreamHandler)
        fmt = root.handlers[0].formatter
        assert fmt is not None and fmt._fmt == "%(asctime)s %(levelname)s %(message)s"
        assert root.level == logging.WARNING
        for name in ("google_auth_oauthlib.flow", "httpx2", "httpx", "anthropic"):
            assert not logging.getLogger(name).isEnabledFor(logging.INFO), name
        assert logging.getLogger("frontdesk.web.server").isEnabledFor(logging.WARNING)
    finally:
        for h in root.handlers[:]:
            root.removeHandler(h)
        root.handlers.extend(saved_handlers)
        root.setLevel(saved_level)
