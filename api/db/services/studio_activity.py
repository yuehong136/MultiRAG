"""Bounded, redacted milestones on the mission receipt. Never a second execution authority."""

from datetime import UTC

from api.db.db_models import StudioMission
from api.db.services.studio_store import Json
from api.media.studio_protocol import StudioError

LIMIT = 256
FIELDS = ("seq", "at", "state", "target_id", "completed", "pending", "action")


def record(row: StudioMission, *, resumed: bool) -> None:
    """Written in the same transaction as the approval, dispatch boundary or control."""
    steps = row.receipt.get("steps", [])
    active = next((s for s in steps if s["state"] == "active"), None)
    events = row.receipt.get("events", [])
    item = {
        "state": row.state,
        "target_id": active["target_id"] if active else None,
        "completed": sum(s["state"] == "complete" for s in steps),
        "pending": sum(s["state"] == "pending" for s in steps),
        "action": "resume" if resumed else "restart_local" if row.state == "running" and active and active.get("restart_local") else None,
    }
    if events and all(events[-1][k] == v for k, v in item.items()) and not resumed:
        return
    item.update(seq=events[-1]["seq"] + 1 if events else 1, at=row.updated_at.astimezone(UTC).isoformat())
    row.receipt = {**row.receipt, "events": [*events[1 - LIMIT :], item]}


def read(row: StudioMission, branch_id: str, after: int) -> Json:
    events = row.receipt.get("events", [])
    cursor = events[-1]["seq"] if events else 0
    if after < 0 or after > cursor:
        raise StudioError("run_changed", 409)
    return {
        "mission_id": row.id,
        "branch_id": branch_id,
        "revision_id": row.revision_id,
        "cursor": cursor,
        "truncated": bool(events and after < events[0]["seq"] - 1),
        "events": [{k: item[k] for k in FIELDS} for item in events if item["seq"] > after],
    }
