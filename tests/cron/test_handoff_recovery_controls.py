"""Cross-process lifetime exclusion and fail-closed logical recovery controls."""
from __future__ import annotations

from tests.fixtures import cron_sqlite as cron_sqlite_oracle

import json
import select
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from cron import notepad
from cron.storage import handoff, migrate_cron
from tests.cron import test_cron_handoff as helpers

sources = helpers.sources


@pytest.mark.parametrize("change", ["value", "schema", "absent-file", "absent-table"])
def test_checkpoint_recovery_rejects_logical_changes(sources, monkeypatch, change):
    home, remote = sources
    optional = home / "cron" / "notepad.db"
    if change == "absent-file":
        optional.unlink()
    elif change == "absent-table":
        with sqlite3.connect(optional) as conn:
            conn.execute("DROP TABLE cron_notepad")
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        helpers.insert_execution(conn, "completed")
    handoff.prepare(home)
    real = migrate_cron.migrate

    def unavailable(*args, **kwargs):
        if kwargs.get("catch_up"):
            raise sqlite3.OperationalError("CP unavailable")
        return real(*args, **kwargs)

    monkeypatch.setattr(migrate_cron, "migrate", unavailable)
    with pytest.raises(sqlite3.OperationalError, match="CP unavailable"):
        handoff.activate(home, connection_factory=lambda _: sqlite3.connect(remote))
    if change in ("absent-file", "absent-table"):
        with sqlite3.connect(optional) as conn:
            cron_sqlite_oracle.notepad_schema(conn)
        # Even restoring exact fence SQL must not hide the original absence.
        for operation in ("INSERT", "UPDATE", "DELETE"):
            with sqlite3.connect(optional) as conn:
                conn.execute(handoff._trigger("cron_notepad", operation)[1])
    else:
        with sqlite3.connect(home / "cron" / "executions.db") as conn:
            if change == "schema":
                conn.execute("ALTER TABLE executions ADD COLUMN injected TEXT")
            else:
                name, sql = handoff._trigger("executions", "UPDATE")
                conn.execute(f"DROP TRIGGER {name}")
                conn.execute("UPDATE executions SET error='changed'")
                conn.execute(sql)
    monkeypatch.setattr(migrate_cron, "migrate", real)
    with pytest.raises(RuntimeError, match="logical values/schema/absence changed"):
        handoff.activate(home, connection_factory=lambda _: sqlite3.connect(remote))
    assert json.loads((home / "cron-aurora-primary.json").read_text())["phase"] == "catching-up"


def test_cross_process_lease_and_retained_writer(sources):
    home, remote = sources
    path = home / "cron" / "executions.db"
    with sqlite3.connect(path) as conn:
        helpers.insert_execution(conn, "completed")
    code = '''
import sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from cron.storage.fence import activity
home = Path(sys.argv[1])
conn = sqlite3.connect(home / 'cron' / 'executions.db')
conn.execute("SELECT * FROM executions").fetchall()
with activity(home):
    print('LEASED', flush=True)
    sys.stdin.readline()
print('RELEASED', flush=True)
sys.stdin.readline()
try:
    conn.execute("UPDATE executions SET error='late'")
except sqlite3.IntegrityError as exc:
    assert 'cron handoff' in str(exc)
    print('FENCED', flush=True)
else:
    raise AssertionError('retained writer admitted after activation')
finally:
    conn.close()
'''
    proc = subprocess.Popen([sys.executable, "-c", code, str(home), str(Path(__file__).resolve().parents[2])],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert select.select([proc.stdout], [], [], 10)[0]
        assert proc.stdout.readline().strip() == "LEASED"
        assert handoff.prepare(home)["phase"] == "draining"
        with pytest.raises(RuntimeError, match="source activity still in flight"):
            handoff.activate(home, connection_factory=lambda _: sqlite3.connect(remote))
        proc.stdin.write("release\n")
        proc.stdin.flush()
        assert select.select([proc.stdout], [], [], 10)[0]
        assert proc.stdout.readline().strip() == "RELEASED"
        assert handoff.prepare(home)["phase"] == "frozen"
        handoff.activate(home, connection_factory=lambda _: sqlite3.connect(remote))
        stdout, stderr = proc.communicate("write\n", timeout=10)
        assert proc.returncode == 0, stderr
        assert stdout.strip() == "FENCED"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)
