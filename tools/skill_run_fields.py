"""Pure run metadata contract, shared by capture and local lifecycle writers."""
import hashlib


def held_out_for_card(card_id: str) -> bool:
    return int(hashlib.sha256(card_id.encode("utf-8")).hexdigest()[:8], 16) % 10 < 3


def preserve_capture(old: dict, new: dict | None) -> dict:
    """Caller handoffs may replace metadata but not observed skill evidence."""
    merged = dict(new or {})
    for key in ("skills_used", "held_out"):
        if key in old:
            merged[key] = old[key]
    return merged
