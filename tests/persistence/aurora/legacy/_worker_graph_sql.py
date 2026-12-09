"""Audited SQL boundary for the restricted worker graph, not an SQL router.

SQLite's table authorizer cannot inspect bound values. In particular a schema
probe or a query for an unported coordination namespace must not silently return
empty. Permit the existing graph closures' narrow SQL shapes; refuse unknown
shapes touching these two multi-domain interfaces, including empty no-op writes.
This is a trusted-callback correctness fence, not a hostile-Python sandbox.
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from typing import Any

from persistence.aurora._worker_graph_rows import TABLES

_NAMES = frozenset(t.sql for t in TABLES)


def _namespace_sql(sql: str, params: Any) -> bool:
    normalized = ' '.join(re.sub(r"'(?:''|[^'])*'|[^']+", lambda m: m[0] if m[0].startswith("'") else m[0].lower(), sql).split())
    # These reads cannot address any namespace outside the populated graph.
    if re.fullmatch(r'select (?:key|value|key, ?value|count\(\*\)) from coordination(?: order by rowid)?', normalized):
        return True
    if re.fullmatch(r"select (?:key|value|key, ?value) from coordination where namespace ?= ?'state_meta' and key ?(?:= ?\?|glob \?|like \? escape '\\')(?: order by rowid)?", normalized):
        return True
    if re.fullmatch(r"update coordination set value ?= ?\? where namespace ?= ?'state_meta' and key ?= ?\?", normalized):
        return True
    if re.fullmatch(r"delete from coordination where namespace ?= ?'state_meta'(?: and key ?= ?\?)?", normalized):
        return True
    # Admit the COMPLETE reviewed statement, not a prefix: even a dormant
    # subquery/upsert arm or RETURNING read must not see unhydrated namespaces
    # as empty. Values are only bound parameters or SQL string literals (with
    # doubled quotes), never expressions. Keep the existing metadata upsert.
    scalar = r"(?:\?|'(?:''|[^'])*')"
    insert = re.fullmatch(
        r"insert(?: or replace)? into coordination(?: ?\(namespace, ?key, ?value\))?"
        rf" values ?\(('state_meta'|\?), ?{scalar}, ?{scalar}\)"
        r"(?: on conflict\(namespace, ?key\) do update set value ?= ?excluded\.value)?",
        normalized,
    )
    if insert is not None:
        return insert[1] == "'state_meta'" or (isinstance(params, (tuple, list)) and bool(params) and params[0] == 'state_meta')
    return False


def _schema_sql(sql: str, params: Any) -> bool:
    normalized = ' '.join(re.sub(r"'(?:''|[^'])*'|[^']+", lambda m: m[0] if m[0].startswith("'") else m[0].lower(), sql).split())
    return (normalized == "select 1 from sqlite_master where type='table' and name=?"
            and isinstance(params, (tuple, list)) and len(params) == 1 and params[0] in _NAMES)


class Cursor(sqlite3.Cursor):
    def execute(self, sql: str, parameters: Any = ()) -> Cursor:
        self.connection.prepare(sql, parameters)
        return super().execute(sql, parameters)

    def executemany(self, sql: str, seq_of_parameters: Any) -> Cursor:
        # Reauthorize bound namespace/schema predicates for EVERY parameter set,
        # not merely the first SQLite prepare of a cached statement.
        executed = False
        for parameters in seq_of_parameters:
            self.execute(sql, parameters)
            executed = True
        if not executed and self.connection.restricted:
            # With no bindings, neither execute nor SQLite's authorizer ran.
            # Refuse conservatively: a dummy execution could mutate the graph,
            # and SQL/namespace admission cannot be inferred from prior SQL.
            raise sqlite3.DatabaseError('worker graph empty executemany batch is unsupported')
        return self

    def executescript(self, sql_script: str) -> Cursor:
        if self.connection.restricted:
            raise sqlite3.DatabaseError('worker graph scripts are unsupported')
        return super().executescript(sql_script)


class Connection(sqlite3.Connection):
    restricted = False
    setup_only = False
    policy: Callable[..., int] | None = None

    def prepare(self, sql: str, parameters: Any) -> None:
        if not self.restricted:
            return
        if self.setup_only:
            existing = re.match(r'\s*CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+\w+\s*\(', sql, re.IGNORECASE)
            if existing is None:
                raise sqlite3.DatabaseError('worker graph setup must be an existing-table no-op')

        def authorize(action, arg1, arg2, database, source):
            if action == sqlite3.SQLITE_READ and arg1 == 'sqlite_master' and not _schema_sql(sql, parameters):
                return sqlite3.SQLITE_DENY
            if action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                if arg1 == 'coordination' and not _namespace_sql(sql, parameters):
                    return sqlite3.SQLITE_DENY
            return self.policy(action, arg1, arg2, database, source)
        # Reinstall even for identical SQL: SQLite otherwise caches authorization
        # independently of the bound namespace/schema target.
        self.set_authorizer(authorize)

    def cursor(self, factory=Cursor) -> Cursor:
        if self.restricted and factory is not Cursor:
            raise sqlite3.DatabaseError('worker graph cursor factory is unsupported')
        return super().cursor(factory)

    def execute(self, sql: str, parameters: Any = ()) -> Cursor:
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, seq_of_parameters: Any) -> Cursor:
        return self.cursor().executemany(sql, seq_of_parameters)

    def executescript(self, sql_script: str) -> Cursor:
        return self.cursor().executescript(sql_script)
