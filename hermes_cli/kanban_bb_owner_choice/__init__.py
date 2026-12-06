"""BB-specific private verifier; not Desktop evidence or execution authority.

Application uses the private canonical Aurora transaction after independent proof
reads. Receipt recovery is separate; no local SQLite substitute is permitted.
"""
from .apply import apply
from .verify import Verified, verify

__all__ = ['Verified', 'apply', 'verify']
