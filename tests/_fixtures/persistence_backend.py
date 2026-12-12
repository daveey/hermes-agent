"""Register the explicitly opted-in legacy fixture during staged Aurora migration.

Unconfigured tests use production Aurora adapters with a disposable in-memory CP.
The loader remains for the frozen legacy inventory and direct SQLite oracle tests.
"""
import importlib


def load_sqlite_test_module(part):
    return importlib.import_module("tests._fixtures.persistence_sqlite" + part)


def install():
    import persistence_assembly
    persistence_assembly._test_backend_loader = load_sqlite_test_module
