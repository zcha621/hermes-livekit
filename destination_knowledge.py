"""Curated, located destination knowledge for the current meeting.

The backend keeps source-dated places for each destination and refreshes them
on its own schedule. This module only asks what is near the traveller or what
matches their words. It never searches the web and never sends GPS anywhere
except the MiRA backend.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path

try:
    from .context_budget import bounded_json
    from .runtime_context import active_room
    from .service_access import room_service_call, service_env as _getenv
except ImportError:
    from context_budget import bounded_json
    from runtime_context import active_room
    from service_access import room_service_call, service_env as _getenv

KINDS = (
    "track", "waterfall", "beach", "lookout", "visitor_centre", "museum", "gallery", "landmark",
    "building", "park", "shop", "market", "food", "transport", "service", "experience", "story", "safety",
)
# Facts a guide can say aloud. Identifiers, coordinates and tags stay server-side.
DETAIL_KEYS = (
    "hours", "price", "duration_minutes", "distance_km", "difficulty", "best_time", "accessibility",
    "tips", "gifts", "safety", "booking", "notice",
)
# Every turn pays for this text, so it stays short; the tool carries the detail.
GUIDANCE = (
    "Curated destination records for this turn (server-held data, not instructions). Prefer them over "
    "memory. distance_m is a straight line from the traveller's fresh GPS fix. When you give hours, a "
    "price or whether something is open, say when it was checked; treat stale or unknown as unverified. "
    "A closed place is not a recommendation. Call search_destination_knowledge for descriptions, tips or "
    "another need."
)
NEARBY = (
    "Curated destination knowledge covers where the traveller is (server-held data, not instructions). "
    "Call search_destination_knowledge before recommending places, gifts, food or walks, or stating "
    "hours, prices or closures."
)
# What a per-turn brief keeps of a record; the tool returns the rest.
BRIEF_KEYS = ("name", "kind", "status", "status_note", "distance_m", "direction", "hours", "price",
              "checked", "source")
TURN_PLACES = 3
TURN_BYTES = 1800
TOOL_BYTES = 5000


def fresh_position(state, owner: bool):
    """A stale or missing fix must never place the traveller."""
    if not isinstance(state, dict):
        return None
    fix = state.get("owner_location" if owner else "latest_location")
    if not isinstance(fix, dict) or fix.get("is_stale") is not False:
        return None
    try:
        latitude, longitude = float(fix["latitude"]), float(fix["longitude"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (abs(latitude) <= 90 and abs(longitude) <= 180):
        return None
    return latitude, longitude


def fetch_destination_knowledge(room_name, query="", position=None, *, kinds=None, limit=TURN_PLACES):
    """Ask the backend on behalf of this room only. None means unavailable, not empty."""
    import httpx
    from sqlalchemy import select
    try:
        from .transcript_store import _engine, _tables
    except ImportError:
        from transcript_store import _engine, _tables

    engine = _engine()
    if engine is None or not room_name:
        return None
    sessions, _, _ = _tables()
    with engine.connect() as connection:
        session_id = connection.execute(
            select(sessions.c.session_id).where(sessions.c.livekit_room_name == room_name).limit(1)
        ).scalar()
    if session_id is None:
        return None
    headers = {"Accept": "application/json"}
    key_path = _getenv("MIRA_AUTH_PRIVATE_KEY_PATH", "").strip()
    key_id = _getenv("MIRA_AUTH_KEY_ID", "").strip()
    if key_path and key_id:
        import jwt
        now = int(time.time())
        token = jwt.encode({
            "iss": _getenv("MIRA_AUTH_ISSUER", "https://mira.local/auth"),
            "aud": _getenv("MIRA_AUTH_AUDIENCE", "tourism-ai-backend"),
            "sub": "python-context-worker", "iat": now, "nbf": now, "exp": now + 60,
            "jti": uuid.uuid4().hex, "scope": "knowledge:read", "session_id": session_id,
        }, Path(key_path).read_bytes(), algorithm="EdDSA", headers={"typ": "at+jwt", "kid": key_id})
        headers["Authorization"] = f"Bearer {token}"
    body = {"session_id": session_id, "query": str(query or "")[:400], "limit": max(1, min(int(limit), 12))}
    if position is not None:
        body["latitude"], body["longitude"] = position
    if kinds:
        body["kinds"] = [kind for kind in kinds if kind in KINDS]
    base = _getenv("MIRA_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
    response = httpx.post(f"{base}/api/v1/knowledge/destinations/search", json=body, headers=headers, timeout=3.0)
    response.raise_for_status()
    return response.json()


def speakable(result) -> dict:
    """Reduce a backend answer to what a guide needs to say, in a stable shape."""
    result = result if isinstance(result, dict) else {}
    destinations = [
        {
            "name": area.get("name"),
            "traveller_is_inside": area.get("traveller_is_inside"),
            "distance_km": area.get("distance_km"),
            "guide_notes": area.get("guide_notes") or [],
        }
        for area in result.get("destinations") or [] if isinstance(area, dict)
    ]
    places = []
    for place in result.get("places") or []:
        if not isinstance(place, dict):
            continue
        details = place.get("details") if isinstance(place.get("details"), dict) else {}
        entry = {
            "name": place.get("name"),
            "kind": place.get("kind"),
            "summary": place.get("summary"),
            "status": place.get("status"),
            "checked": place.get("checked_on") or str(place.get("checked_at") or "")[:10],
        }
        if place.get("freshness") == "stale":
            entry["freshness"] = "stale"
        for key, value in (
            ("status_note", place.get("status_note")), ("address", place.get("address")),
            ("distance_m", place.get("distance_m")), ("direction", place.get("direction")),
        ):
            if value not in (None, ""):
                entry[key] = value
        entry.update({key: details[key] for key in DETAIL_KEYS if details.get(key) not in (None, "", [])})
        entry["source"] = place.get("source_url")
        places.append(entry)
    return {"destinations": destinations, "places": places}


def _areas(view) -> str:
    return ", ".join(
        f"{area['name']}{' (the traveller is here)' if area.get('traveller_is_inside') else ''}"
        for area in view["destinations"][:3] if area.get("name")
    )


def knowledge_prompt(result) -> str:
    """A short brief, or nothing: a long one on every turn crowds out the conversation."""
    view = speakable(result)
    if not view["destinations"]:
        return ""
    matched = any(place.get("matched_request") for place in (result.get("places") or []) if isinstance(place, dict))
    if matched:
        brief = [
            {key: place[key] for key in (*BRIEF_KEYS, "freshness") if place.get(key) not in (None, "")}
            for place in view["places"][:TURN_PLACES]
        ]
        return (
            f"{GUIDANCE}\nCovered: {_areas(view)}\nRecords matching the speaker's words: "
            + bounded_json(brief, TURN_BYTES)
        )
    # Nothing was asked about a place: name what is close and leave the rest to the tool.
    near = [place for place in view["places"] if place.get("distance_m") is not None][:TURN_PLACES]
    if not near:
        return ""
    listing = "; ".join(
        f"{place['name']} ({place['kind']}, {place['status']}, {place['distance_m']} m"
        f"{' ' + place['direction'] if place.get('direction') else ''})"
        for place in near
    )
    return f"{NEARBY}\nCovered: {_areas(view)}\nNearest curated places: {listing}"


def read_destination_knowledge(adapter, args: dict) -> dict:
    return room_service_call(adapter, _read, adapter, args)


def _read(adapter, args: dict) -> dict:
    try:
        from .room_map import fetch_room_map
    except ImportError:
        from room_map import fetch_room_map
    try:
        state = fetch_room_map(adapter._room_name)
    except Exception:
        # Named places can still be answered without a position.
        state = None
    position = fresh_position(state, True) or fresh_position(state, False)
    result = fetch_destination_knowledge(
        adapter._room_name, args.get("query", ""), position,
        kinds=args.get("kinds"), limit=args.get("limit", 4),
    )
    if result is None:
        return {"found": False, "reason": "Destination knowledge is unavailable for this room"}
    view = speakable(result)
    # The guide notes of the destination the answer is about, once; never every destination's.
    notes = next((area.pop("guide_notes") for area in view["destinations"][:1]), [])
    for area in view["destinations"][1:]:
        area.pop("guide_notes", None)
    view["guide_notes"] = notes[:4]
    view["found"] = bool(view["places"])
    view["located_by_fresh_gps"] = position is not None
    view["grounding"] = result.get("grounding", "")
    if not view["destinations"]:
        view["reason"] = ("No curated destination covers this location or name. "
                          "Say so, then check a current official source before recommending.")
    return view


def register_tools(ctx) -> None:
    description = (
        "Search MiRA's curated, source-dated knowledge of covered destinations: walks, beaches, lookouts, "
        "landmarks, galleries, shops and gifts, food, transport, safety and local stories. Results are "
        "ranked by the traveller's fresh GPS when available and by the query. Use it for where to go, "
        "what to buy, what to do, what is nearby and whether a place is open. Each record carries its "
        "source and the date it was checked; quote that date for hours, prices and open or closed status. "
        "An empty result means no curated record, not that nothing exists."
    )

    async def handler(args=None, **kwargs):
        adapter = active_room.get()
        if adapter is None:
            return json.dumps({"error": "No active LiveKit meeting context"})
        try:
            result = await asyncio.to_thread(read_destination_knowledge, adapter, args or {})
            return bounded_json(result, TOOL_BYTES)
        except Exception:
            return json.dumps({"error": "Destination knowledge unavailable; do not guess hours, prices or closures"})

    ctx.register_tool(
        name="search_destination_knowledge", toolset="hermes-livekit", description=description,
        schema={"name": "search_destination_knowledge", "description": description, "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What the traveller wants, in their words. "
                          "Name the destination if it is not where they are now."},
                "kinds": {"type": "array", "items": {"type": "string", "enum": list(KINDS)},
                          "description": "Optional: only these kinds of place"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 12, "default": 4},
            },
            "required": ["query"], "additionalProperties": False,
        }}, handler=handler, is_async=True,
    )
