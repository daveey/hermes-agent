"""The cron pg-schema bridge client; no automatic replay of uncertain writes."""
from __future__ import annotations

import http.client
import json
import re
from persistence.core.errors import PersistenceError, PermanentStoreError, StoreUnavailable
import urllib.error
import urllib.request

from cron.storage.config import PrimaryConfig


class _BridgeRouteNotFound(StoreUnavailable):
    """An older control plane may not yet expose an observation route."""


class Row:
    def __init__(self, columns, values):
        self._columns = tuple(columns)
        self._values = tuple(values)

    def keys(self):
        return list(self._columns)

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                key = self._columns.index(key)
            except ValueError:
                raise IndexError(key) from None
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


class Cursor:
    def __init__(self, result):
        columns = tuple(result["columns"])
        rows = result["rows"]
        self._rows = iter(Row(columns, values) for values in rows)
        self.rowcount = result["rowcount"]
        self.description = [(c, None, None, None, None, None, None) for c in columns] or None

    def fetchone(self):
        return next(self._rows, None)

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return self._rows


class Connection:
    """The remote SQL interface used by cron; each transaction serializes writers within one home.

    Cron contains read-modify-write operations without an explicit BEGIN, relying on its local
    connection discipline. Acquire the CP's per-scope advisory lock before even those reads so
    multiple processes cannot race notepad caps, incident dedup or ledger transitions.
    """
    _ROOT = "/v1/stores/pg-schema/hermes_cron"
    _BEGIN = re.compile(r"^\s*BEGIN(?:\s+(?:DEFERRED|IMMEDIATE|EXCLUSIVE))?\s*;?\s*$", re.IGNORECASE)

    def __init__(self, config: PrimaryConfig):
        self.config = config
        self._tx_id = None
        self._closed = False

    @property
    def in_transaction(self):
        return self._tx_id is not None

    def _check_open(self):
        if self._closed:
            raise PermanentStoreError("Cannot operate on a closed cron connection")

    def _send_post(
        self,
        full_url: str,
        payload,
        *,
        headers: dict[str, str],
        timeout: float = 30,
        error_prefix: str = "cron control plane",
        include_error_detail: bool = False,
        close_on_transport_error: bool = True,
        method: str = "POST",
    ):
        from hermes_cli.aurora_pytest_guard import live_cp_refusal_message

        refusal = live_cp_refusal_message(full_url)
        if refusal:
            raise StoreUnavailable(refusal)
        data = json.dumps(payload).encode() if method == "POST" else None
        req = urllib.request.Request(full_url, data=data, headers=headers, method=method)
        try:
            # Do not inherit a proxy for loopback CP and never follow a redirect with the bearer.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
            with opener.open(req, timeout=timeout) as response:
                result = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            error = (PermanentStoreError if exc.code == 409 else
                     _BridgeRouteNotFound if exc.code == 404 else StoreUnavailable)
            if include_error_detail:
                try:
                    detail = exc.read().decode(errors="replace")
                except (http.client.HTTPException, OSError) as read_error:
                    detail = f"unreadable error response: {read_error}"
                raise error(f"{error_prefix} HTTP {exc.code}: {detail}") from None
            # Do not expose SQL parameters or server error bodies (cron payloads can be private).
            raise error(f"{error_prefix} HTTP {exc.code}") from None
        except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError) as exc:
            if close_on_transport_error:
                self._closed = True
            if include_error_detail:
                raise StoreUnavailable(f"{error_prefix} unavailable or invalid response: {exc}") from None
            raise StoreUnavailable(f"{error_prefix} unavailable ({type(exc).__name__})") from None
        if not isinstance(result, dict):
            if close_on_transport_error:
                self._closed = True
            raise StoreUnavailable(f"{error_prefix} returned a non-object")
        return result

    def _post(self, path, payload, *, timeout: float = 30):
        headers = {"Content-Type": "application/json", "X-Hermes-Store-Scope": self.config.scope}
        if self.config.token:
            headers["Authorization"] = f"Bearer {self.config.token}"
        return self._send_post(self.config.url + self._ROOT + path, payload, headers=headers, timeout=timeout)

    def pending_delivery_keys(self) -> tuple[str, ...]:
        """One short, read-only CP snapshot; no writer lock or retained transaction.

        Used by housekeeping's once-per-second watcher, not read-modify-write callers.
        The server owns the whole transaction so a timed-out observation leaks no tx handle.
        """
        self._check_open()
        headers = {"X-Hermes-Store-Scope": self.config.scope}
        if self.config.token:
            headers["Authorization"] = f"Bearer {self.config.token}"
        try:
            result = self._send_post(
                self.config.url + "/v1/stores/cron/pending-delivery-keys", None,
                headers=headers, timeout=0.5, method="GET",
            )
        except _BridgeRouteNotFound:
            return self._legacy_pending_delivery_keys()
        keys = result.get("execution_ids")
        if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
            raise StoreUnavailable("invalid cron queue observation")
        return tuple(keys)

    def _legacy_pending_delivery_keys(self) -> tuple[str, ...]:
        """Compatibility during CP expansion; only a missing route permits fallback."""
        try:
            result = self._post("/observe", {}, timeout=0.5)
        except _BridgeRouteNotFound:
            # Old control planes during rollout retain the existing fresh probe.
            result = self._post("/exec", {"read_only": True, "statements": [{
                "sql": "SELECT execution_id FROM deliveries WHERE status='pending' ORDER BY execution_id",
                "params": [],
            }]}, timeout=0.5)
        try:
            return tuple(row[0] for row in Cursor(result["results"][0]).fetchall())
        except (KeyError, IndexError, TypeError):
            raise StoreUnavailable("invalid cron queue observation") from None

    def exec_batch(self, statements, *, read_only: bool = False, timeout: float = 30) -> list[Cursor]:
        """Run one or more statements atomically in a single POST /exec round-trip.

        For write batches (``read_only=False``), prepends ``BEGIN IMMEDIATE`` inside the same
        server-side transaction so the CP acquires the per-scope advisory lock without burning
        separate ``tx/begin``, ``tx/exec``, and ``tx/commit`` HTTP round-trips.
        """
        self._check_open()
        if self._tx_id is not None:
            raise PermanentStoreError("Cannot run exec_batch while a transaction is open")
        payload_stmts = []
        if not read_only:
            payload_stmts.append({"sql": "BEGIN IMMEDIATE", "params": []})
        for sql, params in statements:
            payload_stmts.append({"sql": sql, "params": list(params)})
        result = self._post(
            "/exec",
            {"read_only": read_only, "statements": payload_stmts},
            timeout=timeout,
        )
        try:
            raw_results = result["results"]
            if not isinstance(raw_results, list):
                raise TypeError("results must be a list")
            offset = 0 if read_only else 1
            if len(raw_results) != len(statements) + offset:
                raise IndexError("statement result count mismatch")
            return [Cursor(r) for r in raw_results[offset:]]
        except (KeyError, IndexError, TypeError):
            raise StoreUnavailable("invalid cron control plane batch result") from None

    def exec_one(self, sql, parameters=(), *, read_only: bool = False, timeout: float = 30) -> Cursor:
        """Run a single statement atomically via POST /exec (1 HTTP round-trip)."""
        return self.exec_batch([(sql, parameters)], read_only=read_only, timeout=timeout)[0]

    def _begin(self):
        self._check_open()
        if self._tx_id is not None:
            return
        result = self._post("/tx/begin", {"read_only": False})
        tx_id = result.get("tx_id")
        if not isinstance(tx_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", tx_id):
            self._closed = True
            raise StoreUnavailable("cron control plane omitted transaction id")
        self._tx_id = tx_id
        try:
            self._post(f"/tx/{tx_id}/exec", {"sql": "BEGIN IMMEDIATE", "params": []})
        except BaseException:
            self.close()
            raise

    def execute(self, sql, parameters=()):
        self._begin()
        if self._BEGIN.fullmatch(sql):
            return Cursor({"columns": [], "rows": [], "rowcount": -1})
        try:
            result = self._post(f"/tx/{self._tx_id}/exec", {"sql": sql, "params": list(parameters)})
            return Cursor(result)
        except (KeyError, TypeError):
            raise StoreUnavailable("invalid cron control plane statement result") from None

    def executemany(self, sql, seq_of_parameters):
        self._begin()
        result = self._post(f"/tx/{self._tx_id}/exec",
                            {"sql": sql, "params_list": [list(p) for p in seq_of_parameters]})
        return Cursor(result)

    def commit(self):
        self._check_open()
        if self._tx_id is None:
            return
        tx_id, self._tx_id = self._tx_id, None
        try:
            self._post(f"/tx/{tx_id}/commit", {})
        except BaseException:
            # A lost commit reply has an unknown outcome. Never start another transaction here.
            self._closed = True
            raise

    def rollback(self):
        if self._tx_id is not None:
            tx_id, self._tx_id = self._tx_id, None
            try:
                self._post(f"/tx/{tx_id}/rollback", {})
            except PersistenceError:
                # Preserve the original caller error; the CP expires abandoned transactions.
                self._closed = True

    def close(self):
        self.rollback()
        self._closed = True

    def __enter__(self):
        self._check_open()
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
