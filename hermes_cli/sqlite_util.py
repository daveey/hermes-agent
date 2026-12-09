"""Retired raw local SQL capability; transaction utilities are backend-neutral."""
from contextlib import contextmanager

from hermes_cli.project_store.transactions import write_txn
from persistence.core.errors import CapabilityUnsupported


def open_db(*args, **kwargs):
    raise CapabilityUnsupported("local SQL databases are retired; use profile persistence")


def add_column_if_missing(*args, **kwargs):
    raise CapabilityUnsupported("local SQL schema mutation is retired")


@contextmanager
def transaction(connection, *, immediate=False):
    try:
        if immediate:
            connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


__all__ = ["add_column_if_missing", "open_db", "transaction", "write_txn"]
