"""Register the SQLite parity backend only from explicit pytest bootstraps."""
import importlib


def load_sqlite_test_module(part):
    return importlib.import_module("tests._fixtures.persistence_sqlite" + part)


def install():
    import persistence_assembly
    persistence_assembly._test_backend_loader = load_sqlite_test_module
