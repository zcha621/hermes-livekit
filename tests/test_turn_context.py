"""A turn's live meeting context travels with the model request, not in the system prompt."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

# test_adapter makes Hermes and the plugin importable, in that order.
from test_adapter import livekit_adapter, make_adapter
from test_plugin_hooks import plugin

import runtime_context  # noqa: E402
import speech_stream  # noqa: E402

CONTEXT = "LiveKit meeting context: the current speaker is Ana."


def user(text):
    return {"role": "user", "content": [{"type": "input_text", "text": text}]}


def developer_texts(request):
    return [speech_stream._message_text(item) for item in request["input"] if item.get("role") == "developer"]


class LiveContextRequestTests(unittest.TestCase):
    def test_context_is_placed_just_before_the_newest_user_message(self):
        history = [user("Earlier question"), {"type": "message", "role": "assistant", "content": "Earlier answer"}]
        request = {"model": "m", "instructions": "System prompt", "input": [*history, user("Where next?")]}
        placed = speech_stream.live_context_request(request, CONTEXT)
        self.assertEqual(placed["input"][:2], history)
        self.assertEqual(placed["input"][2], {
            "type": "message", "role": "developer", "content": [{"type": "input_text", "text": CONTEXT}]})
        self.assertEqual(placed["input"][3], user("Where next?"))
        # The system prompt stays as it was, and so does the request that was passed in.
        self.assertEqual(placed["instructions"], "System prompt")
        self.assertEqual(len(request["input"]), 3)

    def test_later_calls_of_the_turn_keep_the_context_in_the_same_place(self):
        opening = [user("Earlier"), user("Where next?")]
        later = [*opening, {"type": "function_call", "name": "web_search", "arguments": "{}"},
                 {"type": "function_call_output", "output": "found"}]
        first = speech_stream.live_context_request({"input": opening}, CONTEXT)["input"]
        second = speech_stream.live_context_request({"input": later}, CONTEXT)["input"]
        self.assertEqual(second[:len(first)], first)

    def test_a_request_that_already_carries_the_context_is_left_alone(self):
        placed = speech_stream.live_context_request({"input": [user("Where next?")]}, CONTEXT)
        # Every profile's copy of the plugin sees the request; only the first adds the context.
        self.assertIsNone(speech_stream.live_context_request(placed, CONTEXT))

    def test_other_request_formats_get_it_at_the_end_of_their_system_prompt(self):
        place = speech_stream.live_context_request
        chat = {"messages": [{"role": "system", "content": "System prompt"}, {"role": "user", "content": "Hi"}]}
        self.assertEqual(place(chat, CONTEXT)["messages"],
                         [{"role": "system", "content": f"System prompt\n\n{CONTEXT}"}, {"role": "user", "content": "Hi"}])
        self.assertIsNone(place(place(chat, CONTEXT), CONTEXT))
        parts = {"messages": [{"role": "system", "content": [{"type": "text", "text": "System prompt"}]}]}
        self.assertEqual(place(parts, CONTEXT)["messages"][0]["content"][-1], {"type": "text", "text": CONTEXT})
        bare = {"messages": [{"role": "user", "content": "Hi"}]}
        self.assertEqual(place(bare, CONTEXT)["messages"][0], {"role": "system", "content": CONTEXT})
        blocks = {"system": [{"type": "text", "text": "System prompt"}], "messages": [{"role": "user", "content": "Hi"}]}
        placed = place(blocks, CONTEXT)
        self.assertEqual(placed["system"][-1], {"type": "text", "text": CONTEXT})
        self.assertEqual(placed["messages"], blocks["messages"])
        self.assertIsNone(place(placed, CONTEXT))
        text = {"system": "System prompt", "messages": [{"role": "user", "content": "Hi"}]}
        self.assertEqual(place(text, CONTEXT)["system"], f"System prompt\n\n{CONTEXT}")
        # A Responses request with no user message in it.
        self.assertEqual(place({"instructions": "System prompt", "input": []}, CONTEXT)["instructions"],
                         f"System prompt\n\n{CONTEXT}")

    def test_nothing_changes_without_a_context_or_a_known_format(self):
        self.assertIsNone(speech_stream.live_context_request({"input": [user("Hi")]}, "  "))
        self.assertIsNone(speech_stream.live_context_request({"prompt": "Hi"}, CONTEXT))
        self.assertIsNone(speech_stream.live_context_request(None, CONTEXT))

    def test_newest_user_text_is_read_from_either_format(self):
        self.assertEqual(speech_stream.last_user_text({"input": [user("First"), user("Second"),
                                                                {"type": "function_call", "name": "x"}]}), "Second")
        self.assertEqual(speech_stream.last_user_text({"messages": [{"role": "user", "content": "Typed"}]}), "Typed")
        self.assertEqual(speech_stream.last_user_text({"input": []}), "")


class MiddlewareContextTests(unittest.TestCase):
    def setUp(self):
        sessions = runtime_context._request_context["sessions"]
        saved = dict(sessions)
        sessions.clear()
        self.addCleanup(lambda: (sessions.clear(), sessions.update(saved)))

    def call(self, adapter, turn, request, **route):
        room, active = plugin.active_room.set(adapter), plugin.active_turn.set(turn)
        try:
            return plugin._voice_first_response_middleware(platform="livekit", request=request, **route)
        finally:
            plugin.active_turn.reset(active)
            plugin.active_room.reset(room)

    def test_each_model_request_of_a_turn_carries_its_live_context(self):
        turn = SimpleNamespace(text="Where next?", _livekit_live_context=CONTEXT, _livekit_text_only=True)
        adapter = SimpleNamespace(first_response_effort=lambda: "")
        result = self.call(adapter, turn, {"input": [user("Where next?")]}, session_id="s1", api_call_count=1)
        self.assertEqual(developer_texts(result["request"]), [CONTEXT])
        self.assertIn("livekit_live_context", result["reason"])
        # A turn whose context is still in its channel prompt is sent as it is.
        plain = SimpleNamespace(text="Where next?", _livekit_text_only=True)
        self.assertIsNone(self.call(adapter, plain, {"input": [user("Where next?")]}, session_id="s2"))
        self.assertIsNone(plugin._voice_first_response_middleware(
            platform="discord", request={"input": [user("Where next?")]}, session_id="s1"))

    def test_the_log_names_the_part_of_a_request_that_stopped_repeating(self):
        plugin._REQUEST_PARTS.clear()
        self.addCleanup(plugin._REQUEST_PARTS.clear)
        turn = SimpleNamespace(text="Where next?", _livekit_text_only=True)
        adapter = SimpleNamespace(first_response_effort=lambda: "")
        tools = [{"type": "function", "name": "search", "description": "Search."}]

        def send(instructions, items, session="s9"):
            self.call(adapter, turn, {"instructions": instructions, "tools": tools, "input": items},
                      session_id=session, api_call_count=1)

        with self.assertNoLogs("gateway.platforms.livekit", level="INFO"):
            send("You are Sarah.\n\nIt is 10:00.", [user("Where next?")])
            # A request that only grows repeats the one before it.
            send("You are Sarah.\n\nIt is 10:00.", [user("Where next?"), user("And then?")])
            send("Another conversation.", [user("Hello")], session="s10")
        with self.assertLogs("gateway.platforms.livekit", level="INFO") as logs:
            send("You are Sarah.\n\nIt is 10:01.", [user("Where next?"), user("And then?"), user("More?")])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("instructions paragraph 2 (2 of 6 parts): 'It is 10:01.'", logs.output[0])
        self.assertNotIn("tool", logs.output[0])
        # The live context moves to the newest message on every turn; that is not reported.
        moving = SimpleNamespace(text="Where next?", _livekit_live_context=CONTEXT, _livekit_text_only=True)
        with self.assertNoLogs("gateway.platforms.livekit", level="INFO"):
            for items in ([user("One")], [user("One"), user("Two")], [user("One"), user("Two"), user("Three")]):
                result = self.call(adapter, moving, {"instructions": "You are Sarah.", "input": items},
                                   session_id="s11", api_call_count=1)
                self.assertEqual(developer_texts(result["request"]), [CONTEXT])

    def test_request_parts_follow_the_request(self):
        parts = speech_stream.request_parts({
            "instructions": "One.\n\nTwo.", "tools": [{"name": "search"}, {"function": {"name": "walk"}}],
            "input": [user("Hi")]})
        self.assertEqual([name for name, _, _ in parts],
                         ["instructions paragraph 1", "instructions paragraph 2", "tool search", "tool walk", "input item 1"])
        moved = speech_stream.request_parts({"instructions": "One.\n\nTwo.", "tools": [{"name": "walk"}, {"name": "search"}],
                                             "input": [user("Hello"), user("Hi")]})
        self.assertEqual(speech_stream.changed_request_parts(parts, moved), [
            "tool walk (3 of 6 parts, was 'tool search'): '{\"name\": \"walk\"}'",
            "input item 1 (5 of 6 parts): " + repr(parts and moved[4][2]),
        ])
        self.assertEqual(speech_stream.request_parts(None), [])
        self.assertEqual(speech_stream.changed_request_parts(parts, parts + [("input item 2", "x", "y")]), [])

    def test_a_spoken_turn_may_ask_for_the_faster_tier_on_its_conversational_calls(self):
        ask = speech_stream.service_tier_request
        opening = {"input": [user("Where next?")]}
        self.assertEqual(ask(opening, "priority", provider="openai-codex", api_call_count=1)["service_tier"], "priority")
        self.assertNotIn("service_tier", opening)
        looked_up = {"input": [user("Where next?"), {"type": "function_call", "name": "web_search", "arguments": "{}"},
                               {"type": "function_call_output", "output": "found"}]}
        self.assertIsNotNone(ask(looked_up, "priority", provider="openai-codex", api_call_count=2))
        worked = {"input": [user("Plan it"), {"type": "function_call", "name": "execute_code", "arguments": "{}"},
                            {"type": "function_call_output", "output": "done"}]}
        self.assertIsNone(ask(worked, "priority", provider="openai-codex", api_call_count=2))
        # Off, unknown tiers, other providers and formats, and a tier that is already set.
        self.assertIsNone(ask(opening, "", provider="openai-codex", api_call_count=1))
        self.assertIsNone(ask(opening, "turbo", provider="openai-codex", api_call_count=1))
        self.assertIsNone(ask(opening, "priority", provider="custom", api_call_count=1))
        self.assertIsNone(ask({"messages": [user("Hi")]}, "priority", provider="openai-codex", api_call_count=1))
        self.assertIsNone(ask({**opening, "service_tier": "flex"}, "priority", provider="openai-codex", api_call_count=1))

        spoken = SimpleNamespace(text="Where next?", _livekit_text_only=False)
        typed = SimpleNamespace(text="Where next?", _livekit_text_only=True)
        adapter = SimpleNamespace(first_response_effort=lambda: "", voice_service_tier=lambda: "priority")
        result = self.call(adapter, spoken, opening, session_id="s20", api_call_count=1, provider="openai-codex")
        self.assertEqual(result["request"]["service_tier"], "priority")
        self.assertIn("livekit_voice_service_tier", result["reason"])
        self.assertIsNone(self.call(adapter, typed, opening, session_id="s21", api_call_count=1, provider="openai-codex"))
        quiet = SimpleNamespace(first_response_effort=lambda: "", voice_service_tier=lambda: "")
        self.assertIsNone(self.call(quiet, spoken, opening, session_id="s22", api_call_count=1, provider="openai-codex"))

    def test_the_room_chooses_the_context_from_the_newest_user_message(self):
        seen = []
        adapter = SimpleNamespace(first_response_effort=lambda: "",
                                  live_context_for=lambda turn, text: seen.append(text) or "Context of the queued message")
        turn = SimpleNamespace(text="First question", _livekit_live_context=CONTEXT, _livekit_text_only=True)
        result = self.call(adapter, turn, {"input": [user("First question"), user("Queued question")]}, session_id="s1")
        self.assertEqual(seen, ["Queued question"])
        self.assertEqual(developer_texts(result["request"]), ["Context of the queued message"])

    def test_a_turn_hermes_starts_itself_keeps_the_last_context_of_its_session(self):
        turn = SimpleNamespace(text="Where next?", _livekit_live_context=CONTEXT, _livekit_text_only=True)
        self.call(SimpleNamespace(first_response_effort=lambda: ""), turn, {"input": [user("Where next?")]}, session_id="s1")
        internal = plugin._voice_first_response_middleware(
            platform="livekit", request={"input": [user("A background task finished.")]}, session_id="s1")
        self.assertEqual(developer_texts(internal["request"]), [CONTEXT])
        self.assertEqual(internal["reason"], "livekit_live_context")
        self.assertIsNone(plugin._voice_first_response_middleware(
            platform="livekit", request={"input": [user("A background task finished.")]}, session_id="another"))

    def test_only_a_bounded_number_of_sessions_is_remembered(self):
        for number in range(runtime_context.SESSION_CONTEXTS_MAX + 5):
            runtime_context.remember_session_context(f"s{number}", CONTEXT)
        self.assertEqual(len(runtime_context._request_context["sessions"]), runtime_context.SESSION_CONTEXTS_MAX)
        self.assertEqual(runtime_context.session_context("s0"), "")
        self.assertEqual(runtime_context.session_context(f"s{runtime_context.SESSION_CONTEXTS_MAX + 4}"), CONTEXT)

    def test_registering_the_middleware_announces_that_requests_carry_context(self):
        ready = runtime_context.request_context_ready()
        self.addCleanup(runtime_context.set_request_context_ready, ready)
        runtime_context.set_request_context_ready(False)
        context = Mock()
        context.register_middleware.side_effect = RuntimeError("this Hermes has no request middleware")
        plugin.register(context)
        self.assertFalse(runtime_context.request_context_ready())
        plugin.register(Mock())
        self.assertTrue(runtime_context.request_context_ready())


class AdapterContextTests(unittest.IsolatedAsyncioTestCase):
    PROFILE = {"display_name": "John", "invocation_keyterms": ("John",),
               "system_prompt": "You are John, a Rotorua guide.", "is_active": True}

    def adapter(self, extra=None):
        adapter = make_adapter(extra)
        adapter._room_name = "test-room"
        adapter._room = SimpleNamespace(remote_participants={},
                                        local_participant=SimpleNamespace(set_attributes=AsyncMock()))
        return adapter

    async def prepare(self, adapter, text, *, transcript, ready=True):
        event = livekit_adapter.MessageEvent(
            text=text, message_type=livekit_adapter.MessageType.TEXT,
            source=SimpleNamespace(user_id="speaker-1", user_name=None, chat_type="group"))
        with (
            patch.object(livekit_adapter, "request_context_ready", return_value=ready),
            patch.object(adapter, "_participant_connection_metadata",
                         return_value={"mira_agent_uuid": "u-1", "can_bring_agent": "true"}),
            patch.object(adapter, "_load_agent_profile", return_value=self.PROFILE),
            patch.object(adapter, "_participant_display_name", return_value="Zhuang"),
            patch.object(adapter, "_match_keyterm", return_value=("John", text.split(", ", 1)[-1])),
            patch.object(adapter, "_append_transcript", return_value=None),
            patch.object(adapter, "_publish_transcript_entry", AsyncMock()),
            patch.object(adapter, "_publish_agent_event", AsyncMock()),
            patch.object(adapter, "_set_agent_state", AsyncMock(return_value=1)),
            patch.object(adapter, "_fetch_room_transcript", return_value=()),
            patch.object(adapter, "_merge_db_transcript_into_context", return_value=transcript),
            patch.object(adapter, "_transcript_context", return_value=transcript),
            patch.object(adapter, "_mcp_identifier_context", return_value=""),
        ):
            self.assertTrue(await adapter._prepare_invoked_event(event))
        return event

    async def test_the_channel_prompt_stays_the_same_from_turn_to_turn(self):
        adapter = self.adapter()
        first = await self.prepare(adapter, "John, hello", transcript="Transcript: Zhuang said hello.")
        second = await self.prepare(adapter, "John, where next?", transcript="Transcript: Zhuang asked where next.")
        # Hermes rebuilds its agent when this text changes: it holds the speaker's identity only.
        self.assertEqual(first.channel_prompt, second.channel_prompt)
        self.assertIn("PERSONAL IDENTITY OVERRIDE", first.channel_prompt)
        self.assertNotIn("LiveKit meeting context", first.channel_prompt)
        self.assertIn("LiveKit meeting context: the current speaker is Zhuang", first._livekit_live_context)
        # Beside the request, "silently" must not cancel the spoken lead-in before a lookup.
        context = first._livekit_live_context
        self.assertLess(context.index("Use tools silently"), context.index("The one exception, only when a spoken request needs a lookup"))
        self.assertIn("say one short sentence with your likely answer, if you have one", context)
        self.assertIn("Zhuang said hello", first._livekit_live_context)
        self.assertIn("Zhuang asked where next", second._livekit_live_context)
        self.assertNotIn("PERSONAL IDENTITY OVERRIDE", second._livekit_live_context)
        prompt = livekit_adapter.turn_prompt(second)
        self.assertLess(prompt.index("PERSONAL IDENTITY OVERRIDE"), prompt.index("LiveKit meeting context"))

    async def test_a_message_answered_inside_another_turn_gets_its_own_context(self):
        adapter = self.adapter()
        first = await self.prepare(adapter, "John, hello", transcript="Transcript: one.")
        queued = await self.prepare(adapter, "John, where next?", transcript="Transcript: two.")
        own, later = first._livekit_live_context, queued._livekit_live_context
        self.assertNotEqual(own, later)
        self.assertEqual(adapter.live_context_for(first, f"[Zhuang] {first.text}"), own)
        self.assertEqual(adapter.live_context_for(first, f"Gateway message origin: {{}}\n\n{queued.text}"), later)
        # Text the room has not seen leaves the turn with its own context.
        self.assertEqual(adapter.live_context_for(first, "A background task finished."), own)
        self.assertEqual(adapter.live_context_for(SimpleNamespace(text="x"), "unknown"), "")

    async def test_without_request_middleware_the_whole_context_stays_in_the_channel_prompt(self):
        for adapter, ready in ((self.adapter(), False), (self.adapter({"context": {"per_request": False}}), True)):
            event = await self.prepare(adapter, "John, hello", transcript="Transcript: Zhuang said hello.", ready=ready)
            self.assertFalse(hasattr(event, "_livekit_live_context"))
            self.assertTrue(event.channel_prompt.startswith("PERSONAL IDENTITY OVERRIDE"))
            self.assertIn("LiveKit meeting context: the current speaker is Zhuang", event.channel_prompt)
            self.assertIn("Zhuang said hello", event.channel_prompt)
            self.assertEqual(list(adapter._live_contexts), [])


if __name__ == "__main__":
    unittest.main()
