import asyncio
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from test_adapter import livekit_adapter as mod, make_adapter, authorize_unflagged_participants
import itinerary_context
import itinerary_tools
from runtime_context import active_room, active_turn


class MeetingItineraryTests(IsolatedAsyncioTestCase):
    def adapter(self):
        adapter = authorize_unflagged_participants(make_adapter())
        self.addCleanup(mod.LIVE_ADAPTERS.discard, adapter)
        adapter.source_connection_metadata = lambda identity: {"mira_account_id": identity + "-account"}
        adapter._fetch_room_transcript = Mock(return_value=[])
        adapter._shared_map_context = Mock(return_value="Shared map")
        return adapter

    async def test_each_voice_or_text_turn_loads_current_personal_draft_without_preplanning(self):
        adapter = self.adapter()
        snapshots = [
            {"linked": True, "version": "a" * 64, "draft": None, "itinerary": None},
            {"linked": True, "version": "b" * 64, "draft": {"revision": 1, "title": "Museum draft", "items": []}, "itinerary": None},
            {"linked": True, "version": "c" * 64, "draft": None, "itinerary": {"revision": 1, "title": "Museum confirmed", "items": []}},
            {"linked": True, "version": "d" * 64, "draft": None, "itinerary": None},
        ]
        with patch("itinerary_tools._send_gateway_command", side_effect=snapshots) as post:
            for index, snapshot in enumerate(snapshots):
                event = adapter._build_spoken_transcript_event("Plan my afternoon", "alice")
                event._livekit_text_only = bool(index % 2)
                self.assertTrue(await adapter._prepare_invoked_event(event, force_invoke=True))
                self.assertEqual(event._livekit_itinerary_version, snapshot["version"])
                self.assertIn("no itinerary or planning-page visit is required", mod.turn_prompt(event))
                self.assertIn("save_itinerary_draft", mod.turn_prompt(event))
                self.assertIn('"draft":null' if snapshot["draft"] is None else 'Museum draft', mod.turn_prompt(event))
                self.assertIn('"itinerary":null' if snapshot["itinerary"] is None else 'Museum confirmed', mod.turn_prompt(event))
            self.assertEqual(post.call_count, 4)
            self.assertTrue(all(c.args[0]["source"]["user_id"] == "alice" for c in post.call_args_list))

    async def test_unavailable_is_not_empty_and_unbound_never_reads_other_account(self):
        adapter = self.adapter()
        with patch("itinerary_tools._send_gateway_command", side_effect=RuntimeError("offline")):
            event = adapter._build_spoken_transcript_event("What is my plan?", "alice")
            await adapter._prepare_invoked_event(event, force_invoke=True)
            self.assertIn("workspace is unavailable", mod.turn_prompt(event))
            self.assertIsNone(event._livekit_itinerary_version)
        adapter.source_connection_metadata = lambda _: {}
        with patch("itinerary_tools._send_gateway_command") as post:
            self.assertEqual(itinerary_context.load_workspace(adapter, "guest"), {"linked": False})
            post.assert_not_called()

    async def test_parallel_native_reads_bind_speaker_and_exclude_planning_conversation(self):
        adapter = self.adapter()
        async def read(identity):
            room = active_room.set(adapter)
            event = SimpleNamespace(source=SimpleNamespace(user_id=identity, chat_id=identity+"-chat"))
            turn = active_turn.set(event)
            try:
                await asyncio.sleep(0)
                result = json.loads(await itinerary_tools._handle_get_itinerary_workspace({"plan": "draft", "account_id": "wrong"}))
                self.assertEqual(event._livekit_itinerary_version, identity)
                self.assertEqual(result["itinerary"]["title"], identity)
                self.assertNotIn("private conversation", json.dumps(result))
            finally:
                active_turn.reset(turn)
                active_room.reset(room)
        def post(command):
            identity = command["source"]["user_id"]
            return {"linked": True, "version": identity, "draft": {"title": identity, "revision": 1, "items": []}, "conversation": ["private conversation"]}
        with patch("itinerary_tools._send_gateway_command", side_effect=post):
            await asyncio.gather(read("alice"), read("bob"))

    async def test_browser_edit_during_response_prevents_agent_overwrite(self):
        event = SimpleNamespace(_livekit_itinerary_version="old")
        token = active_turn.set(event)
        try:
            with patch("itinerary_tools._post_gateway_command", return_value={"version": "new"}) as post:
                result = json.loads(await itinerary_tools._handle_save_itinerary_draft({"plan_text": "09:00 - Museum", "plan_date": "2026-12-05"}))
            self.assertIn("changed", result["error"])
            self.assertEqual(post.call_count, 1)
        finally:
            active_turn.reset(token)

    async def test_successful_save_updates_version_for_confirmation_in_same_turn(self):
        event = SimpleNamespace(_livekit_itinerary_version="old")
        token = active_turn.set(event)
        try:
            with patch("itinerary_tools._post_gateway_command", side_effect=[{"version": "old"}, {"version": "draft-version", "draft": {"revision": 2}}, {"version": "confirmed"}]) as post:
                await itinerary_tools._handle_save_itinerary_draft({"plan_text": "09:00 - Museum", "plan_date": "2026-12-05"})
                await itinerary_tools._handle_confirm_itinerary_draft({"expected_revision": 2})
            self.assertEqual(post.call_args_list[1].args[0]["expected_version"], "old")
            self.assertEqual(post.call_args_list[2].args[0]["expected_version"], "draft-version")
        finally:
            active_turn.reset(token)

    def test_large_drafts_and_confirmed_plans_have_independent_bounded_evidence(self):
        plan = {"revision": 9, "title": "Long plan", "items": [{"activity": "a" * 500} for _ in range(100)]}
        evidence = itinerary_context.workspace_evidence({"linked": True, "draft": plan, "itinerary": plan})
        self.assertLess(len(evidence.encode()), 9000)
        parsed = json.loads(evidence)
        for key in ("draft", "itinerary"):
            self.assertEqual(parsed[key]["metadata"]["revision"], 9)
            self.assertTrue(parsed[key]["items"]["_context_omitted"])
