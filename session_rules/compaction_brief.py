"""Shared active-brief framing, recognized after transcript metadata is dropped."""

HANDOFF_PREFIX = (
    "[CONTEXT COMPACTION — ACTIVE WORKING BRIEF] Earlier turns were compacted into this working brief. "
    "Active Goal and Immediate Next Step are current obligations; continue that work unless the latest "
    "user message changes or stops it. Verified completed work must not be repeated. "
    "The latest user message, system instructions, safety rules and persistent memory remain authoritative. "
    "Your tools remain fully active: use them normally for the active task, rather than narrating actions. "
    "The closing summary boundary separates this brief from the live exchange; it does not cancel these obligations."
)
