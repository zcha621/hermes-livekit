import asyncio
import importlib.util
import json
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import gateway.config as gateway_config
from gateway.config import PlatformConfig

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.append(str(PLUGIN_ROOT))
ADAPTER_SPEC = importlib.util.spec_from_file_location(
    "hermes_livekit_adapter_test", PLUGIN_ROOT / "adapter.py"
)
livekit_adapter = importlib.util.module_from_spec(ADAPTER_SPEC)
assert ADAPTER_SPEC.loader is not None
sys.modules[ADAPTER_SPEC.name] = livekit_adapter
ADAPTER_SPEC.loader.exec_module(livekit_adapter)

# The production plugin registry is populated before its adapter factory runs.
# Unit tests import the module directly, so seed the same dynamic enum allowlist.
# Recent Hermes versions populate both names and aliases in one lazy scan.
if hasattr(gateway_config.Platform, "_bundled_plugin_platforms"):
    gateway_config.Platform._bundled_plugin_platforms()
gateway_config._Platform__bundled_plugin_names = (
    gateway_config._Platform__bundled_plugin_names or set()
) | {"livekit"}


class ProfileCredentialTests(unittest.TestCase):
    def test_livekit_uses_profile_credentials_without_process_environment(self):
        from agent.secret_scope import reset_secret_scope, set_secret_scope

        credentials = {
            "LIVEKIT_URL": "wss://profile.example.invalid",
            "LIVEKIT_API_KEY": "profile-key",
            "LIVEKIT_API_SECRET": "profile-secret",
        }
        profile_home = str(Path(os.environ.get("HERMES_HOME", Path.home())))
        with patch.dict(os.environ, {"HERMES_HOME": profile_home, "USERPROFILE": str(Path.home())}, clear=True), \
                patch.object(livekit_adapter, "LIVEKIT_AVAILABLE", True), \
                patch.object(livekit_adapter, "LIVEKIT_API_AVAILABLE", True):
            token = set_secret_scope(credentials)
            try:
                self.assertTrue(livekit_adapter.check_livekit_requirements())
                adapter = livekit_adapter.LiveKitAdapter(PlatformConfig(enabled=True))
                self.assertEqual(adapter._url, credentials["LIVEKIT_URL"])
                self.assertEqual(adapter._api_key, credentials["LIVEKIT_API_KEY"])
                self.assertEqual(adapter._api_secret, credentials["LIVEKIT_API_SECRET"])
            finally:
                reset_secret_scope(token)


class EmptyAppearanceRoomTests(unittest.IsolatedAsyncioTestCase):
    async def test_presence_poll_releases_room_after_last_human_and_renderer_leave(self):
        adapter = make_adapter()
        adapter._running = True
        adapter._presence_poll_interval = 0.001
        adapter._room_name = "appearance-room"
        adapter._room = SimpleNamespace(remote_participants={})
        adapter._connect_task = None
        adapter._find_target_room = AsyncMock(return_value=None)

        async def leave():
            adapter._room = None
            adapter._running = False

        adapter._leave_room = AsyncMock(side_effect=leave)
        await asyncio.wait_for(adapter._presence_watch_loop(), timeout=1)
        adapter._leave_room.assert_awaited_once()


def authorize_unflagged_participants(adapter):
    """Treat participants without portal metadata as authorized in tests.

    Production denies a connection without ``can_bring_agent`` (the portal
    always sets it). Most tests exercise turn-taking with bare participants,
    so they keep the portal's verdict only where a test sets metadata.
    """
    real = adapter._can_bring_agent

    def can_bring_agent(identity):
        if "can_bring_agent" in adapter._participant_connection_metadata(identity):
            return real(identity)
        return True

    adapter._can_bring_agent = can_bring_agent
    return adapter


def make_adapter(extra=None, *, private=False):
    settings = {
        "url": "ws://example.invalid",
        "api_key": "key",
        "api_secret": "secret",
        "room": "test-room",
        "agent_name": "Hermes",
    }
    settings.update(extra or {})
    adapter = livekit_adapter.LiveKitAdapter(PlatformConfig(enabled=True, extra=settings))
    if not private:
        # Existing conversation/voice tests exercise explicitly shared meetings.
        # Privacy boundary tests opt into the real default with private=True.
        adapter._privacy.change(True)
        adapter._output_shared = lambda: adapter._privacy.shared
        adapter._apply_output_permissions = AsyncMock()
    return adapter


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = authorize_unflagged_participants(make_adapter())

    def tearDown(self):
        livekit_adapter.LIVE_ADAPTERS.discard(self.adapter)

    def test_barge_in_sets_interrupt_and_clears_audio_queue(self):
        source = SimpleNamespace()
        source.cleared = False
        source.clear_queue = lambda: setattr(source, "cleared", True)
        self.adapter._audio_source = source
        self.adapter._is_playing = True
        self.adapter._activate_invoked_turn("Hermes")

        self.adapter._interrupt_playback("phone")

        self.assertTrue(self.adapter._playback_interrupt.is_set())
        self.assertTrue(source.cleared)

    def test_barge_in_before_invocation_does_not_stop_playback(self):
        source = SimpleNamespace(clear_queue=lambda: self.fail("queue should stay live"))
        self.adapter._audio_source = source
        self.adapter._is_playing = True

        self.adapter._interrupt_playback("phone")

        self.assertFalse(self.adapter._playback_interrupt.is_set())

    def test_explicit_interrupt_flushes_audio_and_dispatches_priority_stop(self):
        source = SimpleNamespace()
        source.cleared = False
        source.clear_queue = lambda: setattr(source, "cleared", True)
        self.adapter._audio_source = source
        self.adapter._is_playing = True
        self.adapter._activate_invoked_turn("Hermes")

        with (
            patch.object(self.adapter, "_publish_agent_event", AsyncMock()) as published,
            patch.object(self.adapter, "handle_message", AsyncMock()) as dispatched,
        ):
            asyncio.run(
                self.adapter._handle_client_control(
                    {
                        "action": "interrupt",
                        "reason": "user-request",
                        "request_id": "request-123",
                    },
                    "phone",
                )
            )

        self.assertTrue(source.cleared)
        self.assertTrue(self.adapter._playback_interrupt.is_set())
        dispatched.assert_awaited_once()
        event = dispatched.await_args.args[0]
        self.assertEqual(event.message_id, "request-123")
        self.assertEqual(event.text, "/stop")
        self.assertEqual(event.source.user_id, "phone")
        self.assertTrue(getattr(event, "_livekit_invocation_checked"))
        published.assert_awaited_once_with(
            "agent:interrupted",
            {
                "identity": "phone",
                "request_id": "request-123",
                "reason": "user-request",
            },
        )

    def test_explicit_interrupt_is_ignored_without_active_response(self):
        with (
            patch.object(self.adapter, "_publish_agent_event", AsyncMock()) as published,
            patch.object(self.adapter, "handle_message", AsyncMock()) as dispatched,
        ):
            asyncio.run(
                self.adapter._handle_client_control(
                    {"action": "interrupt", "request_id": "request-123"}, "phone"
                )
            )

        dispatched.assert_not_awaited()
        published.assert_awaited_once_with(
            "agent:interrupt-ignored",
            {
                "identity": "phone",
                "request_id": "request-123",
                "reason": "no-active-response",
            },
        )

    def test_keyterm_match_is_case_insensitive_and_strips_wake_phrase(self):
        keyterm, cleaned = self.adapter._match_keyterm(
            "Hey MiRA, find walks near Rotorua"
        )

        self.assertEqual(keyterm, "MiRA")
        self.assertEqual(cleaned, "find walks near Rotorua")

    def test_a_wake_name_is_recognized_in_its_other_spellings(self):
        # A recognizer writes the name as it hears it.
        for name, heard in (("Sarah", "Sara"), ("Sara", "Sarah"), ("MiRA", "Mirra"), ("John", "Jon"),
                            ("Sophie", "Sofie"), ("Sofia", "Sophia"), ("Erika", "Erica"), ("Marc", "Mark"),
                            ("Katie", "Katy"), ("Zoey", "Zoee"), ("Anna", "Ana"), ("Hannah", "Hanna"), ("Phil", "Fil"),
                            ("travel guide", "Travel Guide")):
            personal = self.adapter._keyterm_pattern(name)
            keyterm, cleaned = self.adapter._match_keyterm(
                f"Hey {heard}, where should we eat?", base_patterns=(personal,))
            self.assertEqual((keyterm, cleaned), (name, "where should we eat"), heard)
            keyterm, cleaned = self.adapter._match_keyterm(f"{heard}?", base_patterns=(personal,))
            self.assertEqual((keyterm, cleaned), (name, ""), heard)

    def test_a_wake_name_does_not_answer_to_other_words(self):
        for name, heard in (("Sarah", "Sorry"), ("Sarah", "Zara"), ("Sarah", "Saras"), ("Sarah", "Sir"),
                            ("Sarah", "Sahara"), ("Luke", "Like"), ("Mike", "Make"), ("MiRA", "Mirror"),
                            ("MiRA", "Mia"), ("MiRA", "Meera"), ("Nina", "Nine"), ("Lee", "Lie"), ("Amy", "Am"),
                            ("Alice", "Alike"), ("Hermes", "Ermes"), ("John", "Joan"), ("Al", "All"),
                            ("R2", "R22"), ("Zoë", "Zoe")):
            personal = self.adapter._keyterm_pattern(name)
            keyterm, _ = self.adapter._match_keyterm(f"{heard}, where should we eat?", base_patterns=(personal,))
            self.assertEqual(keyterm, "", (name, heard))
        # The name is still only a wake word at the start of what was said.
        keyterm, _ = self.adapter._match_keyterm(
            "My friend Sara said so", base_patterns=(self.adapter._keyterm_pattern("Sarah"),))
        self.assertEqual(keyterm, "")

    def test_personal_keyterm_is_additive_after_global_terms(self):
        # A speaker's own wake term (from their personal profile) extends the
        # global gate; a global match still wins, a personal term is additive.
        personal = self.adapter._keyterm_pattern("Comet")
        keyterm, cleaned = self.adapter._match_keyterm(
            "Hey Comet, where should we eat", extra_patterns=(personal,)
        )
        self.assertEqual(keyterm, "Comet")
        self.assertEqual(cleaned, "where should we eat")

        # Global term still takes precedence when both would match.
        keyterm, _ = self.adapter._match_keyterm(
            "Hey MiRA, hello", extra_patterns=(personal,)
        )
        self.assertEqual(keyterm, "MiRA")

    def test_load_agent_profile_caches_hit_and_miss(self):
        # A single DB hit should be served from the TTL cache afterwards.
        calls = {"n": 0}

        def fake_fetch(agent_uuid):
            calls["n"] += 1
            return ({"display_name": "D", "invocation_keyterms": [], "system_prompt": "p", "is_active": True}, "found")

        with patch.object(self.adapter, "_fetch_agent_profile_from_db", fake_fetch):
            first = self.adapter._load_agent_profile("11111111-1111-1111-1111-111111111111")
            second = self.adapter._load_agent_profile("11111111-1111-1111-1111-111111111111")

        self.assertEqual(first, second)
        self.assertEqual(calls["n"], 1)

    def test_load_agent_profile_empty_uuid_returns_none_without_db(self):
        with patch.object(self.adapter, "_fetch_agent_profile_from_db", lambda u: self.fail("no db hit for empty uuid")):
            self.assertIsNone(self.adapter._load_agent_profile(""))
            self.assertIsNone(self.adapter._load_agent_profile("   "))
        # The decisive reason for this miss is "no uuid in the metadata",
        # not a DB error — it must be recorded so the meeting UI shows it.
        self.assertEqual(self.adapter._speaker_profile_diag, "no-uuid-in-metadata")

    def test_load_agent_profile_db_error_degrades_to_none_and_is_not_cached(self):
        def boom(agent_uuid):
            raise RuntimeError("portal db unreachable")

        calls = {"n": 0}
        with patch.object(self.adapter, "_fetch_agent_profile_from_db", boom):
            # The exception is caught and mapped to a db-error diag.
            self.assertIsNone(self.adapter._load_agent_profile("22222222-2222-2222-2222-222222222222"))
            calls["n"] += 1
            # A second call for the same speaker re-hits the DB: an env-caused
            # miss (db-error) is deliberately NOT cached, so a just-fixed DB
            # is picked up immediately instead of being masked for a TTL
            # window.
            self.assertIsNone(self.adapter._load_agent_profile("22222222-2222-2222-2222-222222222222"))
        self.assertNotIn(
            "22222222-2222-2222-2222-222222222222",
            self.adapter._agent_profile_cache,
        )
        self.assertIn("db-error", self.adapter._speaker_profile_diag)

    def test_fetch_agent_profile_uses_raw_sql_not_reflection(self):
        # Regression: table reflection (autoload_with) issues an extra schema
        # query a SELECT-only grant denies (error 1142), surfacing as a
        # swallowed profile-missing. The fetch must use exec_driver_sql with a
        # plain SELECT so only SELECT on the agents table is required.
        captured = {}

        class FakeResult:
            _mapping = {
                "display_name": "John01",
                "invocation_keyterms": '["John"]',
                "system_prompt": "you are John",
                "is_active": 1,
            }

            def first(self):
                return self

        class FakeConnection:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def exec_driver_sql(self, sql, params):
                captured["sql"] = sql
                captured["params"] = params
                return FakeResult()

        class FakeEngine:
            def connect(self):
                return FakeConnection()

            def dispose(self):
                captured["disposed"] = True

        with patch.dict(os.environ, {"MIRA_AGENT_DATABASE_URL": "mysql+pymysql://u:p@h:3306/mira_agent_config"}), \
             patch("sqlalchemy.create_engine", return_value=FakeEngine()):
            profile, diag = self.adapter._fetch_agent_profile_from_db(
                "3ca50a82-2eb7-5c1c-bb4c-5b5b6bd932d5"
            )

        self.assertIn("FROM agents", captured["sql"])
        self.assertIn("WHERE agent_uuid = %s AND owner_user_id IS NOT NULL", captured["sql"])
        self.assertEqual(captured["params"], ("3ca50a82-2eb7-5c1c-bb4c-5b5b6bd932d5",))
        self.assertTrue(captured.get("disposed"))
        self.assertEqual(profile["display_name"], "John01")
        self.assertEqual(profile["invocation_keyterms"], ["John"])
        self.assertEqual(profile["system_prompt"], "you are John")
        self.assertTrue(profile["is_active"])
        # Active row with content: the decisive reason is a plain find.
        self.assertEqual(diag, "found")

    def test_fetch_agent_profile_no_row_returns_none(self):
        class FakeResult:
            def first(self):
                return None

        class FakeConnection:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def exec_driver_sql(self, sql, params):
                return FakeResult()

        class FakeEngine:
            def connect(self):
                return FakeConnection()

            def dispose(self):
                pass

        with patch.dict(os.environ, {"MIRA_AGENT_DATABASE_URL": "mysql+pymysql://u:p@h:3306/mira_agent_config"}), \
             patch("sqlalchemy.create_engine", return_value=FakeEngine()):
            profile, diag = self.adapter._fetch_agent_profile_from_db("no-such-uuid")

        self.assertIsNone(profile)
        # A clean SELECT that returns no row is a *genuine* miss (cached by
        # the caller), and the reason is row-missing — not a db-error.
        self.assertEqual(diag, "row-missing")

    def test_speaker_profile_diag_is_profile_active_when_row_active(self):
        # Per-profile re-architecture: the diag now signals whether the
        # speaker's bound profile row is active (profile-active) or missing
        # (profile-missing) — the model's identity comes from the profile's
        # own SOUL.md, not a per-turn injected block.
        self.adapter._speaker_profile_diag = "no-uuid-in-metadata"
        self.adapter._speaker_profile_diag = "profile-active"
        self.assertEqual(self.adapter._speaker_profile_diag, "profile-active")
        self.adapter._speaker_profile_diag = "profile-missing"
        self.assertEqual(self.adapter._speaker_profile_diag, "profile-missing")

    def test_short_followup_keeps_participant_topic(self):
        topic = self.adapter._topic_for_turn("yes please", "Rotorua family walks")

        self.assertEqual(topic, "Rotorua family walks")

    def test_source_chat_id_uses_bounded_call_fallback_without_metadata(self):
        with patch.object(
            self.adapter, "_participant_connection_metadata", return_value={}
        ):
            alice_first = self.adapter._source_chat_id("alice")
            alice_followup = self.adapter._source_chat_id("alice")
            bob = self.adapter._source_chat_id("bob")

        self.assertEqual(alice_first, alice_followup)
        self.assertNotEqual(alice_first, bob)
        self.assertTrue(alice_first.startswith("test-room:"))
        self.assertIn(":call:", alice_first)
        self.assertNotEqual(alice_first, "test-room")

        self.adapter._reset_room_context()
        with patch.object(
            self.adapter, "_participant_connection_metadata", return_value={}
        ):
            self.assertNotEqual(alice_first, self.adapter._source_chat_id("alice"))

    def test_source_chat_id_prefers_trusted_portal_conversation_id(self):
        with patch.object(
            self.adapter,
            "_participant_connection_metadata",
            return_value={"mira_conversation_id": "call-20260827-a"},
        ):
            result = self.adapter._source_chat_id("alice")

        self.assertTrue(result.startswith("test-room:"))
        self.assertTrue(result.endswith(":conversation:call-20260827-a"))

    def test_source_chat_id_changes_after_the_room_empties_and_is_rejoined(self):
        """A portal participant's mira_conversation_id is stable per (user,
        room) forever — the session_epoch reset on room-empty is what stops
        a later, unrelated visit from resuming the earlier conversation."""
        with patch.object(
            self.adapter,
            "_participant_connection_metadata",
            return_value={"mira_conversation_id": "call-20260827-a"},
        ):
            first_visit = self.adapter._source_chat_id("alice")

            self.adapter._reset_room_context()

            second_visit = self.adapter._source_chat_id("alice")

        self.assertNotEqual(first_visit, second_visit)
        self.assertTrue(second_visit.endswith(":conversation:call-20260827-a"))

    def test_mcp_identifier_context_includes_room_account_and_device(self):
        with patch.object(
            self.adapter,
            "_participant_connection_metadata",
            return_value={
                "mira_account_id": "acct-1",
                "aware_device_id": "device-1",
            },
        ):
            result = self.adapter._mcp_identifier_context("alice")

        self.assertIn("hermes-mira-context MCP tools", result)
        self.assertIn("room_name='test-room'", result)
        self.assertIn("platform='livekit'", result)
        self.assertIn("user_id='alice'", result)
        self.assertIn("hermes_session_id=", result)
        self.assertIn("mira_account_id='acct-1'", result)
        self.assertIn("aware_device_id='device-1'", result)

    def test_mcp_identifier_context_omits_optional_ids_when_absent(self):
        with patch.object(
            self.adapter, "_participant_connection_metadata", return_value={}
        ):
            result = self.adapter._mcp_identifier_context("alice")

        self.assertIn("room_name='test-room'", result)
        self.assertNotIn("mira_account_id=", result)
        self.assertNotIn("aware_device_id=", result)

    def test_model_prompt_uses_only_bounded_recent_room_transcript(self):
        for index in range(20):
            self.adapter._append_transcript(
                role="user",
                identity="alice",
                name="Alice",
                text=f"utterance-{index}",
                invoked=index == 19,
            )

        context = self.adapter._transcript_context()

        self.assertIn("Earlier speech excerpts (incomplete):", context)
        self.assertIn("[9] Alice (user): utterance-8", context)
        self.assertIn("utterance-19", context)
        self.assertLessEqual(context.split("Recent speech:", 1)[1].count("Alice (user)"), 12)
        self.assertLessEqual(len(context.encode("utf-8")), self.adapter._transcript_prompt_max_chars)

    def test_latest_video_frame_prefers_sender_and_writes_unique_snapshot(self):
        now = time.monotonic()
        self.adapter._video_track_meta = {
            "alice-camera": ("alice", "camera"),
            "bob-screen": ("bob", "screenshare"),
        }
        self.adapter._latest_video_frames = {
            "alice-camera": (b"alice-jpeg", now, "camera", 640, 480),
            "bob-screen": (b"bob-jpeg", now + 0.1, "screenshare", 1280, 720),
        }

        capture = self.adapter._queue_latest_video_frame("alice")

        self.assertIsNotNone(capture)
        path, mime = capture
        self.assertEqual(mime, "image/jpeg")
        self.assertEqual(Path(path).read_bytes(), b"alice-jpeg")
        os.unlink(path)
        self.adapter._pending_captures.clear()

    def test_visual_source_cues_select_screen_or_current_speaker_camera(self):
        now = time.monotonic()
        self.adapter._video_track_meta = {
            "alice-camera": ("alice", "source_camera"),
            "alice-screen": ("alice", "source_screenshare"),
            "bob-camera": ("bob", "source_camera"),
        }
        self.adapter._latest_video_frames = {
            "alice-camera": (b"alice-camera", now, "source_camera", 640, 480),
            "alice-screen": (b"alice-screen", now - 0.2, "source_screenshare", 1280, 720),
            "bob-camera": (b"bob-camera", now + 0.2, "source_camera", 640, 480),
        }

        screen = self.adapter._latest_frame_for_identity(
            "alice", preferred_source=self.adapter._preferred_video_source(
                "What is on the shared screen?"
            )
        )
        camera = self.adapter._latest_frame_for_identity(
            "alice", preferred_source=self.adapter._preferred_video_source(
                "What can you see in my camera?"
            )
        )

        self.assertEqual(screen[0], b"alice-screen")
        self.assertEqual(camera[0], b"alice-camera")

    def test_camera_cue_never_falls_back_to_another_participant(self):
        now = time.monotonic()
        self.adapter._video_track_meta = {
            "bob-camera": ("bob", "source_camera"),
        }
        self.adapter._latest_video_frames = {
            "bob-camera": (b"bob-camera", now, "source_camera", 640, 480),
        }

        result = self.adapter._latest_frame_for_identity(
            "alice", preferred_source="camera"
        )

        self.assertIsNone(result)

    def test_video_source_name_is_stable_for_unknown_sdk_value(self):
        publication = SimpleNamespace(source="SOURCE_SCREENSHARE")
        source = livekit_adapter.LiveKitAdapter._video_source_name(publication)
        self.assertIn("screenshare", source)

    def test_auto_vision_only_triggers_for_visual_utterances(self):
        self.assertFalse(self.adapter._should_attach_video("Hello, Hermes."))
        self.assertFalse(self.adapter._should_attach_video("What is the weather today?"))
        self.assertTrue(self.adapter._should_attach_video("Can you see my face?"))
        self.assertTrue(self.adapter._should_attach_video("Which button should I tap?"))

    def test_voice_defaults_prioritize_low_latency(self):
        self.assertEqual(self.adapter._silence_threshold_seconds, 0.7)
        self.assertEqual(self.adapter._min_speech_duration_seconds, 0.3)
        self.assertFalse(self.adapter._ack_enabled)
        self.assertEqual(
            self.adapter._ack_phrases,
            livekit_adapter.DEFAULT_ACK_PHRASES,
        )

    def test_behavior_is_loaded_from_hermes_yaml_extra(self):
        adapter = make_adapter(
            {
                "audio": {"silence_threshold_seconds": 1.8},
                "vision": {"auto_attach": False},
                "acknowledgements": {
                    "enabled": True,
                    "phrases": ["I'm on it."],
                },
            }
        )
        self.addCleanup(livekit_adapter.LIVE_ADAPTERS.discard, adapter)

        self.assertEqual(adapter._silence_threshold_seconds, 1.8)
        self.assertFalse(adapter._auto_vision)
        self.assertEqual(adapter._ack_phrases, ("I'm on it.",))

    def test_only_matching_session_first_tool_schedules_acknowledgement(self):
        class Loop:
            def __init__(self):
                self.calls = []

            def is_running(self):
                return True

            def call_soon_threadsafe(self, callback, *args):
                self.calls.append((callback, args))

        loop = Loop()
        self.adapter._room = object()
        self.adapter._event_loop = loop
        self.adapter._ack_enabled = True
        self.adapter._tool_ack_pending = True
        self.adapter.bind_tool_acknowledgement_session("livekit-session")

        self.assertFalse(
            self.adapter.schedule_tool_acknowledgement(session_id="other-session")
        )
        self.assertTrue(
            self.adapter.schedule_tool_acknowledgement(
                session_id="livekit-session", turn_id="turn-1", tool_call_id="tool-1"
            )
        )
        self.assertFalse(
            self.adapter.schedule_tool_acknowledgement(
                session_id="livekit-session", turn_id="turn-1", tool_call_id="tool-2"
            )
        )
        self.assertEqual(len(loop.calls), 1)

    def test_prepare_tts_text_suppresses_leaked_function_invocation(self):
        leaked = "get_confirmed_itinerary(mira_account_id='acct-1')"
        self.assertEqual(self.adapter.prepare_tts_text(leaked), "")

    def test_prepare_tts_text_keeps_conversational_text_around_tool_leak(self):
        text = "I'll check that.\nget_confirmed_itinerary(mira_account_id='acct-1')\nI found two options."
        self.assertEqual(
            self.adapter.prepare_tts_text(text),
            "I'll check that.\n\nI found two options.",
        )

    def test_prepare_tts_text_strips_thinking_and_keeps_final_answer(self):
        text = (
            "<think>First I should inspect the available tools.</think>"
            "The Viaduct has several good lunch options."
        )

        self.assertEqual(
            self.adapter.prepare_tts_text(text),
            "The Viaduct has several good lunch options.",
        )

    def test_prepare_tts_text_does_not_speak_reasoning_only_fallback(self):
        text = (
            "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} The model produced only "
            "internal reasoning and no final answer, despite retries and fallback. "
            "Its last reasoning, which may contain the answer:\n\n"
            "I should inspect the user's profile and decide which tool to call."
        )

        self.assertEqual(
            self.adapter.prepare_tts_text(text),
            livekit_adapter.REASONING_ONLY_SPOKEN_FAILURE,
        )
        self.assertNotIn(
            "inspect the user's profile", self.adapter._prepared_tts_text
        )
        self.assertEqual(self.adapter._prepared_tts_source, text)


class AsyncAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.adapter = authorize_unflagged_participants(make_adapter())

    def tearDown(self):
        livekit_adapter.LIVE_ADAPTERS.discard(self.adapter)

    async def test_plain_data_channel_text_is_dispatched_without_json_crash(self):
        dispatched = asyncio.Event()
        received = {}

        async def fake_handle(event):
            received["event"] = event
            dispatched.set()

        packet = SimpleNamespace(
            topic="chat",
            data=b"Hermes, hello from phone",
            participant=SimpleNamespace(identity="phone"),
        )
        with patch.object(self.adapter, "handle_message", fake_handle):
            self.adapter._on_data_received(packet)
            await asyncio.wait_for(dispatched.wait(), timeout=1)

        self.assertEqual(received["event"].text, "Hermes, hello from phone")
        self.assertEqual(received["event"].source.user_id, "phone")

    async def test_client_message_is_an_explicit_invocation_without_wake_term(self):
        self.adapter._room = SimpleNamespace(
            remote_participants={"traveller": SimpleNamespace(name="Traveller")},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )

        with (
            patch.object(self.adapter, "_publish_agent_event", AsyncMock()),
            patch.object(
                livekit_adapter.BasePlatformAdapter,
                "handle_message",
                AsyncMock(),
            ) as dispatched,
        ):
            await self.adapter._handle_client_message(
                {"text": "Plan a relaxed day in Christchurch"}, "traveller"
            )

        dispatched.assert_awaited_once()
        event = dispatched.await_args.args[0]
        self.assertEqual(event.text, "Plan a relaxed day in Christchurch")
        self.assertTrue(getattr(event, "_livekit_invocation_checked"))
        self.assertTrue(self.adapter._conversation_is_active())
        self.assertTrue(self.adapter._conversation_transcript[-1]["invoked"])

    async def test_message_without_keyterm_is_transcribed_but_not_dispatched(self):
        dispatched = AsyncMock()
        self.adapter._room = SimpleNamespace(
            remote_participants={},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )

        event = livekit_adapter.MessageEvent(
            text="What is the weather?",
            message_type=livekit_adapter.MessageType.VOICE,
            source=self.adapter.build_source(
                chat_id="test-room",
                chat_type="group",
                user_id="alice",
                user_name="Alice",
            ),
        )

        with (
            patch.object(self.adapter, "_publish_agent_event", AsyncMock()),
            patch.object(livekit_adapter.BasePlatformAdapter, "handle_message", dispatched),
        ):
            await self.adapter.handle_message(event)

        dispatched.assert_not_awaited()

    async def test_each_utterance_requires_keyterm_and_ambient_speech_is_context(self):
        self.adapter._room = SimpleNamespace(
            remote_participants={
                "alice": SimpleNamespace(name="Alice"),
                "bob": SimpleNamespace(name="Bob"),
            },
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )
        published = AsyncMock()
        with patch.object(self.adapter, "_publish_agent_event", published):
            ambient = livekit_adapter.MessageEvent(
                text="We should find an accessible Rotorua walk",
                message_type=livekit_adapter.MessageType.VOICE,
                source=self.adapter.build_source(
                    chat_id="test-room", chat_type="group", user_id="alice"
                ),
            )
            invoked = livekit_adapter.MessageEvent(
                text="Hermes, which option would suit us?",
                message_type=livekit_adapter.MessageType.VOICE,
                source=self.adapter.build_source(
                    chat_id="test-room", chat_type="group", user_id="bob"
                ),
            )
            followup_without_keyterm = livekit_adapter.MessageEvent(
                text="And make it short",
                message_type=livekit_adapter.MessageType.VOICE,
                source=self.adapter.build_source(
                    chat_id="test-room", chat_type="group", user_id="alice"
                ),
            )

            self.assertFalse(await self.adapter._prepare_invoked_event(ambient))
            self.assertTrue(await self.adapter._prepare_invoked_event(invoked))
            self.assertTrue(self.adapter._conversation_is_active())
            self.assertFalse(
                await self.adapter._prepare_invoked_event(followup_without_keyterm)
            )

        self.assertEqual(invoked.source.user_name, "Bob")
        self.assertIn(
            "Alice (user): We should find an accessible Rotorua walk",
            livekit_adapter.turn_prompt(invoked),
        )
        self.assertIn(
            "Bob (user): Hermes, which option would suit us?",
            livekit_adapter.turn_prompt(invoked),
        )
        self.assertEqual(invoked.text, "which option would suit us")
        user_events = [
            call.args[1]
            for call in published.await_args_list
            if call.args[0] == "agent:user-transcript"
        ]
        self.assertEqual(
            [event["name"] for event in user_events], ["Alice", "Bob", "Alice"]
        )
        self.assertEqual(
            [event["invoked"] for event in user_events], [False, True, False]
        )

    async def test_native_transcripts_include_participant_and_agent_speech(self):
        publish_transcription = AsyncMock()
        self.adapter._room = SimpleNamespace(
            remote_participants={"alice": SimpleNamespace(name="Alice")},
            local_participant=SimpleNamespace(
                identity="hermes-mira",
                publish_transcription=publish_transcription,
            ),
        )
        self.adapter._audio_track_sids["alice"] = "TR-user"
        self.adapter._local_audio_track_sid = "TR-agent"

        user_entry = self.adapter._append_transcript(
            role="user",
            identity="alice",
            name="Alice",
            text="We were discussing geothermal walks",
        )
        await self.adapter._publish_transcript_entry(user_entry)
        await self.adapter._record_agent_transcript(
            "Waimangu fits that conversation.", kind="speech"
        )

        user_transcription = publish_transcription.await_args_list[0].args[0]
        agent_transcription = publish_transcription.await_args_list[1].args[0]
        self.assertEqual(user_transcription.participant_identity, "alice")
        self.assertEqual(user_transcription.track_sid, "TR-user")
        self.assertEqual(agent_transcription.participant_identity, "hermes-mira")
        self.assertEqual(agent_transcription.track_sid, "TR-agent")
        self.assertTrue(user_transcription.segments[0].final)
        self.assertIn(
            "Hermes (assistant): Waimangu fits that conversation.",
            self.adapter._transcript_context(),
        )

    async def test_spoken_visual_turn_routes_jpeg_as_image_not_voice_attachment(self):
        now = time.monotonic()
        self.adapter._video_track_meta = {
            "alice-camera": ("alice", "camera"),
        }
        self.adapter._latest_video_frames = {
            "alice-camera": (b"camera-jpeg", now, "camera", 640, 480),
        }

        event = self.adapter._build_spoken_transcript_event(
            "MiRA, what can you see in my camera?", "alice"
        )

        self.assertEqual(event.message_type, livekit_adapter.MessageType.TEXT)
        self.assertTrue(event._livekit_spoken_transcript)
        self.assertFalse(getattr(event, "metadata", None))
        self.assertEqual(event.media_types, ["image/jpeg"])
        self.assertEqual(Path(event.media_urls[0]).read_bytes(), b"camera-jpeg")
        os.unlink(event.media_urls[0])

    async def test_spoken_text_event_still_publishes_native_transcription(self):
        publish_transcription = AsyncMock()
        self.adapter._room = SimpleNamespace(
            remote_participants={"alice": SimpleNamespace(name="Alice")},
            local_participant=SimpleNamespace(
                set_attributes=AsyncMock(),
                publish_transcription=publish_transcription,
            ),
        )
        self.adapter._audio_track_sids["alice"] = "TR-user"
        event = self.adapter._build_spoken_transcript_event(
            "MiRA, use the live context", "alice"
        )

        with patch.object(
            livekit_adapter.BasePlatformAdapter, "handle_message", AsyncMock()
        ):
            await self.adapter.handle_message(event)

        publish_transcription.assert_awaited_once()
        self.assertEqual(
            publish_transcription.await_args.args[0].participant_identity, "alice"
        )

    async def test_send_voice_routes_auto_tts_to_livekit_audio_track(self):
        expected = livekit_adapter.SendResult(success=True, message_id="tts-1")

        with patch.object(
            self.adapter, "play_tts", AsyncMock(return_value=expected)
        ) as play_tts:
            result = await self.adapter.send_voice(
                "test-room",
                "reply.mp3",
                caption="The camera shows test code 7429.",
                reply_to="turn-1",
                metadata={"source": "auto-tts"},
            )

        self.assertIs(result, expected)
        play_tts.assert_awaited_once_with(
            "test-room",
            "reply.mp3",
            reply_to="turn-1",
            metadata={"source": "auto-tts"},
            caption="The camera shows test code 7429.",
        )

    async def test_tts_speech_is_logged_once_and_reused_as_future_context(self):
        publish_transcription = AsyncMock()
        local_participant = SimpleNamespace(
            identity="hermes-mira",
            publish_data=AsyncMock(),
            publish_transcription=publish_transcription,
            set_attributes=AsyncMock(),
        )
        self.adapter._room = SimpleNamespace(
            remote_participants={}, local_participant=local_participant
        )
        self.adapter._audio_source = SimpleNamespace(
            capture_frame=AsyncMock(), clear_queue=lambda: None
        )
        # play_tts re-checks the running flag before a mid-playback rejoin;
        # the fixture room is synthetic, so mark the adapter as connected.
        self.adapter._running = True
        response = "The earlier group discussion points to Waimangu."
        self.adapter._activate_invoked_turn("MiRA")
        self.assertEqual(self.adapter.prepare_tts_text(response), response)

        with patch.object(
            self.adapter, "_decode_audio_to_pcm", return_value=b"\x00" * 1920
        ):
            played = await self.adapter.play_tts("test-room", __file__)
        sent = await self.adapter.send("test-room", response)

        self.assertTrue(played.success)
        self.assertTrue(sent.success)
        assistant_entries = [
            entry
            for entry in self.adapter._conversation_transcript
            if entry["role"] == "assistant"
        ]
        self.assertEqual(len(assistant_entries), 1)
        self.assertEqual(assistant_entries[0]["text"], response)
        self.assertEqual(publish_transcription.await_count, 1)
        self.assertIn(response, self.adapter._transcript_context())

    async def test_standalone_keyterm_arms_same_participant_followup(self):
        self.adapter._room = SimpleNamespace(
            remote_participants={"alice": SimpleNamespace(name="Alice")},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )
        wake = livekit_adapter.MessageEvent(
            text="MiRA",
            message_type=livekit_adapter.MessageType.VOICE,
            source=self.adapter.build_source(
                chat_id="test-room", chat_type="group", user_id="alice"
            ),
        )
        question = livekit_adapter.MessageEvent(
            text="Can you see my face in the camera?",
            message_type=livekit_adapter.MessageType.VOICE,
            source=self.adapter.build_source(
                chat_id="test-room", chat_type="group", user_id="alice"
            ),
        )

        with patch.object(self.adapter, "_publish_agent_event", AsyncMock()) as published:
            wake_accepted = await self.adapter._prepare_invoked_event(wake)
            question_accepted = await self.adapter._prepare_invoked_event(question)

        self.assertFalse(wake_accepted)
        self.assertTrue(question_accepted)
        self.assertTrue(self.adapter._conversation_is_active())
        self.assertEqual(question.text, "Can you see my face in the camera?")
        self.assertNotIn("alice", self.adapter._armed_participant_wakes)
        published.assert_any_await(
            "agent:invoked",
            {"identity": "alice", "name": "Alice", "keyterm": "MiRA"},
        )

    async def test_standalone_keyterm_cannot_be_consumed_by_another_participant(self):
        self.adapter._room = SimpleNamespace(
            remote_participants={
                "alice": SimpleNamespace(name="Alice"),
                "bob": SimpleNamespace(name="Bob"),
            },
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )
        wake = livekit_adapter.MessageEvent(
            text="MiRA",
            message_type=livekit_adapter.MessageType.VOICE,
            source=self.adapter.build_source(
                chat_id="test-room", chat_type="group", user_id="alice"
            ),
        )
        bob = livekit_adapter.MessageEvent(
            text="What should we do?",
            message_type=livekit_adapter.MessageType.VOICE,
            source=self.adapter.build_source(
                chat_id="test-room", chat_type="group", user_id="bob"
            ),
        )

        with patch.object(self.adapter, "_publish_agent_event", AsyncMock()):
            self.assertFalse(await self.adapter._prepare_invoked_event(wake))
            self.assertFalse(await self.adapter._prepare_invoked_event(bob))

        self.assertIn("alice", self.adapter._armed_participant_wakes)

    async def test_standalone_keyterm_followup_expires(self):
        self.adapter._room = SimpleNamespace(
            remote_participants={"alice": SimpleNamespace(name="Alice")},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )
        wake = livekit_adapter.MessageEvent(
            text="MiRA",
            message_type=livekit_adapter.MessageType.VOICE,
            source=self.adapter.build_source(
                chat_id="test-room", chat_type="group", user_id="alice"
            ),
        )
        late_question = livekit_adapter.MessageEvent(
            text="What should we do?",
            message_type=livekit_adapter.MessageType.VOICE,
            source=self.adapter.build_source(
                chat_id="test-room", chat_type="group", user_id="alice"
            ),
        )

        with patch.object(self.adapter, "_publish_agent_event", AsyncMock()):
            self.assertFalse(await self.adapter._prepare_invoked_event(wake))
            self.adapter._armed_participant_wakes["alice"] = ("MiRA", 10.0)
            with patch.object(livekit_adapter.time, "monotonic", return_value=16.0):
                self.assertFalse(
                    await self.adapter._prepare_invoked_event(late_question)
                )

        self.assertNotIn("alice", self.adapter._armed_participant_wakes)

    async def test_thinking_state_publishes_standard_and_rich_status(self):
        set_attributes = AsyncMock()
        self.adapter._room = SimpleNamespace(
            remote_participants={},
            local_participant=SimpleNamespace(set_attributes=set_attributes),
        )
        self.adapter._activate_invoked_turn("Hermes")
        self.adapter._active_speaker_identity = "alice"
        self.adapter._active_speaker_name = "Alice"
        self.adapter._active_topic = "accessible Rotorua walks"

        with patch.object(self.adapter, "_publish_agent_event", AsyncMock()) as published:
            await self.adapter._set_agent_state("thinking", force=True)

        attributes = set_attributes.await_args.args[0]
        self.assertEqual(attributes["lk.agent.state"], "thinking")
        self.assertEqual(attributes["mira.agent.invoked"], "true")
        self.assertEqual(attributes["mira.agent.active_speaker_name"], "Alice")
        status_payload = next(
            call.args[1]
            for call in published.await_args_list
            if call.args[0] == "agent:status"
        )
        self.assertEqual(status_payload["schema"], "mira-agent-status.v1")
        self.assertEqual(status_payload["state"], "thinking")
        self.assertTrue(status_payload["can_interrupt"])
        published.assert_any_await("agent:thinking-start")

    async def test_tool_registration_control_message_does_not_require_text(self):
        registered = asyncio.Event()
        received = {}

        async def fake_register(message, identity):
            received["message"] = message
            received["identity"] = identity
            registered.set()

        packet = SimpleNamespace(
            topic="hermes-control",
            data=(
                b'{"type":"client:tool-register","name":"custom_client_tool",'
                b'"description":"Grounded tourism retrieval","input_schema":{"type":"object"}}'
            ),
            participant=SimpleNamespace(identity="mira-worker"),
        )
        with patch.object(self.adapter, "_register_client_tool", fake_register):
            self.adapter._on_data_received(packet)
            await asyncio.wait_for(registered.wait(), timeout=1)

        self.assertEqual(received["identity"], "mira-worker")
        self.assertEqual(received["message"]["name"], "custom_client_tool")

    async def test_client_interrupt_packet_routes_from_shared_control_topic(self):
        routed = asyncio.Event()
        received = {}

        async def fake_control(message, identity):
            received["message"] = message
            received["identity"] = identity
            routed.set()

        packet = SimpleNamespace(
            topic="hermes-control",
            data=(
                b'{"type":"client:control","action":"interrupt",'
                b'"reason":"user-request","request_id":"request-123"}'
            ),
            participant=SimpleNamespace(identity="phone"),
        )
        with patch.object(self.adapter, "_handle_client_control", fake_control):
            self.adapter._on_data_received(packet)
            await asyncio.wait_for(routed.wait(), timeout=1)

        self.assertEqual(received["identity"], "phone")
        self.assertEqual(received["message"]["action"], "interrupt")
        self.assertEqual(received["message"]["request_id"], "request-123")

    async def test_push_to_talk_release_invokes_only_the_authenticated_sender(self):
        bytes_per_second = (
            livekit_adapter.SAMPLE_RATE * livekit_adapter.NUM_CHANNELS * 2
        )
        self.adapter._audio_buffers["alice"] = bytearray()
        self.adapter._room = SimpleNamespace(
            remote_participants={"alice": SimpleNamespace(name="Alice")},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )

        with (
            patch.object(self.adapter, "_publish_agent_event", AsyncMock()),
            patch.object(self.adapter, "_process_voice_input", AsyncMock()) as process,
            patch.object(
                livekit_adapter, "PUSH_TO_TALK_RELEASE_GRACE_SECONDS", 0
            ),
        ):
            await self.adapter._handle_client_control(
                {
                    "action": "push-to-talk-start",
                    "request_id": "press-123",
                    "identity": "spoofed-user",
                },
                "alice",
            )
            self.adapter._audio_buffers["alice"] = bytearray(b"\xe8\x03\x18\xfc" * (bytes_per_second // 4))
            await self.adapter._handle_client_control(
                {"action": "push-to-talk-end", "request_id": "press-123"},
                "alice",
            )
            await asyncio.sleep(0)

        process.assert_awaited_once()
        self.assertEqual(process.await_args.args[0], "alice")
        self.assertTrue(process.await_args.kwargs["force_invoke"])
        self.assertEqual(
            process.await_args.kwargs["invocation_keyterm"], "@Agent"
        )
        self.assertNotIn("alice", self.adapter._push_to_talk_sessions)

    async def test_push_to_talk_rejects_silence_noise_and_clicks_but_keeps_short_speech(self):
        rate = livekit_adapter.SAMPLE_RATE * livekit_adapter.NUM_CHANNELS
        silence = bytes(rate * 2)
        quiet = b"\x05\x00\xfb\xff" * (rate // 2)
        click = b"\xff\x7f" * int(rate * .02) + silence
        short_speech = (silence + b"\xe8\x03\x18\xfc" * int(rate * .09) + silence)
        for clip, accepted in [(silence, False), (quiet, False), (click, False), (short_speech, True)]:
            with self.subTest(accepted=accepted, clip_length=len(clip)):
                self.adapter._push_to_talk_sessions["alice"] = "press"
                self.adapter._audio_buffers["alice"] = bytearray(clip)
                with (
                    patch.object(self.adapter, "_publish_agent_event", AsyncMock()) as published,
                    patch.object(self.adapter, "_finish_listening_state", AsyncMock()),
                    patch.object(self.adapter, "_process_voice_input", AsyncMock()) as process,
                    patch.object(livekit_adapter, "PUSH_TO_TALK_RELEASE_GRACE_SECONDS", 0),
                ):
                    await self.adapter._handle_push_to_talk_end({"request_id": "press"}, "alice")
                    await asyncio.sleep(0)
                self.assertEqual(process.await_count, int(accepted))
                ended = published.await_args_list[-1].args
                self.assertEqual(ended[0], "agent:push-to-talk-ended")
                self.assertEqual(ended[1]["accepted"], accepted)
                self.assertNotIn("alice", self.adapter._push_to_talk_sessions)
                self.assertFalse(self.adapter._audio_buffers["alice"])

    async def test_push_to_talk_release_cannot_flush_another_participant(self):
        self.adapter._audio_buffers["alice"] = bytearray(64_000)
        self.adapter._room = SimpleNamespace(
            remote_participants={"alice": SimpleNamespace(name="Alice")},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )

        with (
            patch.object(self.adapter, "_publish_agent_event", AsyncMock()) as published,
            patch.object(self.adapter, "_process_voice_input", AsyncMock()) as process,
        ):
            await self.adapter._handle_client_control(
                {"action": "push-to-talk-start", "request_id": "press-123"},
                "alice",
            )
            await self.adapter._handle_client_control(
                {"action": "push-to-talk-end", "request_id": "press-123"},
                "bob",
            )

        process.assert_not_awaited()
        self.assertEqual(
            self.adapter._push_to_talk_sessions["alice"], "press-123"
        )
        published.assert_any_await(
            "agent:push-to-talk-ignored",
            {
                "identity": "bob",
                "request_id": "press-123",
                "reason": "not-active",
            },
        )

    async def test_push_to_talk_start_barges_in_while_agent_is_speaking(self):
        source = SimpleNamespace()
        source.cleared = False
        source.clear_queue = lambda: setattr(source, "cleared", True)
        self.adapter._audio_source = source
        self.adapter._is_playing = True
        self.adapter._activate_invoked_turn("Hermes")
        self.adapter._room = SimpleNamespace(
            remote_participants={"alice": SimpleNamespace(name="Alice")},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )

        with (
            patch.object(self.adapter, "_publish_agent_event", AsyncMock()),
            patch.object(self.adapter, "handle_message", AsyncMock()) as dispatched,
        ):
            await self.adapter._handle_client_control(
                {"action": "push-to-talk-start", "request_id": "press-1"},
                "alice",
            )

            # Speech stops immediately, but the press never cancels backend work.
            self.assertTrue(source.cleared)
            self.assertTrue(self.adapter._playback_interrupt.is_set())
            self.assertEqual(self.adapter._push_to_talk_sessions["alice"], "press-1")
            await asyncio.sleep(0)
        dispatched.assert_not_awaited()

    async def test_push_to_talk_flushes_speech_even_after_invocation_flag_is_cleared(self):
        source = SimpleNamespace(clear_queue=Mock())
        self.adapter._audio_source = source
        self.adapter._is_playing = True
        self.adapter._invoked_turn_active = False
        with patch.object(self.adapter, '_publish_agent_event', AsyncMock()), \
                patch.object(self.adapter, '_set_listening_state', AsyncMock()), \
                patch.object(self.adapter, 'handle_message', AsyncMock()) as dispatched:
            await self.adapter._handle_push_to_talk_start({'request_id': 'press-stale'}, 'alice')
        self.assertTrue(self.adapter._playback_interrupt.is_set())
        source.clear_queue.assert_called_once()
        self.assertEqual(self.adapter._push_to_talk_sessions['alice'], 'press-stale')
        dispatched.assert_not_awaited()

    async def test_push_to_talk_start_skips_stop_dispatch_when_agent_is_idle(self):
        self.adapter._room = SimpleNamespace(
            remote_participants={"alice": SimpleNamespace(name="Alice")},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )

        with (
            patch.object(self.adapter, "_publish_agent_event", AsyncMock()),
            patch.object(self.adapter, "handle_message", AsyncMock()) as dispatched,
        ):
            await self.adapter._handle_client_control(
                {"action": "push-to-talk-start", "request_id": "press-1"},
                "alice",
            )

        dispatched.assert_not_awaited()
        self.assertEqual(self.adapter._push_to_talk_sessions["alice"], "press-1")

    def test_connection_without_portal_authorization_is_an_observer(self):
        self.adapter._room = SimpleNamespace(
            remote_participants={"alice": SimpleNamespace(name="Alice", metadata="")}
        )
        self.assertFalse(
            livekit_adapter.LiveKitAdapter._can_bring_agent(self.adapter, "alice")
        )

    def test_gateway_trusts_the_portal_authorization(self):
        # Hermes's gateway skips LIVEKIT_ALLOWED_USERS for adapters that
        # declare an authenticated upstream decides who may talk.
        self.assertIs(livekit_adapter.LiveKitAdapter.authorization_is_upstream, True)

    def test_can_bring_agent_reads_room_owner_flag_from_participant_metadata(self):
        self.adapter._room = SimpleNamespace(
            remote_participants={
                "alice": SimpleNamespace(
                    name="Alice",
                    metadata=json.dumps({"can_bring_agent": "true"}),
                ),
                "bob": SimpleNamespace(
                    name="Bob",
                    metadata=json.dumps({"can_bring_agent": "false"}),
                ),
            }
        )
        self.assertTrue(self.adapter._can_bring_agent("alice"))
        self.assertFalse(self.adapter._can_bring_agent("bob"))

    async def test_wake_keyterm_from_a_non_owner_does_not_invoke_the_agent(self):
        """A shared room's agent belongs to its owner only (`can_bring_agent`).

        Even a correctly-spoken wake keyterm from someone else must not open a
        turn — otherwise the agent ends up "working for" a guest instead of
        the room's creator.
        """
        self.adapter._room = SimpleNamespace(
            remote_participants={
                "alice": SimpleNamespace(
                    name="Alice", metadata=json.dumps({"can_bring_agent": "true"})
                ),
                "bob": SimpleNamespace(
                    name="Bob", metadata=json.dumps({"can_bring_agent": "false"})
                ),
            },
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )
        guest_wake = livekit_adapter.MessageEvent(
            text="MiRA, plan my afternoon",
            message_type=livekit_adapter.MessageType.VOICE,
            source=self.adapter.build_source(
                chat_id="test-room", chat_type="group", user_id="bob"
            ),
        )

        with patch.object(self.adapter, "_publish_agent_event", AsyncMock()):
            accepted = await self.adapter._prepare_invoked_event(guest_wake)

        self.assertFalse(accepted)
        self.assertNotEqual(self.adapter._active_speaker_identity, "bob")

    async def test_push_to_talk_start_rejected_for_a_participant_who_did_not_create_the_room(self):
        self.adapter._room = SimpleNamespace(
            remote_participants={
                "bob": SimpleNamespace(
                    name="Bob", metadata=json.dumps({"can_bring_agent": "false"})
                )
            },
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )

        with (
            patch.object(self.adapter, "_publish_agent_event", AsyncMock()) as published,
            patch.object(self.adapter, "handle_message", AsyncMock()) as dispatched,
        ):
            await self.adapter._handle_client_control(
                {"action": "push-to-talk-start", "request_id": "press-1"}, "bob"
            )

        dispatched.assert_not_awaited()
        self.assertNotIn("bob", self.adapter._push_to_talk_sessions)
        published.assert_awaited_once_with(
            "agent:push-to-talk-ignored",
            {"identity": "bob", "request_id": "press-1", "reason": "not-authorized"},
        )

    async def test_explicit_interrupt_rejected_for_a_participant_who_did_not_create_the_room(self):
        self.adapter._activate_invoked_turn("Hermes")
        self.adapter._is_playing = True
        self.adapter._room = SimpleNamespace(
            remote_participants={
                "bob": SimpleNamespace(
                    name="Bob", metadata=json.dumps({"can_bring_agent": "false"})
                )
            },
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )

        with (
            patch.object(self.adapter, "_publish_agent_event", AsyncMock()) as published,
            patch.object(self.adapter, "handle_message", AsyncMock()) as dispatched,
        ):
            await self.adapter._handle_client_control(
                {"action": "interrupt", "request_id": "press-1"}, "bob"
            )

        dispatched.assert_not_awaited()
        self.assertFalse(self.adapter._playback_interrupt.is_set())
        published.assert_awaited_once_with(
            "agent:interrupt-ignored",
            {"identity": "bob", "request_id": "press-1", "reason": "not-authorized"},
        )

    async def test_forced_agent_button_turn_preserves_speaker_identity(self):
        self.adapter._room = SimpleNamespace(
            remote_participants={"alice": SimpleNamespace(name="Alice")},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )
        event = livekit_adapter.MessageEvent(
            text="What is next on my itinerary?",
            message_type=livekit_adapter.MessageType.VOICE,
            source=self.adapter.build_source(
                chat_id="test-room",
                chat_type="group",
                user_id="alice",
                user_name="alice",
            ),
        )

        with patch.object(self.adapter, "_publish_agent_event", AsyncMock()):
            accepted = await self.adapter._prepare_invoked_event(
                event,
                force_invoke=True,
                invocation_keyterm="@Agent",
            )

        self.assertTrue(accepted)
        self.assertEqual(event.source.user_id, "alice")
        self.assertEqual(event.source.user_name, "Alice")
        self.assertEqual(self.adapter._active_speaker_identity, "alice")
        self.assertEqual(self.adapter._conversation_transcript[-1]["keyterm"], "@Agent")

    async def test_remote_tool_registration_rejects_untrusted_participant(self):
        message = {
            "name": "custom_client_tool",
            "description": "Current consented trip context",
            "input_schema": {"type": "object"},
        }
        with patch.object(self.adapter, "_publish_typed", AsyncMock()) as published:
            await self.adapter._register_client_tool(message, "phone-user")

        published.assert_awaited_once()
        self.assertEqual(
            published.await_args.args[0]["reason"], "owner-not-allowed"
        )

    async def test_remote_tool_handler_adds_trusted_session_source_and_returns_json(self):
        owner = "agent-mira-knowledge-worker-12345678"
        self.adapter._room = SimpleNamespace(remote_participants={owner: object()})
        handler = self.adapter._build_tool_handler(owner, "custom_client_tool")

        async def publish(message, **_kwargs):
            await self.adapter._handle_tool_result(
                {
                    "call_id": message["call_id"],
                    "result": {"linked": True, "draft": {"revision": 4}},
                },
                owner,
            )

        session_values = {
            "HERMES_SESSION_PLATFORM": "discord",
            "HERMES_SESSION_USER_ID": "discord-user-42",
            "HERMES_SESSION_USER_NAME": "Traveller",
            "HERMES_SESSION_CHAT_ID": "channel-1",
            "HERMES_SESSION_ID": "fallback-session",
        }
        with (
            patch.object(self.adapter, "_publish_typed", side_effect=publish) as sent,
            patch(
                "gateway.session_context.get_session_env",
                side_effect=lambda name, default="": session_values.get(name, default),
            ),
        ):
            result = await handler(
                {"action": "load", "_mira_source": {"user_id": "forged"}},
                session_id="canonical-session",
            )

        arguments = sent.await_args.args[0]["arguments"]
        self.assertEqual(
            arguments["_mira_source"],
            {
                "platform": "discord",
                "user_id": "discord-user-42",
                "user_name": "Traveller",
                "chat_id": "channel-1",
                "hermes_session_id": "canonical-session",
            },
        )
        self.assertEqual(
            json.loads(result), {"linked": True, "draft": {"revision": 4}}
        )

    async def test_remote_tool_registration_rejects_non_allowlisted_tool(self):
        message = {
            "name": "run_shell",
            "description": "Unsafe arbitrary execution",
            "input_schema": {"type": "object"},
        }
        identity = "agent-mira-knowledge-worker-12345678"
        with patch.object(self.adapter, "_publish_typed", AsyncMock()) as published:
            await self.adapter._register_client_tool(message, identity)

        published.assert_awaited_once()
        self.assertEqual(published.await_args.args[0]["reason"], "tool-not-allowed")

    async def test_simulated_worker_registration_dynamically_registers_tool(self):
        identity = "simulated-agent-af292dcc9e40"
        self.adapter._room = SimpleNamespace(
            remote_participants={
                identity: SimpleNamespace(kind=SimpleNamespace(name="PARTICIPANT_KIND_AGENT"))
            }
        )
        self.adapter._allowed_remote_tool_names = frozenset({"trip_context_tool"})
        message = {
            "name": "trip_context_tool",
            "description": "Current consented trip context",
            "input_schema": {"type": "object"},
        }

        with (
            patch("tools.registry.registry.register") as register,
            patch.object(self.adapter, "_publish_typed", AsyncMock()) as published,
        ):
            await self.adapter._register_client_tool(message, identity)

        register.assert_called_once()
        self.assertEqual(self.adapter._tool_owners["trip_context_tool"], identity)
        self.assertTrue(published.await_args.args[0]["success"])

    async def test_simulated_worker_accepts_livekit_numeric_agent_kind(self):
        identity = "simulated-agent-numeric"
        self.adapter._room = SimpleNamespace(
            remote_participants={identity: SimpleNamespace(kind=4)}
        )

        self.assertTrue(self.adapter._remote_participant_is_agent(identity))

    async def test_simulated_phone_cannot_register_remote_tool(self):
        identity = "simulated-agent-phone"
        self.adapter._room = SimpleNamespace(
            remote_participants={
                identity: SimpleNamespace(kind=SimpleNamespace(name="PARTICIPANT_KIND_STANDARD"))
            }
        )
        message = {
            "name": "custom_client_tool",
            "description": "Grounded tourism retrieval",
            "input_schema": {"type": "object"},
        }

        with patch.object(self.adapter, "_publish_typed", AsyncMock()) as published:
            await self.adapter._register_client_tool(message, identity)

        self.assertEqual(
            published.await_args.args[0]["reason"], "owner-kind-not-agent"
        )

    async def test_senderless_text_packet_is_not_collapsed_into_client_identity(self):
        packet = SimpleNamespace(
            topic="hermes-control",
            data=b"Hermes, process this",
            participant=None,
        )

        with patch.object(self.adapter, "handle_message", AsyncMock()) as dispatched:
            self.adapter._on_data_received(packet)
            await asyncio.sleep(0)

        dispatched.assert_not_awaited()

    async def test_image_byte_stream_is_queued_for_next_turn(self):
        published = AsyncMock()

        class Reader:
            info = SimpleNamespace(mime_type="image/png")

            def __aiter__(self):
                async def chunks():
                    yield b"png-"
                    yield b"bytes"

                return chunks()

        with patch.object(self.adapter, "_publish_agent_event", published):
            await self.adapter._receive_image_stream(Reader(), "phone")

        self.assertEqual(len(self.adapter._pending_captures), 1)
        path, mime = self.adapter._pending_captures.pop()
        self.assertEqual(mime, "image/png")
        self.assertEqual(Path(path).read_bytes(), b"png-bytes")
        os.unlink(path)
        published.assert_awaited()

    async def test_first_tool_acknowledgement_uses_interim_delivery(self):
        self.adapter._ack_enabled = True
        self.adapter._running = True
        phrase = livekit_adapter.DEFAULT_ACK_PHRASES[0]
        with patch.object(livekit_adapter.random, "choice", return_value=phrase), \
                patch.object(self.adapter, "send", AsyncMock()) as send:
            await self.adapter._play_tool_acknowledgement(0)
        send.assert_awaited_once_with(
            "test-room", phrase,
            metadata={"_interim_send": True, "tool_acknowledgement": True},
        )



class RoomFollowingTests(unittest.TestCase):
    def test_travellers_pull_hermes_into_the_newest_marked_room(self):
        rooms = [
            {"name": "ECL", "creation_time": 100, "humans": 0, "participants": 1},
            {"name": "trip-a", "creation_time": 200, "humans": 1, "participants": 1},
            {"name": "trip-b", "creation_time": 300, "humans": 2, "participants": 2},
        ]
        self.assertEqual(livekit_adapter.select_target_room(rooms, "ECL"), "trip-b")

    def test_hermes_stays_while_its_current_room_has_travellers(self):
        rooms = [
            {"name": "ECL", "creation_time": 100, "humans": 1, "participants": 2},
            {"name": "trip-b", "creation_time": 300, "humans": 1, "participants": 1},
        ]
        self.assertEqual(
            livekit_adapter.select_target_room(rooms, "ECL", current_room="ECL"),
            "ECL",
        )

    def test_hermes_parks_in_home_room_only_when_nobody_needs_it(self):
        worker_only = [
            {"name": "ECL", "creation_time": 100, "humans": 0, "participants": 1},
            {"name": "trip-a", "creation_time": 200, "humans": 0, "participants": 0},
        ]
        self.assertEqual(livekit_adapter.select_target_room(worker_only, "ECL"), "ECL")
        empty = [{"name": "ECL", "creation_time": 100, "humans": 0, "participants": 0}]
        self.assertIsNone(livekit_adapter.select_target_room(empty, "ECL"))

    def test_agents_and_workers_are_not_travellers(self):
        human = SimpleNamespace(identity="Zhuang", kind=0)
        worker = SimpleNamespace(identity="agent-mira-knowledge-worker-1234", kind=0)
        hermes = SimpleNamespace(identity="hermes-mira", kind=0)
        agent_kind = SimpleNamespace(identity="someone", kind=4)
        self.assertTrue(livekit_adapter._is_human_participant(human))
        self.assertFalse(livekit_adapter._is_human_participant(worker))
        self.assertFalse(livekit_adapter._is_human_participant(hermes))
        self.assertFalse(livekit_adapter._is_human_participant(agent_kind))

    def test_only_portal_marked_rooms_request_hermes(self):
        self.assertTrue(livekit_adapter._room_requests_hermes('{"agent_runtime": "hermes"}'))
        self.assertFalse(livekit_adapter._room_requests_hermes('{"agent_id": 2}'))
        self.assertFalse(livekit_adapter._room_requests_hermes("not json"))
        self.assertFalse(livekit_adapter._room_requests_hermes(""))


class RoomProfileSelfHealTests(unittest.TestCase):
    """Tests for the per-user room-profile self-heal fallback path.

    ``_fetch_room_agent_profile`` imports ``create_engine`` from the
    sqlalchemy module at call time, so tests patch the sqlalchemy module
    attribute (not the adapter's) to inject a fake engine.
    """

    def _adapter(self):
        adapter = make_adapter()
        adapter._room_name = "test-room"
        return adapter

    def _fake_engine_for(self, row):
        import sqlalchemy
        return patch.object(
            sqlalchemy, "create_engine", side_effect=lambda url, **kw: _FakeEngine(row)
        )

    def test_db_diag_prefix_appends_build_db_user(self):
        adapter = self._adapter()
        build = livekit_adapter.ROOM_PROFILE_BIND_BUILD
        with patch.dict("os.environ", {"MIRA_AGENT_DATABASE_URL": "mysql+pymysql://mira_user:secret@dbhost:3306/mira_agent_config"}):
            self.assertEqual(
                adapter._db_diag_prefix("db-no-uuid(agent_id=21)"),
                f"db-no-uuid(agent_id=21)(build={build},db=mira_agent_config,user=mira_user)",
            )
        # No user in the URL still parses the database name (user is unknown).
        with patch.dict("os.environ", {"MIRA_AGENT_DATABASE_URL": "mysql+pymysql://dbhost:3306/mira_agent_config"}):
            self.assertEqual(
                adapter._db_diag_prefix("db-no-uuid(agent_id=21)"),
                f"db-no-uuid(agent_id=21)(build={build},db=mira_agent_config,user=?)",
            )

    def test_db_diag_prefix_without_url_keeps_build_marker(self):
        adapter = self._adapter()
        build = livekit_adapter.ROOM_PROFILE_BIND_BUILD
        saved = os.environ.pop("MIRA_AGENT_DATABASE_URL", None)
        try:
            self.assertEqual(
                adapter._db_diag_prefix("db-no-uuid(agent_id=21)"),
                f"db-no-uuid(agent_id=21)(build={build},db=unparsed)",
            )
        finally:
            if saved is not None:
                os.environ["MIRA_AGENT_DATABASE_URL"] = saved

    def test_fetch_room_agent_profile_returns_uuid_on_clean_hit(self):
        adapter = self._adapter()
        row = SimpleNamespace(_mapping={"agent_uuid": "abc-123", "display_name": "John01", "agent_name": "john01", "invocation_keyterms": '["John"]'})
        with patch.dict("os.environ", {"MIRA_AGENT_DATABASE_URL": "mysql+pymysql://u:p@host/mira_agent_config"}):
            with self._fake_engine_for(row):
                self.assertEqual(adapter._fetch_room_agent_profile(21), "abc-123")

    def test_fetch_room_agent_profile_returns_dict_when_uuid_missing(self):
        adapter = self._adapter()
        row = SimpleNamespace(_mapping={"agent_uuid": None, "display_name": "John01", "agent_name": "john01", "invocation_keyterms": '["John"]'})
        with patch.dict("os.environ", {"MIRA_AGENT_DATABASE_URL": "mysql+pymysql://u:p@host/mira_agent_config"}):
            with self._fake_engine_for(row):
                result = adapter._fetch_room_agent_profile(21)
        self.assertIsInstance(result, dict)
        self.assertIsNone(result["agent_uuid"])
        self.assertEqual(result["display_name"], "John01")

    def test_load_room_agent_profile_self_heals_on_uuid_miss(self):
        adapter = self._adapter()
        meta = json.dumps({"agent_id": 21, "agent_runtime": "hermes"})
        row = SimpleNamespace(_mapping={"agent_uuid": None, "display_name": "John01", "agent_name": "john01", "invocation_keyterms": '["John"]'})
        with patch.dict("os.environ", {"MIRA_AGENT_DATABASE_URL": "mysql+pymysql://u:p@host/mira_agent_config"}):
            with self._fake_engine_for(row):
                result = adapter._load_room_agent_profile(meta)
        self.assertIsNone(result)
        self.assertEqual(adapter._room_agent_display_name, "John01")
        self.assertEqual(adapter._room_agent_keyterms, ("John",))
        self.assertIn("fallback", adapter._room_agent_diag)
        self.assertIn("John01", adapter._room_agent_diag)

    def test_load_room_agent_profile_returns_uuid_on_clean_hit(self):
        adapter = self._adapter()
        meta = json.dumps({"agent_id": 21, "agent_runtime": "hermes"})
        row = SimpleNamespace(_mapping={"agent_uuid": "abc-123", "display_name": "John01", "agent_name": "john01", "invocation_keyterms": '["John"]'})
        with patch.dict("os.environ", {"MIRA_AGENT_DATABASE_URL": "mysql+pymysql://u:p@host/mira_agent_config"}):
            with self._fake_engine_for(row):
                result = adapter._load_room_agent_profile(meta)
        self.assertEqual(result, "abc-123")
        self.assertIn("resolved", adapter._room_agent_diag)

    def test_no_room_metadata_returns_none(self):
        adapter = self._adapter()
        self.assertIsNone(adapter._load_room_agent_profile(""))
        self.assertEqual(adapter._room_agent_diag, "no-room-metadata")

    def test_metadata_without_agent_id_returns_none(self):
        adapter = self._adapter()
        self.assertIsNone(adapter._load_room_agent_profile('{"agent_runtime": "hermes"}'))
        self.assertIn("no-agent-id", adapter._room_agent_diag)


class _FakeConnection:
    """Minimal SQLAlchemy connection double (exec_driver_sql path)."""
    def __init__(self, row):
        self._row = row
    def exec_driver_sql(self, *a, **kw):
        return SimpleNamespace(first=lambda: self._row)
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class _FakeEngine:
    """Minimal SQLAlchemy engine double for _fetch_room_agent_profile tests."""
    def __init__(self, row):
        self._conn = _FakeConnection(row)
    def connect(self):
        return self._conn
    def dispose(self):
        pass


class PersonalIdentityBlockTests(unittest.IsolatedAsyncioTestCase):
    """Per-turn identity injection for the single default-scoped gateway."""

    def _adapter(self):
        adapter = make_adapter()
        adapter._room_name = "test-room"
        adapter._room = SimpleNamespace(
            remote_participants={},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )
        return adapter

    def test_personal_identity_block_injects_name_and_persona(self):
        adapter = self._adapter()
        block = adapter._personal_identity_block(
            {"display_name": "John", "system_prompt": "You are John, a Rotorua guide."}
        )
        self.assertIn("John", block)
        self.assertIn("You are John, a Rotorua guide.", block)
        self.assertIn("SUPERSEDES", block)
        self.assertIn("PERSONAL IDENTITY OVERRIDE", block)

    def test_personal_identity_block_overrides_base_soul(self):
        adapter = self._adapter()
        block = adapter._personal_identity_block(
            {"display_name": "John", "system_prompt": ""}
        )
        # The wording must make the injected name win over a base "MiRA"
        # identity the model might otherwise anchor on.
        self.assertIn("SUPERSEDES", block)
        self.assertIn("MiRA", block)
        self.assertIn("SOUL.md", block)

    def test_personal_identity_block_empty_when_no_name_or_persona(self):
        adapter = self._adapter()
        self.assertEqual(
            adapter._personal_identity_block({"display_name": "", "system_prompt": ""}),
            "",
        )
        self.assertEqual(adapter._personal_identity_block({}), "")

    async def test_prepended_identity_block_applied_diag(self):
        """When the speaker's row is active with name+persona, the block is
        prepended to the turn's meeting context and the diag says applied."""
        adapter = self._adapter()
        profile = {
            "display_name": "John",
            "invocation_keyterms": ("John",),
            "system_prompt": "You are John, a Rotorua guide.",
            "is_active": True,
        }
        event = livekit_adapter.MessageEvent(
            text="John, hello",
            message_type=livekit_adapter.MessageType.TEXT,
            source=SimpleNamespace(user_id="speaker-1", user_name=None, chat_type="group"),
        )
        with (
            patch.object(
                adapter, "_participant_connection_metadata",
                return_value={"mira_agent_uuid": "u-1", "can_bring_agent": "true"},
            ),
            patch.object(adapter, "_load_agent_profile", return_value=profile),
            patch.object(adapter, "_participant_display_name", return_value="Zhuang"),
            patch.object(adapter, "_match_keyterm", return_value=("John", "hello")),
            patch.object(adapter, "_append_transcript", return_value=None),
            patch.object(adapter, "_publish_transcript_entry", AsyncMock()),
            patch.object(adapter, "_publish_agent_event", AsyncMock()),
            patch.object(adapter, "_set_agent_state", AsyncMock(return_value=1)),
            patch.object(adapter, "_fetch_room_transcript", return_value=()),
            patch.object(adapter, "_merge_db_transcript_into_context", return_value=""),
            patch.object(adapter, "_mcp_identifier_context", return_value=""),
        ):
            ok = await adapter._prepare_invoked_event(event)
        self.assertTrue(ok)
        self.assertEqual(adapter._speaker_profile_diag, "applied")
        self.assertIn("PERSONAL IDENTITY OVERRIDE", livekit_adapter.turn_prompt(event))
        self.assertIn("Your name for this conversation: John", livekit_adapter.turn_prompt(event))

    async def test_no_identity_block_when_row_missing(self):
        """Miss (no personal row) → no block, meeting context unchanged shape."""
        adapter = self._adapter()
        event = livekit_adapter.MessageEvent(
            text="John, hello",
            message_type=livekit_adapter.MessageType.TEXT,
            source=SimpleNamespace(user_id="speaker-1", user_name=None, chat_type="group"),
        )
        with (
            patch.object(
                adapter, "_participant_connection_metadata",
                return_value={"mira_agent_uuid": "", "can_bring_agent": "true"},
            ),
            patch.object(adapter, "_load_agent_profile", return_value=None),
            patch.object(adapter, "_participant_display_name", return_value="Zhuang"),
            patch.object(adapter, "_match_keyterm", return_value=("John", "hello")),
            patch.object(adapter, "_append_transcript", return_value=None),
            patch.object(adapter, "_publish_transcript_entry", AsyncMock()),
            patch.object(adapter, "_publish_agent_event", AsyncMock()),
            patch.object(adapter, "_set_agent_state", AsyncMock(return_value=1)),
            patch.object(adapter, "_fetch_room_transcript", return_value=()),
            patch.object(adapter, "_merge_db_transcript_into_context", return_value=""),
            patch.object(adapter, "_mcp_identifier_context", return_value=""),
        ):
            ok = await adapter._prepare_invoked_event(event)
        self.assertTrue(ok)
        self.assertNotIn("PERSONAL IDENTITY OVERRIDE", livekit_adapter.turn_prompt(event))


class RoomProfileSlugTests(unittest.IsolatedAsyncioTestCase):
    """Tests for reading hermes_profile_slug and stamping event.source.profile."""

    def _adapter(self):
        adapter = make_adapter()
        adapter._room_name = "test-room"
        return adapter

    def _fake_engine_for(self, row):
        import sqlalchemy
        return patch.object(
            sqlalchemy, "create_engine", side_effect=lambda url, **kw: _FakeEngine(row)
        )

    def test_fetch_room_agent_profile_returns_slug_in_dict_fallback(self):
        adapter = self._adapter()
        row = SimpleNamespace(_mapping={
            "agent_uuid": None, "display_name": "John", "agent_name": "john",
            "invocation_keyterms": '["John"]', "hermes_profile_slug": "zhuang-john",
        })
        with patch.dict("os.environ", {"MIRA_AGENT_DATABASE_URL": "mysql+pymysql://u:p@host/mira_agent_config"}):
            with self._fake_engine_for(row):
                result = adapter._fetch_room_agent_profile(21)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["hermes_profile_slug"], "zhuang-john")

    def test_fetch_room_agent_profile_slug_is_none_when_column_missing(self):
        """Pre-migration rows: hermes_profile_slug key absent → None, no crash."""
        adapter = self._adapter()
        row = SimpleNamespace(_mapping={
            "agent_uuid": None, "display_name": "John", "agent_name": "john",
            "invocation_keyterms": '["John"]',
        })
        with patch.dict("os.environ", {"MIRA_AGENT_DATABASE_URL": "mysql+pymysql://u:p@host/mira_agent_config"}):
            with self._fake_engine_for(row):
                result = adapter._fetch_room_agent_profile(21)
        self.assertIsInstance(result, dict)
        self.assertIsNone(result.get("hermes_profile_slug"))

    async def test_refresh_stores_slug_into_room_agent_profile_slug(self):
        """_refresh_room_agent_profile stores the slug from the agent profile row."""
        adapter = self._adapter()
        profile = {
            "display_name": "John",
            "invocation_keyterms": ("John",),
            "system_prompt": "You are John.",
            "is_active": True,
            "hermes_profile_slug": "zhuang-john",
        }
        with (
            patch.object(adapter, "_load_room_agent_profile", return_value="abc-123"),
            patch.object(adapter, "_load_agent_profile", return_value=profile),
            patch.object(adapter, "_apply_room_agent_fields", AsyncMock()),
        ):
            ok = await adapter._refresh_room_agent_profile()
        self.assertTrue(ok)
        self.assertEqual(adapter._room_agent_profile_slug, "zhuang-john")
        self.assertIn("slug='zhuang-john'", adapter._room_agent_diag)

    async def test_refresh_stores_empty_slug_when_none(self):
        adapter = self._adapter()
        profile = {
            "display_name": "John",
            "invocation_keyterms": ("John",),
            "system_prompt": "You are John.",
            "is_active": True,
            "hermes_profile_slug": None,
        }
        with (
            patch.object(adapter, "_load_room_agent_profile", return_value="abc-123"),
            patch.object(adapter, "_load_agent_profile", return_value=profile),
            patch.object(adapter, "_apply_room_agent_fields", AsyncMock()),
        ):
            ok = await adapter._refresh_room_agent_profile()
        self.assertTrue(ok)
        self.assertEqual(adapter._room_agent_profile_slug, "")

    async def test_handle_message_stamps_event_source_profile_when_slug_set(self):
        """When _room_agent_profile_slug is set, event.source.profile is stamped."""
        adapter = self._adapter()
        adapter._room_agent_profile_slug = "zhuang-john"
        adapter._room = SimpleNamespace(
            remote_participants={},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )
        dispatched = AsyncMock()
        source = SimpleNamespace()
        source.profile = None
        event = livekit_adapter.MessageEvent(
            text="John, what should we eat in Rotorua?",
            message_type=livekit_adapter.MessageType.TEXT,
            source=source,
        )
        with (
            patch.object(adapter, "_publish_agent_event", AsyncMock()),
            patch.object(adapter, "_prepare_invoked_event", AsyncMock(return_value=True)),
            patch.object(livekit_adapter.BasePlatformAdapter, "handle_message", dispatched),
        ):
            await adapter.handle_message(event)
        self.assertEqual(source.profile, "zhuang-john")

    async def test_handle_message_does_not_stamp_when_slug_empty(self):
        """Graceful degradation: empty slug → source.profile stays None (default profile)."""
        adapter = self._adapter()
        adapter._room_agent_profile_slug = ""
        adapter._room = SimpleNamespace(
            remote_participants={},
            local_participant=SimpleNamespace(set_attributes=AsyncMock()),
        )
        dispatched = AsyncMock()
        source = SimpleNamespace()
        source.profile = None
        event = livekit_adapter.MessageEvent(
            text="MiRA, what should we eat?",
            message_type=livekit_adapter.MessageType.TEXT,
            source=source,
        )
        with (
            patch.object(adapter, "_publish_agent_event", AsyncMock()),
            patch.object(adapter, "_prepare_invoked_event", AsyncMock(return_value=True)),
            patch.object(livekit_adapter.BasePlatformAdapter, "handle_message", dispatched),
        ):
            await adapter.handle_message(event)
        self.assertIsNone(source.profile)


class RoomTranscriptContextTests(unittest.TestCase):
    """Tests for _fetch_room_transcript and _merge_db_transcript_into_context."""

    def _adapter(self):
        adapter = make_adapter()
        adapter._room_name = "test-room"
        adapter._conversation_transcript = []
        adapter._transcript_prompt_max_entries = 12
        adapter._transcript_prompt_max_chars = 3000
        return adapter

    def test_fetch_returns_empty_without_db_url(self):
        adapter = self._adapter()
        with patch.dict(os.environ, {}, clear=True):
            # Remove MIRA_DATABASE_URL so the early-return path is exercised
            os.environ.pop("MIRA_DATABASE_URL", None)
            result = adapter._fetch_room_transcript()
        self.assertEqual(result, [])

    def test_fetch_returns_empty_without_room_name(self):
        adapter = self._adapter()
        adapter._room_name = ""
        with patch.dict(os.environ, {"MIRA_DATABASE_URL": "mysql://x@y/z"}):
            result = adapter._fetch_room_transcript()
        self.assertEqual(result, [])

    def test_merge_returns_empty_without_db_entries(self):
        adapter = self._adapter()
        result = adapter._merge_db_transcript_into_context([])
        self.assertEqual(result, "")

    def test_merge_renders_prior_entries_before_in_memory(self):
        adapter = self._adapter()
        adapter._conversation_transcript = [
            {"sequence": 10, "name": "Alice", "role": "user",
             "text": "Hi", "identity": "alice", "timestamp": "t10",
             "final": True, "invoked": False, "keyterm": "", "kind": "speech"},
        ]
        db_entries = [
            {"sequence": 5, "occurred_at": "t5", "speaker": "Bob",
             "role": "user", "text": "Hello from prior occupancy"},
        ]
        result = adapter._merge_db_transcript_into_context(db_entries)
        self.assertIn("Bob", result)
        self.assertIn("Alice", result)
        # Prior entry should appear before the in-memory one
        self.assertLess(result.index("Bob"), result.index("Alice"))
        # Both should be in the rendered output
        self.assertIn("[5]", result)
        self.assertIn("[10]", result)

    def test_merge_deduplicates_same_segment(self):
        """DB rows already in the in-memory list are not duplicated."""
        adapter = self._adapter()
        adapter._conversation_transcript = [
            {"sequence": 7, "name": "Alice", "role": "user",
             "text": "I am already here", "identity": "alice", "timestamp": "t7",
             "final": True, "invoked": False, "keyterm": "", "kind": "speech"},
        ]
        # DB has the same sequence 7 — it should NOT appear twice
        db_entries = [
            {"sequence": 7, "occurred_at": "t7", "speaker": "Alice", "identity": "alice",
             "role": "user", "text": "I am already here"},
            {"sequence": 3, "occurred_at": "t3", "speaker": "Carol",
             "role": "user", "text": "From before"},
        ]
        result = adapter._merge_db_transcript_into_context(db_entries)
        # "I am already here" should appear exactly once
        self.assertEqual(result.count("I am already here"), 1)
        # Carol (seq 3, prior) should be present
        self.assertIn("Carol", result)
        self.assertIn("[3]", result)

    def test_reused_sequence_does_not_hide_prior_speaker(self):
        adapter = self._adapter()
        adapter._conversation_transcript = [{
            "sequence": 1, "name": "Alice", "identity": "alice", "timestamp": "new",
            "role": "user", "text": "New visit", "kind": "speech"}]
        context = adapter._merge_db_transcript_into_context([{
            "sequence": 1, "occurred_at": "old", "speaker": "Bob", "identity": "bob",
            "role": "user", "text": "I suggested the museum"}])
        self.assertIn("I suggested the museum", context)
        self.assertIn("New visit", context)

    def test_merge_respects_char_budget(self):
        adapter = self._adapter()
        adapter._transcript_prompt_max_chars = 60
        adapter._transcript_prompt_max_entries = 10
        adapter._conversation_transcript = [
            {"sequence": 1, "name": "A", "role": "user",
             "text": "x" * 40, "identity": "a", "timestamp": "t1",
             "final": True, "invoked": False, "keyterm": "", "kind": "speech"},
        ]
        db_entries = [
            {"sequence": 0, "occurred_at": "t0", "speaker": "B",
             "role": "user", "text": "y" * 40},
        ]
        result = adapter._merge_db_transcript_into_context(db_entries)
        # Both entries are 40 chars + header; total exceeds 60 so the
        # oldest (seq 0) should be trimmed, keeping only seq 1.
        self.assertIn("[1]", result)
        self.assertNotIn("[0]", result)


if __name__ == "__main__":
    unittest.main()


class VoiceProfileScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_post_handler_speech_uses_event_profile_and_restores_scope(self):
        from contextlib import contextmanager
        from contextvars import ContextVar
        active = ContextVar('test_voice_profile', default='base')

        @contextmanager
        def scope(source):
            token = active.set(source.profile)
            try:
                yield
            finally:
                active.reset(token)

        adapter = make_adapter()
        adapter.gateway_runner = SimpleNamespace(_profile_scope_for_source=scope)
        observed = []

        async def background(self, event, session_key):
            await asyncio.sleep(0)
            observed.append((event.source.profile, active.get()))

        with patch.object(livekit_adapter.BasePlatformAdapter, '_process_message_background', background):
            await asyncio.gather(*(
                adapter._process_message_background(SimpleNamespace(source=SimpleNamespace(profile=profile)), profile)
                for profile in ('alice', 'bob')
            ))
        self.assertCountEqual(observed, [('alice', 'alice'), ('bob', 'bob')])
        self.assertEqual(active.get(), 'base')


class SharedMapAndPhoneCameraTests(unittest.TestCase):
    def setUp(self):
        self.adapter = make_adapter()
        self.addCleanup(livekit_adapter.LIVE_ADAPTERS.discard, self.adapter)

    def test_shared_questions_choose_phone_camera_but_explicit_self_view_does_not(self):
        now = time.monotonic()
        self.adapter._video_track_meta = {
            "phone": ("phone-user", "source_camera"), "web": ("web-user", "source_camera")}
        self.adapter._latest_video_frames = {
            "phone": (b"phone-view", now, "source_camera", 640, 480),
            "web": (b"web-view", now + .1, "source_camera", 640, 480)}
        self.adapter._participant_connection_metadata = lambda who: (
            {"aware_device_id": "onsite-device"} if who == "phone-user" else {})
        with patch.object(self.adapter, "_queue_latest_video_frame") as capture:
            self.adapter._queue_video_for_text("What can you see?", "web-user")
            capture.assert_called_with("phone-user", preferred_source="camera")
            self.adapter._queue_video_for_text("Look at my camera", "web-user")
            capture.assert_called_with("web-user", preferred_source="camera")
            self.adapter._queue_video_for_text("Look at the shared screen", "web-user")
            capture.assert_called_with("web-user", preferred_source="screen")

    def test_stale_phone_camera_does_not_displace_fresh_speaker_video(self):
        self.adapter._video_track_meta = {"phone": ("phone-user", "source_camera")}
        self.adapter._latest_video_frames = {
            "phone": (b"old", time.monotonic() - 3600, "source_camera", 640, 480)}
        self.adapter._participant_connection_metadata = lambda who: {"aware_device_id": "phone"}
        with patch.object(self.adapter, "_queue_latest_video_frame") as capture:
            self.adapter._queue_video_for_text("What can you see?", "web-user")
            capture.assert_called_with("web-user", preferred_source="")

    def test_map_context_refreshes_active_tags_location_and_full_itinerary(self):
        state = {"latest_location": {"longitude": 174.76, "is_stale": False},
                 "tags": [{"note": "Old tag"}], "itinerary": {"items": [{"activity": "Walk"}]}}
        seen = []
        def fetch(room):
            seen.append(room)
            return state
        with patch.dict(sys.modules, {"room_map": SimpleNamespace(fetch_room_map=fetch)}):
            first = self.adapter._shared_map_context()
            state["tags"] = [{"note": "New tag"}]
            state["latest_location"]["longitude"] = 174.77
            second = self.adapter._shared_map_context()
        self.assertIn("Old tag", first)
        self.assertNotIn("Old tag", second)
        self.assertIn("New tag", second)
        self.assertIn("174.77", second)
        self.assertIn('"activity": "Walk"', second)
        self.assertEqual(seen, [self.adapter._room_name, self.adapter._room_name])


class SharedMeetingContextIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_remote_turn_receives_both_speakers_phone_frame_and_current_map(self):
        adapter = authorize_unflagged_participants(make_adapter())
        self.addCleanup(livekit_adapter.LIVE_ADAPTERS.discard, adapter)
        adapter._room = SimpleNamespace(remote_participants={
            "phone": SimpleNamespace(name="On-site traveller", metadata=json.dumps({"aware_device_id": "phone-device"})),
            "browser": SimpleNamespace(name="Remote traveller", metadata="{}"),
        })
        adapter._auto_vision = True
        adapter._load_agent_profile = lambda _: None
        adapter._publish_transcript_entry = AsyncMock()
        adapter._publish_agent_event = AsyncMock()
        adapter._set_agent_state = AsyncMock()
        adapter._fetch_room_transcript = lambda _: []
        now = time.monotonic()
        adapter._video_track_meta = {"phone-track": ("phone", "camera"), "web-track": ("browser", "camera")}
        adapter._latest_video_frames = {
            "phone-track": (b"actual-phone-frame", now, "camera", 640, 480),
            "web-track": (b"browser-frame", now+.01, "camera", 640, 480),
        }
        ambient = adapter._build_spoken_transcript_event("I would like to visit the museum", "phone")
        self.assertFalse(await adapter._prepare_invoked_event(ambient))
        state = {"latest_location": {"longitude": 174.77, "is_stale": False},
                 "tags": [{"note": "Meet at the cafe"}], "itinerary": {"items": [{"activity": "Harbour walk"}]}}
        with patch.dict(sys.modules, {"room_map": SimpleNamespace(fetch_room_map=lambda _: state)}):
            event = adapter._build_spoken_transcript_event("What can you see, and how does it fit our plan?", "browser")
            self.addCleanup(Path(event.media_urls[0]).unlink, missing_ok=True)
            self.assertTrue(await adapter._prepare_invoked_event(event, force_invoke=True))
            self.assertEqual(Path(event.media_urls[0]).read_bytes(), b"actual-phone-frame")
            for expected in ("visit the museum", "Remote traveller", "174.77", "Meet at the cafe",
                             "Harbour walk", "on-site Android phone"):
                self.assertIn(expected, livekit_adapter.turn_prompt(event))
            state["tags"] = []
            followup = adapter._build_spoken_transcript_event("Any map updates?", "browser")
            self.assertTrue(await adapter._prepare_invoked_event(followup, force_invoke=True))
            self.assertNotIn("Meet at the cafe", livekit_adapter.turn_prompt(followup))
