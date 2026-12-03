import json
import sys
import unittest
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))
from context_budget import bounded_json, byte_size, excerpt, map_evidence, transcript_evidence


class EvidenceBudgetTests(unittest.TestCase):
    def entry(self, index, text):
        return {'sequence': index, 'name': 'Alice', 'identity': 'alice',
                'timestamp': '2026-12-01T12:00:00+13:00', 'role': 'user', 'text': text}

    def test_one_huge_unicode_utterance_cannot_overflow(self):
        text = '\u65c5\u884c\U0001f30f' * 10000
        result = transcript_evidence([self.entry(1, text)], 3000, 12)
        self.assertLessEqual(byte_size(result), 3000)
        self.assertIn('[excerpt]', result)
        self.assertIn('Alice (user)', result)
        self.assertIn('2026-12-01', result)

    def test_compaction_keeps_recent_turn_and_source_attribution(self):
        entries = [self.entry(i, f'We might visit stop {i}; this is not confirmed. ' * 5) for i in range(80)]
        result = transcript_evidence(entries, 3000, 12)
        self.assertLessEqual(byte_size(result), 3000)
        self.assertIn('Earlier speech excerpts (incomplete)', result)
        self.assertIn('[79] Alice (user)', result)
        self.assertIn('this is not confirmed', result)
        self.assertIn('get_meeting_transcript', result)
        self.assertEqual(entries[-1]['text'], 'We might visit stop 79; this is not confirmed. ' * 5)
        self.assertEqual(result, transcript_evidence(entries, 3000, 12))

    def test_map_reserves_location_and_omits_complete_items_explicitly(self):
        location = {'latitude': -36.85, 'longitude': 174.76, 'is_stale': False,
                    'participant_name': 'Phone', 'observed_at': '2026-12-01T00:00:00Z'}
        state = {'latest_location': location,
                 'itinerary': {'revision': 7, 'title': 'Confirmed trip',
                               'items': [{'activity': f'Stop {i}', 'note': 'x' * 200} for i in range(100)]},
                 'tags': [{'note': 'x' * 1000} for _ in range(100)],
                 'track': [{'latitude': 1}] * 10000}
        result = map_evidence(state)
        decoded = json.loads(result)
        self.assertEqual(decoded['latest_location'], location)
        self.assertEqual(decoded['itinerary']['metadata']['revision'], 7)
        self.assertTrue(decoded['itinerary']['items']['_context_omitted'])
        self.assertEqual(decoded['itinerary']['items']['total_items'], 100)
        self.assertLessEqual(byte_size(result), 11600)
        self.assertNotIn('track', decoded)

    def test_unavailable_location_never_reuses_previous_fix(self):
        map_evidence({'latest_location': {'longitude': 174.76}})
        decoded = json.loads(map_evidence({'latest_location': None, 'itinerary': None}))
        self.assertIsNone(decoded['latest_location'])
        self.assertIsNone(decoded['itinerary'])

    def test_oversized_factual_string_is_omitted_not_misrepresented(self):
        value = {'claim': 'The venue is open ' + 'x' * 3000 + ' except today', 'revision': 2}
        result = json.loads(bounded_json(value, 200))
        self.assertNotIn('claim', result)
        self.assertTrue(result['_context_omitted'])
        self.assertEqual(result['revision'], 2)

    def test_no_generated_facts_and_no_cross_call_state(self):
        first = transcript_evidence([self.entry(1, 'Alice suggests a museum')], 3000, 12)
        second = transcript_evidence([self.entry(2, 'Bob suggests a beach')], 3000, 12)
        self.assertNotIn('museum', second)
        self.assertNotIn('beach', first)
        self.assertEqual(transcript_evidence([], 3000, 12), '')

    def test_unicode_excerpt_never_splits_a_character(self):
        for budget in range(80):
            value = excerpt('\U0001f30f' * 100, budget)
            self.assertLessEqual(byte_size(value), budget)
            self.assertNotIn('\ufffd', value)


if __name__ == '__main__':
    unittest.main()
