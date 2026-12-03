import unittest
from types import SimpleNamespace
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from interaction_privacy import InteractionPrivacy, owner_identities

class PrivacyPolicyTests(unittest.TestCase):
    def test_default_and_late_private_answer(self):
        policy = InteractionPrivacy()
        old = policy.generation
        self.assertFalse(policy.permits_shared(old))
        policy.change(True)
        self.assertFalse(policy.permits_shared(old))
        self.assertTrue(policy.permits_shared(policy.generation))
        shared = policy.generation
        policy.change(False)
        self.assertFalse(policy.permits_shared(shared))
        policy.change(True)
        self.assertFalse(policy.permits_shared(shared))
        self.assertFalse(policy.permits_shared(None))

    def test_missing_corrupt_binding_fails_closed(self):
        p = SimpleNamespace(identity="owner", metadata='{"can_bring_agent":"true"}')
        for room in ('{}', 'invalid', '[]', '{"agent_owner_account_id":"a"}'):
            self.assertEqual(owner_identities(room, [p]), [])

    def test_account_binding_beats_name_and_shared_access(self):
        people = [SimpleNamespace(identity=name, metadata=json.dumps(meta)) for name, meta in [
            ('owner-phone', {'mira_account_id':'a'}),
            ('owner-browser', {'mira_account_id':'a'}),
            ('old-name', {'mira_account_id':'b','can_bring_agent':'true'}),
            ('renderer', {'mira_account_id':'a','type':'agent'}),
        ]]
        self.assertEqual(owner_identities('{"agent_owner_account_id":"a","agent_video_owner_identity":"old-name"}', people), ['owner-browser','owner-phone'])
        self.assertEqual(owner_identities('{"agent_video_owner_identity":"owner-phone"}', people), ['owner-phone'])

    def test_toggle_rejects_truthy_strings(self):
        with self.assertRaises(ValueError): InteractionPrivacy().change('false')

if __name__ == '__main__': unittest.main()
