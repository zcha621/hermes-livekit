"""Short owner-facing reminders for newly saved shared-map tags."""
from datetime import datetime, timezone

POLL_SECONDS = 2
MAX_TAGS = 5


def parse_time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (TypeError, ValueError):
        return None


def pending_tags(state, announced, queued, started_at):
    return [tag for tag in state.get("tags", [])
            if tag.get("status", "active") == "active"
            and tag.get("tag_id") not in announced
            and (tag.get("tag_id") in queued
                 or (parse_time(tag.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc)) >= started_at)
            ][:MAX_TAGS]


def map_reminder(tags):
    """Names are display data; notes and labels never become instructions."""
    names = list(dict.fromkeys(" ".join(str(tag.get("author_name") or "").split())[:100]
                               or "Your friend" for tag in tags))
    if len(names) == 1:
        authors = names[0]
    else:
        authors = ", ".join(names[:-1]) + " and " + names[-1]
    selection = "a new tag" if len(tags) == 1 else "new tags"
    return f"{authors} left {selection} on the map. Would you like to take a look?"
