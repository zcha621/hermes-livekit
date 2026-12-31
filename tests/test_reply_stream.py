"""Streamed replies: sentences are spoken while the model is still writing."""
import asyncio
import contextvars
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from test_adapter import livekit_adapter as mod, make_adapter


S1 = "The coastal walk fits before your museum booking."
S2 = "With the time you have left, I would take the short loop."
S3 = "Leave a little extra time for the return trip through town."
FULL = f"{S1} {S2} {S3}"
PCM = b"\0" * 1920


class ReplyStreamTests(IsolatedAsyncioTestCase):
    def setUp(self):
        worker = self.worker = make_adapter()
        self.addCleanup(mod.LIVE_ADAPTERS.discard, worker)
        worker._room = SimpleNamespace()
        worker._running = True
        worker._audio_source = SimpleNamespace(capture_frame=AsyncMock(), wait_for_playout=AsyncMock())
        worker._ensure_connected_for_playback = AsyncMock()
        worker._record_agent_transcript = AsyncMock()
        worker._set_agent_state = AsyncMock(return_value=1)
        worker._finish_state_if_current = AsyncMock()
        worker._publish_agent_event = AsyncMock()
        worker._send_interaction = AsyncMock()
        self.event = SimpleNamespace(
            source=SimpleNamespace(platform="livekit", chat_id="test-room"), text="Where should we walk?")
        self.enterContext(patch.object(mod, "_uses_kokoro", return_value=True))
        self.enterContext(patch.object(mod, "STREAM_REPLY_IDLE_SECONDS", 0.05))
        # A pause in the stream speaks a closed sentence; these tests are about steady streams.
        self.enterContext(patch.object(mod, "STREAM_REPLY_SETTLE_SECONDS", 60))
        self.synthesized = []
        def synthesize(text):
            self.synthesized.append(text)
            return PCM
        self.synthesize = self.enterContext(
            patch.object(worker, "_synthesize_continuation", side_effect=synthesize))
        self.enterContext(patch.object(worker, "_decode_audio_to_pcm", return_value=PCM))
        self.received = []
        async def original(event, text):
            self.received.append(text)
            return await worker.play_tts("test-room", "reply.mp3")
        self.runner = SimpleNamespace(_send_voice_reply=original)
        mod._install_runner_voice_preparation(self.runner)
        for variable, value in ((mod.active_room, worker), (mod.active_turn, self.event)):
            self.addCleanup(variable.reset, variable.set(value))

    def feed(self, text, iteration=1, size=4):
        for start in range(0, len(text), size):
            self.worker.stream_reply_text(self.event, iteration, text[start:start + size])

    def transcripts(self):
        return [call.args[0] for call in self.worker._record_agent_transcript.await_args_list]

    async def spoken(self, count):
        async def wait():
            while self.worker._record_agent_transcript.await_count < count:
                await asyncio.sleep(0.005)
        await asyncio.wait_for(wait(), 2)

    async def quiet(self):
        """Wait until the current speaking session has ended."""
        reply = self.event._livekit_reply_stream
        async def wait():
            while reply.busy or reply.player is None or not reply.player.done() or self.worker._is_playing:
                await asyncio.sleep(0.005)
        await asyncio.wait_for(wait(), 2)

    async def finish(self, text=FULL):
        await self.runner._send_voice_reply(self.event, text)
        return await self.worker.send("test-room", text)

    async def test_first_sentence_is_heard_before_the_reply_is_complete(self):
        self.feed(S1 + " With the")
        await self.spoken(1)
        self.assertEqual(self.transcripts(), [S1])
        self.assertEqual(self.synthesized, [S1])
        self.worker._audio_source.capture_frame.assert_awaited_once()
        self.assertEqual(self.worker._last_spoken_source, "")

        self.feed(" time you have left, I would take the short loop. Leave a little extra time for the")
        await self.spoken(2)
        await self.finish()

        self.assertEqual(self.transcripts(), [S1, S2, S3])
        self.assertEqual(self.synthesized, [S1, S2, S3])
        self.assertEqual(self.received, [])
        self.assertEqual(self.worker._audio_source.capture_frame.await_count, 3)
        self.assertEqual({call.kwargs.get("kind") for call in self.worker._record_agent_transcript.await_args_list},
                         {"speech"})
        # The streamed speech counted as this reply: the text send adds no second copy.
        self.assertEqual(self.worker._last_spoken_source, "")
        self.assertFalse(self.worker._is_playing)

    async def test_slow_synthesis_opens_the_next_reply_with_a_phrase(self):
        worker = self.worker
        self.assertFalse(worker.slow_synthesis())             # nothing measured yet
        worker.note_synthesis(100, 0.2)
        self.assertFalse(worker.slow_synthesis())             # a fast synthesizer keeps sentences whole
        worker.note_synthesis(50, 1.3)
        worker.note_synthesis(100, 2.2)
        self.assertTrue(worker.slow_synthesis())
        long = "Try the easy waterfront stroll from the Ferry Building through the Viaduct Harbour to Wynyard Quarter."
        with patch.object(worker, "note_synthesis"):
            self.feed(long + " " + S2)
            await self.spoken(1)
            self.assertEqual(self.synthesized[0], "Try the easy waterfront stroll")
            await self.finish(long + " " + S2)
            await self.quiet()
        self.assertEqual(" ".join(self.transcripts()), long + " " + S2)
        worker._phrase_openings = False
        self.assertFalse(worker.slow_synthesis())

    async def test_slow_synthesis_cuts_a_sentence_it_could_not_finish_in_time(self):
        worker = self.worker
        worker.note_synthesis(100, 2.5)                       # 25 ms per character
        self.assertEqual(worker.passage_budget(2.0), 80)
        self.assertEqual(worker.passage_budget(0.5), mod.SLOW_PASSAGE_MIN_CHARS)
        long = ("It is an easy, roughly twenty-minute stroll, and I like how the harbour views give way "
                "to the lively bars and playgrounds of Wynyard Quarter.")
        with patch.object(worker, "note_synthesis"):
            self.feed(f"{S1} {long} And")
            await self.spoken(1)
            reply = f"{S1} {long} And that is the plan."
            await self.finish(reply)
            await self.quiet()
        passages = self.transcripts()
        self.assertEqual(passages[:2], [S1, "It is an easy, roughly twenty-minute stroll,"])
        self.assertEqual(" ".join(passages), reply)

    async def test_passages_arriving_together_share_one_speaking_session(self):
        release = asyncio.Event()
        async def hold(frame):
            await release.wait()
        self.worker._audio_source.capture_frame.side_effect = hold
        self.feed(FULL + " And")
        await self.spoken(1)
        release.set()
        await self.finish(FULL + " And then head home.")
        self.assertEqual(self.transcripts(), [S1, f"{S2} {S3}", "And then head home."])

    async def test_a_passage_is_not_much_longer_than_the_one_playing_before_it(self):
        long = "Then settle in at the gallery cafe, which is a lovely way to slow down after the waterfront walk."
        self.feed(f"{S1} {long} {long} {long} And")
        await self.spoken(1)
        reply = f"{S1} {long} {long} {long} And that is the plan."
        await self.finish(reply)
        passages = self.transcripts()
        self.assertEqual(passages[:2], [S1, long])
        self.assertEqual(" ".join(passages), reply)
        for previous, passage in zip(passages, passages[1:]):
            self.assertLessEqual(len(passage), max(mod.STREAM_PASSAGE_MIN_LIMIT, 2 * len(previous)))

    async def test_single_sentence_reply_takes_the_normal_path(self):
        self.feed("The museum opens at nine.")
        await self.finish("The museum opens at nine.")
        self.assertEqual(self.received, ["The museum opens at nine."])
        self.assertEqual(self.transcripts(), ["The museum opens at nine."])
        self.synthesize.assert_not_called()

    async def test_everything_already_spoken_closes_the_turn_without_repeating(self):
        self.feed(f"{S1} {S2} Leave")
        await self.spoken(2)
        await self.quiet()
        self.worker._set_agent_state.reset_mock()
        await self.finish(f"{S1} {S2}")
        self.assertEqual(self.transcripts(), [S1, S2])
        self.assertEqual(self.received, [])
        self.worker._set_agent_state.assert_awaited_once_with("idle", force=True)

    async def test_final_text_that_differs_is_spoken_in_full(self):
        self.feed("Let me think about the best option for you. Maybe")
        await self.spoken(1)
        final = "The harbour bridge walk is the best choice today."
        await self.finish(final)
        self.assertEqual(self.received, [final])
        self.assertEqual(self.transcripts(), ["Let me think about the best option for you.", final])

    async def test_barge_in_stops_streamed_speech_and_the_rest_stays_unspoken(self):
        self.worker._activate_invoked_turn("Hermes")
        self.worker._audio_source.clear_queue = lambda: None
        self.worker._audio_source.capture_frame.side_effect = (
            lambda frame: self.worker._interrupt_playback("owner", explicit=True))
        with patch.object(self.worker, "handle_message", AsyncMock()):
            self.feed(S1 + " With the time you have left, I would take the short loop. Leave")
            await self.spoken(1)
            await self.quiet()
            await self.finish()
        self.assertEqual(self.transcripts(), [S1])
        self.assertEqual(self.received, [])
        self.worker._audio_source.capture_frame.assert_awaited_once()

    async def test_markup_or_reasoning_leaves_the_reply_to_the_verified_path(self):
        self.feed("<think>The user wants a walk, so compare both.</think> " + FULL + " And")
        await asyncio.sleep(0.02)
        self.synthesize.assert_not_called()
        self.assertEqual(self.transcripts(), [])
        await self.finish(FULL)
        # The sanitized final reply is spoken by the normal opening-then-rest path.
        self.assertEqual(self.received, [S1])
        self.assertEqual(self.transcripts(), [S1, f"{S2} {S3}"])

    async def test_typed_turn_disabled_setting_and_closed_turn_never_stream(self):
        self.event._livekit_text_only = True
        self.feed(FULL)
        self.event._livekit_text_only = False
        self.worker._stream_speech = False
        self.feed(FULL)
        self.worker._stream_speech = True
        self.event._livekit_reply_closed = True
        self.feed(FULL)
        await asyncio.sleep(0.02)
        self.assertFalse(hasattr(self.event, "_livekit_reply_stream"))
        self.synthesize.assert_not_called()
        silent = make_adapter({"audio": {"stream_speech": False}})
        self.addCleanup(mod.LIVE_ADAPTERS.discard, silent)
        self.assertFalse(silent._stream_speech)

    async def test_update_before_a_tool_speaks_only_what_streaming_has_not(self):
        self.worker._event_loop = asyncio.get_running_loop()
        update = "That sounds like a lovely plan. Let me check the ferry times."
        self.feed(update)
        await self.spoken(1)
        self.worker.pause_reply_stream(self.event)
        with patch.object(self.worker, "_speak_conversation_update", AsyncMock()) as speak:
            await self.worker.send("test-room", update, metadata={"_interim_send": True})
            await asyncio.sleep(0)
        self.assertEqual(speak.call_args.args[0], "Let me check the ferry times.")
        self.assertEqual(self.transcripts(), ["That sounds like a lovely plan.", "Let me check the ferry times."])
        await self.quiet()

        final = "The next ferry leaves at ten past two. Shall I add it to your plan?"
        self.feed(final, iteration=2)
        await self.spoken(3)
        await self.finish(final)
        self.assertEqual(self.transcripts()[2:], ["The next ferry leaves at ten past two.",
                                                  "Shall I add it to your plan?"])
        self.assertEqual(self.received, [])

    async def test_failed_synthesis_hands_the_unspoken_rest_to_the_normal_path(self):
        self.synthesize.side_effect = [PCM, b""]
        self.feed(f"{S1} {S2} Leave")
        await self.spoken(1)
        await self.quiet()
        await self.finish()
        self.assertEqual(self.received, [f"{S2} {S3}"])
        self.assertEqual(self.transcripts(), [S1, f"{S2} {S3}"])

    async def test_other_voice_provider_does_not_stream(self):
        mod._uses_kokoro.return_value = False
        self.feed(FULL)
        await asyncio.sleep(0.02)
        await self.finish()
        self.synthesize.assert_not_called()
        self.assertEqual(self.received, [FULL])

    async def test_model_thread_delta_reaches_the_loop_with_its_turn_context(self):
        self.worker._event_loop = asyncio.get_running_loop()
        context = contextvars.copy_context()
        seen = []
        def synthesize(text):
            seen.append(mod.active_turn.get())
            return PCM
        self.synthesize.side_effect = synthesize
        for variable in (mod.active_room, mod.active_turn):
            variable.set(None)
        scheduled = await asyncio.to_thread(
            context.run, self.worker.schedule_reply_text, self.event, 1, S1 + " With")
        self.assertTrue(scheduled)
        await self.spoken(1)
        self.assertEqual(seen, [self.event])


class PausedStreamTests(IsolatedAsyncioTestCase):
    """A closed sentence is spoken when the model stops writing text after it."""

    feed, transcripts, spoken, quiet, finish = (
        ReplyStreamTests.feed, ReplyStreamTests.transcripts, ReplyStreamTests.spoken,
        ReplyStreamTests.quiet, ReplyStreamTests.finish)

    def setUp(self):
        ReplyStreamTests.setUp(self)
        self.enterContext(patch.object(mod, "STREAM_REPLY_SETTLE_SECONDS", 0.02))

    async def test_sentence_before_a_tool_call_is_spoken_while_the_model_still_writes_the_call(self):
        self.worker._event_loop = asyncio.get_running_loop()
        update = "I'll check which indoor spots are open today."
        self.feed(update)
        await self.spoken(1)
        self.assertEqual(self.transcripts(), [update])
        # The tool starts and Hermes delivers the same sentence as an interim update: not repeated.
        self.worker.pause_reply_stream(self.event)
        with patch.object(self.worker, "_speak_conversation_update", AsyncMock()) as speak:
            await self.worker.send("test-room", update, metadata={"_interim_send": True})
            await asyncio.sleep(0)
        speak.assert_not_called()
        await self.quiet()
        self.feed(FULL, iteration=2)
        await self.spoken(2)
        await self.finish(FULL)
        self.assertEqual(" ".join(self.transcripts()), f"{update} {FULL}")
        self.assertEqual(self.received, [])

    async def test_one_sentence_reply_is_spoken_when_its_text_ends(self):
        self.feed("The museum opens at nine.")
        await self.spoken(1)
        await self.finish("The museum opens at nine.")
        self.assertEqual(self.transcripts(), ["The museum opens at nine."])
        self.assertEqual(self.synthesized, ["The museum opens at nine."])
        self.assertEqual(self.received, [])

    async def test_unfinished_text_waits_for_the_rest(self):
        for text in ("The museum opens at", "Start from the car park at Mt.", "Sure."):
            with self.subTest(text):
                self.feed(text)
                await asyncio.sleep(0.1)
                self.assertEqual(self.synthesized, [])
                self.event._livekit_reply_stream.splitter.flush()

    async def test_a_tool_that_starts_first_leaves_the_sentence_to_the_interim_update(self):
        self.worker._event_loop = asyncio.get_running_loop()
        self.feed("I'll check which indoor spots are open today.")
        self.worker.pause_reply_stream(self.event)
        await asyncio.sleep(0.1)
        self.assertEqual(self.synthesized, [])


class ImmediateSynthesisReplyStreamTests(ReplyStreamTests):
    """The same behaviour when synthesis finishes before playback gets a turn."""

    def setUp(self):
        super().setUp()
        async def immediately(function, *args, **kwargs):
            return function(*args, **kwargs)
        self.enterContext(patch.object(mod.asyncio, "to_thread", immediately))


if __name__ == "__main__":
    import unittest
    unittest.main()
