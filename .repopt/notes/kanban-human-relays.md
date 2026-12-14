# Kanban human comment relays

Required invariant: human attribution belongs to a real interactive reply, not arbitrary agent prose. Verify canonical session history and require the comment body to match the newest typed user reply verbatim (ignoring surrounding whitespace); paraphrases remain agent notes. Traverse past assistant/tool-heavy transcript pages rather than making the latest 100 rows an attribution horizon. Workers, delegates, synthetic messages and unavailable provenance cannot acquire human attribution.

Lane requirement redirects must materialize in the work graph in the same turn, including a card reconciling OPTIMIZE.md and replacement/removal of stale waits. Comments and sidecar skill edits alone do not route work.

Regression coverage: tests/tools/test_kanban_comment_relay.py; existing Aurora handler and schema sanitizer suites. Keep session context scoped to the comment handler: other Aurora handlers have strict keyword signatures.
