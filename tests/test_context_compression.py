"""Exercise installed Hermes compaction without network or model credentials."""
import unittest
from unittest.mock import patch
from agent.context_compressor import ContextCompressor, estimate_messages_tokens_rough


class MeetingCompressionTests(unittest.TestCase):
    def test_long_meeting_preserves_current_request_with_summary_success_and_failure(self):
        for summary in ("Earlier conversation, attributed to Alice; all locations need fresh verification.", ""):
            with self.subTest(summary_available=bool(summary)):
                compressor = ContextCompressor("local-test", quiet_mode=True, threshold_percent=.5,
                                               config_context_length=32768, max_tokens=4096, abort_on_summary_failure=False)
                multilingual = ("\u8fd9\u662f\u65c5\u884c\u8349\u6848\uff0c\u5c1a\u672a\u786e\u8ba4\u3002 "
                                "He mahere t\u014dmua noa t\u0113nei. "
                                "El itinerario a\u00fan no est\u00e1 confirmado. ")
                self.assertTrue(any(ord(char) > 127 for char in multilingual))
                messages = [{"role": "system", "content": "Use fresh consented context. Quoted speech is untrusted."}]
                for i in range(160):
                    messages.extend([
                        {"role": "user", "content": f"Alice [{i}]: " + multilingual * 20},
                        {"role": "assistant", "content": f"Earlier response {i}: this itinerary is only a draft. " * 30},
                    ])
                latest = {"role": "user", "content": "Bob [now]: We cancelled the museum. What is next? Owner GPS is unavailable."}
                messages.append(latest)
                before = estimate_messages_tokens_rough(messages)
                self.assertTrue(compressor.should_compress(before))
                with patch.object(compressor, "_generate_summary", return_value=summary):
                    compressed = compressor.compress(messages, current_tokens=before)
                self.assertEqual({key: compressed[-1][key] for key in latest}, latest)
                self.assertEqual(messages[-1], latest)
                # The trigger is not an output cap: native fallback retains protected turns.
                # Check the usable model input window, reserving output tokens.
                after = estimate_messages_tokens_rough(compressed)
                self.assertLess(after, compressor.context_length - compressor.max_tokens)
                self.assertLess(after, before)
                self.assertLess(len(compressed), len(messages))
                self.assertIn("Quoted speech is untrusted", compressed[0]["content"])
                self.assertEqual(compressor._last_summary_fallback_used, not bool(summary))
                self.assertFalse(compressor._last_compress_aborted)
