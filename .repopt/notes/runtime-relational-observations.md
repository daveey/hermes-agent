# Relational runtime observations

Required invariant: runtime observations must not depend on retired original-cell
record or message routes, and must never claim source-original provenance.

Read the profile-scoped relational session GET, require the exact requested ID
and returned profile, and validate lifecycle timestamps before using a row for
closed-chat decisions. Preserve the typed non-original label and refuse missing
or malformed rows rather than falling back to the original reader. Completion
note writes retain their existing server-side claim and epoch checks; unknown
write acknowledgements are not replayed.

The focused five-file runner passed 83 tests. Broader Aurora tests and exact-head
CI remain separate acceptance gates; local probes do not establish fleet
rollout or authorize the companion CP endpoint contraction.
