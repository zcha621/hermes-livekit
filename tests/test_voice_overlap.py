"""Exercise the runner handoff with deterministic PCM and no network or GPU."""
import asyncio
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from test_adapter import livekit_adapter as mod, make_adapter


OPENING = "The coastal walk fits before your museum booking."
REST = ("With the time you have left, I would take the short loop and leave a little "
        "extra time for the return trip through town.")
FULL = OPENING + " " + REST


class SpeechOverlapTests(IsolatedAsyncioTestCase):
    def setUp(self):
        worker = self.worker = make_adapter()
        self.addCleanup(mod.LIVE_ADAPTERS.discard, worker)
        worker._room = SimpleNamespace()
        worker._audio_source = SimpleNamespace(capture_frame=AsyncMock(), wait_for_playout=AsyncMock())
        worker._ensure_connected_for_playback = AsyncMock()
        worker._record_agent_transcript = AsyncMock()
        worker._set_agent_state = AsyncMock(return_value=1)
        worker._finish_state_if_current = AsyncMock()
        worker._publish_agent_event = AsyncMock()
        self.event = SimpleNamespace(source=SimpleNamespace(platform="livekit", chat_id="test-room"))
        self.synthetic = self.enterContext(patch.object(mod, "_uses_kokoro", return_value=True))
        self.received = []
        async def original(event, text):
            self.received.append(text)
            return await worker.play_tts("test-room", "opening.mp3")
        self.runner = SimpleNamespace(_send_voice_reply=original)
        mod._install_runner_voice_preparation(self.runner)
        self.enterContext(patch.object(worker, "_decode_audio_to_pcm", return_value=b"\0"*1920))

    async def invoke(self, text=FULL):
        token = mod.active_room.set(self.worker)
        try:
            return await self.runner._send_voice_reply(self.event, text)
        finally:
            mod.active_room.reset(token)

    async def test_first_frame_before_remaining_audio_and_single_speaking_session(self):
        release = threading.Event()
        paths = []
        def synthesize(*, text, output_path):
            if not release.wait(2):
                return json.dumps({"success": False})
            paths.append((text, Path(output_path)))
            Path(output_path).write_bytes(b"fake")
            return json.dumps({"success": True})
        self.worker._audio_source.capture_frame.side_effect = lambda frame: release.set()
        with patch.dict(sys.modules, {"tools.tts_tool": SimpleNamespace(text_to_speech_tool=synthesize)}):
            result = await self.invoke("<think>private</think>" + FULL)
        self.assertTrue(result.success)
        self.assertEqual(self.received, [OPENING])
        self.assertEqual([pair[0] for pair in paths], [REST])
        self.assertFalse(paths[0][1].exists())
        self.assertEqual(self.worker._audio_source.capture_frame.await_count, 2)
        self.worker._audio_source.wait_for_playout.assert_awaited_once()
        self.worker._set_agent_state.assert_awaited_once_with("speaking", force=True)
        self.assertEqual([call.args[0] for call in self.worker._record_agent_transcript.await_args_list],
                         [OPENING, REST])
        self.assertIsNone(mod._runner_voice_script.get())

    async def test_barge_in_while_waiting_does_not_play_remaining_audio(self):
        release = threading.Event()
        first = asyncio.Event()
        self.worker._audio_source.capture_frame.side_effect = lambda frame: first.set()
        try:
            with patch.object(self.worker, "_synthesize_continuation", side_effect=lambda _: release.wait(2)):
                task = asyncio.create_task(self.invoke())
                await asyncio.wait_for(first.wait(), 1)
                self.worker._interrupt_playback("owner", explicit=True)
                await asyncio.wait_for(task, 1)
        finally:
            release.set()
        self.worker._audio_source.capture_frame.assert_awaited_once()
        self.worker._record_agent_transcript.assert_awaited_once_with(OPENING, kind="speech")

    async def test_privacy_change_drops_continuation(self):
        self.worker._audio_source.capture_frame.side_effect = lambda frame: self.worker._privacy.change(False)
        with patch.object(self.worker, "_synthesize_continuation", return_value=b"\0"*1920):
            await self.invoke()
        self.worker._audio_source.capture_frame.assert_awaited_once()

    async def test_short_or_other_provider_stays_whole_and_typed_turn_stays_silent(self):
        with patch.object(self.worker, "_synthesize_continuation") as synthesize:
            await self.invoke(OPENING)
            self.synthetic.return_value = False
            await self.invoke()
            self.event._livekit_text_only = True
            await self.invoke()
            synthesize.assert_not_called()
        self.assertEqual(self.received, [OPENING, FULL])

    def test_decimal_and_abbreviation_do_not_split(self):
        script = "We could take the shorter path all the way past Mt. Eden and then walk another 1.5 km " + REST
        self.assertEqual(mod._speech_parts(script), (script, ""))
