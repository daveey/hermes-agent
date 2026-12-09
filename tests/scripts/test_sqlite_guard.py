"""Behavioral controls for the production SQLite engine regression guard."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('sqlite_guard', ROOT / 'scripts/check_sqlite.py')
assert SPEC is not None and SPEC.loader is not None
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


class SQLiteGuardTests(unittest.TestCase):
    def test_committed_repository_is_guarded_from_another_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, str(ROOT / 'scripts/check_sqlite.py')],
                cwd=directory, capture_output=True, text=True, timeout=90, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_engine_spellings_and_aliases_are_rejected(self):
        samples = [
            'import sqlite3 as engine\nengine.connect("state.db")',
            'from sqlite3.dbapi2 import connect as open_db',
            'import aiosqlite',
            'import _sqlite3',
            'import pysqlite3',
            'import apsw',
            'import importlib\nimportlib.import_module("sqlite3").connect(":memory:")',
            '__import__("sqlite3.dbapi2")',
        ]
        for source in samples:
            with self.subTest(source=source):
                self.assertTrue(guard.sqlite_lines('runtime.py', source))
        for path, source in [
            ('runtime.sh', 'sqlite3 "$HOME/state.db" "select 1"'),
            ('runtime.ts', 'import Database from "better-sqlite3";'),
            ('runtime.js', 'const sql = require("node:sqlite");'),
        ]:
            self.assertTrue(guard.sqlite_lines(path, source))

    def test_comments_and_documentation_are_not_engine_access(self):
        self.assertEqual(guard.sqlite_lines('runtime.py',
            '# import sqlite3\n"""sqlite3.connect is forbidden."""\nx = "state.db"\n'), [])
        self.assertEqual(guard.sqlite_lines('runtime.sh', '# sqlite3 is retired\ntrue\n'), [])

    def test_source_forms_are_included_in_repository_scan(self):
        sources = {
            'runtime.jsx': 'const db = require("better-sqlite3");',
            'runtime.mts': 'import db from "node:sqlite";',
            'runtime.cts': 'const db = require("better-sqlite3");',
            'bin/shell': '#!/usr/bin/env bash\nsqlite3 state.db "select 1"',
            'bin/python': '#!/usr/bin/env python3\nimport sqlite3',
            'bin/node': '#!/usr/bin/env node\nrequire("node:sqlite")',
            'bin/clean': '#!/bin/sh\nprintf ok',
            'README': 'SQLite documentation',
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for path, text in sources.items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
            failures = guard.scan(root, list(sources), {'test_patterns': [], 'files': {}})
            self.assertEqual({failure.split(':')[0] for failure in failures},
                set(sources) - {'bin/clean', 'README'})

    def test_literal_import_and_cli_bypasses_fail_repository_scan(self):
        sources = [
            'import importlib\nimportlib.import_module(name="sqlite3").connect("state.db")',
            'from importlib import import_module as load\nload(name="sqlite3.dbapi2")',
            'import builtins\nbuiltins.__import__("sqlite3")',
            'from builtins import __import__ as load\nload("sqlite3")',
            'from importlib import *\nimport_module("sqlite3")',
            'from subprocess import *\nrun(["sqlite3", "state.db"])',
            'def unrelated():\n import json as __import__\ndef runtime():\n return __import__("sqlite3")',
            'import subprocess\nsubprocess.Popen(["db-reader", "state.db"], -1, "/usr/bin/sqlite3")',
            'import subprocess\nsubprocess.Popen("true; sqlite3 state.db", -1, None, None, None, None, None, False, True)',
            'import subprocess\nsubprocess.run(["echo", "-c", "sqlite3 state.db"], executable="/bin/sh")',
            'import subprocess\nsubprocess.getoutput("sqlite3 state.db")',
            'from subprocess import getstatusoutput as run\nrun(cmd="sqlite3 state.db")',
            'import subprocess\nsubprocess.run(["sqlite3", "state.db", "SELECT 1"], check=True)',
            'import subprocess\nsubprocess.run(["env", "sqlite3", "state.db"])',
            'import subprocess\nsubprocess.run(["nice", "sqlite3", "state.db"])',
            'import subprocess\nsubprocess.run(["python3", "-c", "import sqlite3"])',
            'import subprocess\nsubprocess.run(["python3", "-c", "import apsw"])',
            'import subprocess\nsubprocess.run(["python3", "-c", "import aiosqlite"])',
            'import subprocess\nsubprocess.run(["python3", "-c", "import pysqlite3"])',
            'import os\nos.execl("/usr/bin/sqlite3", "sqlite3", "state.db")',
            'import asyncio\nasyncio.create_subprocess_exec("sqlite3", "state.db")',
            'from asyncio import create_subprocess_shell as launch\nlaunch("sqlite3 state.db")',
            'import os\nos.posix_spawn("/usr/bin/sqlite3", ["sqlite3", "state.db"], os.environ)',
            'from os import posix_spawnp as launch\nlaunch("sqlite3", ["sqlite3", "state.db"], {})',
            'from os import spawnv as launch\nlaunch(0, "/usr/bin/sqlite3", ["sqlite3", "state.db"])',
            'import subprocess\nsubprocess.run(["db-reader", "state.db"], executable="/usr/bin/sqlite3")',
            'from subprocess import Popen as spawn\nspawn(args=["/usr/bin/sqlite3", "state.db"])',
            'import os\nos.system("sqlite3 state.db")',
            'import os\nos.system("/usr/bin/env sqlite3 state.db")',
            'import os\nos.system("time sqlite3 state.db")',
            'import os\nos.system("arbitrary-wrapper sqlite3 state.db")',
            'import os\nos.popen("/usr/bin/env sqlite3 state.db")',
            'import subprocess\nsubprocess.run("/usr/bin/env sqlite3 state.db", shell=True)',
            'import os\nos.popen(cmd="sqlite3 state.db")',
            'import subprocess\nsubprocess.run("true; sqlite3 state.db", shell=True)',
            'import os\nos.system("true && sqlite3 state.db")',
            'import os\nos.popen("true\\nsqlite3 state.db")',
            'import os\nos.system("true # comment\\nsqlite3 state.db")',
            'import os\nos.system(\'sh -c "sqlite3 state.db"\')',
            'import subprocess\nsubprocess.run(["bash", "-lc", "true; sqlite3 state.db"])',
            'import os\nos.system("! sqlite3 state.db")',
            'import os\nos.system(">/dev/null sqlite3 state.db")',
            'import os\nos.system("2>/dev/null sqlite3 state.db")',
            'def first():\n from importlib import import_module as load\n load("sqlite3")\ndef second():\n from json import loads as load\n load("{}")',
            'from importlib import import_module as load\ndef first():\n load("sqlite3")\n def nested():\n  from json import loads as load\n  load("{}")',
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for source in sources:
                with self.subTest(source=source):
                    (root / 'runtime.py').write_text(source)
                    self.assertTrue(guard.scan(root, ['runtime.py'], {'test_patterns': [], 'files': {}}))

    def test_diagnostic_strings_are_not_engine_access(self):
        self.assertEqual(guard.sqlite_lines('runtime.py',
            'import asyncio\nasyncio.create_subprocess_exec("true")\nasyncio.create_subprocess_shell("echo ok")'), [])
        self.assertEqual(guard.sqlite_lines('runtime.py',
            'import os\nos.posix_spawn("/usr/bin/true", ["true"], {})'), [])
        self.assertEqual(guard.sqlite_lines('runtime.py',
            'logger.info("sqlite3")\nraise RuntimeError("sqlite3.connect is prohibited")'), [])
        self.assertEqual(guard.sqlite_lines('runtime.py',
            'import os\nos.system("echo sqlite3")\nos.popen(\'printf "%s" "; sqlite3"\')'), [])
        self.assertEqual(guard.sqlite_lines('runtime.py',
            'import os\nos.system("! true")\nos.system(\'echo "! sqlite3"\')'), [])
        self.assertEqual(guard.sqlite_lines('runtime.py',
            'import os\nos.popen(cmd="echo sqlite3")'), [])

    def test_unsupported_literal_shell_programs_fail_closed(self):
        # This deliberately refuses even harmless programs outside the grammar;
        # no parsed-clean claim is made about comments, multiline or nested shells.
        for command in ['echo ok # comment\ntrue', 'sh -c "echo ok"']:
            self.assertTrue(guard.shell_engine(command))

    def test_ui_vocabulary_and_non_engine_launches_are_not_access(self):
        for source in ['const icons = {sqlite: "database"};', 'const ext = /\\.(db|sqlite3)$/;',
                       '/** sqlite3 persistence is retired */\nconst active = true;']:
            self.assertEqual(guard.sqlite_lines('view.ts', source), [])
        for source in ['const url = "https://example.test"; require("sqlite3");',
                       'import /* split */ ("node:sqlite");',
                       'import {Database}\nfrom "better-sqlite3";']:
            self.assertTrue(guard.sqlite_lines('runtime.ts', source))
        self.assertEqual(guard.sqlite_lines('installer.py',
            'import subprocess\nsubprocess.run(["sudo", "true"])\nsubprocess.run(["bash", "-c", "echo ok"])'), [])

    def test_allowlist_is_path_scoped_and_malformed_source_fails_closed(self):
        policy = {'test_patterns': ['tests/*'], 'files': {'ops/migrate.py': 'one-shot migration'}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sources = {
                'runtime.py': 'import sqlite3',
                'new/nested.py': 'from sqlite3 import connect',
                'tests/fixture.py': 'import sqlite3',
                'ops/migrate.py': 'import sqlite3',
                'ops/not_migration.py': 'import sqlite3',
                'malformed.py': 'def broken(',
            }
            for path, source in sources.items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(source)
            failures = guard.scan(root, list(sources), policy)
            self.assertEqual({line.split(':')[0] for line in failures},
                {'runtime.py', 'new/nested.py', 'ops/not_migration.py', 'malformed.py'})
            self.assertFalse(guard.allowed('runtime/tests_fake.py', policy))
            self.assertFalse(guard.allowed('ops/migrate_copy.py', policy))


if __name__ == '__main__':
    unittest.main()