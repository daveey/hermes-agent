"""Deterministic regressions for the independently reviewed handoff races."""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from cron import delivery_outcome, delivery_queue, executions, jobs, notepad
from cron.storage import handoff, migrate_cron
from tests.cron import test_cron_handoff as helpers

sources = helpers.sources


@pytest.mark.parametrize("missing", ["file", "table"])
def test_constructor_inflight_prevents_ready_and_preserves_optional_absence(sources, monkeypatch, missing):
    from tests.fixtures import cron_sqlite as sqlite_util
    from tests.fixtures.cron_sqlite import install_cron_sqlite
    install_cron_sqlite(monkeypatch)
    home, _remote = sources
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_AURORA_CRON", "0")
    monkeypatch.setattr(notepad, "NOTEPAD_FILE", None)
    path = home / "cron" / "notepad.db"
    if missing == "file":
        path.unlink()
    else:
        with sqlite3.connect(path) as conn:
            conn.execute("DROP TABLE cron_notepad")
    entered, release = threading.Event(), threading.Event()
    real = sqlite_util.open_db

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite_util, "open_db", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(notepad.set_note, "job", "late", "must be included")
        try:
            assert entered.wait(10)
            result = handoff.prepare(home)
            assert result["phase"] == "draining"
            if missing == "file":
                assert not path.exists()
            else:
                with sqlite3.connect(path) as conn:
                    assert conn.execute("PRAGMA table_info(cron_notepad)").fetchall() == []
        finally:
            release.set()
        future.result(timeout=10)
    assert handoff.prepare(home)["phase"] == "frozen"
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT value FROM cron_notepad").fetchone()[0] == "must be included"
    with pytest.raises(sqlite3.OperationalError, match="fenced"):
        notepad.set_note("job", "late", "forbidden")


def test_pending_retry_accepts_real_checkpoint_only_if_logically_identical(sources, monkeypatch):
    home, remote = sources
    retained = sqlite3.connect(home / "cron" / "executions.db")
    retained.execute("PRAGMA journal_mode=WAL")
    helpers.insert_execution(retained, "completed")
    handoff.prepare(home)
    real = migrate_cron.migrate

    def fail_after_checkpoint(*args, **kwargs):
        if kwargs.get("catch_up"):
            retained.close()  # last real WAL holder naturally checkpoints/removes WAL
            raise sqlite3.OperationalError("CP unavailable")
        return real(*args, **kwargs)

    monkeypatch.setattr(migrate_cron, "migrate", fail_after_checkpoint)
    with pytest.raises(sqlite3.OperationalError, match="CP unavailable"):
        handoff.activate(home, connection_factory=lambda _: sqlite3.connect(remote))
    pending = json.loads((home / "cron-aurora-primary.json").read_text())
    assert pending["phase"] == "catching-up"
    assert migrate_cron.data_fence(pending["initial"]["after"]) != migrate_cron.data_fence(migrate_cron.stamps(home))
    monkeypatch.setattr(migrate_cron, "migrate", real)
    assert handoff.activate(home, connection_factory=lambda _: sqlite3.connect(remote))["phase"] == "ready"


def test_real_drain_cannot_freeze_between_finish_and_outcome_writeback(sources, monkeypatch):
    from tests.fixtures.cron_sqlite import install_cron_sqlite
    install_cron_sqlite(monkeypatch)
    home, remote = sources
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_AURORA_CRON", "0")
    monkeypatch.setattr(delivery_queue, "DELIVERY_DB", None)
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", None)
    job = jobs.create_job(prompt="fixture", schedule="every 1h")
    job.update(last_status="delivery_queued", canonical_completions=["one"], last_delivery_error=None)
    jobs.save_jobs([job])
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        helpers.insert_execution(conn, "completed")
        conn.execute("UPDATE executions SET delivery_outcome='queued', job_id=?", (job["id"],))
    delivery_queue.enqueue("one", job, "payload")
    real = delivery_outcome.settle_quietly

    def paused(*args):
        # Actual drain has already committed terminal status, but not settled the ledger/job.
        assert delivery_queue.get_status("one")["status"] == "delivered"
        assert handoff.prepare(home)["phase"] == "draining"
        real(*args)

    monkeypatch.setattr(delivery_outcome, "settle_quietly", paused)
    sent = []
    assert delivery_queue.drain(lambda *args: sent.append(args) or None) == 1
    assert len(sent) == 1
    assert jobs.get_job(job["id"])["last_status"] == "ok"
    assert jobs.get_job(job["id"])["last_delivery_error"] is None
    assert handoff.prepare(home)["phase"] == "frozen"
    monkeypatch.setenv("HERMES_AURORA_CRON", "1")
    handoff.activate(home, connection_factory=lambda _: sqlite3.connect(remote))
    with sqlite3.connect(remote) as conn:
        assert conn.execute("SELECT status,delivery_outcome FROM executions").fetchone() == ("completed", "delivered")
    assert len(sent) == 1

@pytest.mark.parametrize("failure", ["ledger", "job"])
def test_failed_postsend_bookkeeping_remains_draining_until_idempotent_repair(sources, monkeypatch, failure):
    from tests.fixtures.cron_sqlite import install_cron_sqlite
    install_cron_sqlite(monkeypatch)
    home, _remote = sources
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_AURORA_CRON", "0")
    monkeypatch.setattr(delivery_queue, "DELIVERY_DB", None)
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", None)
    job = jobs.create_job(prompt="fixture", schedule="every 1h")
    job.update(last_status="delivery_queued", canonical_completions=["one"], last_delivery_error=None)
    jobs.save_jobs([job])
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        helpers.insert_execution(conn, "completed")
        conn.execute("UPDATE executions SET delivery_outcome='queued', job_id=?", (job["id"],))
    delivery_queue.enqueue("one", job, "payload")
    target, name = ((executions, "settle_delivery_outcome") if failure == "ledger"
                    else (delivery_outcome, "_settle_job_record"))
    original = getattr(target, name)

    def unavailable(*args):
        raise sqlite3.OperationalError("write-back unavailable")

    monkeypatch.setattr(target, name, unavailable)
    sent = []
    assert delivery_queue.drain(lambda *args: sent.append(args) or None) == 1
    assert delivery_queue.get_status("one")["status"] == "delivered"
    assert handoff.prepare(home)["phase"] == "draining"
    monkeypatch.setattr(target, name, original)
    assert delivery_outcome.settle_queued_delivery(job["id"], "one")
    assert jobs.get_job(job["id"])["last_status"] == "ok"
    assert executions.latest_execution(job["id"])["delivery_outcome"] == "delivered"
    assert handoff.prepare(home)["phase"] == "frozen"
    assert len(sent) == 1