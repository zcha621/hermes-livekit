"""Speech from the local server arrives as WAV and is converted without ffmpeg."""
import math
import os
import struct
import tempfile
import unittest
import wave
from unittest.mock import patch

from test_adapter import livekit_adapter as mod


def write_wav(path, samples, rate, channels=1, width=2):
    with wave.open(path, "wb") as target:
        target.setnchannels(channels)
        target.setsampwidth(width)
        target.setframerate(rate)
        if width == 2:
            target.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        else:
            target.writeframes(bytes(samples))


def tone(rate, seconds=0.5, frequency=1000.0, amplitude=12000):
    return [round(amplitude * math.sin(2 * math.pi * frequency * index / rate))
            for index in range(int(rate * seconds))]


class WavDecodeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "speech.wav")

    def decoded(self):
        pcm = mod._wav_to_room_pcm(self.path)
        return None if pcm is None else list(struct.unpack(f"<{len(pcm) // 2}h", pcm))

    def test_audio_at_the_room_rate_is_passed_through(self):
        samples = tone(mod.SAMPLE_RATE, 0.1)
        write_wav(self.path, samples, mod.SAMPLE_RATE)
        self.assertEqual(self.decoded(), samples)

    def test_kokoro_rate_is_raised_to_the_room_rate(self):
        for rate in (24000, 16000):
            write_wav(self.path, tone(rate), rate)
            decoded, expected = self.decoded(), tone(mod.SAMPLE_RATE)
            self.assertEqual(len(decoded), len(expected), rate)
            # Away from the edges the result is the same tone at the higher rate.
            worst = max(abs(a - b) for a, b in zip(decoded[400:-400], expected[400:-400]))
            self.assertLess(worst, 12000 * 0.01, rate)

    def test_stereo_is_mixed_down_and_loud_audio_does_not_wrap(self):
        left, right = tone(mod.SAMPLE_RATE, 0.05), [0] * int(mod.SAMPLE_RATE * 0.05)
        write_wav(self.path, [value for pair in zip(left, right) for value in pair], mod.SAMPLE_RATE, channels=2)
        mixed = self.decoded()
        self.assertEqual(len(mixed), len(left))
        self.assertLessEqual(max(abs(a - b / 2) for a, b in zip(mixed, left)), 0.5)
        write_wav(self.path, [32767, -32768] * 2400, 24000)
        loud = self.decoded()
        self.assertTrue(all(-32768 <= value <= 32767 for value in loud))
        self.assertGreater(max(loud), 20000)

    def test_other_files_are_left_to_ffmpeg(self):
        write_wav(self.path, [0, 128, 255] * 100, 24000, width=1)          # 8-bit samples
        self.assertIsNone(self.decoded())
        write_wav(self.path, tone(22050, 0.05), 22050)                      # not a whole multiple
        self.assertIsNone(self.decoded())
        with open(self.path, "wb") as target:                               # MP3 data under a .wav name
            target.write(b"ID3" + bytes(64))
        self.assertIsNone(self.decoded())
        completed = type("Completed", (), {"returncode": 0, "stdout": b"pcm", "stderr": b""})()
        with patch.object(mod.subprocess, "run", return_value=completed) as run:
            self.assertEqual(mod.LiveKitAdapter._decode_audio_to_pcm(self.path), b"pcm")
            run.assert_called_once()

    def test_a_wav_file_never_starts_ffmpeg(self):
        write_wav(self.path, tone(24000, 0.05), 24000)
        with patch.object(mod.subprocess, "run", side_effect=AssertionError("ffmpeg started")):
            pcm = mod.LiveKitAdapter._decode_audio_to_pcm(self.path)
        self.assertEqual(len(pcm), int(mod.SAMPLE_RATE * 0.05) * 2)


if __name__ == "__main__":
    unittest.main()
