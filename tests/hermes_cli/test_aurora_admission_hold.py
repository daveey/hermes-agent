"""Unit tests for Aurora Control Plane ``admission_hold`` wiring into panel observations."""
from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import patch

from hermes_cli import aurora_kanban as ak
from hermes_cli import aurora_kanban_panel as akp
from hermes_cli import execution_observations as eo
from hermes_cli import kanban_nonrunning_reason as knr
from tests.hermes_cli.test_aurora_kanban_contract import FakeAuroraClient, _iso

NOW_S = 1796160010.0


def _make_hold(**overrides: Any) -> dict[str, Any]:
    hold: dict[str, Any] = {
        "code": "lane_daily_card_cap",
        "family": "lane",
        "disposition": "waiting",
        "actor": "dispatcher",
        "summary": "Lane 'hermes' daily card cap reached (50/50 today UTC)",
        "next_action": "Wait for 00:00 UTC reset or raise/clear daily_card_cap on lane 'hermes'",
        "freshness": "current",
        "observed_at": NOW_S - 10.0,
        "valid_until": NOW_S + 170.0,
        "source_revision": "aurora/cp/admission/t_ready_1/1796160000",
        "evidence_ref": "aurora/cp/admission/t_ready_1/lane_daily_card_cap",
        "scope": "task",
    }
    hold.update(overrides)
    return hold


def _make_ready_card(
    card_id: str = "t_ready_1",
    *,
    lane: str = "hermes",
    session_id: str = "sess-ready-1",
    unmet_dependencies: int = 0,
    admission_hold: Any = None,
    include_hold_key: bool = True,
) -> dict[str, Any]:
    card: dict[str, Any] = {
        "id": card_id,
        "title": "Ready card waiting on admission",
        "body": "Body",
        "status": "ready",
        "lane": lane,
        "owning_session_id": session_id,
        "unmet_dependencies": unmet_dependencies,
        "red": False,
        "created_at": _iso(int(NOW_S - 600)),
        "updated_at": _iso(int(NOW_S - 30)),
        "metadata": {"board": lane},
    }
    if include_hold_key and admission_hold is not None:
        card["admission_hold"] = admission_hold
    return card


class TestAuroraReadyAdmissionHold(unittest.TestCase):
    def setUp(self) -> None:
        ak._OPEN_CARDS_CACHE = None
        ak._WAIT_HIST_CACHE.clear()

    def tearDown(self) -> None:
        ak._OPEN_CARDS_CACHE = None
        ak._WAIT_HIST_CACHE.clear()

    def test_translate_card_preserves_admission_hold_copy_only_when_mapping(self) -> None:
        hold = _make_hold()
        card = _make_ready_card(admission_hold=hold)
        translated = ak.translate_card(card, now_s=int(NOW_S))
        self.assertEqual(translated["admission_hold"], hold)
        self.assertIsNot(translated["admission_hold"], hold)

        no_hold_card = _make_ready_card(include_hold_key=False)
        translated_no_hold = ak.translate_card(no_hold_card, now_s=int(NOW_S))
        self.assertNotIn("admission_hold", translated_no_hold)

        bad_hold_card = _make_ready_card(admission_hold="not-a-dict")
        translated_bad = ak.translate_card(bad_hold_card, now_s=int(NOW_S))
        self.assertNotIn("admission_hold", translated_bad)

    def test_ready_card_waiting_admission_hold_selected_as_current(self) -> None:
        hold = _make_hold()
        card = _make_ready_card(admission_hold=hold)
        cli = FakeAuroraClient(cards=[card])

        with (
            patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")),
            patch.object(akp.time, "time", return_value=NOW_S),
        ):
            rows = ak.session_tasks_for_panel(["sess-ready-1"], client=cli)
            detail = ak.session_card_detail_for_panel("t_ready_1", client=cli)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "ready")
        self.assertEqual(row["admission_hold"], hold)
        obs_list = row.get("execution_observations")
        self.assertIsInstance(obs_list, list)
        self.assertEqual(len(obs_list), 1)
        obs = obs_list[0]
        self.assertEqual(obs["version"], 1)
        self.assertEqual(obs["state"], "unknown")
        self.assertEqual(obs["source"], "kanban.card")
        self.assertEqual(
            obs["identity"],
            {
                "kind": "card",
                "work_id": "t_ready_1",
                "gateway": "hub",
                "profile": "default",
                "board": "hermes",
            },
        )
        self.assertEqual(obs["owner"]["gateway"], "hub")
        self.assertEqual(obs["owner"]["profile"], "default")
        self.assertEqual(obs["owner"]["session"], "sess-ready-1")
        self.assertEqual(obs["source_revision"], hold["source_revision"])
        self.assertEqual(obs["evidence_refs"], [hold["evidence_ref"]])

        selected = knr.select(obs_list, row, now=NOW_S)
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected["freshness"], "current")
        self.assertEqual(selected["code"], "lane_daily_card_cap")
        self.assertEqual(selected["family"], "lane")
        self.assertEqual(selected["disposition"], "waiting")
        self.assertEqual(selected["actor"], "dispatcher")
        self.assertEqual(selected["summary"], hold["summary"])
        self.assertEqual(selected["next_action"], hold["next_action"])
        self.assertEqual(selected["scope"], "task")
        self.assertEqual(selected["observer"], "hub")
        self.assertEqual(selected["observed_at"], NOW_S - 10.0)
        self.assertEqual(selected["valid_until"], NOW_S + 170.0)

        # Projection via execution_observations.project retains the valid non_running_reason.
        projected = eo.project(obs, now=NOW_S, source_class="sidebar")
        self.assertEqual(projected["non_running_reason"]["freshness"], "current")
        self.assertEqual(projected["non_running_reason"]["code"], "lane_daily_card_cap")

        # session_card_detail_for_panel also enriches ready task with execution_observations.
        assert detail is not None
        detail_task = detail["detail"]["task"]
        detail_selected = knr.select(detail_task.get("execution_observations"), detail_task, now=NOW_S)
        assert detail_selected is not None
        self.assertEqual(detail_selected["freshness"], "current")
        self.assertEqual(detail_selected["code"], "lane_daily_card_cap")

    def test_ready_card_blocked_admission_holds_lane_paused_and_capability_mismatch(self) -> None:
        cases = [
            (
                "t_paused",
                _make_hold(
                    code="lane_paused",
                    family="lane",
                    disposition="blocked",
                    actor="owner",
                    summary="Lane 'hermes' is paused",
                    next_action="Resume lane 'hermes' to allow dispatch",
                    source_revision="aurora/cp/admission/t_paused/1796160000",
                    evidence_ref="aurora/cp/admission/t_paused/lane_paused",
                ),
            ),
            (
                "t_cap",
                _make_hold(
                    code="capability_mismatch",
                    family="placement",
                    disposition="blocked",
                    actor="agent",
                    summary="No online worker satisfies required capabilities ['gpu']",
                    next_action="Bring an eligible worker online or update required capabilities",
                    source_revision="aurora/cp/admission/t_cap/1796160000",
                    evidence_ref="aurora/cp/admission/t_cap/capability_mismatch",
                ),
            ),
        ]
        cards = [_make_ready_card(cid, admission_hold=hold) for cid, hold in cases]
        cli = FakeAuroraClient(cards=cards)

        with (
            patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")),
            patch.object(akp.time, "time", return_value=NOW_S),
        ):
            rows = ak.session_tasks_for_panel(["sess-ready-1"], client=cli)

        by_id = {r["id"]: r for r in rows}
        for cid, hold in cases:
            selected = knr.select(by_id[cid].get("execution_observations"), by_id[cid], now=NOW_S)
            assert selected is not None
            self.assertEqual(selected["freshness"], "current")
            self.assertEqual(selected["disposition"], "blocked")
            self.assertEqual(selected["code"], hold["code"])
            self.assertEqual(selected["summary"], hold["summary"])

    def test_ready_card_without_admission_hold_fails_closed(self) -> None:
        card = _make_ready_card(include_hold_key=False)
        cli = FakeAuroraClient(cards=[card])

        with (
            patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")),
            patch.object(akp.time, "time", return_value=NOW_S),
        ):
            rows = ak.session_tasks_for_panel(["sess-ready-1"], client=cli)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertNotIn("execution_observations", row)
        selected = knr.select(row.get("execution_observations"), row, now=NOW_S)
        assert selected is not None
        self.assertEqual(selected["freshness"], "unknown")
        self.assertEqual(selected["unknown_reason"], "dispatcher_evidence_missing")

    def test_ready_card_stale_admission_hold_stays_stale_honest_clock(self) -> None:
        stale_obs_at = NOW_S - 300.0
        stale_valid_until = NOW_S - 120.0
        card_past = _make_ready_card(
            "t_stale_1",
            admission_hold=_make_hold(observed_at=stale_obs_at, valid_until=stale_valid_until),
        )
        # Zero-TTL hold (valid_until == observed_at < now) must also never fabricate freshness.
        zero_ttl_at = NOW_S - 5.0
        card_zero_ttl = _make_ready_card(
            "t_stale_zero",
            admission_hold=_make_hold(observed_at=zero_ttl_at, valid_until=zero_ttl_at),
        )
        cli = FakeAuroraClient(cards=[card_past, card_zero_ttl])

        with (
            patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")),
            patch.object(akp.time, "time", return_value=NOW_S),
        ):
            rows = ak.session_tasks_for_panel(["sess-ready-1"], client=cli)

        by_id = {r["id"]: r for r in rows}

        sel_past = knr.select(by_id["t_stale_1"].get("execution_observations"), by_id["t_stale_1"], now=NOW_S)
        assert sel_past is not None
        self.assertEqual(sel_past["freshness"], "unknown")
        self.assertEqual(sel_past["unknown_reason"], "dispatcher_evidence_stale")
        self.assertEqual(sel_past["observed_at"], stale_obs_at)
        self.assertEqual(sel_past["valid_until"], stale_valid_until)

        sel_zero = knr.select(by_id["t_stale_zero"].get("execution_observations"), by_id["t_stale_zero"], now=NOW_S)
        assert sel_zero is not None
        self.assertEqual(sel_zero["freshness"], "unknown")
        self.assertEqual(sel_zero["unknown_reason"], "dispatcher_evidence_stale")
        self.assertEqual(sel_zero["observed_at"], zero_ttl_at)
        self.assertEqual(sel_zero["valid_until"], zero_ttl_at)

    def test_clock_clamping_and_inverted_clock_fail_closed(self) -> None:
        # 1. Slight future observed_at (<= 120s) is clamped to now_s preserving bounded TTL.
        future_card = _make_ready_card(
            "t_future_skew",
            admission_hold=_make_hold(observed_at=NOW_S + 5.0, valid_until=NOW_S + 9999.0),
        )
        future_short_ttl = _make_ready_card(
            "t_future_short_ttl",
            admission_hold=_make_hold(observed_at=NOW_S + 5.0, valid_until=NOW_S + 100.0),
        )
        # 2. Excessive future skew (> 120s) fails closed.
        far_future_card = _make_ready_card(
            "t_far_future",
            admission_hold=_make_hold(observed_at=NOW_S + 3600.0, valid_until=NOW_S + 3780.0),
        )
        # 3. Inverted clocks (both past and future-skewed) must fail closed, never un-invert.
        inverted_card = _make_ready_card(
            "t_inverted",
            admission_hold=_make_hold(observed_at=NOW_S - 10.0, valid_until=NOW_S - 20.0),
        )
        future_inverted_card = _make_ready_card(
            "t_future_inverted",
            admission_hold=_make_hold(observed_at=NOW_S + 50.0, valid_until=NOW_S + 20.0),
        )
        # 4. Explicit non-current, blank, null, or non-string freshness must NEVER promote to current.
        noncurrent_cards = [
            _make_ready_card("t_nc_stale", admission_hold=_make_hold(freshness="stale")),
            _make_ready_card("t_nc_none", admission_hold=_make_hold(freshness=None)),
            _make_ready_card("t_nc_empty", admission_hold=_make_hold(freshness="")),
            _make_ready_card("t_nc_ws", admission_hold=_make_hold(freshness="   ")),
            _make_ready_card("t_nc_bool", admission_hold=_make_hold(freshness=False)),
            _make_ready_card("t_nc_int", admission_hold=_make_hold(freshness=123)),
        ]
        # 5. Omitted valid_until defaults from producer observed_at (honest for both fresh & stale).
        omitted_vu_fresh = _make_ready_card(
            "t_omit_vu_fresh",
            admission_hold={k: v for k, v in _make_hold(observed_at=NOW_S - 10.0).items() if k != "valid_until"},
        )
        omitted_vu_stale = _make_ready_card(
            "t_omit_vu_stale",
            admission_hold={k: v for k, v in _make_hold(observed_at=NOW_S - 300.0).items() if k != "valid_until"},
        )
        cli = FakeAuroraClient(
            cards=[
                future_card,
                future_short_ttl,
                far_future_card,
                inverted_card,
                future_inverted_card,
                *noncurrent_cards,
                omitted_vu_fresh,
                omitted_vu_stale,
            ]
        )

        with (
            patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")),
            patch.object(akp.time, "time", return_value=NOW_S),
        ):
            rows = ak.session_tasks_for_panel(["sess-ready-1"], client=cli)

        by_id = {r["id"]: r for r in rows}

        sel_future = knr.select(by_id["t_future_skew"].get("execution_observations"), by_id["t_future_skew"], now=NOW_S)
        assert sel_future is not None
        self.assertEqual(sel_future["freshness"], "current")
        self.assertEqual(sel_future["observed_at"], NOW_S)
        self.assertEqual(sel_future["valid_until"], NOW_S + 180.0)

        sel_short = knr.select(
            by_id["t_future_short_ttl"].get("execution_observations"),
            by_id["t_future_short_ttl"],
            now=NOW_S,
        )
        assert sel_short is not None
        self.assertEqual(sel_short["freshness"], "current")
        self.assertEqual(sel_short["observed_at"], NOW_S)
        self.assertEqual(sel_short["valid_until"], NOW_S + 95.0)

        for cid in ("t_far_future", "t_inverted", "t_future_inverted"):
            self.assertNotIn("execution_observations", by_id[cid], f"{cid} must not attach observation")
            sel = knr.select(by_id[cid].get("execution_observations"), by_id[cid], now=NOW_S)
            assert sel is not None
            self.assertEqual(sel["freshness"], "unknown")
            self.assertEqual(sel["unknown_reason"], "dispatcher_evidence_missing")

        for cid in ("t_nc_stale", "t_nc_none", "t_nc_empty", "t_nc_ws", "t_nc_bool", "t_nc_int"):
            sel = knr.select(by_id[cid].get("execution_observations"), by_id[cid], now=NOW_S)
            assert sel is not None
            self.assertEqual(sel["freshness"], "unknown", f"{cid} must not promote to current")

        sel_ov_fresh = knr.select(
            by_id["t_omit_vu_fresh"].get("execution_observations"),
            by_id["t_omit_vu_fresh"],
            now=NOW_S,
        )
        assert sel_ov_fresh is not None
        self.assertEqual(sel_ov_fresh["freshness"], "current")
        self.assertEqual(sel_ov_fresh["valid_until"], NOW_S + 170.0)

        sel_ov_stale = knr.select(
            by_id["t_omit_vu_stale"].get("execution_observations"),
            by_id["t_omit_vu_stale"],
            now=NOW_S,
        )
        assert sel_ov_stale is not None
        self.assertEqual(sel_ov_stale["freshness"], "unknown")
        self.assertEqual(sel_ov_stale["unknown_reason"], "dispatcher_evidence_stale")

    def test_missing_or_malformed_timestamps_never_fabricate_freshness(self) -> None:
        bad_timing_holds: list[tuple[str, dict[str, Any]]] = [
            ("t_no_obs_at", {k: v for k, v in _make_hold().items() if k != "observed_at"}),
            ("t_none_obs_at", _make_hold(observed_at=None)),
            ("t_bad_obs_at", _make_hold(observed_at="not-a-float")),
            ("t_bool_obs_at", _make_hold(observed_at=True)),
            ("t_neg_obs_at", _make_hold(observed_at=-1.0)),
            ("t_huge_obs_at", _make_hold(observed_at=10**400)),
            ("t_nan_obs_at", _make_hold(observed_at=float("nan"))),
            ("t_zero_vu", _make_hold(observed_at=NOW_S - 10.0, valid_until=0.0)),
            ("t_none_vu", _make_hold(observed_at=NOW_S - 10.0, valid_until=None)),
            ("t_bad_vu", _make_hold(observed_at=NOW_S - 10.0, valid_until="bad")),
            ("t_huge_vu", _make_hold(observed_at=NOW_S - 10.0, valid_until=10**400)),
        ]
        cards = [_make_ready_card(cid, admission_hold=hold) for cid, hold in bad_timing_holds]
        cli = FakeAuroraClient(cards=cards)

        with (
            patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")),
            patch.object(akp.time, "time", return_value=NOW_S),
        ):
            rows = ak.session_tasks_for_panel(["sess-ready-1"], client=cli)

        by_id = {r["id"]: r for r in rows}
        for cid, _ in bad_timing_holds:
            self.assertNotIn("execution_observations", by_id[cid], f"{cid} must not fabricate fresh evidence")
            sel = knr.select(by_id[cid].get("execution_observations"), by_id[cid], now=NOW_S)
            assert sel is not None
            self.assertEqual(sel["freshness"], "unknown")
            self.assertEqual(sel["unknown_reason"], "dispatcher_evidence_missing")

    def test_incomplete_or_malformed_admission_hold_skipped_fail_closed(self) -> None:
        bad_holds: list[tuple[str, Any]] = [
            ("t_bad_missing_summary", {k: v for k, v in _make_hold().items() if k != "summary"}),
            ("t_bad_blank_code", _make_hold(code="   ")),
            ("t_bad_blank_next_action", _make_hold(next_action="\t\n")),
            ("t_bad_disposition", _make_hold(disposition="unknown")),
            ("t_bad_disposition_running", _make_hold(disposition="running")),
            ("t_bad_non_str_family", _make_hold(family=123)),
            ("t_bad_non_mapping", ["not", "a", "mapping"]),
        ]
        cards = [_make_ready_card(cid, admission_hold=hold) for cid, hold in bad_holds]
        cli = FakeAuroraClient(cards=cards)

        with (
            patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")),
            patch.object(akp.time, "time", return_value=NOW_S),
        ):
            rows = ak.session_tasks_for_panel(["sess-ready-1"], client=cli)

        by_id = {r["id"]: r for r in rows}
        for cid, _ in bad_holds:
            row = by_id[cid]
            self.assertNotIn("execution_observations", row, f"{cid} should have skipped malformed admission_hold")
            selected = knr.select(row.get("execution_observations"), row, now=NOW_S)
            assert selected is not None
            self.assertEqual(selected["freshness"], "unknown")
            self.assertEqual(selected["unknown_reason"], "dispatcher_evidence_missing")

    def test_dep_blocked_ready_card_still_downgrades_to_todo_and_ignores_ready_reason(self) -> None:
        producer = {
            "id": "t_parent_1",
            "title": "Upstream running card",
            "status": "running",
            "lane": "hermes",
            "owning_session_id": "sess-other",
            "started_at": _iso(int(NOW_S - 200)),
            "updated_at": _iso(int(NOW_S - 10)),
            "lease_owner": "worker-1",
            "current_run_id": "run_p1",
            "metadata": {"board": "hermes"},
        }
        dep_child = _make_ready_card(
            "t_dep_ready",
            unmet_dependencies=1,
            admission_hold=_make_hold(
                code="unmet_dependencies",
                family="dependency",
                disposition="waiting",
                summary="Waiting on 1 unmet dependency",
            ),
        )
        cli = FakeAuroraClient(
            cards=[producer, dep_child],
            dependencies={"t_dep_ready": ["t_parent_1"]},
        )

        with (
            patch.object(ak, "_resolve_gateway_profile", return_value=("hub", "default")),
            patch.object(akp.time, "time", return_value=NOW_S),
        ):
            rows = ak.session_tasks_for_panel(["sess-ready-1"], client=cli)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "todo")
        self.assertEqual(row["blocked_upstream"]["id"], "t_parent_1")
        self.assertNotIn("execution_observations", row)
        selected = knr.select(row.get("execution_observations"), row, now=NOW_S)
        assert selected is not None
        self.assertEqual(selected["freshness"], "unknown")
        self.assertEqual(selected["unknown_reason"], "lifecycle_reason_unobserved")


if __name__ == "__main__":
    unittest.main()
