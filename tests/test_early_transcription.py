"""Open-microphone utterances are transcribed while their closing silence is confirmed."""
import asyncio
import struct
import sys
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from test_adapter import livekit_adapter as mod, make_adapter


RATE = mod.SAMPLE_RATE * mod.NUM_CHANNELS * 2
POLL_INTERVAL = mod.POLL_INTERVAL  # the tests below run the loop faster
EARLY = mod.EARLY_TRANSCRIPT_SILENCE_SECONDS


def speech(seconds):
    samples = int(seconds * mod.SAMPLE_RATE * mod.NUM_CHANNELS)
    return struct.pack(f"<{samples}h", *([12000, -12000] * (samples // 2)))


def silence(seconds):
    return bytes(int(seconds * RATE) // 2 * 2)


class Clock:
    """The time module with a monotonic clock the test moves by hand."""

    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class EarlyTranscriptionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        worker = self.worker = make_adapter()
        self.addCleanup(mod.LIVE_ADAPTERS.discard, worker)
        worker._running = True
        worker._silence_threshold_seconds = 0.7
        worker._min_speech_duration_seconds = 0.3
        worker._publish_agent_event = AsyncMock()
        worker._finish_listening_state = AsyncMock()
        self.clock = Clock()
        self.enterContext(patch.object(mod, "time", self.clock))
        self.enterContext(patch.object(mod, "POLL_INTERVAL", 0.001))
        self.transcribed = []
        async def transcribe(pcm):
            self.transcribed.append(pcm)
            return {"transcript": f"utterance {len(self.transcribed)}"}
        worker._transcribe_pcm = Mock(side_effect=transcribe)
        self.finished = []
        async def process(identity, pcm, *, early=None):
            self.finished.append((pcm, await early if early else None))
        worker._process_voice_input = Mock(side_effect=process)
        self.buffer = worker._audio_buffers["owner"] = bytearray()

    async def asyncSetUp(self):
        loop = asyncio.create_task(self.worker._check_silence_loop())
        async def stop():
            self.worker._running = False
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
        self.addAsyncCleanup(stop)

    async def until(self, condition):
        async def wait():
            while not condition():
                await asyncio.sleep(0.002)
        await asyncio.wait_for(wait(), 5)

    async def say(self, seconds):
        """Speech the silence loop has heard, followed by the start of a silence."""
        self.buffer.extend(speech(seconds))
        heard = self.clock.now
        await self.until(lambda: self.worker._last_audio_time.get("owner") == heard)
        self.buffer.extend(silence(0.1))

    async def wait(self, seconds):
        self.clock.now += seconds
        await asyncio.sleep(0.02)

    async def test_transcript_is_started_during_the_closing_silence_and_reused(self):
        await self.say(1.0)
        await self.wait(EARLY - 0.1)
        self.assertEqual(self.transcribed, [])
        self.clock.now += 0.1
        await self.until(lambda: self.transcribed)
        self.assertEqual(self.finished, [])
        self.buffer.extend(silence(0.6))
        self.clock.now += 0.4
        await self.until(lambda: self.finished)
        await self.wait(1.0)
        # The utterance keeps a short tail of its closing silence.
        self.assertEqual(self.finished, [(speech(1.0) + silence(0.2), {"transcript": "utterance 1"})])
        # The early recording held all of the speech.
        self.assertEqual(self.transcribed, [speech(1.0) + silence(0.1)])
        self.assertEqual(self.worker._early_transcripts, {})

    async def test_more_speech_replaces_the_early_transcript(self):
        await self.say(1.0)
        self.clock.now += EARLY
        await self.until(lambda: self.transcribed)
        self.clock.now += 0.1
        await self.say(0.5)
        self.clock.now += EARLY
        await self.until(lambda: len(self.transcribed) == 2)
        self.buffer.extend(silence(0.6))
        self.clock.now += 0.4
        await self.until(lambda: self.finished)
        (pcm, result), = self.finished
        self.assertEqual(result, {"transcript": "utterance 2"})
        self.assertEqual(self.transcribed[1], speech(1.0) + silence(0.1) + speech(0.5) + silence(0.1))

    async def test_setting_turns_early_transcription_off(self):
        self.worker._early_transcription = False
        await self.say(1.0)
        await self.wait(0.4)
        self.buffer.extend(silence(0.6))
        self.clock.now += 0.4
        await self.until(lambda: self.finished)
        self.assertEqual((self.transcribed, self.finished), ([], [(speech(1.0) + silence(0.2), None)]))

    async def test_noise_too_short_to_be_speech_is_not_transcribed(self):
        await self.say(0.05)
        await self.wait(0.4)
        self.buffer.extend(silence(0.6))
        await self.wait(0.4)
        self.assertEqual((self.transcribed, self.finished), ([], []))

    async def test_a_one_syllable_reply_is_transcribed(self):
        await self.say(0.2)
        self.buffer.extend(silence(0.4))
        self.clock.now += EARLY
        await self.until(lambda: self.transcribed)
        self.buffer.extend(silence(0.2))
        self.clock.now += 0.4
        await self.until(lambda: self.finished)
        self.assertEqual(self.finished, [(speech(0.2) + silence(0.2), {"transcript": "utterance 1"})])

    async def test_silence_is_checked_often_enough_to_time_it(self):
        # The wait for the end of an utterance runs long by up to one check interval.
        self.assertLessEqual(POLL_INTERVAL, 0.05)
        # Shorter than this, the pause after the agent's name starts a recognition.
        self.assertGreaterEqual(EARLY, 0.5)
        self.assertLess(mod.EARLY_TRANSCRIPT_SILENCE_SECONDS, self.worker._silence_threshold_seconds)


class EarlyTranscriptChoiceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        worker = self.worker = make_adapter()
        self.addCleanup(mod.LIVE_ADAPTERS.discard, worker)
        worker._min_speech_duration_seconds = 0.3
        worker._transcribe_pcm = AsyncMock(return_value={"transcript": "early"})
        self.buffer = bytearray(speech(1.0) + silence(0.4))

    def start(self, last_time=5.0, elapsed=EARLY):
        self.worker._start_early_transcript("owner", self.buffer, last_time, elapsed)
        return self.worker._early_transcripts.get("owner", (None, None, 0, None, 0))[3]

    def take(self, last_time=5.0, buffer=None):
        buffer = self.buffer if buffer is None else buffer
        return self.worker._take_early_transcript(
            "owner", buffer, last_time, len(buffer) - int(0.7 * RATE))

    async def test_one_transcript_per_silence(self):
        self.assertIsNone(self.start(elapsed=0.2))
        task = self.start()
        self.assertIs(self.start(elapsed=0.5), task)
        self.assertIsNot(self.start(last_time=6.0), task)
        self.assertEqual(self.worker._transcribe_pcm.await_count, 0)
        await asyncio.sleep(0)
        self.assertEqual(self.worker._transcribe_pcm.await_count, 2)

    async def test_constant_noise_does_not_keep_recognition_running(self):
        first = self.start(last_time=5.0)
        second = self.start(last_time=6.0)
        self.assertIsNot(second, first)
        # Later pauses of the same utterance wait for its end.
        self.assertIs(self.start(last_time=7.0), second)
        self.assertIsNone(self.take(last_time=7.0))
        # The next utterance has its own recording.
        self.buffer = bytearray(self.buffer)
        self.assertIsNotNone(self.start(last_time=8.0))
        await asyncio.sleep(0)
        self.assertEqual(self.worker._transcribe_pcm.await_count, 3)

    async def test_recognition_in_progress_is_not_overlapped(self):
        async with self.worker._stt_lock:
            self.assertIsNone(self.start())
        self.assertIsNotNone(self.start())
        await asyncio.sleep(0)

    async def test_transcript_is_used_only_for_the_speech_it_heard(self):
        task = self.start()
        self.buffer.extend(silence(0.5))
        self.assertIs(self.take(), task)
        self.assertIsNone(self.take())                      # taken once
        self.start()
        self.assertIsNone(self.take(last_time=6.0))         # the speaker went on
        self.start()
        self.assertIsNone(self.take(buffer=bytearray(self.buffer)))  # the recording was restarted
        await asyncio.sleep(0)

    async def test_speech_the_silence_check_missed_makes_the_transcript_stale(self):
        self.start()
        self.buffer.extend(silence(0.1) + speech(0.04) + silence(0.9))
        self.assertIsNone(self.take())
        await asyncio.sleep(0)

    async def test_failed_early_transcript_is_not_reported_as_an_unhandled_error(self):
        self.worker._transcribe_pcm = AsyncMock(side_effect=RuntimeError("speech service restarted"))
        task = self.start()
        await asyncio.gather(task, return_exceptions=True)
        self.assertIsInstance(task.exception(), RuntimeError)


class EarlyTranscriptUseTests(IsolatedAsyncioTestCase):
    def setUp(self):
        worker = self.worker = make_adapter()
        self.addCleanup(mod.LIVE_ADAPTERS.discard, worker)
        worker.handle_message = AsyncMock()
        worker._build_spoken_transcript_event = Mock(side_effect=lambda text, identity: SimpleNamespace(text=text))
        self.calls = []
        def transcribe(path):
            self.calls.append(path)
            return {"transcript": "transcribed at the end"}
        module = SimpleNamespace(transcribe_audio=transcribe)
        self.enterContext(patch.dict(sys.modules, {
            "speech.transcription.transcriber": module, "tools.transcription_tools": module}))

    async def heard(self, early):
        await self.worker._process_voice_input("owner", bytes(960), early=early)
        return self.worker.handle_message.await_args.args[0].text

    async def test_early_transcript_replaces_the_final_transcription(self):
        async def ready():
            return {"transcript": "transcribed early"}
        self.assertEqual(await self.heard(asyncio.create_task(ready())), "transcribed early")
        self.assertEqual(self.calls, [])

    async def test_failed_early_transcript_falls_back_to_the_recording(self):
        async def broken():
            raise RuntimeError("speech service restarted")
        self.assertEqual(await self.heard(asyncio.create_task(broken())), "transcribed at the end")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(await self.heard(None), "transcribed at the end")
