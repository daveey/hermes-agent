"""Final-answer admission: frozen turn custody and bounded fail-closed gate evaluation.

``runtime`` owns selection, retry scaffolding and terminal checks. Capabilities certify
this implementation's buffered path, not arbitrary surface or plugin adapters.
"""
from types import MappingProxyType

from agent.final_admission.runtime import begin_turn, evaluate_candidate, terminal_text

PRE_FINAL_GATE_CAPABILITIES = MappingProxyType({
    "version": 1,
    "replace": True,
    "accepts_hold_budget": True,
    "needs_buffer": True,
    "post_transform_release": True,
    "interrupt_precedence": True,
})

__all__ = ["PRE_FINAL_GATE_CAPABILITIES", "begin_turn", "evaluate_candidate", "terminal_text"]
