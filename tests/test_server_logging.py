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
