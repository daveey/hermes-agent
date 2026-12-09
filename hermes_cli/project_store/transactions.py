"""Explicit transactions for control-plane SQL-shaped connections."""
from contextlib import contextmanager


@contextmanager
def write_txn(connection):
    """Commit once, roll back failed work, and never replay an uncertain commit."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
    except BaseException:
        connection.rollback()
        raise
    else:
        connection.commit()
