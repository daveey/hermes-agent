"""Read quality aggregates and record a user's explicitly stated verdict."""
from __future__ import annotations

import json
import sys
from typing import Any
from urllib.parse import quote


def _display(value: Any, suffix: str = "") -> str:
    if value is None:
        return "unknown"
    if isinstance(value, float):
        return f"{value:.1f}{suffix}"
    return f"{value}{suffix}"


def stats(args: Any, client: Any, as_json: bool) -> int:
    if not getattr(args, "quality", False):
        print("Aurora stats requires --quality (use governors for current lane counts)", file=sys.stderr)
        return 2
    lane = getattr(args, "board", None)
    data = client.request("GET", "/v1/cards/quality", query={
        "since": args.since, "lane": lane if lane != "default" else None,
    })
    if as_json:
        print(json.dumps(data, indent=2))
        return 0
    print(f"Delivery quality — completed in {data['since']} (source: aurora)")
    print("First-pass = done cards with no retained explicit return / done cards; not proof of review.")
    for row in data["lanes"]:
        print(f"\n{row['lane']} / {row['project_inbox'] or '(other owning sessions)'}")
        print(f"  Done: {row['cards_done']}  First-pass: {_display(row['first_pass_pct'], '%')}")
        print(f"  Changes requested: {row['changes_requested']}  Returns/card: "
              f"{_display(row['changes_requested_per_card'])}")
        print(f"  Blocks: {row['blocks']}  Escalations: {row['escalations']}")
        print(f"  Post-approval fix-up commits: {_display(row['fixup_commits_after_approval'])} "
              f"({row['fixup_cards_observed']} cards observed)")
        print(f"  Median time to review: {_display(row['median_time_to_review_seconds'], 's')} "
              f"({row['review_cards_observed']} cards observed)")
    if not data["lanes"]:
        print("No completed cards in this window.")
    return 0


def verdict(args: Any, client: Any, as_json: bool) -> int:
    data = client.request("PATCH", f"/v1/cards/{quote(args.task_id, safe='')}", body={
        "metadata": {"user_verdict": args.verdict, "user_verdict_note": args.note},
        "actor": "concierge-user-verdict",
    })
    if as_json:
        print(json.dumps(data, indent=2))
    else:
        print(f"Recorded user verdict {args.verdict} on {args.task_id}")
    return 0
