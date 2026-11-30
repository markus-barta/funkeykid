"""Suite-wide isolation (FUNK-52 review): no test may write the real AI log or cost ledger.

Many tests mock the AI providers; their calls now also reach the cost ledger and the log writer thread,
which would otherwise write to FUNKEYKID_DATA or /data (a real installation's history, if writable)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture(autouse=True)
def _isolated_ai_files(tmp_path_factory, monkeypatch):
    if "server" not in sys.modules:            # tests that never import server need nothing here
        try:
            import server  # noqa: F401
        except Exception:
            yield
            return
    server = sys.modules["server"]
    if not hasattr(server, "AI_COSTS_PATH"):
        yield
        return
    d = tmp_path_factory.mktemp("ai-files")      # its own folder: tests that list tmp_path see nothing extra
    monkeypatch.setattr(server, "AI_COSTS_PATH", str(d / "ai-costs.json"))
    monkeypatch.setattr(server, "AI_LOG_PATH", str(d / "ai-log.jsonl"))
    monkeypatch.setattr(server.set_backups, "folder", str(d / "set-backups"))      # FUNK-114
    monkeypatch.setattr(server.set_backups, "_newest", None)
    monkeypatch.setattr(server.set_backups, "_read", {})
    monkeypatch.setattr(server, "_costs", {"days": {}, "since": None})
    monkeypatch.setattr(server, "_costs_rev", 0)
    monkeypatch.setattr(server, "_costs_saved_rev", 0)
    monkeypatch.setattr(server, "_ai_log_lines", 0)
    monkeypatch.setattr(server, "_ai_log_tail_checked", False)
    monkeypatch.setattr(server, "_ai_log_saved", [])
    yield
    server._ai_log_flush(5)                    # queued writes land in the test folder before the real paths come back
