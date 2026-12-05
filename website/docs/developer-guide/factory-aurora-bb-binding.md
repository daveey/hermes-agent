---
title: Inert Aurora BB binding runtime
---

The frozen `hermes --run-module hermes_cli.kanban_bb_binding_runtime REQUEST_ID`
independently reads the credentialed Board record. The existing profile-local
`bb_owner_response.source` exact gateway/profile pin defaults unavailable; this
change configures/enrolls nobody. Source profile is not Board-authenticated.
Canonical `POST /v1/cards/{task}/bb-owner-binding` requires both CP bearer and
existing `HERMES_CP_CARD_PUBLISHER_TOKEN`; CP validates publication owner scope,
Babybear tenant and complete lifecycle generation in one read-only MVCC cut.
No default-board/shadow SQLite, Desktop ActionStore, choice/proof/receipt writer
or native enrollment is restored. Missing source/credentials/CP remain unavailable.
C must use the separately reviewed CP `bb_owner_input.record_tx` with its trusted
policy callback after native proof verification; a binding is never that proof.
