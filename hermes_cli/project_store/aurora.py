"""SQLite-shaped CP connection for the per-profile projects store.

Explicit non-live DB paths remain SQLite. Primary Aurora failures never fall back.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

from hermes_constants import get_hermes_home


class Row:
    """The sequence/mapping subset of sqlite3.Row consumed by projects_db."""

    def __init__(self, columns, values):
        self._columns = columns
        self._values = values

    def keys(self):
        return list(self._columns)

    def __getitem__(self, key):
        if isinstance(key, str):
            key = self._columns.index(key)
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


class Cursor:
    def __init__(self, result, row_factory):
        columns = result.get("columns", [])
        self._rows = iter(Row(columns, row) if row_factory is sqlite3.Row else tuple(row)
                          for row in result.get("rows", []))
        self.rowcount = result.get("rowcount", -1)
        self.description = [(c, None, None, None, None, None, None) for c in columns] or None

    def fetchone(self):
        return next(self._rows, None)

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return self._rows


def _read_env(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    from hermes_cli.env_loader import parse_dotenv_text

    # Reuse Hermes's tokenizer without interpolating or changing process env.
    return {key: value for key, value in parse_dotenv_text(text) if value is not None}


def open_primary(path: Path):
    """Only the context-bound live path may select Aurora (including explicit live paths)."""
    # Profile/root identity is logical: resolving a symlinked profile can turn it
    # into default and lose the root's inherited settings. Resolve only for I/O equality.
    home = get_hermes_home().expanduser()
    if path.expanduser().resolve() != (home / "projects.db").resolve():
        return None
    root = home.parent.parent if home.parent.name == "profiles" else home
    profile = home.name if home != root else "default"
    # Root defaults are inherited by named profiles, then profile files and process env win.
    sources = [
        _read_env(base / filename)
        for base in dict.fromkeys((root, home))
        for filename in (".env", "aurora-cp.env")
    ]
    sources.append(dict(os.environ))
    sources.reverse()
    primary = next((source["HERMES_AURORA_PRIMARY"] for source in sources
                    if "HERMES_AURORA_PRIMARY" in source), "")
    if primary.strip().lower() not in {"1", "true", "yes", "on"}:
        return None

    def value(*keys):
        # Resolve each alias family within a source before inheriting older defaults.
        return next((source[k] for source in sources for k in keys if source.get(k)), "")

    url = value("HERMES_AURORA_CP_URL", "HERMES_CONTROL_PLANE_URL") or "http://127.0.0.1:8780"
    token = value("HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN")
    if not token:
        raise sqlite3.OperationalError("Aurora projects primary requires a control-plane token")
    return Connection(url, token, profile)


class Connection:
    """Statements and explicit transactions use the restricted pg-schema bridge."""

    def __init__(self, url: str, token: str, profile: str):
        self.url = url.rstrip("/")
        self.token = token
        self.profile = profile
        self.row_factory = sqlite3.Row
        self.isolation_level = None
        self._tx_id = None
        self._closed = False

    @property
    def in_transaction(self):
        return self._tx_id is not None

    def _post(self, suffix, body):
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database")
        payload = {**body, "profile": self.profile}
        request = urllib.request.Request(
            f"{self.url}/v1/stores/pg-schema/projects/{suffix}",
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode(errors="replace")
            except (http.client.HTTPException, OSError) as read_error:
                detail = f"unreadable error response: {read_error}"
            error = sqlite3.IntegrityError if exc.code == 409 else sqlite3.OperationalError
            raise error(f"Aurora projects HTTP {exc.code}: {detail}") from None
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
            raise sqlite3.OperationalError(f"Aurora projects unavailable or invalid response: {exc}") from None

    def execute(self, sql, parameters=()):
        command = sql.strip().rstrip(";").upper()
        if re.fullmatch(r"BEGIN(?: IMMEDIATE| DEFERRED| EXCLUSIVE)?", command):
            if self.in_transaction:
                raise sqlite3.OperationalError("cannot start a transaction within a transaction")
            self._tx_id = self._post("tx/begin", {"read_only": False})["tx_id"]
            return Cursor({}, self.row_factory)
        if command in {"COMMIT", "ROLLBACK"}:
            self._finish(command.lower())
            return Cursor({}, self.row_factory)
        return self._execute({"sql": sql, "params": list(parameters)})

    def _execute(self, statement):
        if self._tx_id:
            result = self._post(f"tx/{self._tx_id}/exec", statement)
        else:
            result = self._post("exec", {"read_only": False, "statements": [statement]})["results"][0]
        return Cursor(result, self.row_factory)

    def executemany(self, sql, parameters):
        rows = [list(row) for row in parameters]
        if not rows:
            return Cursor({"rowcount": 0}, self.row_factory)
        return self._execute({"sql": sql, "params_list": rows})

    def _finish(self, operation):
        if self._tx_id:
            # Never replay an uncertain commit. A failed connection must be discarded.
            tx_id, self._tx_id = self._tx_id, None
            try:
                self._post(f"tx/{tx_id}/{operation}", {})
            except BaseException:
                # Even cancellation or an unexpected protocol failure leaves the outcome unknown.
                self._closed = True
                raise

    def commit(self):
        self._finish("commit")

    def rollback(self):
        self._finish("rollback")

    def close(self):
        if not self._closed:
            try:
                self.rollback()
            finally:
                self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
