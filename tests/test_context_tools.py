import asyncio
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from test_adapter import livekit_adapter as mod, make_adapter, authorize_unflagged_participants
import context_tools


class ContextToolsTests(IsolatedAsyncioTestCase):
    def setUp(self):
        ctx = Mock()
        context_tools.register_tools(ctx)
        self.handlers = {call.kwargs["name"]: call.kwargs["handler"] for call in ctx.register_tool.call_args_list}

    async def test_unbound_tools_fail_closed(self):
        for handler in self.handlers.values():
            self.assertIn("error", json.loads(await handler({"room_name": "someone-elses-room"})))

    async def test_real_hermes_registry_dispatch_preserves_context(self):
        from tools.registry import ToolRegistry
        registry = ToolRegistry()
        context_tools.register_tools(SimpleNamespace(register_tool=registry.register))
        token = context_tools.active_room.set(SimpleNamespace(_room_name="registry-room"))
        try:
            with patch("room_map.fetch_room_map", return_value={"latest_location": {"longitude": 174.77}}):
                result = await asyncio.to_thread(registry.dispatch, "get_traveller_location", {})
            self.assertEqual(json.loads(result)["room_name"], "registry-room")
            self.assertEqual(json.loads(result)["latest_location"]["longitude"], 174.77)
        finally:
            context_tools.active_room.reset(token)

    async def test_runtime_dispatch_propagates_room_to_parallel_tools_and_cleans_up(self):
        base = make_adapter()
        supervisor = mod.MultiRoomLiveKitAdapter(base.config)
        self.addCleanup(mod.LIVE_ADAPTERS.discard, base)
        for name in ("room-a", "room-b"):
            worker = supervisor._make_room_worker(name)
            self.addCleanup(mod.LIVE_ADAPTERS.discard, worker)
            supervisor._room_workers[name] = worker
        observed = {}

        async def process(dispatcher, event, key):
            await asyncio.sleep(0)
            # Models cannot choose another room, even with unexpected arguments.
            observed[key] = json.loads(await self.handlers["get_traveller_location"]({"room_name": "wrong"}))

        def fetch(room):
            return {"latest_location": {"participant_name": room, "local_time": "fresh"}}

        with patch.object(mod.BasePlatformAdapter, "_process_message_background", process), patch("room_map.fetch_room_map", side_effect=fetch):
            await asyncio.gather(*(
                supervisor._process_message_background(SimpleNamespace(source=SimpleNamespace(chat_id=name)), name)
                for name in supervisor._room_workers
            ))
        for name in supervisor._room_workers:
            self.assertEqual(observed[name]["latest_location"]["participant_name"], name)
        self.assertIsNone(context_tools.active_room.get())

    async def test_reads_refresh_and_do_not_reuse_revoked_gps(self):
        worker = SimpleNamespace(_room_name="current-room", _fetch_room_transcript=Mock(return_value=[
            {"speaker": "Phone", "text": "Museum first"}, {"speaker": "Friend", "text": "Then lunch"}]))
        token = context_tools.active_room.set(worker)
        try:
            states = [
                {"latest_location": {"longitude": 174.76, "is_stale": False},
                 "owner_location": {"longitude": 174.7, "participant_name": "Owner"}},
                {"latest_location": {"longitude": 174.77, "is_stale": True}},
                {"latest_location": None},
                {"itinerary": {"title": "Saved plan", "revision": 3}},
            ]
            with patch("room_map.fetch_room_map", side_effect=states) as fetch:
                first = json.loads(await self.handlers["get_traveller_location"]())
                second = json.loads(await self.handlers["get_traveller_location"]())
                missing = json.loads(await self.handlers["get_traveller_location"]())
                plan = json.loads(await self.handlers["get_confirmed_itinerary"]())
            self.assertNotEqual(first["latest_location"], second["latest_location"])
            self.assertEqual(first["owner_location"]["participant_name"], "Owner")
            self.assertIsNone(second["owner_location"])
            self.assertIsNone(missing["owner_location"])
            self.assertTrue(second["latest_location"]["is_stale"])
            self.assertFalse(missing["found"])
            self.assertEqual(plan["itinerary"]["revision"], 3)
            self.assertEqual(fetch.call_count, 4)
            transcript = json.loads(await self.handlers["get_meeting_transcript"]({"limit": 1000}))
            self.assertEqual([e["speaker"] for e in transcript["entries"]], ["Phone", "Friend"])
            worker._fetch_room_transcript.assert_called_once_with(500)
        finally:
            context_tools.active_room.reset(token)

    async def test_location_and_time_are_fetched_before_model_even_with_custom_soul(self):
        adapter = authorize_unflagged_participants(make_adapter())
        self.addCleanup(mod.LIVE_ADAPTERS.discard, adapter)
        adapter._load_agent_profile = lambda _: {"is_active": True, "display_name": "Custom", "system_prompt": "Speak like a pirate"}
        adapter._fetch_room_transcript = Mock(return_value=[])
        adapter._drain_place_tag_nudges = lambda: ""
        state = {"latest_location": {"participant_name": "Phone traveller", "longitude": 174.76,
                 "timezone": "Pacific/Auckland", "local_time": "2026-11-03T12:00:00+13:00", "is_stale": False},
                 "itinerary": {"title": "Pre-planned museum visit"}}
        with patch("room_map.fetch_room_map", return_value=state) as fetch:
            for question in ("Where am I?", "What time is it here?"):
                event = adapter._build_spoken_transcript_event(question, "phone")
                self.assertTrue(await adapter._prepare_invoked_event(event, force_invoke=True))
                for expected in ("Phone traveller", "Pacific/Auckland", "12:00:00", "Pre-planned museum visit", "independently of SOUL"):
                    self.assertIn(expected, mod.turn_prompt(event))
            self.assertEqual(fetch.call_count, 2)


class RoomEvidenceTests(IsolatedAsyncioTestCase):
    async def test_current_roster_includes_silent_people_and_excludes_services(self):
        adapter = make_adapter()
        self.addCleanup(mod.LIVE_ADAPTERS.discard, adapter)
        adapter._room = SimpleNamespace(remote_participants={
            "alice": SimpleNamespace(identity="alice", name="Alice", kind=0),
            "bob": SimpleNamespace(identity="bob", name="Bob", kind=0),
            "agent-worker": SimpleNamespace(identity="agent-worker", name="Worker", kind=4),
        })
        adapter._participant_topics = {"alice": "Discussing a walk", "departed": "Old participant"}
        evidence = adapter._room_evidence()
        self.assertIn('Alice', evidence)
        self.assertIn('Bob', evidence)
        self.assertIn('Discussing a walk', evidence)
        self.assertNotIn('Worker', evidence)
        self.assertNotIn('Old participant', evidence)
        del adapter._room.remote_participants['bob']
        self.assertNotIn('Bob', adapter._room_evidence())
        self.assertIn('fresh attributed frame', evidence)

    async def test_roster_is_bounded_even_with_large_participant_metadata(self):
        adapter = make_adapter()
        self.addCleanup(mod.LIVE_ADAPTERS.discard, adapter)
        adapter._room = SimpleNamespace(remote_participants={
            str(i): SimpleNamespace(identity=str(i), name='n' * 10000, kind=0)
            for i in range(200)
        })
        evidence = adapter._room_evidence()
        self.assertLess(len(evidence.encode('utf-8')), 3400)
        self.assertIn('_context_omitted', evidence)


class BoundedToolResultTests(IsolatedAsyncioTestCase):
    def test_multilingual_plan_pages_preserve_qualifications_and_revision(self):
        rows = [{"id": str(i), "notes": "????????" * 150} for i in range(20)]
        result = {"found": True, "itinerary": {"revision": 7, "items": rows}}
        collected, args = [], {}
        while True:
            encoded = context_tools.bounded_result(result, "get_confirmed_itinerary", args)
            self.assertLessEqual(len(encoded.encode("utf-8")), context_tools.TOOL_BUDGET)
            page = json.loads(encoded)
            self.assertEqual(page["itinerary"]["revision"], 7)
            collected.extend(page["itinerary"]["items"])
            cursor = page["pagination"]
            if cursor["next_offset"] is None:
                break
            args = {"offset": cursor["next_offset"], "snapshot": cursor["snapshot"]}
        self.assertEqual(collected, rows)
        changed = {**result, "itinerary": {"revision": 8, "items": rows}}
        self.assertEqual(json.loads(context_tools.bounded_result(changed, "get_confirmed_itinerary", args))["status"], "context_changed")

    def test_huge_row_is_explicitly_omitted_without_starving_later_rows(self):
        result = {"entries": [{"text": "x" * 20000}, {"speaker": "Alice", "text": "Actually, that is cancelled"}]}
        page = json.loads(context_tools.bounded_result(result, "get_meeting_transcript", {}))
        self.assertEqual(page["pagination"]["omitted_oversized_indices"], [0])
        self.assertEqual(page["entries"], result["entries"][1:])
        self.assertIsNone(page["pagination"]["next_offset"])


class SimultaneousVisualContextTests(IsolatedAsyncioTestCase):
    async def test_screen_and_camera_keep_separate_fresh_provenance(self):
        import time
        from pathlib import Path
        adapter = authorize_unflagged_participants(make_adapter())
        self.addCleanup(mod.LIVE_ADAPTERS.discard, adapter)
        now = time.monotonic()
        adapter._video_track_meta = {"s": ("presenter", "screen"), "c": ("phone", "camera")}
        adapter._latest_video_frames = {"s": (b"screen", now, "screen", 1280, 720),
                                        "c": (b"camera", now, "camera", 640, 480)}
        adapter._participant_connection_metadata = lambda who: {"aware_device_id": "phone"} if who == "phone" else {}
        adapter._queue_video_for_text("Compare the shared screen with the phone camera", "owner")
        paths, _ = adapter._drain_pending_captures()
        for path in paths:
            self.addCleanup(Path(path).unlink, missing_ok=True)
        self.assertEqual([Path(path).read_bytes() for path in paths], [b"screen", b"camera"])
        self.assertIn("presenter", adapter._capture_provenance[paths[0]])
        self.assertIn("phone", adapter._capture_provenance[paths[1]])
        adapter._latest_video_frames["s"] = (b"old screen", now - 100, "screen", 1280, 720)
        adapter._queue_video_for_text("Compare screen and camera", "owner")
        fresh, _ = adapter._drain_pending_captures()
        for path in fresh:
            self.addCleanup(Path(path).unlink, missing_ok=True)
        self.assertEqual([Path(path).read_bytes() for path in fresh], [b"camera"])


class AutomaticVisualContextTests(IsolatedAsyncioTestCase):
    async def test_nonvisual_invocation_receives_fresh_screen_and_phone_camera(self):
        import time
        from pathlib import Path
        adapter = authorize_unflagged_participants(make_adapter())
        self.addCleanup(mod.LIVE_ADAPTERS.discard, adapter)
        adapter._load_agent_profile = lambda _: None
        adapter._fetch_room_transcript = lambda _: []
        adapter._drain_place_tag_nudges = lambda: ""
        now = time.monotonic()
        adapter._video_track_meta = {"s": ("presenter", "screen"), "c": ("phone", "camera")}
        adapter._latest_video_frames = {"s": (b"screen", now, "screen", 1280, 720),
                                        "c": (b"camera", now, "camera", 640, 480)}
        adapter._participant_connection_metadata = lambda who: {"aware_device_id": "phone"} if who == "phone" else {}
        with patch("room_map.fetch_room_map", return_value=None):
            ambient = adapter._build_spoken_transcript_event("What next?", "owner")
            self.assertFalse(await adapter._prepare_invoked_event(ambient))
            self.assertEqual(ambient.media_urls, [])
            event = adapter._build_spoken_transcript_event("What next?", "owner")
            self.assertTrue(await adapter._prepare_invoked_event(event, force_invoke=True))
            for path in event.media_urls:
                self.addCleanup(Path(path).unlink, missing_ok=True)
            self.assertEqual([Path(path).read_bytes() for path in event.media_urls], [b"screen", b"camera"])
            self.assertIn("Attached screen frame", mod.turn_prompt(event))
            self.assertIn("Attached camera frame", mod.turn_prompt(event))
            self.assertIn("presenter", mod.turn_prompt(event))
            # Operator opt-out prevents automatic context capture.
            adapter._context_vision = False
            plain = adapter._build_spoken_transcript_event("What next?", "owner")
            self.assertTrue(await adapter._prepare_invoked_event(plain, force_invoke=True))
            self.assertEqual(plain.media_urls, [])

    def test_live_frame_encoder_bounds_resolution(self):
        from io import BytesIO
        from PIL import Image
        adapter = make_adapter()
        self.addCleanup(mod.LIVE_ADAPTERS.discard, adapter)
        rgba = SimpleNamespace(width=3840, height=2160, data=b"\x80" * (3840 * 2160 * 4))
        frame = SimpleNamespace(convert=lambda _: rgba)
        result = Image.open(BytesIO(adapter._encode_video_frame(frame)))
        self.assertEqual(result.size, (1600, 900))
        self.assertEqual(result.format, "JPEG")


class SampleFreshnessTests(IsolatedAsyncioTestCase):
    def test_context_io_cannot_make_old_sample_look_live_or_delete_user_photo(self):
        import time
        from pathlib import Path
        adapter = make_adapter()
        self.addCleanup(mod.LIVE_ADAPTERS.discard, adapter)
        now = time.monotonic()
        adapter._video_track_meta = {"c": ("owner", "camera")}
        adapter._latest_video_frames = {"c": (b"camera", now, "camera", 640, 480)}
        path, mime = adapter._queue_latest_video_frame("owner", preferred_source="camera")
        self.addCleanup(Path(path).unlink, missing_ok=True)
        adapter._capture_sampled_at[path] -= 20
        event = SimpleNamespace(media_urls=[path, "user-photo.png"], media_types=[mime, "image/png"])
        adapter._prune_stale_captures(event)
        self.assertEqual(event.media_urls, ["user-photo.png"])
        self.assertEqual(event.media_types, ["image/png"])
        self.assertNotIn(path, adapter._capture_provenance)
        self.assertFalse(Path(path).exists())
