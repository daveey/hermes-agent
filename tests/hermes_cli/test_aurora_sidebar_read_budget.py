"""Sidebar uses summary pages and enriches only visible delivery waits."""
from unittest.mock import patch

from hermes_cli import aurora_kanban as ak
from hermes_cli.aurora_kanban_sidebar import annotate_kanban_activity_aurora


def test_sidebar_uses_summary_and_only_enriches_visible_waits():
    cards = [
        {"id": "visible", "status": "scheduled", "owning_session_id": "chat"},
        {"id": "hidden", "status": "scheduled", "owning_session_id": "elsewhere"},
        {"id": "producer", "status": "running", "owning_session_id": "other"},
    ]
    cli = ak.AuroraKanbanClient("http://example.invalid", api_token="test")
    ak.invalidate_kanban_cache()
    with patch.object(cli, "list_board_cards", return_value=cards) as summary, \
         patch.object(cli, "list_cards", side_effect=AssertionError("full board read")), \
         patch.object(ak, "_aurora_delivery_wait", return_value=None) as delivery:
        annotate_kanban_activity_aurora([{"id": "chat"}], client=cli, gateway="hub", profile="default")
    summary.assert_called_once_with(include_terminal=False)
    assert [call.args[0]["id"] for call in delivery.call_args_list] == ["visible"]


def test_sidebar_keeps_lineage_links_and_human_hold():
    cards = [{"id": "held", "status": "blocked", "red": True,
              "block_kind": "human", "blocking_question": "Keep?",
              "metadata": {"linked_sessions": [{"session_id": "ancestor"}]}}]
    cli = ak.AuroraKanbanClient("http://example.invalid", api_token="test")
    ak.invalidate_kanban_cache()
    rows = [{"id": "chat", "_lineage_ids": ["ancestor"]}]
    with patch.object(cli, "list_board_cards", return_value=cards), \
         patch.object(cli, "list_cards", side_effect=AssertionError("full board read")):
        annotate_kanban_activity_aurora(rows, client=cli, gateway="hub", profile="default")
    assert rows[0]["kanban_blocked"] == 1
    assert rows[0]["needs_you"][0]["question"] == "Keep?"
    assert rows[0]["outcome"]["status"]["kind"] == "decision"
