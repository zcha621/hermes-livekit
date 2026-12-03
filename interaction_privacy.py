"""Owner-authorized, occupancy-scoped agent output policy. Missing binding denies output."""
import json


def object_json(value):
    try:
        result = json.loads(value or "{}")
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


def owner_identities(room_metadata, participants):
    room = object_json(room_metadata)
    account = room.get("agent_owner_account_id")
    identity = room.get("agent_video_owner_identity")
    owners = []
    for participant in participants:
        metadata = object_json(getattr(participant, "metadata", ""))
        if metadata.get("type") in {"agent", "system"}:
            continue
        if (account and metadata.get("mira_account_id") == account) or (
            not account and identity and participant.identity == identity
        ):
            owners.append(participant.identity)
    return sorted(set(owners))


class InteractionPrivacy:
    def __init__(self):
        self.shared = False
        self.generation = 0

    def change(self, shared):
        if not isinstance(shared, bool):
            raise ValueError("shared must be a boolean")
        if self.shared != shared:
            self.generation += 1
            self.shared = shared

    def permits_shared(self, turn_generation):
        # An answer that started private must never become public after a toggle.
        return self.shared and turn_generation == self.generation
