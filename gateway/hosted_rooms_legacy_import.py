"""The legacy online local-room importer has been retired."""
from persistence.core.errors import StoreUnavailable


def import_legacy_rooms(*args, **kwargs):
    raise StoreUnavailable("Local hosted-room import is retired; use an offline migration tool")
