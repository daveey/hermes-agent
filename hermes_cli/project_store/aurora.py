"""SQL-shaped CP connection for the per-profile projects store.

Only the context-bound live path is supported. Aurora failures never fall back.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlencode

from cron.storage.config import PrimaryConfig
from cron.storage.connection import Connection as ScopedConnection, Cursor
from persistence.core.errors import StoreUnavailable, PermanentStoreError
from hermes_cli import aurora_env
from hermes_constants import get_hermes_home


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
        aurora_env.load_profile_aurora_env(base, filename, allow_empty=True)
        for base in dict.fromkeys((root, home))
        for filename in (".env", "aurora-cp.env")
    ]
    sources.append(dict(os.environ))
    sources.reverse()
    if not aurora_env.retired_store_enabled("HERMES_AURORA_PROJECTS", sources):
        return None

    url = aurora_env.resolve_cp_url(sources=sources, keys=aurora_env.AURORA_URL_ENV_KEYS, default=aurora_env.DEFAULT_CP_URL)
    token = aurora_env.resolve_cp_token(sources=sources, keys=aurora_env.PRIMARY_TOKEN_ENV_KEYS) or ""
    if not token:
        raise StoreUnavailable("Aurora projects primary requires a control-plane token")
    return Connection(url, token, profile)


class Connection(ScopedConnection):
    """Statements and explicit transactions use the restricted pg-schema bridge."""

    _ROOT = "/v1/stores/pg-schema/projects"
    _BEGIN_CMD = re.compile(r"BEGIN(?: IMMEDIATE| DEFERRED| EXCLUSIVE)?")

    def __init__(self, url: str, token: str, profile: str):
        self.url = url.rstrip("/")
        self.token = token
        self.profile = profile
        self.isolation_level = None
        super().__init__(PrimaryConfig(self.url, self.token, self.profile))

    def _check_open(self):
        if self._closed:
            raise PermanentStoreError("Cannot operate on a closed database")

    def _post(self, suffix, body, *, timeout: float = 15):
        self._check_open()
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        return self._send_post(
            f"{self.url}{self._ROOT}/{suffix.lstrip('/')}",
            {**body, "profile": self.profile},
            headers=headers,
            timeout=timeout,
            error_prefix="Aurora projects",
            include_error_detail=True,
            close_on_transport_error=False,
        )

    def display_snapshot(self) -> dict:
        """Fresh typed read; explicit transactions continue to use their own source."""
        self._check_open()
        return self._send_post(
            f"{self.url}/v1/stores/projects/snapshot?" + urlencode({
                "profile": self.profile, "include_archived": "true",
            }),
            None,
            method="GET",
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=15,
            error_prefix="Aurora projects snapshot",
            close_on_transport_error=False,
        )

    def observed_revision(self) -> int:
        """A bounded-staleness display hint, never writer/RMW authority."""
        from cron.storage.connection import _BridgeRouteNotFound

        self._check_open()
        try:
            result = self._post("observe", {}, timeout=0.5)
        except _BridgeRouteNotFound:
            result = self._post("exec", {"read_only": True, "statements": [{
                "sql": "SELECT COALESCE(MAX(revision),0) FROM change_revisions", "params": [],
            }]}, timeout=0.5)
        revision = result["results"][0]["rows"][0][0]
        if type(revision) is not int or revision < 0:
            raise ValueError("Invalid Aurora projects revision")
        return revision

    def execute(self, sql, parameters=()):
        command = sql.strip().rstrip(";").upper()
        if self._BEGIN_CMD.fullmatch(command):
            if self.in_transaction:
                raise StoreUnavailable("cannot start a transaction within a transaction")
            self._tx_id = self._post("tx/begin", {"read_only": False})["tx_id"]
            return Cursor({"columns": (), "rows": (), "rowcount": -1})
        if command in {"COMMIT", "ROLLBACK"}:
            self._finish(command.lower())
            return Cursor({"columns": (), "rows": (), "rowcount": -1})
        return self._execute({"sql": sql, "params": list(parameters)})

    def _execute(self, statement):
        if self._tx_id:
            result = self._post(f"tx/{self._tx_id}/exec", statement)
        else:
            result = self._post("exec", {"read_only": False, "statements": [statement]})["results"][0]
        return Cursor(result)

    def executemany(self, sql, parameters):
        rows = [list(row) for row in parameters]
        if not rows:
            return Cursor({"columns": (), "rows": (), "rowcount": 0})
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