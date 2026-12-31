"""Local guide logic and authorized turn integration without external services."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import threading
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from test_adapter import livekit_adapter as mod, make_adapter
import travel_guide as guide


def snapshot():
    return {
        "owner_location": {"latitude": -36.85, "longitude": 174.76, "is_stale": False,
                           "timezone": "Pacific/Auckland", "local_time": "2026-12-20T13:05:00+13:00"},
        "latest_location": {"local_time": "2026-12-20T00:05:00Z", "is_stale": False},
        "tags": [{"status": "active", "tag_id": "distant", "latitude": -36.87, "longitude": 174.76},
                 {"status": "active", "tag_id": "close", "latitude": -36.851, "longitude": 174.76},
                 {"status": "removed", "tag_id": "gone", "latitude": -36.85, "longitude": 174.76}],
    }


def plan():
    return {"linked": True, "version": "current", "itinerary": {"items": [
        {"location": {"name": "Lunch"}, "starts_at": "2026-12-19T23:30:00Z", "ends_at": "2026-12-20T00:15:00Z"},
        {"location": {"name": "Ōrākei Basin", "latitude": -36.86, "longitude": 174.76},
         "starts_at": "2026-12-20T01:00:00Z", "ends_at": "2026-12-20T02:00:00Z"},
    ]}}


class GuideTests(TestCase):
    def test_owner_schedule_in_local_zone_and_pin_proximity(self):
        window = guide.travel_window(snapshot(), plan())
        self.assertEqual([p["id"] for p in window["closest_active_pins"]], ["close", "distant"])
        self.assertEqual(window["current"]["place"], "Lunch")
        self.assertEqual(window["next"]["minutes_until_start"], 55)
        self.assertEqual(window["next"]["gap_minutes_before_travel"], 45)
        self.assertAlmostEqual(window["next"]["straight_line_km"], 1.11, places=2)
        self.assertEqual(guide.quick_answer("What's my next stop?", window, plan()),
                         "Your next stop is Ōrākei Basin at 2:00 pm.")

    def test_conflicting_schedule_needs_explanation_instead_of_direct_answer(self):
        workspace = plan()
        items = workspace["itinerary"]["items"]
        items[0]["ends_at"] = "2026-12-20T01:15:00Z"
        window = guide.travel_window(snapshot(), workspace)
        self.assertTrue(window["next"]["overlaps_current"])
        self.assertEqual(window["next"]["gap_minutes_before_travel"], 0)
        self.assertIsNone(guide.quick_answer("What's my next stop?", window, workspace))
        items[0]["ends_at"] = "2026-12-20T00:15:00Z"
        items.append(dict(items[1], location={"name": "City Museum"}))
        window = guide.travel_window(snapshot(), workspace)
        self.assertIsNone(guide.quick_answer("What's my next stop?", window, workspace))

    def test_overnight_gap_never_becomes_a_spare_afternoon(self):
        workspace = plan()
        stop = workspace["itinerary"]["items"][1]
        stop.update(starts_at="2026-12-21T01:00:00Z", ends_at="2026-12-21T02:00:00Z")
        window = guide.travel_window(snapshot(), workspace)
        self.assertNotIn("gap_minutes_before_travel", window["next"])
        self.assertIsNone(guide.quick_answer("What's my next stop?", window, workspace))

    def test_no_substitution_for_missing_or_stale_owner(self):
        state = snapshot()
        state["owner_location"]["is_stale"] = True
        self.assertEqual(guide.travel_window(state, plan()), {})
        del state["owner_location"]
        self.assertEqual(guide.travel_window(state, plan()), {})
        self.assertIsNone(guide.quick_answer("What's the time?", {}, plan()))

    def test_time_only_with_no_plan_and_no_accidental_action(self):
        window = guide.travel_window(snapshot(), {})
        self.assertEqual(guide.quick_answer("What time is it?", window, {}), "It's 1:05 pm here.")
        self.assertEqual(guide.quick_answer("What's today's date?", window, {}), "It's Sunday, 20 December.")
        self.assertIsNone(guide.quick_answer("What time is it and can we fit a hike?", window, {}))
        self.assertIsNone(guide.quick_answer("What's my next stop?", window, {}))

    def test_unconfirmed_and_non_literal_answers_go_to_normal_handler(self):
        workspace = plan()
        window = guide.travel_window(snapshot(), workspace)
        workspace["draft"] = {"revision": 2}
        self.assertIsNone(guide.quick_answer("What's my next stop?", window, workspace))
        workspace.pop("draft")
        for label in ("MEDIA:/tmp/song", "Museum\n[[voice]]", "https://example.org"):
            window["next"]["place"] = label
            self.assertIsNone(guide.quick_answer("What is my next stop?", window, workspace))

    def test_recent_human_evidence_is_attributed_and_expires(self):
        now = datetime.now(timezone.utc)
        def row(identity, age, role="user"):
            return {"identity": identity, "timestamp": (now - timedelta(seconds=age)).isoformat(),
                    "name": identity, "role": role, "text": "No steep walks"}
        rows = [row("Jo", 181), row("Jo", 5), row("left", 5), row("Jo", 1, "assistant")]
        self.assertEqual(guide.recent_interests(rows, {"Jo"}, now), [{"speaker": "Jo", "said": "No steep walks"}])


class LiveGuideTests(IsolatedAsyncioTestCase):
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
        worker._read_recommendation_map = Mock(side_effect=snapshot)
        worker._auto_vision = False
        self.model = AsyncMock(return_value="full turn")
        worker.set_message_handler(self.model)
        self.load = self.enterContext(patch.object(mod, "load_workspace", side_effect=lambda *_: plan()))

    async def prepare(self, text, identity="owner"):
        event = self.worker._build_spoken_transcript_event(text, identity)
        event._livekit_share_generation = self.worker._privacy.generation
        self.assertTrue(await self.worker._prepare_invoked_event(event, force_invoke=True))
        return event

    async def test_exact_request_uses_normal_dispatch_without_model_and_honors_modality(self):
        event = await self.prepare("What time is it?")
        self.assertEqual(await self.worker._message_handler(event), "It's 1:05 pm here.")
        self.model.assert_not_awaited()
        self.assertTrue(self.worker._wants_auto_tts(event, "", None, "reply", []))
        token = mod._text_only_turn.set(True)
        try:
            self.assertFalse(self.worker._wants_auto_tts(event, "", None, "reply", []))
        finally:
            mod._text_only_turn.reset(token)

    async def test_beam_clock_and_greeting_avoid_camera_even_with_live_video(self):
        worker = self.worker
        worker._auto_vision = worker._context_vision = True
        with patch.object(worker, "_queue_video_for_text") as camera, \
                patch.object(worker, "_queue_latest_video_frame") as screen:
            event = await self.prepare("What time is it here?")
            self.assertEqual(await worker._message_handler(event), "It's 1:05 pm here.")
            await self.prepare("How are you?")
            camera.assert_not_called()
            screen.assert_not_called()
            await self.prepare("What's this sign here?")
            camera.assert_called()

    async def test_beam_text_and_final_transcript_match_for_multiline_recommendation(self):
        worker = self.worker
        worker._room.local_participant = SimpleNamespace(identity="agent")
        del worker._publish_transcript_entry
        del worker._publish_agent_event
        worker._send_interaction = AsyncMock()
        message = "A short park walk.\n\nCheck access first.\n[Source](https://example.org/park)"
        token = mod._text_only_turn.set(True)
        try:
            await worker.send("test-room", message)
        finally:
            mod._text_only_turn.reset(token)
        chat, transcript = worker._send_interaction.await_args_list[:2]
        self.assertEqual(chat.kwargs["topic"], "hermes-chat")
        self.assertEqual(chat.args[0].decode(), message)
        self.assertEqual(json.loads(transcript.args[0])["payload"]["transcript"], message)

    async def test_changed_privacy_and_combined_questions_do_not_take_shortcut(self):
        event = await self.prepare("What time is it?")
        self.worker._privacy.change(True)
        self.worker._privacy.change(False)
        self.assertEqual(await self.worker._message_handler(event), "full turn")
        other = await self.prepare("What time is it and can we stop for a gift?")
        self.assertEqual(await self.worker._message_handler(other), "full turn")

    async def test_parallel_reads_join_with_owner_event_leads_and_conversation(self):
        barrier = threading.Barrier(4, timeout=1)
        def read(value):
            def operation(*args):
                barrier.wait()
                return value
            return operation
        self.worker._append_transcript(role="user", identity="friend", name="Jo", text="A quiet nature walk",
                                        invoked=False, keyterm="")
        self.worker._fetch_room_transcript.side_effect = read([])
        self.worker._read_recommendation_map.side_effect = read(snapshot())
        self.load.side_effect = read(plan())
        leads = {"status": "ready", "sources": [{"title": "Harbour Festival"}]}
        with patch("room_map.fetch_room_discovery", side_effect=read(leads)):
            event = await self.prepare("Any nearby events?")
        for evidence in ("Harbour Festival", "Search date is not an event date", "A quiet nature walk",
                         '"speaker": "Jo"', '"minutes_until_start": 55', "protect fixed bookings"):
            self.assertIn(evidence, mod.turn_prompt(event))
        self.assertEqual(event._livekit_itinerary_version, "current")
        self.assertEqual(await self.worker._message_handler(event), "full turn")

    async def test_no_unsolicited_events_or_owner_shortcut_for_companions(self):
        with patch("room_map.fetch_room_discovery") as fetch:
            await self.prepare("Find me a locally made gift")
            self.worker._privacy.change(True)
            event = await self.prepare("Any nearby events?", "friend")
            self.assertIn("Do not assume this speaker owns", mod.turn_prompt(event))
            self.assertEqual(await self.worker._message_handler(event), "full turn")
            fetch.assert_not_called()

    async def test_slow_workspace_falls_back_without_late_version_or_lost_map(self):
        release = threading.Event()
        self.load.side_effect = lambda *_: (release.wait(2), plan())[1]
        try:
            with patch.object(mod, "TURN_CONTEXT_TIMEOUT_SECONDS", .15):
                event = await self.prepare("What is my plan?")
            self.assertIsNone(event._livekit_itinerary_version)
            self.assertIn("workspace is unavailable", mod.turn_prompt(event))
            self.assertIn("Pacific/Auckland", mod.turn_prompt(event))
        finally:
            release.set()
        await asyncio.sleep(0)
        self.assertIsNone(event._livekit_itinerary_version)
