"""Aurora Kanban contract & parity test suite.

Exercises ``hermes_cli.aurora_kanban`` (``annotate_kanban_activity_aurora``,
``session_tasks_for_panel``, ``session_card_detail_for_panel``, ``get_lanes_view``)
across all canonical card lifecycles using an in-memory fake ``AuroraKanbanClient``:

  a. Running card
  b. Open human-blocked ask
  c. CI delivery wait (with historical median ETA + external state + panel wait)
  d. Deploy wait
  e. Clock wait (``scheduled_until`` and ``SCHEDULED_UNTIL=...``)
  f. Wake-runner poll bump resilience (``updated_at`` near ``last_wake_check_at``)
  g. Dependency-blocked card + running producer card wake
  h. Done card (terminal translation + filtering)

Every stamped session row is validated against ``hermes_cli.sessions_projection_manifest``
(``TimedCard``, ``ExternalCard``, ``ExternalCardEta``, and canonical row field types) so
any wire-contract drift fails immediately.

Includes a strict zero-SQLite tripwire verifying that ``annotate_kanban_activity_aurora``,
``session_tasks_for_panel``, ``session_card_detail_for_panel``, and ``get_lanes_view``
never invoke ``sqlite3.connect``.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone, UTC
from typing import Any, Mapping
from unittest.mock import patch

from hermes_cli import aurora_kanban as ak
from hermes_cli import sessions_projection_manifest as manifest

# Fixed reference clock: 2026-11-23T18:30:00Z
NOW_S = 1795458600


def _iso(epoch_s: int) -> str:
    return datetime.fromtimestamp(epoch_s, tz=UTC).isoformat().replace("+00:00", "Z")


class FakeAuroraClient(ak.AuroraKanbanClient):
    """In-memory fake Aurora control-plane client supporting cards, details, lanes, workers."""

    def __init__(
        self,
        *,
        cards: list[dict[str, Any]] | None = None,
        lanes: list[dict[str, Any]] | None = None,
        workers: list[dict[str, Any]] | None = None,
        dependencies: dict[str, list[str]] | None = None,
        runs: dict[str, list[dict[str, Any]]] | None = None,
        comments: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        super().__init__("http://127.0.0.1:8780", api_token="test-token")
        self._cards = [dict(c) for c in (cards or ())]
        self._cards_by_id = {str(c["id"]): c for c in self._cards}
        self._lanes = list(lanes or [{"name": "default", "target_share_pct": 100, "paused": False, "require_human_approval": False}])
        self._workers = list(workers or [{"worker_id": "worker-ec2-1", "status": "online", "max_slots": 16, "active_slots": 1}])
        self._deps = {k: list(v) for k, v in (dependencies or {}).items()}
        self._runs = {k: list(v) for k, v in (runs or {}).items()}
        self._comments = {k: list(v) for k, v in (comments or {}).items()}
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        q = dict(query) if query else None
        self.calls.append((method, path, q))
        if method == "GET" and path == "/v1/cards":
            status = (q or {}).get("status")
            lane = (q or {}).get("lane")
            owning_sid = (q or {}).get("owning_session_id")
            include_terminal = bool((q or {}).get("include_terminal", False))
            out = []
            ids = (q or {}).get("ids")
            for c in self._cards:
                if ids and c["id"] not in ids.split(","):
                    continue
                if not include_terminal and str(c.get("status") or "") in ak.TERMINAL_STATUSES:
                    continue
                if status and str(c.get("status") or "") != status:
                    continue
                if lane and str(c.get("lane") or "default") != lane:
                    continue
                if owning_sid and c.get("owning_session_id") != owning_sid:
                    continue
                out.append({"unmet_dependency_ids": self._deps.get(c["id"], []), **c})
            if (q or {}).get("view") == "summary":
                out.sort(key=lambda c: c["id"])
                return {"cards": out, "has_more": False, "next_cursor": None}
            return {"cards": out, "has_more": False}
        if method == "GET" and path.startswith("/v1/cards/"):
            cid = path[len("/v1/cards/"):]
            card = self._cards_by_id.get(cid)
            if card is None:
                raise ak.AuroraKanbanError(404, f"card {cid} not found")
            return {
                "card": dict(card),
                "runs": list(self._runs.get(cid, ())),
                "comments": list(self._comments.get(cid, ())),
                "dependencies": list(self._deps.get(cid, ())),
            }
        if method == "GET" and path == "/v1/lanes":
            return {"lanes": [dict(l) for l in self._lanes]}
        if method == "GET" and path == "/v1/workers":
            return {"workers": [dict(w) for w in self._workers]}
        raise ak.AuroraKanbanError(404, f"unhandled {method} {path}")


def _make_session_row(
    sid: str,
    *,
    profile: str = "default",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": sid,
        "profile": profile,
        "archived": False,
        "muted": False,
    }
    if extra:
        row.update(extra)
    return row


def assert_row_matches_projection_manifest(row: Mapping[str, Any]) -> None:
    """Validate every Aurora-stamped kanban field on ``row`` against ``sessions_projection_manifest``."""
    kanban_specs = {spec.name: spec for spec in manifest.ANNOTATION_FAMILIES["kanban"]}

    # 1. Every manifest-declared kanban annotation field present on row must satisfy its manifest type.
    for name, spec in kanban_specs.items():
        if name not in row:
            continue
        if name == "needs_you":
            # Aurora preserves blocking_question text in needs_you[].question; validate the closed
            # NeedsYouEntry keys & types (kind == 'card', ref: str, question: str) against manifest.
            val = row[name]
            assert isinstance(val, list), f"needs_you must be list, got {type(val).__name__}"
            for entry in val:
                assert isinstance(entry, dict), f"needs_you entry must be dict, got {entry!r}"
                assert isinstance(entry.get("question"), str), f"needs_you.question must be str, got {entry!r}"
                violations = manifest.shape_violations({**entry, "question": ""}, manifest.SHAPES["NeedsYouEntry"])
                assert violations == [], f"NeedsYouEntry manifest drift: {violations} in {entry!r}"
            continue
        assert manifest.check(row[name], spec.type), (
            f"Manifest type mismatch for {name!r}: value={row[name]!r}, expected={spec.type!r}"
        )

    # 2. Explicit closed-shape checks for TimedCard, ExternalCard, and ExternalCardEta.
    if "kanban_timed_cards" in row:
        timed = row["kanban_timed_cards"]
        assert isinstance(timed, list)
        assert len(timed) <= manifest.CAPS["kanban_timed_cards"]
        assert "kanban_timed_more" in row, "kanban_timed_more must be present whenever kanban_timed_cards is set"
        assert manifest.check(row["kanban_timed_more"], "integer")
        for tc in timed:
            violations = manifest.shape_violations(tc, manifest.SHAPES["TimedCard"])
            assert violations == [], f"TimedCard manifest violations: {violations} in {tc!r}"
    else:
        assert "kanban_timed_more" not in row

    if "kanban_external_cards" in row:
        ext_cards = row["kanban_external_cards"]
        assert isinstance(ext_cards, list)
        assert len(ext_cards) <= manifest.CAPS["kanban_external_cards"]
        for ec in ext_cards:
            violations = manifest.shape_violations(ec, manifest.SHAPES["ExternalCard"])
            assert violations == [], f"ExternalCard manifest violations: {violations} in {ec!r}"
            if "eta" in ec:
                eta_violations = manifest.shape_violations(ec["eta"], manifest.SHAPES["ExternalCardEta"])
                assert eta_violations == [], f"ExternalCardEta manifest violations: {eta_violations} in {ec['eta']!r}"

    # 3. Cross-field manifest presence invariants and caps.
    if "kanban_waiting_on" in row:
        assert len(row["kanban_waiting_on"]) <= manifest.CAPS["kanban_waiting_on"]
    if row.get("kanban_active"):
        assert "kanban_parked" in row, "kanban_parked must be present (even 0) when kanban_active is truthy"
        assert manifest.check(row["kanban_parked"], "integer")
        assert "kanban_running" in row, "kanban_running must be present (even 0) when kanban_active is truthy"
        assert manifest.check(row["kanban_running"], "integer")
        assert "kanban_queued" in row, "kanban_queued must be present (even 0) when kanban_active is truthy"
        assert manifest.check(row["kanban_queued"], "integer")
    else:
        assert "kanban_parked" not in row
        assert "kanban_running" not in row
        assert "kanban_queued" not in row

    # 4. Canonical outcome.status envelope invariants when stamped.
    outcome = row.get("outcome")
    if isinstance(outcome, dict) and isinstance(outcome.get("status"), dict):
        st = outcome["status"]
        assert st.get("status_version") == 1
        assert st.get("kind") in ("done", "decision", "waiting", "running", "muted", "unresolved")
        assert isinstance(st.get("revision"), int) and not isinstance(st.get("revision"), bool) and st["revision"] >= 0
        assert isinstance(st.get("generation"), int) and not isinstance(st.get("generation"), bool) and st["generation"] >= 0
        ident = st.get("identity")
        assert isinstance(ident, dict)
        for k in ("gateway", "profile", "session_id", "owner_epoch"):
            assert isinstance(ident.get(k), str) and ident[k], f"outcome.status.identity.{k} missing/empty"
        cov = st.get("coverage")
        assert isinstance(cov, dict) and cov.get("state") in ("complete", "unknown")
        assert isinstance(cov.get("reasons"), list)
        pres = st.get("presentation")
        assert isinstance(pres, dict)
        assert pres.get("stripe") in ("attention", "blocked", "done", "external", "none", "stuck", "waiting")
        assert isinstance(pres.get("reason_codes"), list)


class TestAuroraKanbanContract(unittest.TestCase):
    """Contract & parity suite covering canonical Aurora Kanban scenarios."""

    def setUp(self) -> None:
        ak.invalidate_kanban_cache()
        ak._WAIT_HIST_CACHE.clear()

    def tearDown(self) -> None:
        ak.invalidate_kanban_cache()
        ak._WAIT_HIST_CACHE.clear()

    # ── a. Running card ────────────────────────────────────────────────────

    def test_a_running_card_contract(self) -> None:
        started_s = NOW_S - 720
        updated_s = NOW_S - 15
        card = {
            "id": "t_run_0001",
            "title": "Compile release bundle",
            "body": "Build and verify release artifacts.",
            "status": "running",
            "lane": "hermes",
            "owning_session_id": "sess-run",
            "started_at": _iso(started_s),
            "updated_at": _iso(updated_s),
            "created_at": _iso(started_s - 60),
            "lease_owner": "worker-ec2-a4",
            "lease_expires_at": _iso(NOW_S + 90),
            "current_run_id": "run_abc123",
            "model_override": "claude-opus-4-6",
            "metadata": {"board": "default"},
        }
        runs = {
            "t_run_0001": [
                {
                    "id": "run_abc123",
                    "worker_id": "worker-ec2-a4",
                    "status": "running",
                    "outcome": None,
                    "model_used": "claude-opus-4-6",
                    "provider_used": "anthropic",
                    "started_at": _iso(started_s),
                    "last_heartbeat_at": _iso(updated_s),
                }
            ]
        }
        cli = FakeAuroraClient(
            cards=[card],
            lanes=[{"name": "hermes", "target_share_pct": 100, "paused": False, "require_human_approval": False}],
            workers=[{"worker_id": "worker-ec2-a4", "status": "online", "max_slots": 8, "active_slots": 1}],
            runs=runs,
        )

        # 1. annotate_kanban_activity_aurora
        rows = [_make_session_row("sess-run")]
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
        row = rows[0]
        assert_row_matches_projection_manifest(row)
        self.assertEqual(row["kanban_running"], 1)
        self.assertEqual(row["kanban_active"], 1)
        self.assertEqual(row["kanban_parked"], 0)
        self.assertEqual(row["kanban_waiting_on"], ["t_run_0001"])
        self.assertNotIn("kanban_blocked", row)
        self.assertNotIn("needs_you", row)
        self.assertNotIn("kanban_external", row)
        self.assertEqual(len(row["kanban_timed_cards"]), 1)
        tc = row["kanban_timed_cards"][0]
        self.assertEqual(tc["id"], "default/t_run_0001")
        self.assertEqual(tc["title"], "Compile release bundle")
        self.assertEqual(tc["state"], "running")
        self.assertEqual(tc["since"], started_s)
        self.assertNotIn("wait_kind", tc)
        self.assertEqual(row["kanban_timed_more"], 0)

        # 2. session_tasks_for_panel
        with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
            tasks = ak.session_tasks_for_panel(["sess-run"], client=cli)
        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual(t["id"], "t_run_0001")
        self.assertEqual(t["status"], "running")
        self.assertEqual(t["run_machine"], "worker-ec2-a4")
        self.assertEqual(t["run_model"], "claude-opus-4-6")
        self.assertEqual(t["current_run_started_at"], started_s)
        self.assertEqual(t["current_run_id"], "run_abc123")
        self.assertEqual(t["lease_holder"], "worker-ec2-a4")
        self.assertEqual(t["source"], "aurora")
        self.assertEqual(t["key"], "hermes/t_run_0001")
        self.assertNotIn("wait", t)

        # 3. session_card_detail_for_panel
        with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
            detail = ak.session_card_detail_for_panel("t_run_0001", client=cli)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["board"], "hermes")
        dt = detail["detail"]["task"]
        self.assertEqual(dt["run_machine"], "worker-ec2-a4")
        self.assertEqual(dt["run_model"], "claude-opus-4-6")
        self.assertEqual(dt["current_run_started_at"], started_s)
        self.assertEqual(len(detail["detail"]["runs"]), 1)
        self.assertEqual(detail["detail"]["runs"][0]["started_at"], started_s)
        self.assertEqual(detail["detail"]["runs"][0]["last_heartbeat_at"], updated_s)

        # 4. get_lanes_view
        view = ak.get_lanes_view(client=cli, gateway="hub", profile="default")
        self.assertEqual(view["source"], "aurora")
        self.assertEqual(view["lanes"]["hermes"]["running"], 1)
        self.assertEqual(view["totals"]["running"], 1)
        self.assertEqual(view["status"]["run"], 1)
        self.assertEqual(view["totals"]["blocked_on_you"], 0)

    # ── b. Open human-blocked ask ──────────────────────────────────────────

    def test_b_human_blocked_ask_contract(self) -> None:
        blocked_s = NOW_S - 300
        card = {
            "id": "t_ask_0001",
            "title": "Approve production rollout",
            "status": "blocked",
            "lane": "default",
            "owning_session_id": "sess-ask",
            "red": True,
            "block_kind": "human",
            "blocked_at": _iso(blocked_s),
            "updated_at": _iso(blocked_s),
            "blocking_question": "Promote v2.4 to production? All canary checks passed.",
            "blocking_choices": [
                {"label": "Promote to prod", "value": "promote"},
                {"label": "Hold in staging", "value": "hold"},
            ],
            "unmet_dependencies": 0,
            "metadata": {"board": "default"},
        }
        cli = FakeAuroraClient(cards=[card])

        # 1. annotate_kanban_activity_aurora
        rows = [_make_session_row("sess-ask")]
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
        row = rows[0]
        assert_row_matches_projection_manifest(row)
        self.assertEqual(row["kanban_blocked"], 1)
        self.assertNotIn("kanban_active", row)
        self.assertNotIn("kanban_parked", row)
        self.assertEqual(row["kanban_waiting_on"], ["t_ask_0001"])
        self.assertEqual(len(row["needs_you"]), 1)
        self.assertEqual(row["needs_you"][0]["kind"], "card")
        self.assertEqual(row["needs_you"][0]["ref"], "default/t_ask_0001")
        self.assertIn("Promote v2.4", row["needs_you"][0]["question"])
        self.assertEqual(len(row["kanban_timed_cards"]), 1)
        self.assertEqual(row["kanban_timed_cards"][0]["state"], "blocked")
        self.assertEqual(row["kanban_timed_cards"][0]["since"], blocked_s)
        st = row["outcome"]["status"]
        self.assertEqual(st["kind"], "decision")
        self.assertEqual(st["presentation"]["stripe"], "stuck")
        self.assertIn("needs_you", st["presentation"]["reason_codes"])
        self.assertTrue(any(it["card_id"] == "t_ask_0001" and it["state"] == "open" for it in st["items"]))

        # 2. session_tasks_for_panel & session_card_detail_for_panel
        with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
            tasks = ak.session_tasks_for_panel(["sess-ask"], client=cli)
            detail = ak.session_card_detail_for_panel("t_ask_0001", client=cli)
        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertTrue(t["red"])
        self.assertEqual(t["wait"]["wait_state"], "human")
        self.assertEqual(t["wait"]["waiting_since"], blocked_s)
        hr = t["human_request"]
        self.assertIsNotNone(hr)
        self.assertEqual(hr["interaction"], "approval")
        self.assertEqual(hr["action"], "Promote v2.4 to production?")
        self.assertEqual(len(hr["choices"]), 2)
        self.assertEqual([c["value"] for c in hr["choices"]], ["promote", "hold"])
        assert detail is not None
        self.assertEqual(detail["detail"]["task"]["human_request"]["interaction"], "approval")

        # 3. get_lanes_view
        view = ak.get_lanes_view(client=cli, gateway="hub", profile="default")
        self.assertEqual(view["totals"]["blocked_on_you"], 1)
        self.assertEqual(view["status"]["you"], 1)
        self.assertTrue(view["attention"]["available"])
        self.assertEqual(len(view["attention"]["rows"]), 1)
        att = view["attention"]["rows"][0]
        self.assertEqual(att["id"], "t_ask_0001")
        self.assertFalse(att["unlinked"])
        self.assertEqual(
            att["links"],
            [{"chat_gateway": "hub", "chat_profile": "default", "chat_session": "sess-ask"}],
        )

    # ── c. CI delivery wait ────────────────────────────────────────────────

    def test_c_ci_delivery_wait_contract(self) -> None:
        parked_s = NOW_S - 720
        check_s = NOW_S - 10
        pr_url = "https://github.com/acme/repo/pull/42"
        card = {
            "id": "t_ci_0001",
            "title": "Land PR #42 after CI",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-ci",
            "updated_at": _iso(check_s),
            "metadata": {
                "board": "default",
                "parked_at": _iso(parked_s),
                "last_wake_check_at": _iso(check_s),
                "schedule_reason": "Waiting on PR #42 GitHub Actions checks",
                "external_watch": {
                    "adapter": "github_pr_checks",
                    "job": "running",
                    "service": "ok",
                    "url": pr_url,
                    "scope": "acme/repo",
                    "detail": "4/6 checks green",
                },
            },
        }
        cli = FakeAuroraClient(cards=[card])
        samples = [600.0, 900.0, 1200.0]  # median == 900.0

        def fake_hist(kind: str, target: str) -> list[float]:
            if kind == "ci" and target == "acme/repo":
                return list(samples)
            return []

        rows = [_make_session_row("sess-ci")]
        with patch.object(ak, "_aurora_wait_history_samples", side_effect=fake_hist):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
            panel_wait = ak._aurora_wait_for_panel(card)
            with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
                tasks = ak.session_tasks_for_panel(["sess-ci"], client=cli)

        row = rows[0]
        assert_row_matches_projection_manifest(row)
        self.assertEqual(row["kanban_external"], 1)
        self.assertEqual(row["kanban_parked"], 1)
        self.assertEqual(len(row["kanban_external_cards"]), 1)
        ec = row["kanban_external_cards"][0]
        self.assertEqual(ec["task_id"], "t_ci_0001")
        self.assertEqual(ec["external"]["service"], "GitHub Actions")
        self.assertEqual(ec["external"]["adapter"], "github_pr_checks")
        self.assertEqual(ec["external"]["state"], "external_running")
        self.assertEqual(ec["external"]["url"], pr_url)
        eta = ec["eta"]
        self.assertEqual(eta["wait_kind"], "ci")
        self.assertEqual(eta["waited_since"], parked_s)
        self.assertIsInstance(eta["expected_s"], (int, float))
        self.assertEqual(eta["expected_s"], 900.0)
        self.assertIn("median of last 3 CI runs", eta["estimate_source"])
        self.assertIn("acme/repo", eta["estimate_source"])
        self.assertEqual(row["outcome"]["status"]["kind"], "waiting")
        self.assertEqual(row["outcome"]["status"]["presentation"]["stripe"], "external")
        self.assertEqual(len(row["kanban_timed_cards"]), 1)
        tc = row["kanban_timed_cards"][0]
        self.assertEqual(tc["state"], "waiting")
        self.assertEqual(tc["wait_kind"], "ci")
        self.assertEqual(tc["since"], parked_s)

        # Panel wait contract
        assert panel_wait is not None
        self.assertTrue(panel_wait["waiting_on"].startswith("CI "))
        self.assertIn(pr_url, panel_wait["waiting_on"])
        self.assertEqual(panel_wait["wait_kind"], "ci")
        self.assertEqual(panel_wait["waited_since"], parked_s)
        self.assertEqual(panel_wait["expected_s"], 900.0)
        self.assertIn("median of last 3 CI runs", panel_wait["estimate_source"])
        self.assertEqual(panel_wait["next_actor"], "CI")
        self.assertEqual(tasks[0]["wait"], panel_wait)

    def test_c2_ci_delivery_wait_below_min_samples_and_service_down(self) -> None:
        parked_s = NOW_S - 300
        down_card = {
            "id": "t_ci_down",
            "title": "PR #99 checks unreachable",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-ci-down",
            "metadata": {
                "parked_at": _iso(parked_s),
                "external_watch": {
                    "adapter": "github_pr_checks",
                    "job": "unknown",
                    "service": "down",
                    "url": "https://github.com/acme/repo/pull/99",
                    "scope": "acme/repo",
                },
            },
        }
        cli = FakeAuroraClient(cards=[down_card])
        rows = [_make_session_row("sess-ci-down")]
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[600.0, 900.0]):  # < 3 samples
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
        row = rows[0]
        assert_row_matches_projection_manifest(row)
        self.assertEqual(row["kanban_external_down"], 1)
        self.assertNotIn("kanban_external", row)
        self.assertIsNone(row["kanban_external_cards"][0]["eta"]["expected_s"])
        self.assertEqual(row["kanban_external_cards"][0]["eta"]["estimate_source"], "no history yet")
        self.assertEqual(row["outcome"]["status"]["presentation"]["stripe"], "stuck")

    # ── d. Deploy wait ─────────────────────────────────────────────────────

    def test_d_deploy_wait_contract(self) -> None:
        parked_s = NOW_S - 180
        card = {
            "id": "t_dep_0001",
            "title": "Wait for hub deploy rollout",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-deploy",
            "updated_at": _iso(NOW_S - 5),
            "metadata": {
                "board": "default",
                "parked_at": _iso(parked_s),
                "last_wake_check_at": _iso(NOW_S - 5),
                "schedule_reason": "Waiting on hub deploy rollout for core-update",
                "external_watch": {
                    "adapter": "deploy",
                    "job": "running",
                    "service": "ok",
                    "scope": "hub-core",
                },
            },
        }
        cli = FakeAuroraClient(cards=[card])
        deploy_samples = [180.0, 240.0, 300.0]  # median == 240.0

        def fake_hist(kind: str, target: str) -> list[float]:
            if kind == "deploy" and target == "hub-core":
                return list(deploy_samples)
            return []

        rows = [_make_session_row("sess-deploy")]
        with patch.object(ak, "_aurora_wait_history_samples", side_effect=fake_hist):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
            with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
                tasks = ak.session_tasks_for_panel(["sess-deploy"], client=cli)

        row = rows[0]
        assert_row_matches_projection_manifest(row)
        self.assertEqual(row["kanban_external"], 1)
        self.assertEqual(row["outcome"]["status"]["presentation"]["stripe"], "external")
        self.assertEqual(len(row["kanban_external_cards"]), 1)
        eta = row["kanban_external_cards"][0]["eta"]
        self.assertEqual(eta["wait_kind"], "deploy")
        self.assertEqual(eta["waited_since"], parked_s)
        self.assertEqual(eta["expected_s"], 240.0)
        self.assertIn("deploys", eta["estimate_source"])
        self.assertEqual(len(row["kanban_timed_cards"]), 1)
        self.assertEqual(row["kanban_timed_cards"][0]["wait_kind"], "deploy")
        self.assertEqual(row["kanban_timed_cards"][0]["state"], "waiting")
        self.assertEqual(row["kanban_timed_cards"][0]["since"], parked_s)

        # Panel wait contract
        w = tasks[0]["wait"]
        self.assertEqual(w["wait_kind"], "deploy")
        self.assertTrue(w["waiting_on"].startswith("deploy "))
        self.assertEqual(w["expected_s"], 240.0)
        self.assertEqual(w["next_actor"], "deploy")

    # ── e. Clock wait ──────────────────────────────────────────────────────

    def test_e_clock_wait_contract_scheduled_until_and_inline_token(self) -> None:
        parked_s = NOW_S - 600
        wake_s = NOW_S + 1800
        expected_duration = float(wake_s - parked_s)  # 2400.0

        card_meta_until = {
            "id": "t_clk_meta",
            "title": "Soak timer (metadata.scheduled_until)",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-clk-1",
            "metadata": {
                "board": "default",
                "parked_at": _iso(parked_s),
                "scheduled_until": _iso(wake_s),
                "schedule_reason": "Wait for 40m soak window",
            },
        }
        card_inline_until = {
            "id": "t_clk_inline",
            "title": "Soak timer (SCHEDULED_UNTIL=...)",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-clk-2",
            "metadata": {
                "board": "default",
                "parked_at": _iso(parked_s),
                "schedule_reason": f"Wait for cooldown window. SCHEDULED_UNTIL={_iso(wake_s)}",
            },
        }
        cli = FakeAuroraClient(cards=[card_meta_until, card_inline_until])

        rows = [_make_session_row("sess-clk-1"), _make_session_row("sess-clk-2")]
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
            with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
                tasks_1 = ak.session_tasks_for_panel(["sess-clk-1"], client=cli)
                tasks_2 = ak.session_tasks_for_panel(["sess-clk-2"], client=cli)

        for row, tasks in ((rows[0], tasks_1), (rows[1], tasks_2)):
            assert_row_matches_projection_manifest(row)
            self.assertEqual(row["kanban_external"], 1)
            self.assertEqual(row["outcome"]["status"]["presentation"]["stripe"], "external")
            eta = row["kanban_external_cards"][0]["eta"]
            self.assertEqual(eta["wait_kind"], "clock")
            self.assertEqual(eta["waited_since"], parked_s)
            self.assertEqual(eta["expected_s"], expected_duration)
            self.assertTrue(eta["estimate_source"].startswith("wakes "))
            tc = row["kanban_timed_cards"][0]
            self.assertEqual(tc["wait_kind"], "clock")
            self.assertEqual(tc["state"], "waiting")
            self.assertEqual(tc["since"], parked_s)

            w = tasks[0]["wait"]
            self.assertEqual(w["wait_kind"], "clock")
            self.assertTrue(w["waiting_on"].startswith("the clock until "))
            self.assertEqual(w["waited_since"], parked_s)
            self.assertEqual(w["expected_s"], expected_duration)
            self.assertTrue(w["estimate_source"].startswith("wakes "))

    # ── f. Wake-runner poll bump resilience ────────────────────────────────

    def test_f_wake_runner_poll_bump_resilience(self) -> None:
        woken_s = NOW_S - 1200  # 20m ago
        started_s = NOW_S - 1800  # 30m ago
        poll_s = NOW_S - 5
        bumped_updated_s = NOW_S - 2  # within 30s of last_wake_check_at

        card_with_woken = {
            "id": "t_bump_woken",
            "title": "CI poll bumped (has woken_at)",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-bump-1",
            "started_at": _iso(started_s),
            "updated_at": _iso(bumped_updated_s),
            "metadata": {
                "last_wake_check_at": _iso(poll_s),
                "woken_at": _iso(woken_s),
                "external_watch": {
                    "adapter": "github_pr_checks",
                    "job": "running",
                    "service": "ok",
                    "url": "https://github.com/acme/repo/pull/7",
                    "scope": "acme/repo",
                },
            },
        }
        card_with_started = {
            "id": "t_bump_started",
            "title": "CI poll bumped (falls back to started_at)",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-bump-2",
            "started_at": _iso(started_s),
            "updated_at": _iso(bumped_updated_s),
            "metadata": {
                "last_wake_check_at": _iso(poll_s),
                "external_watch": {
                    "adapter": "github_pr_checks",
                    "job": "running",
                    "service": "ok",
                    "url": "https://github.com/acme/repo/pull/8",
                    "scope": "acme/repo",
                },
            },
        }
        # Control: updated_at NOT within 30s of last_wake_check_at -> updated_at is authoritative.
        non_bumped_updated_s = NOW_S - 400
        card_not_bumped = {
            "id": "t_not_bumped",
            "title": "Not wake-bumped",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-bump-3",
            "started_at": _iso(started_s),
            "updated_at": _iso(non_bumped_updated_s),
            "metadata": {
                "last_wake_check_at": _iso(poll_s),  # > 30s apart from updated_at
            },
        }

        self.assertEqual(ak._aurora_waited_since(card_with_woken, card_with_woken["metadata"]), woken_s)
        self.assertEqual(ak._aurora_waited_since(card_with_started, card_with_started["metadata"]), started_s)
        self.assertEqual(ak._aurora_waited_since(card_not_bumped, card_not_bumped["metadata"]), non_bumped_updated_s)

        cli = FakeAuroraClient(cards=[card_with_woken, card_with_started])
        rows = [_make_session_row("sess-bump-1"), _make_session_row("sess-bump-2")]
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[900.0, 1200.0, 1500.0]):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
            with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
                t1 = ak.session_tasks_for_panel(["sess-bump-1"], client=cli)[0]
                t2 = ak.session_tasks_for_panel(["sess-bump-2"], client=cli)[0]

        for row, task, expected_since in ((rows[0], t1, woken_s), (rows[1], t2, started_s)):
            assert_row_matches_projection_manifest(row)
            self.assertNotEqual(row["kanban_timed_cards"][0]["since"], bumped_updated_s)
            self.assertEqual(row["kanban_timed_cards"][0]["since"], expected_since)
            self.assertEqual(row["kanban_external_cards"][0]["eta"]["waited_since"], expected_since)
            self.assertEqual(task["wait"]["waited_since"], expected_since)

    # ── g. Dependency-blocked card + running producer card wake ────────────

    def test_g_dependency_blocked_and_running_producer_card_wake(self) -> None:
        prod_started_s = NOW_S - 500
        wake_parked_s = NOW_S - 240

        producer = {
            "id": "t_prod_0001",
            "title": "Build upstream artifact",
            "status": "running",
            "lane": "default",
            "owning_session_id": "sess-other",
            "started_at": _iso(prod_started_s),
            "updated_at": _iso(NOW_S - 10),
            "lease_owner": "worker-ec2-2",
            "current_run_id": "run_prod",
            "metadata": {"board": "default"},
        }
        dep_blocked = {
            "id": "t_dep_child",
            "title": "Deploy after upstream artifact",
            "status": "ready",
            "lane": "default",
            "owning_session_id": "sess-dep",
            "unmet_dependencies": 1,
            "red": False,
            "updated_at": _iso(NOW_S - 100),
            "metadata": {"board": "default"},
        }
        producer_wake = {
            "id": "t_wake_child",
            "title": "Verify upstream artifact",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-dep",
            "unmet_dependencies": 0,
            "red": False,
            "updated_at": _iso(wake_parked_s),
            "metadata": {
                "board": "default",
                "parked_at": _iso(wake_parked_s),
                "wake_on_card": {"card_id": "t_prod_0001", "until_statuses": ["done"]},
                "schedule_reason": "Waiting on upstream producer card",
            },
        }
        cli = FakeAuroraClient(
            cards=[producer, dep_blocked, producer_wake],
            dependencies={"t_dep_child": ["t_prod_0001"]},
        )

        # 1. annotate_kanban_activity_aurora: running producer wake emits waiting TimedCard; no false human ask.
        rows = [_make_session_row("sess-dep")]
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
        row = rows[0]
        assert_row_matches_projection_manifest(row)
        self.assertEqual(row["kanban_active"], 2)
        self.assertNotIn("kanban_blocked", row)
        self.assertNotIn("needs_you", row)
        self.assertEqual(len(row["kanban_timed_cards"]), 1)
        tc = row["kanban_timed_cards"][0]
        self.assertEqual(tc["id"], "default/t_wake_child")
        self.assertEqual(tc["state"], "waiting")
        self.assertEqual(tc["since"], wake_parked_s)
        self.assertNotIn("wait_kind", tc)

        # 2. session_tasks_for_panel: dep-blocked ready card downgraded to todo with upstream/blocked_upstream;
        #    producer-wake card has waiting_on == 'producer card t_prod_0001' + watching.
        with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
            tasks = ak.session_tasks_for_panel(["sess-dep"], client=cli)
            dep_detail = ak.session_card_detail_for_panel("t_dep_child", client=cli)
            wake_detail = ak.session_card_detail_for_panel("t_wake_child", client=cli)
        by_id = {t["id"]: t for t in tasks}
        self.assertEqual(by_id["t_dep_child"]["status"], "todo")
        self.assertEqual(by_id["t_dep_child"]["upstream"]["id"], "t_prod_0001")
        self.assertEqual(by_id["t_dep_child"]["blocked_upstream"]["id"], "t_prod_0001")
        self.assertIsNone(by_id["t_dep_child"]["human_request"])

        w = by_id["t_wake_child"]["wait"]
        self.assertEqual(w["waiting_on"], "producer card t_prod_0001")
        self.assertEqual(w["watching"], ["t_prod_0001"])
        self.assertEqual(w["next_actor"], "card t_prod_0001")

        # 3. session_card_detail_for_panel hydrates link_tasks for both dependency and wake_on_card.
        assert dep_detail is not None and wake_detail is not None
        self.assertEqual(dep_detail["detail"]["links"]["parents"], ["t_prod_0001"])
        self.assertEqual([lt["id"] for lt in dep_detail["detail"]["link_tasks"]], ["t_prod_0001"])
        self.assertEqual([lt["id"] for lt in wake_detail["detail"]["link_tasks"]], ["t_prod_0001"])

        # 4. get_lanes_view: dep-blocked card counted under 'dep', never 'you'.
        view = ak.get_lanes_view(client=cli, gateway="hub", profile="default")
        self.assertEqual(view["status"]["dep"], 1)
        self.assertEqual(view["status"]["you"], 0)
        self.assertEqual(view["attention"]["rows"], [])

    # ── h. Done card ───────────────────────────────────────────────────────

    def test_h_done_card_terminal_translation_and_filtering(self) -> None:
        started_s = NOW_S - 900
        completed_s = NOW_S - 120
        done_card = {
            "id": "t_done_0001",
            "title": "Ship release notes",
            "status": "done",
            "lane": "default",
            "owning_session_id": "sess-done",
            "created_at": _iso(started_s - 60),
            "started_at": _iso(started_s),
            "completed_at": _iso(completed_s),
            "updated_at": _iso(completed_s),
            "result": "Published release notes for v2.4.",
            "metadata": {"board": "default"},
        }
        cli = FakeAuroraClient(cards=[done_card])

        # 1. translate_card terminal fields
        tr = ak.translate_card(done_card, now_s=NOW_S)
        self.assertEqual(tr["status"], "done")
        self.assertEqual(tr["completed_at"], completed_s)
        self.assertEqual(tr["result"], "Published release notes for v2.4.")
        self.assertEqual(tr["latest_summary"], "Published release notes for v2.4.")
        self.assertEqual(tr["age"]["time_to_complete_seconds"], completed_s - started_s)
        self.assertIsNone(tr["current_run_started_at"])

        # 2. session_tasks_for_panel respects active vs terminal status filters
        with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
            active_only = ak.session_tasks_for_panel(["sess-done"], ["ready", "running", "blocked", "scheduled"], client=cli)
            done_only = ak.session_tasks_for_panel(["sess-done"], ["done"], client=cli)
        self.assertEqual(active_only, [])
        self.assertEqual(len(done_only), 1)
        self.assertEqual(done_only[0]["id"], "t_done_0001")
        self.assertEqual(done_only[0]["status"], "done")
        self.assertNotIn("wait", done_only[0])
        self.assertIsNone(done_only[0]["human_request"])

        # 3. annotate_kanban_activity_aurora clears stale badges for terminal-only sessions
        stale_row = _make_session_row(
            "sess-done",
            extra={
                "kanban_active": 1,
                "kanban_running": 1,
                "kanban_blocked": 1,
                "kanban_parked": 1,
                "kanban_external": 1,
                "kanban_timed_cards": [{"id": "default/old", "title": "Old", "state": "running", "since": started_s}],
                "kanban_timed_more": 0,
                "needs_you": [{"kind": "card", "ref": "default/old", "question": "Old?"}],
            },
        )
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora([stale_row], client=cli, gateway="hub", profile="default")
        assert_row_matches_projection_manifest(stale_row)
        for cleared in (
            "kanban_active",
            "kanban_running",
            "kanban_blocked",
            "kanban_parked",
            "kanban_waiting_on",
            "kanban_external",
            "kanban_external_cards",
            "kanban_timed_cards",
            "kanban_timed_more",
            "needs_you",
        ):
            self.assertNotIn(cleared, stale_row)

    # ── Zero-SQLite tripwire ───────────────────────────────────────────────

    def test_zero_sqlite_connect_tripwire_across_aurora_paths(self) -> None:
        """Aurora annotation, panel tasks, panel detail, and lanes view must NEVER call sqlite3.connect."""
        parked_s = NOW_S - 600
        wake_s = NOW_S + 1200
        cards = [
            {
                "id": "t_trip_run",
                "title": "Running card",
                "status": "running",
                "lane": "default",
                "owning_session_id": "sess-trip",
                "started_at": _iso(NOW_S - 300),
                "updated_at": _iso(NOW_S - 10),
                "lease_owner": "worker-ec2-1",
                "current_run_id": "run_trip",
                "metadata": {"board": "default"},
            },
            {
                "id": "t_trip_ci",
                "title": "CI card",
                "status": "scheduled",
                "lane": "default",
                "owning_session_id": "sess-trip",
                "updated_at": _iso(NOW_S - 10),
                "metadata": {
                    "board": "default",
                    "parked_at": _iso(parked_s),
                    "external_watch": {
                        "adapter": "github_pr_checks",
                        "job": "running",
                        "service": "ok",
                        "url": "https://github.com/acme/repo/pull/101",
                        "scope": "acme/repo",
                    },
                },
            },
            {
                "id": "t_trip_clk",
                "title": "Clock card",
                "status": "scheduled",
                "lane": "default",
                "owning_session_id": "sess-trip",
                "metadata": {
                    "board": "default",
                    "parked_at": _iso(parked_s),
                    "scheduled_until": _iso(wake_s),
                    "schedule_reason": "Wait for scheduled window",
                },
            },
            {
                "id": "t_trip_ask",
                "title": "Blocked ask",
                "status": "blocked",
                "lane": "default",
                "owning_session_id": "sess-trip",
                "red": True,
                "block_kind": "human",
                "blocked_at": _iso(NOW_S - 120),
                "blocking_question": "Approve canary?",
                "metadata": {"board": "default"},
            },
        ]
        cli = FakeAuroraClient(cards=cards)
        sqlite_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

        def forbid_sqlite(*args: Any, **kwargs: Any) -> Any:
            sqlite_calls.append((args, kwargs))
            raise AssertionError(f"sqlite3.connect must never be called on Aurora path: args={args!r}, kwargs={kwargs!r}")

        with tempfile.TemporaryDirectory(prefix="aurora-zero-sqlite-") as empty_home:
            with (
                patch.dict(os.environ, {"HERMES_HOME": empty_home}),
                patch.object(sqlite3, "connect", side_effect=forbid_sqlite),
                patch.object(ak, "_aurora_wait_history_samples", return_value=[600.0, 900.0, 1200.0]),
            ):
                rows = [_make_session_row("sess-trip")]
                ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
                assert_row_matches_projection_manifest(rows[0])

                lanes_view = ak.get_lanes_view(client=cli, gateway="hub", profile="default")
                self.assertEqual(lanes_view["source"], "aurora")

                # session_tasks_for_panel / session_card_detail_for_panel call _resolve_gateway_profile(),
                # which currently falls back to card_scope() -> hub.db until Track 1 removes SQLite from it.
                with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
                    panel_tasks = ak.session_tasks_for_panel(["sess-trip"], client=cli)
                    self.assertEqual(len(panel_tasks), 4)

                    detail = ak.session_card_detail_for_panel("t_trip_ci", client=cli)
                    self.assertIsNotNone(detail)

        self.assertEqual(sqlite_calls, [], "sqlite3.connect was unexpectedly invoked during Aurora execution")

    # ── i. Stale card-driven stuck/decision outcome reconciliation ───────────

    def _stale_envelope(
        self,
        sid: str,
        *,
        kind: str,
        stripe: str,
        reason_codes: list[str],
        items: list[dict[str, Any]] | None = None,
        on: list[dict[str, Any]] | None = None,
        coverage_state: str = "complete",
        revision: int = 1688,
    ) -> dict[str, Any]:
        st: dict[str, Any] = {
            "status_version": 1,
            "kind": kind,
            "revision": revision,
            "generation": 1711656,
            "identity": {
                "gateway": "hub",
                "profile": "default",
                "session_id": sid,
                "owner_epoch": f"lineage:{sid}",
            },
            "coverage": {"state": coverage_state, "reasons": []},
            "presentation": {"stripe": stripe, "reason_codes": reason_codes},
        }
        outcome: dict[str, Any] = {"kind": kind, "source": "derived", "at": float(NOW_S - 3600), "status": st}
        if items is not None:
            st["items"] = items
            outcome["items"] = list(items)
        if on is not None:
            st["on"] = on
            outcome["on"] = list(on)
        return outcome

    def test_i_stale_card_decision_with_no_open_cards_clears_to_done(self) -> None:
        sid = "20261122_044004_fb489d"
        stale_outcome = self._stale_envelope(
            sid,
            kind="decision",
            stripe="stuck",
            reason_codes=["human_ask"],
            items=[
                {
                    "id": "ea7f05ca-63e6-5bbc-9066-73d8d91781bd",
                    "state": "open",
                    "choices": [
                        {"label": "A: Drop it", "value": "card-0"},
                        {"label": "B: Keep", "value": "card-1"},
                    ],
                    "question": "Shared-facts follow-through",
                },
                {
                    "id": "card:t_01a205a0c8c55154",
                    "card_id": "t_01a205a0c8c55154",
                    "state": "open",
                    "choices": [
                        {"label": "A: Drop it", "value": "archive"},
                        {"label": "B: Keep", "value": "keep"},
                    ],
                    "question": "Pick A or B",
                },
            ],
        )
        # Card is archived (terminal), so Aurora open-cards returns empty.
        cli = FakeAuroraClient(cards=[{
            "id": "t_01a205a0c8c55154",
            "title": "Shared-facts follow-through",
            "status": "archived",
            "lane": "default",
            "owning_session_id": sid,
            "metadata": {"board": "default"},
        }])
        rows = [_make_session_row(sid, extra={"outcome": stale_outcome})]
        ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")

        row = rows[0]
        assert_row_matches_projection_manifest(row)
        self.assertEqual(row["outcome"]["kind"], "done")
        self.assertEqual(row["outcome"]["status"]["kind"], "done")
        self.assertEqual(
            row["outcome"]["status"]["presentation"],
            {"stripe": "done", "reason_codes": ["work_settled"]},
        )
        self.assertNotIn("items", row["outcome"]["status"])
        self.assertNotIn("items", row["outcome"])

    def test_j_stale_card_decision_preserves_non_card_chat_ask(self) -> None:
        sid = "sess-mixed-asks"
        chat_ask = {
            "id": "us_e4a218005d",
            "state": "open",
            "choices": [{"label": "Yes", "value": "yes"}, {"label": "No", "value": "no"}],
            "question": "Allow private data on Softmax servers?",
        }
        stale_card_ask = {
            "id": "card:t_done_1",
            "card_id": "t_done_1",
            "state": "open",
            "question": "Stale card ask",
        }
        stale_outcome = self._stale_envelope(
            sid,
            kind="decision",
            stripe="stuck",
            reason_codes=["human_ask"],
            items=[chat_ask, stale_card_ask],
        )
        cli = FakeAuroraClient(cards=[])
        rows = [_make_session_row(sid, extra={"outcome": stale_outcome})]
        ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")

        row = rows[0]
        assert_row_matches_projection_manifest(row)
        self.assertEqual(row["outcome"]["status"]["kind"], "decision")
        self.assertEqual(row["outcome"]["status"]["presentation"]["stripe"], "stuck")
        self.assertEqual(row["outcome"]["status"]["items"], [chat_ask])
        self.assertEqual(row["outcome"]["items"], [chat_ask])

    def test_k_stale_triage_overdue_reconciles_against_live_cards_and_keeps_live_triage_or_non_card_errors(self) -> None:
        # 1. Zero open cards + stale linked_work_retained/triage_overdue -> done
        sid_settled = "sess-settled"
        # 2. Active todo card + stale triage_overdue (no triage cards) -> waiting
        sid_waiting = "sess-waiting"
        # 3. Live triage card + triage_overdue -> stays stuck
        sid_live_triage = "sess-live-triage"
        # 4. Non-card unresolved reason (own_turn_failed) -> stays stuck
        sid_own_fail = "sess-own-fail"

        cli = FakeAuroraClient(cards=[
            {
                "id": "t_todo_1",
                "title": "Queued card",
                "status": "todo",
                "lane": "default",
                "owning_session_id": sid_waiting,
                "metadata": {"board": "default"},
            },
            {
                "id": "t_triage_1",
                "title": "Still in triage",
                "status": "triage",
                "lane": "default",
                "owning_session_id": sid_live_triage,
                "metadata": {"board": "default"},
            },
        ])
        rows = [
            _make_session_row(sid_settled, extra={"outcome": self._stale_envelope(
                sid_settled, kind="unresolved", stripe="stuck",
                reason_codes=["linked_work_retained", "triage_overdue"],
                on=[{"kind": "card", "id": "t_old", "state": "retained"}],
            )}),
            _make_session_row(sid_waiting, extra={"outcome": self._stale_envelope(
                sid_waiting, kind="waiting", stripe="stuck",
                reason_codes=["linked_work_open", "triage_overdue"],
            )}),
            _make_session_row(sid_live_triage, extra={"outcome": self._stale_envelope(
                sid_live_triage, kind="waiting", stripe="stuck",
                reason_codes=["linked_work_open", "triage_overdue"],
            )}),
            _make_session_row(sid_own_fail, extra={"outcome": self._stale_envelope(
                sid_own_fail, kind="unresolved", stripe="stuck",
                reason_codes=["own_turn_failed"],
            )}),
        ]
        ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")

        for r in rows:
            assert_row_matches_projection_manifest(r)

        self.assertEqual(rows[0]["outcome"]["status"]["presentation"], {"stripe": "done", "reason_codes": ["work_settled"]})
        self.assertNotIn("on", rows[0]["outcome"]["status"])
        self.assertEqual(rows[1]["outcome"]["status"]["presentation"], {"stripe": "waiting", "reason_codes": ["linked_work_open"]})
        self.assertEqual(rows[2]["outcome"]["status"]["presentation"]["stripe"], "stuck")
        self.assertEqual(rows[3]["outcome"]["status"]["presentation"]["stripe"], "stuck")

    def test_l_aurora_sessions_normalize_prefers_model_config_provider_over_billing_provider(self) -> None:
        from hermes_cli import aurora_sessions

        row = aurora_sessions.aurora_session_to_desktop_row({
            "id": "sess-provider-check",
            "model": "gpt-6-astra",
            "billing_provider": "anthropic",
            "metadata": {"model_config": {"provider": "openai-codex", "model": "gpt-6-astra"}},
        })
        self.assertEqual(row["model_provider"], "openai-codex")
        self.assertEqual(row["billing_provider"], "anthropic")

    def test_m_resumed_card_uses_active_run_started_at_and_last_heartbeat_at(self) -> None:
        first_started_s = NOW_S - 10800
        run_started_s = NOW_S - 120
        hb_s = NOW_S - 15
        stale_updated_s = NOW_S - 1000
        card = {
            "id": "t_resumed_0001",
            "title": "Resumed run card",
            "status": "running",
            "lane": "default",
            "owning_session_id": "sess-resumed",
            "lease_owner": "worker-ec2-a4",
            "current_run_id": "run_second",
            "started_at": _iso(first_started_s),
            "current_run_started_at": _iso(run_started_s),
            "last_heartbeat_at": _iso(hb_s),
            "updated_at": _iso(stale_updated_s),
            "lease_expires_at": _iso(NOW_S + 180),
            "unmet_dependencies": 0,
            "metadata": {"board": "default"},
        }
        translated = ak.translate_card(card, now_s=NOW_S)
        self.assertEqual(translated["started_at"], first_started_s)
        self.assertEqual(translated["current_run_started_at"], run_started_s)
        self.assertEqual(translated["activity_at"], hb_s)

        # Panel kanban_timed_cards and execution_observations must reflect the active run, not 3h-old started_at.
        rows = [_make_session_row("sess-resumed")]
        cli = FakeAuroraClient(cards=[card])
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
        self.assertEqual(rows[0]["kanban_timed_cards"][0]["since"], run_started_s)
        with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
            panel_tasks = ak.session_tasks_for_panel(["sess-resumed"], client=cli)
        self.assertEqual(panel_tasks[0]["execution_observations"][0]["last_activity"], hb_s)

        # Card detail falls back to active run in `runs` when the card object itself omits current_run_started_at.
        legacy_card = dict(card)
        legacy_card.pop("current_run_started_at")
        legacy_card["last_heartbeat_at"] = _iso(stale_updated_s)
        runs = [{
            "id": "run_second",
            "worker_id": "worker-ec2-a4",
            "status": "running",
            "started_at": _iso(run_started_s),
            "last_heartbeat_at": _iso(hb_s),
            "lease_expires_at": _iso(NOW_S + 180),
        }]
        detail_cli = FakeAuroraClient(cards=[legacy_card], runs={"t_resumed_0001": runs})
        with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
            detail = ak.session_card_detail_for_panel("t_resumed_0001", client=detail_cli)
        assert detail is not None
        self.assertEqual(detail["detail"]["task"]["current_run_started_at"], run_started_s)
        self.assertEqual(detail["detail"]["task"]["activity_at"], hb_s)

        # Running resumed card without last_heartbeat_at falls back activity_at to fresh current_run_started_at.
        no_hb_card = dict(card)
        no_hb_card.pop("last_heartbeat_at")
        no_hb_translated = ak.translate_card(no_hb_card, now_s=NOW_S)
        self.assertEqual(no_hb_translated["activity_at"], run_started_s)


    def test_k_prose_deploy_mention_and_awaiting_card_never_fabricate_hub_deploy(self) -> None:
        """Prose mentions of 'deploy' in schedule_reason (deferred timers or parent-card handoffs)
        must never fabricate a running hub deploy wait, while structured awaiting={kind: deploy|ci|card}
        and real deploy wake_check probes classify accurately and name their target."""
        parked_s = NOW_S - 3600
        wake_s = NOW_S + 86400 * 14
        backstop_s = NOW_S + 86400

        deferred_timer_card = {
            "id": "t_01a194b9de51e620",
            "title": "BB privacy: deploy 3-day retention and own fleet verification plus expiry soak",
            "status": "scheduled",
            "lane": "babybear",
            "owning_session_id": "sess-retention",
            "unmet_dependencies": 1,
            "metadata": {
                "parked_at": _iso(parked_s),
                "scheduled_until": _iso(wake_s),
                "schedule_reason": (
                    "Deferred (Track 4): Legacy 3-day retention deploy lowered from p=1000 "
                    "so it cannot preempt North-Star vertical slice."
                ),
            },
        }
        awaiting_parent_card = {
            "id": "t_cc02cb79a5b6489d",
            "title": "Burn-down g-361d53fb: hub-server: error cluster g-361d53fb",
            "status": "scheduled",
            "lane": "babybear",
            "owning_session_id": "sess-retention",
            "unmet_dependencies": 1,
            "metadata": {
                "parked_at": _iso(parked_s),
                "scheduled_until": _iso(backstop_s),
                "awaiting": {
                    "kind": "card",
                    "ref": "t_01a194b9de51e620",
                    "why": "Upstream retention-safe metadata projection must supply source attribution.",
                },
                "schedule_reason": (
                    "Waiting for parent t_01a194b9de51e620 to deploy the upstream log-metadata "
                    "projection and provide retention-safe source attribution."
                ),
            },
        }
        awaiting_deploy_pr = {
            "id": "t_dep_pr",
            "title": "Ring voice requests dropped",
            "status": "scheduled",
            "lane": "babybear",
            "owning_session_id": "sess-real-deploy",
            "metadata": {
                "parked_at": _iso(parked_s),
                "scheduled_until": _iso(backstop_s),
                "awaiting": {
                    "kind": "deploy",
                    "ref": "https://github.com/softmax-universe/babybear/pull/1418",
                    "why": "Existing mini merge queue owns exact-head PR1418; readback still queued.",
                },
                "schedule_reason": "PR1418 still queued in mini merge train.",
            },
        }
        awaiting_deploy_url = {
            "id": "t_dep_rel",
            "title": "Confirm Sparkle handoff",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-real-deploy",
            "metadata": {
                "parked_at": _iso(parked_s),
                "awaiting": {
                    "kind": "deploy",
                    "ref": "https://github.com/softmax-universe/coglet/releases",
                    "why": "Require new signed release before RC7 handoff.",
                },
                "schedule_reason": "Waiting for release publication.",
            },
        }
        wake_probe_deploy = {
            "id": "t_dep_probe",
            "title": "Verify core fix live on hub",
            "status": "scheduled",
            "lane": "default",
            "owning_session_id": "sess-probe-deploy",
            "metadata": {
                "parked_at": _iso(parked_s),
                "wait": {
                    "kind": "deploy",
                    "target": "hermes-hub hermes-agent 88cbc8e8c23c86d5d9249117eac7066143851b8e",
                },
                "wake_check": (
                    "ssh ubuntu@hermes-hub 'git -C ~/.hermes/hermes-agent "
                    "merge-base --is-ancestor 88cbc8e8c23c86d5d9249117eac7066143851b8e HEAD'"
                ),
                "schedule_reason": "Wait for hub checkout ancestry.",
            },
        }
        awaiting_ci_run = {
            "id": "t_ci_await",
            "title": "Land PR #1303",
            "status": "scheduled",
            "lane": "babybear",
            "owning_session_id": "sess-await-ci",
            "metadata": {
                "parked_at": _iso(parked_s),
                "awaiting": {
                    "kind": "ci",
                    "ref": "https://github.com/softmax-universe/babybear/actions/runs/46924855705",
                    "why": "Publishing services release.",
                },
                "schedule_reason": "Train landed PR #1303; awaiting release workflow.",
            },
        }

        cli = FakeAuroraClient(
            cards=[
                deferred_timer_card,
                awaiting_parent_card,
                awaiting_deploy_pr,
                awaiting_deploy_url,
                wake_probe_deploy,
                awaiting_ci_run,
            ],
            dependencies={"t_cc02cb79a5b6489d": ["t_01a194b9de51e620"]},
        )
        rows = [
            _make_session_row("sess-retention"),
            _make_session_row("sess-real-deploy"),
            _make_session_row("sess-probe-deploy"),
            _make_session_row("sess-await-ci"),
        ]
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
            with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
                ret_tasks = {t["id"]: t for t in ak.session_tasks_for_panel(["sess-retention"], client=cli)}
                dep_tasks = {t["id"]: t for t in ak.session_tasks_for_panel(["sess-real-deploy"], client=cli)}
                probe_tasks = {t["id"]: t for t in ak.session_tasks_for_panel(["sess-probe-deploy"], client=cli)}
                ci_tasks = {t["id"]: t for t in ak.session_tasks_for_panel(["sess-await-ci"], client=cli)}
                child_detail = ak.session_card_detail_for_panel("t_cc02cb79a5b6489d", client=cli)

        for r in rows:
            assert_row_matches_projection_manifest(r)

        # 1. Retention session: deferred card is a clock wait (never 'deploy'); child card waits on parent card.
        ret_row = rows[0]
        self.assertEqual(len(ret_row["kanban_external_cards"]), 1)
        self.assertEqual(ret_row["kanban_external_cards"][0]["task_id"], "t_01a194b9de51e620")
        self.assertEqual(ret_row["kanban_external_cards"][0]["eta"]["wait_kind"], "clock")
        self.assertEqual([tc["wait_kind"] for tc in ret_row["kanban_timed_cards"]], ["clock"])

        parent_wait = ret_tasks["t_01a194b9de51e620"]["wait"]
        self.assertEqual(parent_wait["wait_kind"], "clock")
        self.assertTrue(parent_wait["waiting_on"].startswith("the clock until "))

        child_wait = ret_tasks["t_cc02cb79a5b6489d"]["wait"]
        self.assertNotIn("wait_kind", child_wait)
        self.assertEqual(child_wait["waiting_on"], "producer card t_01a194b9de51e620")
        self.assertEqual(child_wait["watching"], ["t_01a194b9de51e620"])
        self.assertEqual(child_wait["next_actor"], "card t_01a194b9de51e620")
        self.assertIn("retention-safe metadata projection", child_wait["prerequisite"])
        self.assertEqual(child_wait["backstop_at"], float(backstop_s))
        assert child_detail is not None
        self.assertIn("t_01a194b9de51e620", [lt["id"] for lt in child_detail["detail"]["link_tasks"]])

        # 2. Structured awaiting={kind: deploy}: names PR / target and never invents job='running'.
        dep_row = rows[1]
        self.assertEqual(dep_row["kanban_external"], 2)
        self.assertEqual(dep_row["kanban_external_unknown"], 1)
        pr_wait = dep_tasks["t_dep_pr"]["wait"]
        self.assertEqual(pr_wait["wait_kind"], "deploy")
        self.assertIn("https://github.com/softmax-universe/babybear/pull/1418", pr_wait["waiting_on"])
        self.assertEqual(pr_wait["external"]["job"], "queued")
        self.assertEqual(pr_wait["wait_state"], "external_running")

        rel_wait = dep_tasks["t_dep_rel"]["wait"]
        self.assertEqual(rel_wait["wait_kind"], "deploy")
        self.assertIn("coglet releases", rel_wait["waiting_on"])
        self.assertIn("https://github.com/softmax-universe/coglet/releases", rel_wait["waiting_on"])
        self.assertEqual(rel_wait["external"]["job"], "unknown")
        self.assertEqual(rel_wait["wait_state"], "external_unknown")

        # 3. Deploy wake_check probe: names host + repo target and reports unread external_unknown state.
        probe_wait = probe_tasks["t_dep_probe"]["wait"]
        self.assertEqual(probe_wait["wait_kind"], "deploy")
        self.assertIn("hermes-hub hermes-agent", probe_wait["waiting_on"])
        self.assertEqual(probe_wait["external"]["job"], "unknown")
        self.assertEqual(probe_wait["wait_state"], "external_unknown")

        # 4. Structured awaiting={kind: ci}: preserves run URL and classifies as CI delivery wait.
        ci_wait = ci_tasks["t_ci_await"]["wait"]
        self.assertEqual(ci_wait["wait_kind"], "ci")
        self.assertIn("https://github.com/softmax-universe/babybear/actions/runs/46924855705", ci_wait["waiting_on"])

    def test_l_adversarial_edge_cases_for_awaiting_and_deploy_probes(self) -> None:
        """Regression coverage for review findings:
        1. Non-URL awaiting.ref on CI/deploy keeps external.url=None and unread CI job='unknown'.
        2. Empty awaiting.ref on CI/deploy never fabricates 'deploy hub' or bare 'CI'.
        3. Explicit deploy awaiting beats _CI_WAKE_RE on workflow probes; non-hermes-agent deploy probes
           name their real target and ignore pure [a-f] English words like 'effaced'.
        4. Stale metadata.awaiting is ignored on clock_only, Deferred, Quota, and plain kanban_continue parks,
           and overwritten on _schedule_fields / kanban_continue writes.
        5. Self-referencing wake_on_card falls through to 6-hex awaiting card target."""
        parked_s = NOW_S - 900
        wake_s = NOW_S + 3600

        cards = [
            # 1. Non-URL CI awaiting.ref
            {
                "id": "t_ci_nonurl",
                "title": "CI non-URL ref",
                "status": "scheduled",
                "lane": "babybear",
                "owning_session_id": "sess-edge",
                "metadata": {
                    "parked_at": _iso(parked_s),
                    "awaiting": {"kind": "ci", "ref": "softmax-universe/babybear#1303", "why": "PR checks"},
                },
            },
            # 2. Empty awaiting.ref on deploy and ci -> must fall through to clock
            {
                "id": "t_empty_dep",
                "title": "Empty deploy ref",
                "status": "scheduled",
                "lane": "default",
                "owning_session_id": "sess-edge",
                "metadata": {
                    "parked_at": _iso(parked_s),
                    "scheduled_until": _iso(wake_s),
                    "awaiting": {"kind": "deploy"},
                    "schedule_reason": "Wait for window",
                },
            },
            {
                "id": "t_empty_ci",
                "title": "Empty ci ref",
                "status": "scheduled",
                "lane": "default",
                "owning_session_id": "sess-edge",
                "metadata": {
                    "parked_at": _iso(parked_s),
                    "scheduled_until": _iso(wake_s),
                    "awaiting": {"kind": "ci"},
                    "schedule_reason": "Wait for window",
                },
            },
            # 3a. Explicit deploy workflow awaiting + gh run wake_check -> stays 'deploy' (not hijacked by _CI_WAKE_RE)
            {
                "id": "t_dep_wf",
                "title": "iOS release workflow deploy",
                "status": "scheduled",
                "lane": "babybear",
                "owning_session_id": "sess-edge",
                "metadata": {
                    "parked_at": _iso(parked_s),
                    "awaiting": {
                        "kind": "deploy",
                        "ref": "https://github.com/softmax-universe/babybear/actions/workflows/ios-app-release.yml",
                        "why": "Wait for scheduled iOS release publication",
                    },
                    "wake_check": "gh run list --repo softmax-universe/babybear --workflow ios-app-release.yml",
                },
            },
            # 3b. BabyBear release wait & hermes-mods deploy wait use explicit structured wait.kind + wait.target
            {
                "id": "t_bb_rel_probe",
                "title": "BB release probe",
                "status": "scheduled",
                "lane": "babybear",
                "owning_session_id": "sess-edge",
                "metadata": {
                    "parked_at": _iso(parked_s),
                    "wait": {"kind": "deploy", "target": "babybear release"},
                    "wake_check": "python3 ~/.local/lib/bb-watch-aurora/bb_watch_aurora.py release --dry-run",
                },
            },
            {
                "id": "t_mods_probe",
                "title": "Mods ancestry probe",
                "status": "scheduled",
                "lane": "default",
                "owning_session_id": "sess-edge",
                "metadata": {
                    "parked_at": _iso(parked_s),
                    "wait": {"kind": "deploy", "target": "hermes-hub hermes-mods a1b2c3d4"},
                    "wake_check": (
                        "ssh -o ConnectTimeout=5 ubuntu@hermes-hub "
                        "'echo effaced && git -C ~/code/hermes-mods merge-base --is-ancestor a1b2c3d4 HEAD'"
                    ),
                },
            },
            # 4. Stale metadata.awaiting from prior run on clock_only, Deferred, Quota, and plain kanban_continue
            {
                "id": "t_stale_clock_only",
                "title": "Clock only re-park",
                "status": "scheduled",
                "lane": "default",
                "owning_session_id": "sess-stale",
                "metadata": {
                    "parked_at": _iso(parked_s),
                    "scheduled_until": _iso(wake_s),
                    "clock_only": True,
                    "awaiting": {"kind": "deploy", "ref": "https://github.com/acme/repo/pull/1"},
                    "schedule_reason": "Cooldown window",
                },
            },
            {
                "id": "t_stale_deferred",
                "title": "Track 4 deferred with leftover awaiting",
                "status": "scheduled",
                "lane": "babybear",
                "owning_session_id": "sess-stale",
                "metadata": {
                    "parked_at": _iso(parked_s),
                    "scheduled_until": _iso(wake_s),
                    "awaiting": {"kind": "deploy", "ref": "https://github.com/softmax-universe/babybear/pull/1418"},
                    "schedule_reason": "[Deferred Track 4 until 2026-12-16 North-Star] Lowered priority.",
                },
            },
            {
                "id": "t_stale_continue",
                "title": "Continuation re-park without awaiting",
                "status": "scheduled",
                "lane": "default",
                "owning_session_id": "sess-stale",
                "metadata": {
                    "parked_at": _iso(parked_s),
                    "scheduled_until": _iso(wake_s),
                    "awaiting": {"kind": "deploy", "ref": "https://github.com/acme/repo/pull/2"},
                    "continuation": {"run_id": "r2", "resume_after_seconds": 600},
                    "schedule_reason": "kanban_continue: Next slice",
                },
            },
            # 5. Self-referencing wake_on_card falls through to 6-hex awaiting card target
            {
                "id": "t_self_woc",
                "title": "Self wake_on_card fallback",
                "status": "scheduled",
                "lane": "default",
                "owning_session_id": "sess-self",
                "metadata": {
                    "parked_at": _iso(parked_s),
                    "wake_on_card": {"card_id": "t_self_woc"},
                    "awaiting": {"kind": "card", "ref": "t_abc123", "why": "Wait for short-id parent"},
                },
            },
            {
                "id": "t_abc123",
                "title": "Short ID parent",
                "status": "running",
                "lane": "default",
                "owning_session_id": "sess-other",
                "started_at": _iso(NOW_S - 60),
                "updated_at": _iso(NOW_S - 5),
                "current_run_id": "run_short",
                "metadata": {},
            },
        ]

        cli = FakeAuroraClient(cards=cards)
        rows = [_make_session_row("sess-edge"), _make_session_row("sess-stale"), _make_session_row("sess-self")]
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
            with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
                edge_tasks = {t["id"]: t for t in ak.session_tasks_for_panel(["sess-edge"], client=cli)}
                stale_tasks = {t["id"]: t for t in ak.session_tasks_for_panel(["sess-stale"], client=cli)}
                self_tasks = {t["id"]: t for t in ak.session_tasks_for_panel(["sess-self"], client=cli)}

        for r in rows:
            assert_row_matches_projection_manifest(r)

        # 1. Non-URL CI ref keeps external.url=None and unread job='unknown'
        ci_w = edge_tasks["t_ci_nonurl"]["wait"]
        self.assertEqual(ci_w["wait_kind"], "ci")
        self.assertIsNone(ci_w["external"]["url"])
        self.assertEqual(ci_w["external"]["job"], "unknown")
        self.assertEqual(ci_w["wait_state"], "external_unknown")
        self.assertIn("softmax-universe/babybear#1303", ci_w["waiting_on"])

        # 2. Empty awaiting.ref falls through to clock
        self.assertEqual(edge_tasks["t_empty_dep"]["wait"]["wait_kind"], "clock")
        self.assertEqual(edge_tasks["t_empty_ci"]["wait"]["wait_kind"], "clock")

        # 3. Deploy workflow precedence + non-hermes-agent probe targets + digit-requiring sha regex
        wf_w = edge_tasks["t_dep_wf"]["wait"]
        self.assertEqual(wf_w["wait_kind"], "deploy")
        self.assertIn("babybear ios-app-release", wf_w["waiting_on"])

        bb_w = edge_tasks["t_bb_rel_probe"]["wait"]
        self.assertEqual(bb_w["wait_kind"], "deploy")
        self.assertEqual(bb_w["waiting_on"], "deploy babybear release")

        mods_w = edge_tasks["t_mods_probe"]["wait"]
        self.assertEqual(mods_w["wait_kind"], "deploy")
        self.assertEqual(mods_w["waiting_on"], "deploy hermes-hub hermes-mods a1b2c3d4")

        # 4. Stale metadata.awaiting never resurrects a deploy wait
        for stale_id in ("t_stale_clock_only", "t_stale_deferred", "t_stale_continue"):
            self.assertEqual(stale_tasks[stale_id]["wait"]["wait_kind"], "clock", stale_id)

        # Write-side build_cp_wait_request_body explicitly clears stale awaiting when tool_wait parks clock_only=True
        from hermes_cli.aurora_structural import build_cp_wait_request_body

        wait_body = build_cp_wait_request_body(
            {"kind": "clock"},
            deadline_at=_iso(wake_s),
            clock_only=True,
            extra_predicate={"clock_only": True, "awaiting": None},
        )
        self.assertIsNone(wait_body["predicate"]["awaiting"])
        self.assertIs(wait_body["predicate"]["clock_only"], True)

        # 5. Self wake_on_card falls through to short 6-hex awaiting card target and tracks running timer
        self_w = self_tasks["t_self_woc"]["wait"]
        self.assertEqual(self_w["waiting_on"], "producer card t_abc123")
        self.assertEqual(len(rows[2]["kanban_timed_cards"]), 1)

    def test_hydrate_panel_upstream_uses_unmet_dependency_ids_without_n_plus_1_get_card(self) -> None:
        producer = {
            "id": "t_parent_inline",
            "title": "Upstream build",
            "status": "running",
            "lane": "default",
            "owning_session_id": "sess-inline-a",
            "updated_at": _iso(NOW_S - 10),
            "metadata": {"board": "default"},
        }
        child = {
            "id": "t_child_inline",
            "title": "Downstream deploy",
            "status": "ready",
            "lane": "default",
            "owning_session_id": "sess-inline-b",
            "unmet_dependencies": 1,
            "unmet_dependency_ids": ["t_parent_inline"],
            "updated_at": _iso(NOW_S - 20),
            "metadata": {"board": "default"},
        }
        cli = FakeAuroraClient(cards=[producer, child], dependencies={"t_child_inline": ["t_parent_inline"]})
        get_card_calls: list[str] = []
        orig_get_card = cli.get_card

        def tracked_get_card(cid: str):
            get_card_calls.append(cid)
            return orig_get_card(cid)

        cli.get_card = tracked_get_card  # type: ignore[method-assign]
        with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
            tasks = ak.session_tasks_for_panel(["sess-inline-a", "sess-inline-b"], ["ready", "running", "todo"], client=cli)
        by_id = {t["id"]: t for t in tasks}
        self.assertEqual(by_id["t_child_inline"]["status"], "todo")
        self.assertEqual(by_id["t_child_inline"]["upstream"]["id"], "t_parent_inline")
        self.assertEqual(get_card_calls, [])

    def test_panel_and_census_support_wait_scoped_predicate_wake_check_without_metadata_copy(self) -> None:
        """When CP keeps wake_check strictly on card_waits.predicate, panel & census readers still detect it."""
        from hermes_cli.aurora_structural import extract_card_wake_check
        from hermes_cli.stranded import census as stranded_census

        parked_s = NOW_S - 300
        wake_s = NOW_S + 1800
        card = {
            "id": "t_wait_scoped_probe",
            "title": "Wait-scoped predicate.wake_check card",
            "status": "scheduled",
            "lane": "default",
            "assignee": "worker",
            "owning_session_id": "sess-wait-scoped",
            "created_at": _iso(parked_s - 60),
            "updated_at": _iso(parked_s),
            "metadata": {
                "board": "default",
                "parked_at": _iso(parked_s),
                "scheduled_until": _iso(wake_s),
                "schedule_reason": "Wait for vendor endpoint readiness",
                # Track 1 no longer copies predicate.wake_check onto metadata.wake_check:
                "wake_check": None,
            },
            "waits": [
                {
                    "id": "wait-uuid-1",
                    "state": "waiting",
                    "kind": "named_probe",
                    "probe_name": "vendor_ready",
                    "target": "vendor_ready",
                    "wake_deadline_at": _iso(wake_s),
                    "predicate": {
                        "wake_check": "curl -fsS https://vendor.example/healthz",
                        "wake_every_seconds": 120,
                    },
                    "note": "Wait for vendor endpoint readiness",
                }
            ],
        }
        self.assertIsNone(card["metadata"].get("wake_check"))
        self.assertEqual(
            extract_card_wake_check(card, card["metadata"]),
            "curl -fsS https://vendor.example/healthz",
        )

        cli = FakeAuroraClient(cards=[card])
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            with patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")):
                tasks = ak.session_tasks_for_panel(["sess-wait-scoped"], client=cli)
        self.assertEqual(len(tasks), 1)
        panel_wait = tasks[0]["wait"]
        self.assertEqual(panel_wait["wait_kind"], "clock")
        self.assertEqual(panel_wait["next_actor"], "wake check")
        self.assertEqual(panel_wait["backstop_at"], wake_s)
        self.assertEqual(panel_wait["prerequisite"], "Wait for vendor endpoint readiness")

        facts = stranded_census.facts(card, deps=[], deps_unknown=False, now=NOW_S)
        self.assertEqual(facts.get("probe"), "curl -fsS https://vendor.example/healthz")

    def test_parked_and_queued_cards_never_inflate_running_count(self) -> None:
        """Dependency-blocked, todo, ready-with-unmet-deps, claimable ready, and human-ask cards
        must not inflate Desktop's Blue: Running count (kanban_active - kanban_parked - queued).
        """
        cards = [
            {
                "id": "t_run_1",
                "title": "Actually running",
                "status": "running",
                "lane": "default",
                "owning_session_id": "sess-mix",
                "unmet_dependencies": 0,
                "red": False,
                "updated_at": _iso(NOW_S - 60),
                "metadata": {"board": "default"},
            },
            {
                "id": "t_dep_blk_1",
                "title": "Blocked on dependency",
                "status": "blocked",
                "block_kind": "dependency",
                "lane": "default",
                "owning_session_id": "sess-mix",
                "unmet_dependencies": 1,
                "red": False,
                "updated_at": _iso(NOW_S - 120),
                "metadata": {"board": "default"},
            },
            {
                "id": "t_transient_blk_1",
                "title": "Blocked on transient external error",
                "status": "blocked",
                "block_kind": "transient",
                "lane": "default",
                "owning_session_id": "sess-mix",
                "unmet_dependencies": 0,
                "red": False,
                "updated_at": _iso(NOW_S - 180),
                "metadata": {"board": "default"},
            },
            {
                "id": "t_todo_1",
                "title": "Todo behind parent",
                "status": "todo",
                "lane": "default",
                "owning_session_id": "sess-mix",
                "unmet_dependencies": 1,
                "red": False,
                "updated_at": _iso(NOW_S - 240),
                "metadata": {"board": "default"},
            },
            {
                "id": "t_ready_unmet_1",
                "title": "Ready with unmet dep",
                "status": "ready",
                "lane": "default",
                "owning_session_id": "sess-mix",
                "unmet_dependencies": 1,
                "red": False,
                "updated_at": _iso(NOW_S - 200),
                "metadata": {"board": "default"},
            },
            {
                "id": "t_ready_claimable_1",
                "title": "Ready waiting for worker",
                "status": "ready",
                "lane": "default",
                "owning_session_id": "sess-mix",
                "unmet_dependencies": 0,
                "red": False,
                "updated_at": _iso(NOW_S - 90),
                "metadata": {"board": "default"},
            },
            {
                "id": "t_human_ask_1",
                "title": "Waiting on human approval",
                "status": "blocked",
                "block_kind": "human",
                "lane": "default",
                "owning_session_id": "sess-mix",
                "unmet_dependencies": 0,
                "red": True,
                "blocking_question": "Approve deploy?",
                "updated_at": _iso(NOW_S - 300),
                "metadata": {"board": "default"},
            },
        ]
        cli = FakeAuroraClient(cards=cards)
        existing_turn_obs = {
            "version": 1,
            "identity": {"kind": "turn", "work_id": "turn_1", "gateway": "hub", "profile": "default"},
            "owner": {"gateway": "hub", "profile": "default", "session": "sess-mix"},
            "state": "running",
            "source": "turn.lease",
            "source_revision": "turn_1",
            "evidence_refs": ["turn_1"],
            "observed_at": NOW_S - 10,
            "valid_until": NOW_S + 170,
        }
        row = _make_session_row("sess-mix")
        row["execution_observations"] = [existing_turn_obs]
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora([row], client=cli, gateway="hub", profile="default")

        assert_row_matches_projection_manifest(row)
        # 6 non-human cards in kanban_active: 1 running + 4 parked + 1 claimable ready.
        self.assertEqual(row["kanban_active"], 6)
        self.assertEqual(row["kanban_parked"], 4)
        self.assertEqual(row["kanban_running"], 1)
        self.assertEqual(row["kanban_queued"], 1)
        self.assertEqual(row["kanban_blocked"], 1)
        self.assertEqual(len(row["needs_you"]), 1)
        # Existing turn observation is preserved untouched (no synthetic card observations needed).
        obs = row.get("execution_observations", [])
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["identity"]["kind"], "turn")
        # Desktop Blue = kanban_running == 1; Green = kanban_queued == 1.
        self.assertEqual(row["kanban_active"] - row["kanban_parked"] - row["kanban_queued"], 1)

    def test_exhaustive_aurora_status_partition_invariant(self) -> None:
        """Every valid Aurora (status, block_kind, unmet_dependencies) combination maps to
        exactly one bucket with zero double-counting and Blue (Running) == running count.
        """
        matrix = [
            # (status, block_kind, unmet_dependencies, red, expected_bucket)
            ("running", None, 0, False, "running"),
            ("ready", None, 0, False, "queued"),
            ("ready", None, 1, False, "parked"),
            ("ready", None, 2, False, "parked"),
            ("todo", None, 0, False, "parked"),
            ("todo", "dependency", 1, False, "parked"),
            ("scheduled", None, 0, False, "parked"),
            ("triage", None, 0, False, "parked"),
            ("blocked", "dependency", 1, False, "parked"),
            ("blocked", "transient", 0, False, "parked"),
            ("blocked", "capability", 0, False, "parked"),
            ("blocked", "time", 0, False, "parked"),
            ("blocked", "human", 0, True, "human_blocked"),
            ("blocked", "needs_input", 0, True, "human_blocked"),
            ("future_unknown_status", None, 0, False, "parked"),
            ("done", None, 0, False, "terminal"),
            ("archived", None, 0, False, "terminal"),
            ("cancelled", None, 0, False, "terminal"),
        ]
        open_cards: list[dict[str, Any]] = []
        for idx, (st, bk, unmet, red, expected) in enumerate(matrix):
            card = {
                "id": f"t_mat_{idx}",
                "title": f"Matrix {st}/{bk}/{unmet}",
                "status": st,
                "block_kind": bk,
                "lane": "default",
                "owning_session_id": "sess-matrix",
                "unmet_dependencies": unmet,
                "red": red,
                "blocking_question": "Approve?" if expected == "human_blocked" else "",
                "updated_at": _iso(NOW_S - 60),
                "metadata": {"board": "default"},
            }
            self.assertEqual(
                ak.classify_aurora_card(card),
                expected,
                f"Misclassified ({st}, {bk}, {unmet}, red={red})",
            )
            if expected != "terminal":
                open_cards.append(card)

        cli = FakeAuroraClient(cards=open_cards)
        row = _make_session_row("sess-matrix")
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora([row], client=cli, gateway="hub", profile="default")

        assert_row_matches_projection_manifest(row)
        expected_running = sum(1 for _, _, _, _, b in matrix if b == "running")
        expected_queued = sum(1 for _, _, _, _, b in matrix if b == "queued")
        expected_parked = sum(1 for _, _, _, _, b in matrix if b == "parked")
        expected_human = sum(1 for _, _, _, _, b in matrix if b == "human_blocked")

        self.assertEqual(row["kanban_running"], expected_running)
        self.assertEqual(row["kanban_queued"], expected_queued)
        self.assertEqual(row["kanban_parked"], expected_parked)
        self.assertEqual(row["kanban_blocked"], expected_human)
        self.assertEqual(row["kanban_active"], expected_running + expected_queued + expected_parked)
        # Partition conservation: Blue + Green + Grey + Red == total open cards (zero double-counting).
        total_painted = row["kanban_running"] + row["kanban_queued"] + row["kanban_parked"] + row["kanban_blocked"]
        self.assertEqual(total_painted, len(open_cards))

    def test_annotation_uses_summary_keyset_not_full_card_pages(self) -> None:
        cli = FakeAuroraClient(cards=[{
            "id": "t_ask_0001", "title": "Approve rollout", "status": "blocked",
            "owning_session_id": "sess-ask", "red": True, "block_kind": "human",
            "blocking_question": "Approve deployment?", "unmet_dependencies": 0,
            "metadata": {"board": "default", "linked_sessions": ["sess-linked"]},
        }])
        rows = [_make_session_row("sess-ask"), _make_session_row("sess-linked")]
        with patch.object(ak, "_aurora_wait_history_samples", return_value=[]):
            ak.annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
        for row in rows:
            self.assertEqual(row["kanban_blocked"], 1)
            self.assertEqual(row["needs_you"][0]["question"], "Approve deployment?")
        queries = [q for method, path, q in cli.calls if path == "/v1/cards"]
        self.assertEqual(queries, [{"view": "summary", "order": "id_asc",
                                   "include_terminal": False, "limit": 500, "after": None}])

    def test_sidebar_and_panel_share_isolated_summary_rows(self) -> None:
        cli = FakeAuroraClient(cards=[{"id": "t_running", "status": "running"}])
        ak.invalidate_kanban_cache()
        ak.annotate_kanban_activity_aurora([_make_session_row("sess-cache")], client=cli,
                                           gateway="hub", profile="default")
        first = ak._cached_open_cards(cli)
        first[0]["status"] = "done"
        self.assertEqual(ak._cached_open_cards(cli)[0]["status"], "running")
        queries = [q for method, path, q in cli.calls if path == "/v1/cards"]
        self.assertEqual(queries, [{"view": "summary", "order": "id_asc",
                                   "include_terminal": False, "limit": 500, "after": None}])

    def test_list_all_open_cards_paginates_and_deduplicates(self) -> None:
        """list_all_open_cards fetches all pages past page_size and deduplicates overlapping ids."""
        pages = {
            0: [{"id": "t_1", "status": "running"}, {"id": "t_2", "status": "ready"}],
            2: [{"id": "t_2", "status": "ready"}, {"id": "t_3", "status": "blocked"}],
            4: [{"id": "t_4", "status": "scheduled"}],
        }

        class PagedClient:
            def __init__(self) -> None:
                self.offsets: list[int] = []

            def list_cards(self, *, include_terminal: bool = False, limit: int = 500, offset: int = 0) -> list[dict[str, Any]]:
                assert include_terminal is False
                self.offsets.append(offset)
                return list(pages.get(offset, []))

        cli = PagedClient()
        cards = ak.list_all_open_cards(cli, page_size=2)
        self.assertEqual([c["id"] for c in cards], ["t_1", "t_2", "t_3", "t_4"])
        self.assertEqual(cli.offsets, [0, 2, 4])


if __name__ == "__main__":
    unittest.main()
