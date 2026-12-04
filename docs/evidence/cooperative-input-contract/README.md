# CORE input delivery contract evidence — MODEL ONLY

Owner t_34e37582ab2b4538, separate continuation run
c13c8514-e1b6-43bf-84a1-df986173c5f8. Docs-only proposal; no runtime implementation,
CP/provider requests, production mutation or activation. CP normative proposal pin
9d2108437dd44ad48751cc0a99d0d56f432c01fe section9.4; daemon proposal adoption pin
aafb9f33b35e20979fe9a39ff18fc3510e5d0c87. STATE remains exact
5ced9cbdfb81154d4c06689429ac1fc17cc1d3d5, independently unapproved new revision.

Executed from CORE root with scrubbed environment:

    env -i PATH=/usr/bin:/bin /usr/bin/python3 -I -B docs/evidence/cooperative-input-contract/check_delivery.py
    env -i PATH=/usr/bin:/bin /usr/bin/python3 -I -B docs/evidence/cooperative-input-contract/check_inventory.py

Actual first command: 22 sequential synthetic model/document/projection tests PASS,
0 failures/errors/skips. Raw output retained in raw-delivery-model.txt. Model checks
claim/prepare winners independent age, pre-arm refusal vs pending/durable arm,
failed durability, same-task single invocation, return != drain, terminal-before-
finish and lost ACK/death/corruption conservative debt, digest-chain mutation/gap/
extra/bool rejection and nonrecursive settlement projection. It does NOT implement
the printed complete closed journal validator or actual process/latch/journal.
A miniature synthetic chain validator covers just its named projection; its fixture
is not a production journal event or CP response.

Second command verifies all60 original source files against immutable Git object
hashes/lengths at d82b2300a17b54b24f51814fac6d360dee5cce1a: 0 mismatches. It prints
seven-file supplemental source inventory with hashes/lengths/selected AST spans;
cooperative-update-input-source-inventory.json stores that exact generated object.
These files overlap original coverage where applicable; seven does not imply seven
new unique production files. Inventory is not deployed/loaded dependency closure.

No real CP transactions, input effects, genuine prompt resolution, clock aging,
concurrency, fsync/crash, socket/FD, OS task drain, provider or dispatch behavior is
proved. Required implementation and actual race/process/mutant/restoration tests
remain parent-owned and unfinished. Independent HIGH-RISK EXACT-HEAD review and
required CI/normal coordinated docs landing remain mandatory. Old approvals do not
approve these bytes. No contract review grants runtime acceptance or Fleet release.
