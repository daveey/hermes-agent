"""BB-specific private verifier; not Desktop evidence or execution authority.

Only verify is implemented in this inert prefix. Application and receipt recovery
must use the canonical Aurora transaction, never a local SQLite substitute.
"""
from .verify import Verified, verify

__all__ = ['Verified', 'verify']
