"""Pure formatting for trailing, model-visible per-turn resource notes.

Accounting and message injection belong to callers. No pricing, clock reads or
prompt mutations happen here; identical snapshots always produce identical text.
"""

from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class TurnMeterSnapshot:
    """Caller-supplied accounting at a completed turn (counts are nonnegative).

    ``turn`` is the number of completed model iterations. ``input_tokens`` is
    total input, including ``cached_tokens``. Cost is cumulative USD, or None
    when pricing is unavailable. ``max_cost_usd`` is the configured total cap,
    not remaining spend (which cannot be known when cost is unknown).
    """

    turn: int
    context_tokens: int
    context_window: int | None = None
    input_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float | None = None
    elapsed_s: float = 0.0
    max_iterations: int | None = None
    max_cost_usd: float | None = None


def _tokens(count: int) -> str:
    """Use decimal thousands, one decimal with trailing zeros stripped."""
    if count < 1000:
        return str(count)
    return f"{count / 1000:.1f}".rstrip("0").rstrip(".") + "k"


def _known_money(value: float | None) -> bool:
    return value is not None and isfinite(value) and value >= 0


def format_turn_meter(snapshot: TurnMeterSnapshot) -> str:
    """Return one line, in stable field order with Python's half-even rounding.

    Nonpositive windows are unknown; cache share is bounded to 0–100%.
    Exhausted iteration budgets stay at zero. Invalid monetary measurements
    are unknown, never fabricated zeroes. Elapsed seconds truncate toward zero;
    negative/nonfinite elapsed values display zero.
    """
    ctx = _tokens(snapshot.context_tokens)
    if snapshot.context_window is not None and snapshot.context_window > 0:
        pct = snapshot.context_tokens / snapshot.context_window * 100
        ctx += f"/{_tokens(snapshot.context_window)} ({pct:.0f}%)"
    parts = ["[meter]", f"turn={snapshot.turn}", f"ctx={ctx}"]
    if snapshot.input_tokens > 0:
        cached = min(max(snapshot.cached_tokens, 0), snapshot.input_tokens)
        parts.append(f"cached={cached / snapshot.input_tokens * 100:.0f}%")
    if _known_money(snapshot.cost_usd):
        parts.append(f"cost=${snapshot.cost_usd:.2f}")
    elapsed = max(0, int(snapshot.elapsed_s)) if isfinite(snapshot.elapsed_s) else 0
    parts.append(f"elapsed={elapsed}s")
    if snapshot.max_iterations is not None:
        parts.append(f"iters_left={max(0, snapshot.max_iterations - snapshot.turn)}")
    if _known_money(snapshot.max_cost_usd):
        parts.append(f"cost_cap=${snapshot.max_cost_usd:.2f}")
    return " ".join(parts)
