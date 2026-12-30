import asyncio
import contextlib
import contextvars
import base64
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock
from test_adapter import livekit_adapter as mod, make_adapter

class PrivateTransportTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.adapter = make_adapter(private=True)
        self.owner = SimpleNamespace(identity='owner', metadata=json.dumps({'mira_account_id':'a','can_bring_agent':'true'}))
        self.guest = SimpleNamespace(identity='guest', metadata=json.dumps({'mira_account_id':'b','can_bring_agent':'true'}))
        self.participant = SimpleNamespace(publish_data=AsyncMock(), set_attributes=AsyncMock(), publish_transcription=AsyncMock())
        self.adapter._room = SimpleNamespace(metadata=json.dumps({'agent_owner_account_id':'a'}), remote_participants={'owner':self.owner,'guest':self.guest}, local_participant=self.participant)
        self.adapter._apply_output_permissions = AsyncMock()
        self.adapter._interrupt_playback = Mock()
    def tearDown(self): mod.LIVE_ADAPTERS.discard(self.adapter)

    def prepare_walk(self):
        self.adapter._agent_state = "idle"
        self.adapter._room_agent_profile_slug = "assigned-guide"
        self.adapter._audio_source = SimpleNamespace(capture_frame=AsyncMock(), wait_for_playout=AsyncMock())
        self.adapter._ensure_connected_for_playback = AsyncMock()
        self.adapter._record_agent_transcript = AsyncMock()
        profile = contextvars.ContextVar("profile", default=None)
        @contextlib.contextmanager
        def scope(source):
            token = profile.set(source.profile)
            try:
                yield
            finally:
                profile.reset(token)
        self.adapter.gateway_runner = SimpleNamespace(_profile_scope_for_source=scope,
                                                      _profile_name_for_source=Mock(return_value="default"))
        self.spoken = []
        def synthesize(line):
            self.spoken.append((profile.get(), line))
            return bytes(1920)
        self.adapter._synthesize_continuation = synthesize
        return {"action": "walking-cue", "request_id": "a" * 32, "cue": "Right"}

    async def test_walk_speaks_in_assigned_profile_and_waits_for_playout(self):
        msg = self.prepare_walk()
        released = asyncio.Event()
        playing = asyncio.Event()
        async def drain():
            playing.set()
            await released.wait()
        self.adapter._audio_source.wait_for_playout.side_effect = drain
        task = asyncio.create_task(self.adapter._handle_client_control(msg, "owner"))
        await asyncio.wait_for(playing.wait(), 3)
        self.assertFalse(task.done())
        self.assertEqual(self.spoken, [("assigned-guide", "Let's pause here. We'll turn right.")])
        self.adapter._audio_source.capture_frame.assert_awaited()
        self.adapter._apply_output_permissions.assert_awaited_with(False)
        self.adapter._record_agent_transcript.assert_not_awaited()
        released.set()
        await task
        receipt = self.participant.publish_data.call_args
        self.assertEqual(json.loads(receipt.args[0])["payload"], {
            "identity": "owner", "request_id": msg["request_id"], "accepted": True})
        self.assertEqual(receipt.kwargs["destination_identities"], ["owner"])
        self.assertEqual(self.adapter._agent_state, "idle")

    async def test_walk_never_plays_a_stale_room_or_profile(self):
        msg = self.prepare_walk()
        def switch_profile(line):
            self.adapter._room_agent_profile_slug = "other-guide"
            return bytes(1920)
        self.adapter._synthesize_continuation = switch_profile
        await self.adapter._handle_client_control(msg, "owner")
        self.adapter._audio_source.capture_frame.assert_not_awaited()
        self.participant.publish_data.assert_not_awaited()
        self.assertIsNone(self.adapter._walking_request)

    async def test_walk_rejects_guests_free_text_and_overlapping_speech(self):
        msg = self.prepare_walk()
        await self.adapter._handle_client_control(msg, "guest")
        await self.adapter._handle_client_control(dict(msg, cue="Say anything"), "owner")
        self.assertFalse(self.spoken)
        self.participant.publish_data.assert_not_awaited()
        self.adapter._agent_state = "speaking"
        await self.adapter._handle_client_control(msg, "owner")
        self.assertFalse(self.spoken)
        self.assertFalse(json.loads(self.participant.publish_data.call_args.args[0])["payload"]["accepted"])

    async def test_walk_cancels_in_flight_synthesis_without_interrupting_conversation(self):
        msg = self.prepare_walk()
        loop = asyncio.get_running_loop()
        def cancel(line):
            future = asyncio.run_coroutine_threadsafe(
                self.adapter._handle_client_control(dict(msg, cue="Cancel"), "owner"), loop)
            future.result(2)
            return bytes(1920)
        self.adapter._synthesize_continuation = cancel
        await self.adapter._handle_client_control(msg, "owner")
        self.adapter._audio_source.capture_frame.assert_not_awaited()
        self.adapter._interrupt_playback.assert_not_called()
        self.assertFalse(json.loads(self.participant.publish_data.call_args.args[0])["payload"]["accepted"])

    async def test_default_text_status_and_transcription_are_private(self):
        await self.adapter._send_interaction(b'secret', topic='hermes-chat')
        self.assertEqual(self.participant.publish_data.call_args.kwargs['destination_identities'], ['owner'])
        await self.adapter._set_agent_state('thinking', force=True)
        attrs = self.participant.set_attributes.call_args.args[0]
        self.assertEqual(attrs['lk.agent.state'], 'idle')
        self.assertEqual(attrs['mira.agent.active_speaker_name'], '')
        self.assertEqual(attrs['mira.agent.topic'], '')
        self.assertTrue(all(c.kwargs['destination_identities']==['owner'] for c in self.participant.publish_data.call_args_list))
        await self.adapter._publish_standard_transcription({'text':'secret'})
        self.participant.publish_transcription.assert_not_awaited()

    async def test_missing_owner_never_uses_empty_broadcast_destination(self):
        self.adapter._room.remote_participants = {'guest':self.guest}
        await self.adapter._send_interaction(b'secret')
        self.participant.publish_data.assert_not_awaited()

    async def test_only_owner_can_share_and_old_answers_stay_private(self):
        await self.adapter._handle_interaction_privacy({'shared':True}, 'guest')
        self.assertFalse(self.adapter._privacy.shared)
        old = SimpleNamespace(_livekit_share_generation=self.adapter._privacy.generation)
        await self.adapter._handle_interaction_privacy({'shared':True}, 'owner')
        self.adapter._apply_output_permissions.assert_awaited_with(False)
        token = mod.active_turn.set(old)
        try:
            await self.adapter._send_interaction(b'old answer')
            self.assertEqual(self.participant.publish_data.call_args.kwargs['destination_identities'], ['owner'])
            old._livekit_share_generation = self.adapter._privacy.generation
            await self.adapter._send_interaction(b'new shared answer')
            self.assertEqual(self.participant.publish_data.call_args.kwargs['destination_identities'], [])
            await self.adapter._handle_interaction_privacy({'shared':False}, 'owner')
            await self.adapter._send_interaction(b'late answer')
            self.assertEqual(self.participant.publish_data.call_args.kwargs['destination_identities'], ['owner'])
        finally: mod.active_turn.reset(token)

    async def test_private_audio_requires_owner_and_matching_held_request(self):
        a = self.adapter
        a._push_to_talk_sessions['owner'] = 'request'
        a._private_audio_sessions.add('owner'); a._audio_buffers['owner'] = bytearray()
        packet = dict(request_id='request',sample_rate=48000,pcm=base64.b64encode(b'\x01\x00'*10).decode())
        a._append_private_audio(packet,'guest')
        a._append_private_audio({**packet,'request_id':'old'},'owner')
        a._append_private_audio({**packet,'sample_rate':16000},'owner')
        self.assertEqual(len(a._audio_buffers['owner']), 0)
        a._append_private_audio(packet,'owner')
        self.assertEqual(len(a._audio_buffers['owner']), 20)
        a._append_private_audio({**packet,'pcm':'not base64'},'owner')
        self.assertEqual(len(a._audio_buffers['owner']), 20)

    async def test_private_transcript_does_not_enter_shared_store(self):
        a = self.adapter
        a._schedule_transcript_persistence = Mock()
        entry = {'sequence':1,'identity':'owner','name':'Owner','text':'private','role':'user','invoked':True,'keyterm':'','kind':'speech','timestamp':'2026-12-03T00:00:00Z','id':'one'}
        await a._publish_transcript_entry(entry, publish_standard=False)
        a._schedule_transcript_persistence.assert_not_called()
        await a._publish_transcript_entry({**entry, 'invoked':False}, publish_standard=False)
        a._schedule_transcript_persistence.assert_called_once()  # Ordinary room speech remains room context.

    async def test_unpublishing_public_mic_does_not_end_private_question(self):
        a = self.adapter
        a._private_audio_sessions.add('owner')
        a._push_to_talk_sessions['owner'] = 'held'
        a._audio_buffers['owner'] = bytearray(b'private samples')
        a._cleanup_participant('owner', preserve_private=True)
        self.assertEqual(a._push_to_talk_sessions['owner'], 'held')
        self.assertEqual(a._audio_buffers['owner'], b'private samples')
        a._cleanup_participant('owner')
        self.assertNotIn('owner', a._private_audio_sessions)
        self.assertNotIn('owner', a._audio_buffers)

    async def test_question_started_private_cannot_be_shared_during_transcription(self):
        a = self.adapter
        a._process_voice_input = AsyncMock()
        await a._handle_push_to_talk_start({'request_id':'held','private_audio':True}, 'owner')
        original = a._privacy.generation
        a._audio_buffers['owner'].extend(b'\x10\x10' * 48000)
        await a._handle_interaction_privacy({'shared':True}, 'owner')
        await a._handle_push_to_talk_end({'request_id':'held'}, 'owner')
        import asyncio
        await asyncio.sleep(0)
        self.assertEqual(a._process_voice_input.call_args.kwargs['share_generation'], original)
        self.assertFalse(a._privacy.permits_shared(original))

    async def test_legacy_public_microphone_cannot_start_private_request(self):
        await self.adapter._handle_push_to_talk_start({'request_id':'legacy'}, 'owner')
        self.assertNotIn('owner', self.adapter._push_to_talk_sessions)

    async def test_sharing_avatar_keeps_earlier_audio_private(self):
        a = self.adapter
        del a._apply_output_permissions  # exercise the real transport method
        self.participant.relay = SimpleNamespace(emit=AsyncMock())
        await a._handle_interaction_privacy({'shared': True}, 'owner')
        self.participant.relay.emit.assert_awaited_with('privacy', shared=False, video_shared=True, owners=['owner'])
        await a._apply_output_permissions(False)  # a late private response
        self.participant.relay.emit.assert_awaited_with('privacy', shared=False, video_shared=True, owners=['owner'])
        await a._handle_interaction_privacy({'shared': False}, 'owner')
        self.participant.relay.emit.assert_awaited_with('privacy', shared=False, video_shared=False, owners=['owner'])

    async def test_voice_receipt_is_correlated_and_private_even_when_shared(self):
        self.adapter._privacy.change(True)
        await self.adapter._publish_voice_input_receipt('owner', 'held-request', 'transcribed', 'Hello John')
        call = self.participant.publish_data.call_args
        self.assertEqual(call.kwargs['destination_identities'], ['owner'])
        payload = json.loads(call.args[0])['payload']
        self.assertEqual(payload['request_id'], 'held-request')
        self.assertEqual(payload['transcript'], 'Hello John')
        self.participant.publish_data.reset_mock()
        await self.adapter._publish_voice_input_receipt('owner', '', 'empty')
        self.participant.publish_data.assert_not_awaited()

    async def test_transcription_success_empty_and_failure_all_produce_receipts(self):
        import sys
        from unittest.mock import patch
        a = self.adapter
        a.handle_message = AsyncMock()
        a._build_spoken_transcript_event = Mock(side_effect=lambda *args: SimpleNamespace())
        for result, reason in [({'transcript': 'Hello John'}, 'transcribed'), ({}, 'empty'), (RuntimeError('offline'), 'error')]:
            self.participant.publish_data.reset_mock()
            def transcribe(path):
                if isinstance(result, Exception): raise result
                return result
            with patch.dict(sys.modules, {'speech.transcription.transcriber': SimpleNamespace(transcribe_audio=transcribe),
                                          'tools.transcription_tools': SimpleNamespace(transcribe_audio=transcribe)}):
                await a._process_voice_input('owner', bytes(960), force_invoke=True, request_id='request')
            payload = json.loads(self.participant.publish_data.call_args.args[0])['payload']
            self.assertEqual(payload['reason'], reason)
            self.assertEqual(payload['request_id'], 'request')
        a.handle_message.assert_awaited_once()
        self.assertEqual(a.handle_message.call_args.args[0]._livekit_voice_request_id, "request")

    async def test_voice_receipt_does_not_follow_reused_identity_after_reconnect(self):
        import sys
        from unittest.mock import patch
        a = self.adapter
        a.handle_message = AsyncMock()
        a._build_spoken_transcript_event = Mock(return_value=SimpleNamespace())
        def transcribe(path):
            a._room.remote_participants['owner'] = SimpleNamespace(identity='owner', metadata='{}')
            return {'transcript': 'Old private recording'}
        with patch.dict(sys.modules, {'speech.transcription.transcriber': SimpleNamespace(transcribe_audio=transcribe),
                                          'tools.transcription_tools': SimpleNamespace(transcribe_audio=transcribe)}):
            await a._process_voice_input('owner', bytes(960), request_id='old-request')
        self.participant.publish_data.assert_not_awaited()
