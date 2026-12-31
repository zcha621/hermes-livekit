"""Curated destination knowledge: room-bound reads, speakable evidence, turn integration."""
import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from test_adapter import livekit_adapter as mod, make_adapter
import destination_knowledge as knowledge
import transcript_store as store

PIHA = {"latitude": -36.9545, "longitude": 174.469, "is_stale": False,
        "timezone": "Pacific/Auckland", "local_time": "2026-12-20T15:00:00+13:00"}


def answer(matched=True):
    return {
        "destinations": [{
            "destination_id": "waitakere-ranges", "name": "Waitākere Ranges Regional Park",
            "summary": "Rainforest and surf coast west of Auckland.", "traveller_is_inside": True,
            "distance_km": 4.6, "guide_notes": ["Clean your shoes at every kauri hygiene station."],
            "source_title": "Park page", "source_url": "https://council.example/park",
        }],
        "places": [{
            "place_id": "waitakere-ranges:kitekite-falls", "destination_id": "waitakere-ranges",
            "kind": "waterfall", "name": "Kitekite Falls", "summary": "A forty metre waterfall.",
            "address": "Glen Esk Road, Piha", "tags": ["walk"], "status": "closed",
            "status_note": "Closed after a slip on 14 December 2026.", "latitude": -36.9555,
            "longitude": 174.487, "distance_m": 1604, "direction": "east",
            "details": {"hours": "Daylight hours", "duration_minutes": 60, "internal_code": "x", "tips": []},
            "source_title": "Track page", "source_url": "https://council.example/kitekite",
            "checked_at": "2026-12-19T22:10:00Z", "checked_on": "2026-12-20", "freshness": "fresh",
            "matched_request": matched,
        }],
        "grounding": "Curated destination records.",
    }


class EvidenceTests(TestCase):
    def test_only_a_fresh_fix_of_the_right_person_places_the_traveller(self):
        state = {"owner_location": PIHA, "latest_location": dict(PIHA, latitude=-36.85, is_stale=True)}
        self.assertEqual(knowledge.fresh_position(state, True), (-36.9545, 174.469))
        self.assertIsNone(knowledge.fresh_position(state, False))
        for broken in (None, {}, {"owner_location": {"is_stale": False}},
                       {"owner_location": dict(PIHA, latitude="north")},
                       {"owner_location": dict(PIHA, longitude=999)},
                       {"owner_location": {k: v for k, v in PIHA.items() if k != "is_stale"}}):
            self.assertIsNone(knowledge.fresh_position(broken, True))

    def test_prompt_keeps_checked_dates_and_status_but_not_coordinates(self):
        prompt = knowledge.knowledge_prompt(answer())
        for expected in ("Records matching the speaker's words", '"status": "closed"', '"checked": "2026-12-20"',
                         "Closed after a slip", '"distance_m": 1604', '"hours": "Daylight hours"',
                         "Waitākere Ranges Regional Park (the traveller is here)",
                         "https://council.example/kitekite", "say when it was checked"):
            self.assertIn(expected, prompt)
        for private in ("174.487", "internal_code", "place_id", '"tips"'):
            self.assertNotIn(private, prompt)

    def test_every_turn_pays_little_and_an_unrelated_turn_pays_almost_nothing(self):
        crowded = answer()
        crowded["destinations"][0]["summary"] = "A long description. " * 200
        crowded["destinations"][0]["guide_notes"] = ["A long note. " * 40] * 12
        crowded["places"] = [dict(crowded["places"][0], name=f"Place {number}", summary="Long. " * 300)
                             for number in range(12)]
        self.assertLess(len(knowledge.knowledge_prompt(crowded).encode()), 2600)
        self.assertNotIn("Long.", knowledge.knowledge_prompt(crowded))
        for place in crowded["places"]:
            place["matched_request"] = False
        nearby = knowledge.knowledge_prompt(crowded)
        self.assertLess(len(nearby.encode()), 700)
        self.assertIn("Nearest curated places: Place 0 (waterfall, closed, 1604 m east)", nearby)
        self.assertIn("Call search_destination_knowledge", nearby)
        # Without a position there is nothing nearby to name, so nothing is added.
        for place in crowded["places"]:
            place["distance_m"] = None
        self.assertEqual(knowledge.knowledge_prompt(crowded), "")

    def test_no_covered_destination_adds_nothing_to_the_turn(self):
        for empty in (None, {}, {"destinations": [], "places": []}, {"destinations": "x"[:0]}):
            self.assertEqual(knowledge.knowledge_prompt(empty), "")


class BackendRequestTests(TestCase):
    def test_request_is_bound_to_the_resolved_room_with_a_knowledge_scope(self):
        import httpx
        import jwt
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from sqlalchemy import create_engine, insert
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        sessions, _, _ = store._tables()
        sessions.metadata.create_all(engine)
        room_id = str(uuid4())
        with engine.begin() as conn:
            conn.execute(insert(sessions).values(
                session_id=room_id, livekit_room_name="guide-test", study_id=str(uuid4()),
                status="active", created_at=datetime.now(timezone.utc)))
        key = Ed25519PrivateKey.generate()
        fake_store = SimpleNamespace(_engine=lambda: engine, _tables=store._tables)
        with tempfile.TemporaryDirectory() as directory:
            keyfile = Path(directory) / "key.pem"
            keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            env = {"MIRA_AUTH_PRIVATE_KEY_PATH": str(keyfile), "MIRA_AUTH_KEY_ID": "test-key"}
            with patch.dict(os.environ, env, clear=True), patch.dict(sys.modules, {"transcript_store": fake_store}):
                response = httpx.Response(200, json=answer(), request=httpx.Request("POST", "http://test"))
                with patch("httpx.post", return_value=response) as post:
                    self.assertIsNone(knowledge.fetch_destination_knowledge("other-room", "gifts"))
                    post.assert_not_called()
                    result = knowledge.fetch_destination_knowledge(
                        "guide-test", "gifts " * 200, (-36.95, 174.47), kinds=["shop", "volcano"], limit=99)
                    self.assertEqual(result, answer())
                    args, kwargs = post.call_args
                    self.assertTrue(args[0].endswith("/api/v1/knowledge/destinations/search"))
                    body = kwargs["json"]
                    self.assertEqual((body["session_id"], body["latitude"], body["longitude"]),
                                     (room_id, -36.95, 174.47))
                    self.assertEqual((len(body["query"]), body["kinds"], body["limit"]), (400, ["shop"], 12))
                    claims = jwt.decode(kwargs["headers"]["Authorization"].removeprefix("Bearer "),
                                        key.public_key(), algorithms=["EdDSA"],
                                        audience="tourism-ai-backend", issuer="https://mira.local/auth")
                    self.assertEqual((claims["session_id"], claims["scope"]), (room_id, "knowledge:read"))


class ToolTests(IsolatedAsyncioTestCase):
    def setUp(self):
        ctx = Mock()
        knowledge.register_tools(ctx)
        call = ctx.register_tool.call_args.kwargs
        self.handler, self.schema = call["handler"], call["schema"]

    async def test_tool_fails_closed_without_a_room_and_never_leaks_errors(self):
        self.assertEqual(self.schema["parameters"]["required"], ["query"])
        self.assertIn("error", json.loads(await self.handler({"query": "gifts"})))
        token = knowledge.active_room.set(SimpleNamespace(_room_name="room"))
        try:
            with patch("room_map.fetch_room_map", return_value={"owner_location": PIHA}), \
                    patch.object(knowledge, "fetch_destination_knowledge", side_effect=RuntimeError("key=secret")):
                failed = await self.handler({"query": "gifts"})
            self.assertIn("error", json.loads(failed))
            self.assertNotIn("secret", failed)
        finally:
            knowledge.active_room.reset(token)

    async def test_tool_uses_the_fresh_fix_and_reports_missing_coverage(self):
        token = knowledge.active_room.set(SimpleNamespace(_room_name="room"))
        try:
            with patch("room_map.fetch_room_map", return_value={"owner_location": PIHA}), \
                    patch.object(knowledge, "fetch_destination_knowledge", return_value=answer()) as fetch:
                found = json.loads(await self.handler({"query": "a walk", "kinds": ["waterfall"], "limit": 3}))
            self.assertEqual(fetch.call_args.args, ("room", "a walk", (-36.9545, 174.469)))
            self.assertEqual(fetch.call_args.kwargs, {"kinds": ["waterfall"], "limit": 3})
            self.assertTrue(found["found"] and found["located_by_fresh_gps"])
            self.assertEqual(found["places"][0]["checked"], "2026-12-20")
            with patch("room_map.fetch_room_map", side_effect=RuntimeError("map down")), \
                    patch.object(knowledge, "fetch_destination_knowledge",
                                 return_value={"destinations": [], "places": []}) as fetch:
                missing = json.loads(await self.handler({"query": "gifts in Rotorua"}))
            self.assertIsNone(fetch.call_args.args[2])
            self.assertFalse(missing["found"] or missing["located_by_fresh_gps"])
            self.assertIn("No curated destination", missing["reason"])
        finally:
            knowledge.active_room.reset(token)


class TurnIntegrationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.worker = worker = make_adapter(private=True)
        self.addCleanup(mod.LIVE_ADAPTERS.discard, worker)
        worker._room = SimpleNamespace(
            metadata=json.dumps({"agent_owner_account_id": "a"}),
            remote_participants={
                "owner": SimpleNamespace(identity="owner", name="Alex", metadata=json.dumps(
                    {"mira_account_id": "a", "can_bring_agent": "true"})),
                "friend": SimpleNamespace(identity="friend", name="Jo", metadata='{"can_bring_agent":"true"}'),
            },
        )
        worker._load_agent_profile = Mock(return_value=None)
        worker._publish_agent_event = AsyncMock()
        worker._publish_transcript_entry = AsyncMock()
        worker._set_agent_state = AsyncMock()
        worker._fetch_room_transcript = Mock(return_value=[])
        worker._auto_vision = False
        self.state = {"owner_location": PIHA,
                      "latest_location": dict(PIHA, latitude=-36.8485, longitude=174.765), "tags": []}
        worker._read_recommendation_map = Mock(side_effect=lambda: dict(self.state))
        self.enterContext(patch.object(mod, "load_workspace", return_value={"linked": False}))
        self.fetch = self.enterContext(
            patch.object(mod.destination_knowledge, "fetch_destination_knowledge", return_value=answer()))

    async def prepare(self, text, identity="owner"):
        event = self.worker._build_spoken_transcript_event(text, identity)
        event._livekit_share_generation = self.worker._privacy.generation
        self.assertTrue(await self.worker._prepare_invoked_event(event, force_invoke=True))
        return event

    async def test_owner_turn_carries_records_ranked_from_the_owners_fresh_fix(self):
        event = await self.prepare("Is there a short walk near here?")
        room, text, position = self.fetch.call_args.args
        self.assertEqual((room, position), (self.worker._room_name, (-36.9545, 174.469)))
        self.assertIn("short walk", text)
        self.assertIn("Curated destination records for this turn", mod.turn_prompt(event))
        self.assertIn("Kitekite Falls", mod.turn_prompt(event))
        self.assertIn("Closed after a slip", mod.turn_prompt(event))

    async def test_stale_owner_gps_places_nobody_and_never_borrows_a_companions_fix(self):
        self.state["owner_location"] = dict(PIHA, is_stale=True)
        await self.prepare("What is good at Piha?")
        self.assertIsNone(self.fetch.call_args.args[2])

    async def test_missing_coverage_or_a_failed_read_leaves_the_turn_unchanged(self):
        self.fetch.return_value = {"destinations": [], "places": []}
        event = await self.prepare("Any ideas?")
        self.assertNotIn("Curated destination knowledge", mod.turn_prompt(event))
        self.fetch.side_effect = RuntimeError("backend down")
        event = await self.prepare("Any ideas?")
        self.assertNotIn("Curated destination knowledge", mod.turn_prompt(event))
        self.assertIn("Act as the owner's personal local guide", mod.turn_prompt(event))

    async def test_adapter_read_is_scoped_to_its_own_room(self):
        prompt = await asyncio.to_thread(self.worker._destination_knowledge_context, "a walk", (-36.9, 174.4))
        self.assertEqual(self.fetch.call_args.args, (self.worker._room_name, "a walk", (-36.9, 174.4)))
        self.assertIn("Kitekite Falls", prompt)
        self.fetch.return_value = None
        self.assertEqual(self.worker._destination_knowledge_context("hello", None), "")
