import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

spec = importlib.util.spec_from_file_location(
    "hermes_livekit_plugin_test",
    PLUGIN_ROOT / "__init__.py",
    submodule_search_locations=[str(PLUGIN_ROOT)],
)
plugin = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)


class PluginHookTests(unittest.IsolatedAsyncioTestCase):
    def test_only_process_home_can_create_room_transport(self):
        from hermes_constants import get_process_hermes_home, set_hermes_home_override, reset_hermes_home_override
        home = get_process_hermes_home()
        with patch.object(plugin, "MultiRoomLiveKitAdapter") as factory:
            token = set_hermes_home_override(home / "profiles" / "john")
            try:
                self.assertIsNone(plugin._create_livekit_adapter(Mock()))
                factory.assert_not_called()
            finally:
                reset_hermes_home_override(token)
            token = set_hermes_home_override(home)
            try:
                config = Mock()
                self.assertIs(plugin._create_livekit_adapter(config), factory.return_value)
                factory.assert_called_once_with(config)
            finally:
                reset_hermes_home_override(token)

    def test_platform_hint_requires_database_context_independent_of_soul(self):
        self.assertIn("independent of SOUL", plugin._LIVEKIT_PLATFORM_HINT)
        self.assertIn("For explicit location or time questions", plugin._LIVEKIT_PLATFORM_HINT)
        self.assertIn("MCP servers", plugin._LIVEKIT_PLATFORM_HINT)
        self.assertIn("/no_think", plugin._LIVEKIT_PLATFORM_HINT)
        # Before lookups the likely answer is spoken, and confirmed afterwards without repeating it.
        self.assertIn("one\nsentence of under fifteen words: your likely answer or pick", plugin._LIVEKIT_PLATFORM_HINT)
        self.assertIn("After the lookups do not say the pick again", plugin._LIVEKIT_PLATFORM_HINT)
        # The sentence arrives late when its step holds several tool calls.
        self.assertIn("Make\nexactly one tool call in that first step", plugin._LIVEKIT_PLATFORM_HINT)
        self.assertNotIn("Make independent lookups together in one step", plugin._LIVEKIT_PLATFORM_HINT)
        # A spoken request is not held up by page reads or code unless the speaker asks for depth.
        self.assertIn("Keep a spoken request to quick lookups", plugin._LIVEKIT_PLATFORM_HINT)
        self.assertIn("unless the speaker asks you to check carefully, research or plan", plugin._LIVEKIT_PLATFORM_HINT)
        # A short opening sentence is synthesized sooner than a long one.
        self.assertIn("Open a spoken answer with a\ncomplete sentence of two to six words", plugin._LIVEKIT_PLATFORM_HINT)
        self.assertIn('search_destination_knowledge needs only {"query": "..."}', plugin._LIVEKIT_PLATFORM_HINT)
        import destination_knowledge
        knowledge = Mock()
        destination_knowledge.register_tools(knowledge)
        self.assertEqual(knowledge.register_tool.call_args.kwargs["schema"]["parameters"]["required"], ["query"])
        self.assertNotIn("Aotearoa New Zealand", plugin._LIVEKIT_PLATFORM_HINT)
        self.assertNotIn("Never end a turn", plugin._LIVEKIT_PLATFORM_HINT)

    def test_register_exposes_bundled_skill_read_only(self):
        context = Mock()

        plugin.register(context)

        context.register_skill.assert_called_once_with(
            "mira-new-zealand-tourism", plugin._TOURISM_SKILL_PATH
        )
        context.register_platform.assert_called_once()
        # Read and write capabilities register independently of any SOUL file.
        registered_tool_names = [
            call.kwargs.get("name", call.args[0] if call.args else None)
            for call in context.register_tool.call_args_list
        ]
        self.assertEqual(
            registered_tool_names,
            [
                "get_itinerary_workspace",
                "save_itinerary_draft",
                "confirm_itinerary_draft",
                "add_confirmed_place_to_itinerary",
                "get_local_events",
                "get_confirmed_itinerary",
                "get_traveller_location",
                "get_meeting_transcript",
                "search_destination_knowledge",
                "search_event_sources",
                "inspect_event_source",
                "publish_event_sources",
                "fail_event_research",
            ],
        )
        import yaml
        declared = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text())["provides_tools"]
        self.assertEqual(set(declared), set(registered_tool_names))
        hook_names = [call.args[0] for call in context.register_hook.call_args_list]
        self.assertEqual(
            hook_names,
            ["on_stream_delta", "pre_tool_call", "post_api_request", "on_session_finalize"],
        )
        self.assertEqual(
            [call.args for call in context.register_middleware.call_args_list],
            [("llm_request", plugin._qwen_realtime_request_middleware),
             ("llm_request", plugin._voice_first_response_middleware)],
        )

    def test_first_voice_model_call_uses_light_reasoning_and_tool_steps_keep_the_configured_effort(self):
        adapter = SimpleNamespace(first_response_effort=lambda: "low")
        turn = SimpleNamespace(text="Where should I have lunch nearby?")
        request = {"model": "gpt-6-sol", "reasoning": {"effort": "medium", "summary": "auto"}}
        room, active = plugin.active_room.set(adapter), plugin.active_turn.set(turn)
        try:
            first = plugin._voice_first_response_middleware(
                platform="livekit", request=request, api_call_count=1)
            self.assertEqual(first["request"]["reasoning"], {"effort": "low", "summary": "auto"})
            self.assertEqual(request["reasoning"]["effort"], "medium")
            # After a lookup the turn is still conversation; other tools restore the configured effort.
            def after(tool):
                return plugin._voice_first_response_middleware(platform="livekit", api_call_count=2, request={
                    **request, "input": [{"role": "user", "content": "lunch?"},
                                         {"type": "function_call", "name": tool, "arguments": "{}"}]})
            self.assertEqual(after("search_destination_knowledge")["request"]["reasoning"]["effort"], "low")
            self.assertIsNone(after("save_itinerary_draft"))
            self.assertIsNone(plugin._voice_first_response_middleware(
                platform="livekit", request=request, api_call_count=2))
            self.assertIsNone(plugin._voice_first_response_middleware(
                platform="discord", request=request, api_call_count=1))
            turn.text = "Take your time and plan a detailed itinerary for tomorrow."
            self.assertIsNone(plugin._voice_first_response_middleware(
                platform="livekit", request=request, api_call_count=1))
            turn.text, turn._livekit_text_only = "Where should I have lunch nearby?", True
            self.assertIsNone(plugin._voice_first_response_middleware(
                platform="livekit", request=request, api_call_count=1))
            # Reasoning is switched off where the model's route is known to accept that.
            turn._livekit_text_only = False
            adapter.first_response_effort = lambda: "none"
            def sent(**route):
                return plugin._voice_first_response_middleware(
                    platform="livekit", request=request, api_call_count=1, **route)["request"]["reasoning"]
            self.assertEqual(sent(provider="openai-codex", model="gpt-6-sol"), {"effort": "none"})
            self.assertEqual(sent(provider="openai-codex", model="gpt-6.1-sol"), {"effort": "low", "summary": "auto"})
            self.assertEqual(sent(provider="openrouter", model="gpt-6-sol"), {"effort": "low", "summary": "auto"})
            adapter.first_response_effort = lambda: "low"
            turn._livekit_text_only = True
            # The destination search is callable without a describe step, in typed turns too.
            bridged = {**request, "tools": [
                {"type": "function", "name": "tool_search", "description": "Tools:\n- search_destination_knowledge: places"},
                {"type": "function", "name": "tool_describe", "description": "Load schemas."},
                {"type": "function", "name": "tool_call", "description": "Invoke."}]}
            typed = plugin._voice_first_response_middleware(platform="livekit", request=bridged, api_call_count=1)
            self.assertEqual(typed["reason"], "livekit_known_tool_arguments")
            self.assertEqual(typed["request"]["reasoning"]["effort"], "medium")
            self.assertIn('search_destination_knowledge {"query":', typed["request"]["tools"][1]["description"])
            turn._livekit_text_only = False
            spoken = plugin._voice_first_response_middleware(platform="livekit", request=bridged, api_call_count=1)
            self.assertEqual(spoken["reason"], "livekit_known_tool_arguments+livekit_voice_first_response_effort")
            self.assertEqual(spoken["request"]["reasoning"]["effort"], "low")
            self.assertIn("without describing them", spoken["request"]["tools"][1]["description"])
        finally:
            plugin.active_turn.reset(active)
            plugin.active_room.reset(room)

    def test_stream_text_reaches_only_the_active_livekit_voice_turn(self):
        calls = []
        adapter = SimpleNamespace(schedule_reply_text=lambda *args: calls.append(args))
        turn = SimpleNamespace()
        plugin._on_stream_delta_hook(surface="livekit", kind="text", delta="Hello.", iteration=1)
        room, active = plugin.active_room.set(adapter), plugin.active_turn.set(turn)
        try:
            plugin._on_stream_delta_hook(surface="livekit", kind="reasoning", delta="hidden", iteration=1)
            plugin._on_stream_delta_hook(surface="discord", kind="text", delta="Hello.", iteration=1)
            plugin._on_stream_delta_hook(surface="livekit", kind="text", delta="Hello.", iteration=2)
        finally:
            plugin.active_turn.reset(active)
            plugin.active_room.reset(room)
        self.assertEqual(calls, [(turn, 2, "Hello.")])

    def test_qwen_livekit_request_middleware_sets_native_nonthinking_flag(self):
        request = {
            "messages": [{"role": "user", "content": "recommend lunch"}],
            "extra_body": {"preserved": True},
        }

        result = plugin._qwen_realtime_request_middleware(
            platform="livekit",
            model="OptimizeLLM/Qwen3-VL-30B-A3B-Thinking-NVFP4",
            request=request,
        )

        self.assertIsNotNone(result)
        self.assertEqual(
            result["request"]["extra_body"],
            {"preserved": True, "enable_thinking": False},
        )
        self.assertEqual(
            result["request"]["messages"][-1]["content"],
            "recommend lunch\n\n/no_think",
        )
        self.assertEqual(request["messages"][-1]["content"], "recommend lunch")
        self.assertEqual(request["extra_body"], {"preserved": True})

    def test_qwen_request_middleware_is_livekit_and_model_scoped(self):
        request = {"messages": []}
        self.assertIsNone(
            plugin._qwen_realtime_request_middleware(
                platform="discord", model="Qwen3", request=request
            )
        )
        self.assertIsNone(
            plugin._qwen_realtime_request_middleware(
                platform="livekit", model="gpt-5", request=request
            )
        )

    def test_plugin_defines_no_automatic_model_turn_orchestration(self):
        self.assertFalse(hasattr(plugin, "_on_pre_llm_account_context"))
        self.assertFalse(hasattr(plugin, "_on_pre_llm_live_trip_context"))
        self.assertFalse(hasattr(plugin, "_on_post_llm_account_turn"))

    def test_qwen_text_tool_decision_is_normalized_before_dispatch(self):
        response = SimpleNamespace(
            content=(
                '<tool_call>{"name":"get_confirmed_itinerary",'
                '"arguments":{"mira_account_id":"acct-1"}}'
                "</tool_call>"
            ),
            tool_calls=None,
            finish_reason="stop",
        )

        plugin._on_post_api_request_hook(
            platform="livekit",
            model="OptimizeLLM/Qwen3-VL-30B-A3B-Thinking-NVFP4",
            assistant_message=response,
        )

        self.assertIsNone(response.content)
        self.assertEqual(response.finish_reason, "tool_calls")
        self.assertEqual(len(response.tool_calls), 1)
        self.assertEqual(
            response.tool_calls[0].function.name, "get_confirmed_itinerary"
        )
        self.assertEqual(
            json.loads(response.tool_calls[0].function.arguments),
            {"mira_account_id": "acct-1"},
        )

    def test_qwen_tool_normalizer_is_platform_and_format_scoped(self):
        malformed = SimpleNamespace(
            content="<tool_call>not-json</tool_call>",
            tool_calls=None,
            finish_reason="stop",
        )
        plugin._on_post_api_request_hook(
            platform="livekit",
            model="Qwen3",
            assistant_message=malformed,
        )
        self.assertIsNone(malformed.tool_calls)

        cli_response = SimpleNamespace(
            content=(
                '<tool_call>{"name":"get_confirmed_itinerary",'
                '"arguments":{"mira_account_id":"acct-1"}}</tool_call>'
            ),
            tool_calls=None,
            finish_reason="stop",
        )
        plugin._on_post_api_request_hook(
            platform="cli", model="Qwen3", assistant_message=cli_response
        )
        self.assertIsNone(cli_response.tool_calls)

    @patch.dict(
        "os.environ",
        {
            "LIVEKIT_URL": "wss://livekit.example.test",
            "LIVEKIT_API_KEY": "key",
            "LIVEKIT_API_SECRET": "secret",
            "LIVEKIT_AGENT_NAME": "Environment fallback",
        },
        clear=False,
    )
    def test_env_enablement_does_not_override_portal_agent_name(self):
        seed = plugin._env_enablement()

        self.assertIsNotNone(seed)
        self.assertNotIn("agent_name", seed)

    async def test_tool_hook_is_thread_safe_and_scoped_to_the_originating_room(self):
        import asyncio
        from unittest.mock import AsyncMock
        from test_adapter import make_adapter, livekit_adapter
        worker = make_adapter({"acknowledgements": {"enabled": True}})
        unrelated = make_adapter()
        worker._running = True
        worker._room = object()
        worker._arm_tool_acknowledgement()
        token = plugin.active_room.set(worker)
        try:
            with patch.object(worker, "send", AsyncMock()) as send, \
                    patch.object(unrelated, "send", AsyncMock()) as other:
                await asyncio.to_thread(plugin._on_pre_tool_call_hook,
                                        session_id="session", tool_call_id="call")
                await asyncio.sleep(0)
                await asyncio.gather(*list(worker._tool_ack_tasks))
                send.assert_awaited_once()
                other.assert_not_awaited()
                self.assertEqual(worker._tool_ack_session_id, "session")
        finally:
            plugin.active_room.reset(token)
            livekit_adapter.LIVE_ADAPTERS.discard(worker)
            livekit_adapter.LIVE_ADAPTERS.discard(unrelated)

if __name__ == "__main__":
    unittest.main()
