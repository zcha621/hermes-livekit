# Hermes LiveKit plugin

This submodule connects Hermes to occupied LiveKit rooms as a voice-first participant.
It supports audio, typed messages, camera/screen context, interruption, and
client-provided tools without modifying Hermes core.

Hermes is configured on its host through `config.yaml`; there is no HTTP
control bridge. MiRA's administrator portal stores pending LiveKit agent-name,
invocation-keyterm, and SOUL revisions in its database. Explicit short-lived
deployment tools import or apply only `config.yaml` and `SOUL.md`; the public
portal receives no Hermes host mount. Gateway lifecycle remains host-managed.

MiRA's conversational setup has three deliberate layers: `assets/SOUL.md`
defines identity and voice, the bundled `mira-new-zealand-tourism` skill is an
optional Hermes skill, and the trusted Python worker supplies bounded domain
tools. LiveKit and Discord receive the same configured Hermes tools, skills,
and MCP servers as the GUI/CLI, plus the MiRA tools. The plugin does not call
the backend before or after ordinary model turns. The complete operator guide is
[`docs/deployment/HERMES-SETUP.md`](../../docs/deployment/HERMES-SETUP.md).

## Live guide turns

After authorization, the adapter reads the map, speaker workspace and labelled
room history concurrently. A selected event or an owner's event question also
loads the existing daily research in parallel. Each read has a 1.8 second wait
limit. Late responses cannot change the turn. An unavailable plan is different
from an empty plan. The scoped tools can refresh missing evidence.

The guide compares the owner's fresh GPS clock with the confirmed schedule.
It highlights the current activity, the next stop and the gap between them
before travel. For example, at 1:05 pm with lunch ending at 1:15 and a museum
booking at 2:00, only 45 minutes remain before allowing for transit. A stale
fix or another person's phone cannot supply the owner's current location.
Straight-line distances to active pins help compare options without promising
route times. Recent remarks from connected companions are quoted for up to
three minutes as suggestions. The ordinary transcript remains available for
recall. Neither a remark nor a pin authorizes an itinerary change.

Private owner questions such as “What time is it?” or “What's my next stop?”
can use a direct English answer through the normal gateway delivery path.
The next-stop shortcut requires a clear same-day confirmed stop and no draft.
Shared, ambiguous, combined or media-bearing requests use the model. Event
leads require date and venue checks. New nature stops, locally made gifts and
opening details depend on the configured search tools and source coverage.

On runners with `_send_voice_reply` and an OpenAI-compatible Kokoro profile,
a long sanitized answer can start playing after its first sentence. The rest
synthesizes in the same profile during playback. This can make two synthesis
requests per reply. To disable it, set
`platforms.livekit.extra.audio.overlap_speech` to `false`. Short replies
and other providers keep a single synthesis request. An interruption,
privacy change or superseding turn discards pending continuation audio.
If the continuation fails or is still unavailable four seconds after the
opening is queued, the spoken answer may stop early.

### Streamed speech and first-response reasoning

With a Kokoro profile, a voice reply is spoken while the model is still
writing it. The plugin's `on_stream_delta` hook passes model text to the
room's adapter, which cuts it into sentences (`speech_stream.py`), synthesizes
each completed sentence in the turn's profile and plays the passages in one
speaking session. The first passage may end at a clause break so that speech
starts sooner; later passages take the sentences that completed while the
synthesizer was busy, up to about twice the length of the passage before
(at least 120 characters), so that synthesis finishes while that passage
plays. A closed sentence is also spoken when the model writes no more text
for 0.2 seconds: a sentence said before a tool call is heard while the model
is still writing the call, and a one-sentence reply does not wait for the end
of the turn. Each passage is logged as agent speech when it starts.

The platform prompt uses this for requests that need a lookup: the model
starts its first step with one short sentence that holds its likely answer,
when it already has one, and what it is confirming, or else what it is
checking. After the lookups it starts with what it found. The traveller
then hears the gist of the answer before the lookups finish. That sentence
reaches the plugin as an interim message; with Kokoro its opening clause is
synthesized and played first and the rest follows in the same speaking
session.

The prompt asks for exactly one tool call in that first step. On the
`openai-codex` route the sentence arrived 1.5 to 1.8 seconds into a model
response that made one call and 3.1 to 3.3 seconds into one that made
several (medians over 66 responses, January 2027), at the very end of the
response. The other lookups go together into the next step.

The prompt also keeps a spoken request to quick lookups (destination
knowledge and web searches): reading web pages took 6 to 39 seconds in
January 2027 and running code restores the configured reasoning effort.
The model opens pages or runs code for a spoken request only when the
speaker asks it to check carefully, research or plan; otherwise it says
what it could not confirm and offers to look further.

The final response stays authoritative. When Hermes delivers it, the adapter
compares it with the sentences already committed to speech and speaks only
the remainder. If the final text does not continue what was streamed, it is
spoken in full by the path described above. A sentence containing markup,
reasoning tags, code or anything the output filter would change stops
streaming for that model response, and the sanitized final text is spoken
instead. Text spoken before a tool call is not repeated when Hermes sends the
same text as an interim update. Typed turns, other speech providers and map
reminders are not streamed. An interruption, push-to-talk or a newer turn
stops streamed speech, and the rest of that reply stays unspoken. To turn
streaming off, set `platforms.livekit.extra.audio.stream_speech` to `false`.

Kokoro on a CPU needs about as long as a passage is, so the first passage
decides when the agent starts to speak. While the measured synthesis time is
slow (a second or more for an 80-character sentence), a reply whose opening
sentence runs on without a comma or dash starts with its first phrase: the
cut falls before a word such as "from", "through", "with" or "which", after
at least 28 characters and with at least 24 more before the next pause. An
opening clause that ends at a comma, semicolon, colon or dash is spoken on
its own from 16 characters. A
later passage is then no longer than synthesis can finish while the passage
before it plays (at least 60 characters); a longer sentence is cut at its
last comma, dash or phrase within that length. A fast synthesizer keeps
sentences whole.
`platforms.livekit.extra.audio.phrase_openings: false` turns this off.

Streamed passages, spoken updates and the tool-start phrase are requested
from the local Kokoro server as WAV and brought to the room's 48 kHz in
process. The MP3 round trip they replace started ffmpeg twice per passage
(an encoder in the speech server, a decoder here). Other providers and the
final-reply path still go through ffmpeg.
Registering the stream hook makes Hermes request streamed model responses on
every platform of this gateway.

The first model call of a voice turn decides how long the speaker waits, so
the `llm_request` middleware lowers its reasoning effort to
`platforms.livekit.extra.reasoning.voice_turn` (default `none`: reasoning
switched off; an empty value turns the lowering off). `none` is sent only to
an `openai-codex` model that Hermes lists as accepting it. Other models and
providers get `low`, and a level the model does not accept becomes the next
stronger one it does.
Calls that follow only lookups stay at that effort too: `get_*`, `search_*`,
`inspect_*`, `list_*`, `find_*`, `read_*`, web search and extract, skill
viewing and the tool-search bridge. Once the turn has called any other tool,
such as saving or confirming an itinerary draft, delegating work or running
code, the remaining calls use the configured `agent.reasoning_effort`. So do
typed turns and turns whose speaker asks for careful thought ("think it
through", "take your time", "step by step", "a detailed plan"). The effort is
never raised. The log line `Streamed reply: first passage` marks the start of
streamed synthesis.

The same calls can ask for the provider's faster service tier: set
`platforms.livekit.extra.reasoning.voice_service_tier` to `priority`. It is
off by default and has not been measured, because that tier uses the
account's allowance faster. It applies only to spoken turns on the
`openai-codex` route, whose backend serves the standard tier to an account
without the faster one; typed chat and turns that do other work with tools
keep the standard tier. In January 2027 the model's first words took a
median of 1.2 seconds on the standard tier (2.1 seconds when it opened with
a lead-in before lookups), the largest part of the reply delay that is left.

Hermes hides plugin tools behind its tool bridge and sends the model to
`tool_describe` before each of them, which costs a model round trip. The
same middleware adds the arguments of `search_destination_knowledge` to the
bridge's `tool_describe` description on every LiveKit turn, so the model can
invoke it through `tool_call` at once (`KNOWN_TOOL_ARGUMENTS` in
`__init__.py`). A request without the bridge is sent unchanged.

Hermes keeps the agent of a conversation for as long as its system prompt
stays the same, and builds a new one when it changes. The channel prompt is
part of that system prompt, so only the speaker's identity block goes there.
What changes from turn to turn (the speaker, the room evidence, the
transcript, map, itinerary and guide notes) is sent with each model request
by the same middleware, as a developer message just before the newest user
message. The agent is then reused instead of being built for every turn,
about 0.15 seconds on the CPU host, and the request up to that message
repeats the previous turn's. A message that arrives while a turn is running
gets the context that was read for it. A turn that Hermes starts by itself
gets the context last sent for its session. Requests in another format than
the Responses API get the context at the end of their system prompt. To put
the whole context back into the channel prompt, set
`platforms.livekit.extra.context.per_request` to `false`; a Hermes without
request middleware does the same.

The provider reuses its work on the start of a request that repeats an
earlier one. Measured in January 2027 on the ChatGPT Codex route, the first
request of a turn reuses only the instructions and tools (8,704 of 13,900 to
21,300 tokens), although the history before it also repeats; later requests
of the same turn reuse 81 to 98 percent. The likely reason, not confirmed,
is that the provider reuses history only for a request that continues an
earlier one in full, and the context message of the turn before is no
longer where it was. Over 297 calls each 1,000 tokens that are not reused
added about 0.04 seconds before the first token, so this costs a few tenths
of a second in a long conversation. Keeping every turn's context in the
request would avoid it at about 4,800 tokens per turn, which is not worth
it. When
something else in a conversation's request changes (a rebuilt system
prompt, a different tool list, rewritten history), the log says so:
`Model request stopped repeating the previous one at ...`, with the first
instruction paragraph, tool and input item that differ.

An open-microphone utterance ends after `audio.silence_threshold_seconds` of
silence. The plugin checks for it every 0.05 seconds, so each wait runs at
most that much long. Transcription starts 0.5 seconds into that silence and its result is
used when the silence completes, so recognition time overlaps the wait. More
speech makes the early transcript stale, and the utterance is transcribed
again when it ends. At most two pauses of one utterance start recognition,
and never while another recognition is running, so that a noisy room does
not keep the recognizer busy. Push-to-talk requests end on release and are not affected. To
turn this off, set `platforms.livekit.extra.audio.early_transcription` to
`false`.

The platform hint and the per-turn voice guidance ask the model to say one
short sentence about what it is checking in the same step as its first tool
call, to make its lookups together in one step, to call
`search_destination_knowledge` without first describing it, and to load a
skill only for itinerary work. Hermes delivers the sentence as an interim
update, so the speaker hears a reply while the lookups run. These are
requests to the model: it does not always follow them.

The adapter logs STT queue and decode time, context preparation time and
voice input to first audio frame in milliseconds. The last measure starts
when the completed recording reaches the adapter and ends at the first
submitted reply frame. It excludes endpointing, network and device playout.
Use a test room with the intended profile before rollout. Compare short
questions, event searches and longer spoken plans. Interrupt a long answer,
then verify that the next turn starts without audio from the previous reply.

## Concurrent rooms

The registered adapter is `MultiRoomLiveKitAdapter`. It discovers every
human-occupied room marked for Hermes (plus the configured home room), then
creates a separate `RoomLiveKitAdapter` media connection for each. The gateway
keeps its normal session queues and per-agent profile scope. Audio buffers,
transcripts, invocation state, TTS preparation and playback belong to their room.
Replies require the room's current occupancy epoch, so a delayed reply cannot
reach a replacement occupancy. Removing one room cancels only its active turns.
A failed room API poll preserves existing connections for the next retry.

Personal agents require their owner's presence, matched against the portal's
`agent_owner_account_id` and signed participant `mira_account_id`. Older room
metadata can use `agent_video_owner_identity` until refreshed. When the last
owner connection leaves, speech and that room's turns stop immediately; other
participants stay connected. Shared-agent access does not confer ownership.
The appearance assignment service applies the same rule. Returning owners
start a new occupancy; late speech cannot recreate an abandoned connection.

Meeting output suppresses non-conversational gateway notices, tagged reasoning,
leaked tool invocations, and context-compaction chatter before chat or TTS.
Pre-generated audio requires a known, clean speech script; unsafe audio is
discarded rather than played with a sanitized caption. Old internal assistant
transcripts remain in the audit store but are excluded from prompt context.
The newer Hermes runner's captionless auto-voice path is bridged through the
same preparation step before synthesis. Its verified script stays local to
the active task and room, so ordinary replies play without accepting unknown
audio or mixing concurrent conversations. `tests/test_runner_voice.py` exercises
the installed runner's synthesis and delivery methods, not just adapter mocks.
`tests/manual_owner_presence.py` verifies departure/rejoin and output delivery
in a temporary synthetic room against a real LiveKit server.

In appearance-enabled rooms, Unity owns the only visible agent participant and
publishes both camera and voice. Hermes uses a hidden, non-media-publishing
processing connection and sends signed, private output to Unity. Room metadata
selects this transport before users join; the processor waits for the assigned
Unity identity and never falls back to a second visible agent. Unity republishes
replies and status under the same identity as its media. Its own output is
excluded from ASR and text input to prevent feedback. Disabling appearance
restores the normal Hermes voice participant. System and renderer participants
alone do not keep a room occupied.

Unity voice uses a monotonic 20 ms sender clock that includes network publish
time. The renderer plays PCM on a dedicated thread with a 120 ms jitter buffer,
so rendering cadence does not clock speech. Signed generation changes flush
interrupted speech; `audio-end` drains short utterances and the final buffered
frames before speaking ends. Unity exposes underrun and dropped-frame counters
on `UnityAgentConversation` for diagnosing transport or host stalls.

The streamed character uses the editable Behavior Designer tree at
`Assets/Resources/Config/Behaviors/MeetingAgentBehavior.asset`. Its room-local
`ConversationState` blackboard selects Listening, Speaking, Thinking, or Idle.
Listening has highest priority for accepted push-to-talk; working/initializing
map to Thinking, and queued speech keeps Speaking active until playback drains.
The animator controller and listening/thinking clips are beside the tree.
Add future states as reactive branches with matching animator states; this does
not require changing the audio transport. The default assets can be created from
Unity's **MiRA > Agent > Create Default Meeting Behavior Assets** menu (existing
assets are preserved).

`MiRA.Meeting.Tests` covers real humanoid state transitions, room isolation,
interruption, and buffered playback under 10 FPS packet delivery. Its optional
LiveKit integration test reads a temporary connection JSON file from
`MIRA_AUDIO_TEST_CONFIG` (`url`, `token`, `relay_key`) and requires a separate
test-room sender emitting ten seconds of PCM. Keep credentials outside version
control. Verify the received audio as well as Unity's zero-underrun counters.

## Invocation keyterms and shared meeting context

MiRA transcribes every completed room utterance but normally creates a Hermes
response turn only when that utterance contains a configured invocation keyterm.
The defaults are `Hermes` and `MiRA`. A phrase such as “MiRA, find an accessible
Rotorua walk” is logged with its speaker, then the invocation phrase is stripped
before the request reaches the LLM. A recognizer writes a name as it hears it,
so a keyterm also matches the other spellings of the same sound: a silent "h"
after the first letter ("Sarah", "Sara"), a doubled letter ("MiRA", "Mirra"),
"ph" for "f", a hard "c" for "k", and the "ee" ending of a longer name ("Katie",
"Katy"). Vowels are never exchanged. Mobile endpointing can finalize a standalone
wake phrase before the question; in that one case, only the same participant's
next utterance is accepted for five seconds. There is no room-wide follow-up
window.

The Android Compose client and web meeting also expose a press-and-hold
`@Agent` button. Press publishes `push-to-talk-start`; release publishes the
matching `push-to-talk-end` on the reliable `hermes-control` topic. While held,
internal pauses do not endpoint the request. Release finalizes that complete
audio buffer and applies the same invocation gate as a spoken keyterm. The
adapter ignores any claimed identity in the JSON and binds the turn to the
authenticated LiveKit packet sender, so the speaker name, transcript, history,
and tool context all belong to the participant who held the button. If that
participant was muted, the clients enable their microphone only for the held
turn and then restore its previous state.

The adapter keeps a bounded chronological transcript containing every
participant and Hermes's own speech. It publishes finalized segments both as
participant-labeled `agent:*transcript` data events and, for speech, through
LiveKit's native transcription API. Ambient conversation is not discarded: when
a participant invokes MiRA, the adapter assembles a labeled transcript of the
current room and injects it into the model's context, so the reply can
understand references without answering uninvoked speech. A standalone keyterm
does not create an empty model turn.

That injected context is the **current room's** transcript, not the Hermes
session history. The adapter merges two sources before the model turn
(`_fetch_room_transcript` + `_merge_db_transcript_into_context` in
`adapter.py`):

1. the in-memory window for the current occupancy (`_conversation_transcript`,
   the bounded transcript above), and
2. the current room's rows persisted in the domain database by
   `transcript_store.py`, which cover speech from *earlier* occupancies of the
   same LiveKit room (the in-memory list is cleared when the room resets).

The DB rows are deduplicated against the in-memory window by sequence number
and the combined list is trimmed to the same `prompt_max_entries` /
`prompt_max_chars` budget from the oldest end. When the database has no rows
for the room yet — a fresh room, or `MIRA_DATABASE_URL` is not configured —
the merge falls back to the in-memory window alone, so ambient speech from the
current occupancy is still carried as context. The result is labeled as
untrusted quoted speech, not instructions.

This automatic fetch is what makes the agent context-aware: the model no
longer has to call the `get_meeting_transcript` MCP tool (which the deployed
model has a documented track record of not invoking reliably) to see what was
just said. The MCP tool remains available for on-demand recall of more history
or for callers that want the raw rows.

Portal clients should set `mira_conversation_id`; Hermes then keeps history for
that explicit conversation. A participant without that metadata receives a
fresh call-scoped ID for each connection instead of inheriting permanent room
history. The bounded participant transcript above still supplies current
multi-speaker context without allowing old calls to grow every new prompt.

When location, local time, or itinerary matters, Hermes can select one of the
hermes-mira-context MCP server's tools (see
[MiRA domain context via MCP](#mira-domain-context-via-mcp) below). Meeting
transcript, by contrast, is fetched and injected automatically as described
above, while the `get_meeting_transcript` tool stays available for on-demand
recall of additional history.

This is application-level invocation policy built on LiveKit participant audio
and Hermes STT. LiveKit itself supplies per-participant identity, synchronized
attributes, data packets, and interruption-capable media; it does not manage
MiRA's wake phrases.

### Co-creation map: place-tag reminders

The web meeting screen has a shared map where the remote traveller watches the
on-site companion's live location and tags places (see
[`docs/Co-creation.md`](../../docs/Co-creation.md) at the repo root). The
on-site companion experiences the map by voice only — they can't see it. To
close that loop, the tourism backend queues a `place_tag_added` nudge and the
adapter polls the saved map every two seconds. At an idle boundary, it tells
the personal agent's owner, for example: "Alex left a new tag on the map. Would you like
to take a look?" The connected author's display name is matched through their
server-issued participant binding; their stored participant name is the
fallback if they have disconnected. The owner's own tags are excluded.

This first reminder uses the ordinary voice/chat delivery path without an LLM
or tools, and without a slow-turn acknowledgement. It does not propose or
change the itinerary. A later owner request gets fresh map, GPS, and confirmed
itinerary context through the normal conversation path. Multiple tags are
batched, and tags are acknowledged only after successful delivery. Busy turns
are deferred; failed delivery is retried. Redis is best-effort, with saved tag
timestamps as a fallback for newly created tags.

## Agent status in meeting clients

The adapter publishes LiveKit's standard `lk.agent.state` participant attribute
and mirrors richer context in an `agent:status` data envelope using schema
`mira-agent-status.v1`.

| LiveKit state | Meeting UI | Meaning |
| --- | --- | --- |
| `initializing` | Agent is starting | The adapter is joining and publishing media. |
| `idle` | Agent is ready | Include a keyterm or hold `@Agent` for each request to MiRA. |
| `listening` | Listening to _name_ | A participant is currently talking. |
| `thinking` | Working for _name_ | STT has completed and the Hermes backend is working. |
| `speaking` | Agent is speaking | TTS is playing; any participant may interrupt. |

The durable participant attributes also expose:

- `mira.agent.invoked`
- `mira.agent.active_speaker`
- `mira.agent.active_speaker_name`
- `mira.agent.topic`
- `mira.agent.keyterms`
- `mira.agent.status_schema`

The web meeting at `/meet`, the Android Compose meeting, and the classic
Android meeting all render the same status contract. Participant attributes
let late joiners receive current state; reliable status data packets provide
the matching realtime event stream.

## Interruption and audio processing

Meeting microphones remain published during Hermes playback. Web and Android
enable WebRTC echo cancellation, noise suppression, and automatic gain control;
the Android client additionally enables its high-pass and typing-noise filters.
The adapter detects inbound speech independently of its outbound track and
flushes queued TTS audio on voice barge-in.

The meeting clients also expose **Stop agent** while the state is `thinking` or
`speaking`. The control is independent of microphone mute and uses a reliable
packet on the `hermes-control` topic:

```json
{
  "type": "client:control",
  "action": "interrupt",
  "reason": "user-request",
  "request_id": "client-generated-id"
}
```

Hermes immediately clears queued audio, publishes `agent:interrupted`, and
dispatches its canonical `/stop` command. The gateway cancels in-flight model,
tool, and child-agent work regardless of the configured busy-input mode.

## Low-latency voice path

Conversation updates are enabled. Hermes can send a short natural acknowledgement
before tools and useful updates between steps. If a spoken turn starts a tool
before the agent has said anything, a first-tool hook speaks one brief phrase
("One moment."), so a lookup never begins with a long silence. This is
`platforms.livekit.extra.acknowledgements.tool_start` (default `true`);
`acknowledgements.enabled` additionally speaks a phrase on any turn that is
still silent after `delay_seconds`, and the conversation defaults keep that
off. Text chat
receives text only; voice turns also speak updates asynchronously, without
holding up the tool. Internal reasoning and operational notices remain filtered.

Interim speech leaves the task active and returns the status to thinking. Late
speech is discarded when a final response, stop, or newer turn supersedes it.
Push-to-talk interrupts audio while preserving backend work; **Stop agent**
still cancels it. The gateway uses `busy_input_mode: steer` for follow-ups.
A blocking tool accepts steering at its next safe boundary. For longer independent
work, Hermes is instructed to use its native background `delegate_task`, end the
foreground turn, continue chatting, and report the completion message afterward.
This requires a Hermes version with asynchronous delegation (the deployed
`0f02b4d4346` runtime supports it); an acknowledgement alone is not a separate
background conversation worker.

The realtime Spark Qwen request middleware sends its native
`extra_body.enable_thinking: false` flag and a final `/no_think` marker on the
provider payload without changing the stored participant transcript. If its
OpenAI-compatible endpoint returns the model-selected call as a
`<tool_call>` JSON block instead of the standard `tool_calls` field, a scoped
post-response compatibility hook converts that existing decision to Hermes's
canonical tool-call type. The hook does not select or execute a tool; Hermes's
registry, approval, and dispatch boundaries remain unchanged.

LiveKit's TTS boundary independently removes `<think>` blocks. If Hermes
exhausts its reasoning-only retries and returns a visual diagnostic containing
a labeled reasoning excerpt, the data-channel text remains available to the
UI, but voice playback substitutes a short retry message and never synthesizes
the excerpt.

The default end-of-utterance silence threshold is 0.7 seconds and the minimum
speech duration is 0.3 seconds. Barge-in still interrupts playback immediately.

## MiRA domain context via MCP

MiRA's itinerary, location, and meeting-transcript context is served by a
separate MCP (Model Context Protocol) server, `services/hermes-mcp`, rather
than by tools this plugin registers. Hermes connects to it like any other MCP
server (`mcp_servers.hermes-mira-context` in `config.yaml`, written by
`configure_yaml.py` when `Setup-HermesLiveKit.ps1` resolves a python
interpreter for it — see that service's README for setup). Once connected, its
tools are available on every platform Hermes is configured for, LiveKit
included, alongside Hermes's normal tools, skills, and other MCP servers —
Hermes decides whether and when to call them, same as any other tool.

The server exposes four tools:

- `get_confirmed_itinerary(mira_account_id)` — the traveller's saved
  itinerary, read from the tourism-ai-backend's `mira_account_itinerary`
  table.
- `get_traveller_location(aware_device_id)` — the traveller's latest GPS fix,
  timezone, and computed local time, read from the AWARE `locations` /
  `timezone` tables the Android client streams into.
- `get_meeting_transcript(room_name)` — earlier speech from the current
  LiveKit room, read from `mira_transcript_segment` (written by this
  plugin's `transcript_store.py` as the adapter finalizes each utterance).
  The adapter also fetches and injects the current room's transcript into
  each invoked turn automatically (see above); this tool is the on-demand
  escape hatch for recalling more history or the raw rows.
- `manage_trip_itinerary(action, platform, user_id, hermes_session_id, ...)` —
  load, link, revise, or confirm the traveller's account-wide itinerary,
  proxied to the tourism-ai-backend's `POST /gateway/planning-workspace`.
  `revise` stores an editable draft; `confirm` requires the exact current
  revision and explicit traveller approval before the backend promotes it to
  the confirmed itinerary (and clears the planning conversation so the next
  session starts fresh). There is no pre/post-turn planning hook — Hermes
  calls this only when the conversation requires that action.

The adapter injects the identifiers these tools need (`room_name`,
`platform`, `user_id`, `hermes_session_id`, and — when present in the
speaker's trusted LiveKit participant metadata — `mira_account_id` and
`aware_device_id`) into the model's context on every invoked turn (see
`_mcp_identifier_context` in `adapter.py`), since an MCP tool call carries no
implicit session context the way this plugin's own framework-registered
tools do.

The `/trips` text box is a dedicated chat surface: pressing **Send** is an
explicit Hermes invocation and does not require the `MiRA` voice wake term.
The wake term still applies to ambient speech in a live room.

A generic client-offered remote-tool channel still exists in the adapter
(`client:tool-register` / `agent:tool-call` / `client:tool-result` over the
`hermes-control` topic) for any future tool a connected client wants to
offer — it just has no MiRA-specific tool names allow-listed by default any
more. Configure `platforms.livekit.extra.remote_tools.allowed_names` to opt
one in.

## One-click setup on Windows

After Hermes is installed, open the MiRA repository and double-click:

```text
agents\hermes-livekit\Setup-HermesLiveKit.cmd
```

The launcher installs missing FFmpeg and Python dependencies, enables gateway
auto-start, applies the LiveKit configuration, validates it, and restarts the
gateway. It reuses credentials from the existing Hermes `.env` or from
`infrastructure\livekitserver-docker\.env`; if neither contains a complete
LiveKit configuration, it prompts for the three required values. The window
stays open at the end so success or an actionable error is visible. It also
creates and installs `services\hermes-mcp\.venv` when missing, discovers MiRA
database credentials from `infrastructure\.env.remote`, registers the MCP,
and opts this project into public Nominatim reverse geocoding.

## Scripted install or update

Run PowerShell from the MiRA repository root:

```powershell
.\agents\hermes-livekit\Setup-HermesLiveKit.ps1 `
  -LiveKitEnvFile .\infrastructure\livekitserver-docker\.env `
  -RestartGateway
```

The PowerShell script:

- keeps one rolling backup each of the existing Hermes `.env` and
  `config.yaml`;
- migrates Hermes configuration before applying current settings;
- installs the plugin, MiRA tourism skill, and pinned LiveKit dependencies;
- installs the canonical MiRA SOUL when the file is missing or still the
  generic Hermes starter, while preserving customized SOUL files;
- keeps transport credentials in `.env`;
- writes behavioral settings to Hermes `config.yaml`;
- keeps its temporary plugin rollback outside the discoverable plugin folder
  and removes it after validation;
- removes old `hermes-livekit.backup-*` directories that could override the
  active plugin during Hermes discovery;
- removes legacy control-bridge environment values, scheduled task, process,
  and installed bridge script; and
- optionally restarts or installs auto-start for the Hermes gateway.

Use `-InstallHermes` for a new host, `-InstallFfmpeg` if FFmpeg is missing, and
`-InstallAutoStart` to install Hermes gateway auto-start. Re-running setup reuses
existing `LIVEKIT_*` values unless replacements are supplied. Use
`-ReplaceSoul` only after reviewing a customized SOUL; setup saves the previous
file as `SOUL.md.mira.bak`.

For a private geocoder, run the PowerShell entry point with
`-ReverseGeocoderUrl https://your-nominatim-host/reverse`. Omit that parameter
to preserve an existing choice without enabling a provider on a new setup.

## Evidence routes

LiveKit sessions expose optional tourism evidence routes:

- `get_confirmed_itinerary` / `get_traveller_location` (hermes-mira-context
  MCP server) — saved itinerary, current location and local time;
- the current room's transcript is injected into each invoked turn
  automatically (see [Invocation keyterms and shared meeting
  context](#invocation-keyterms-and-shared-meeting-context)); the
  `get_meeting_transcript` MCP tool remains available for on-demand recall of
  additional history;
- `manage_trip_itinerary` (same MCP server) - account linking plus
  conversational draft revision and explicit confirmation. A draft is not a
  saved itinerary;
- Hermes web and MCP search capabilities for fresh facts, local
  recommendations, or current conditions.

Setup resolves the GUI/CLI toolset surface—including Hermes additions that are
effective but not yet present in an older saved list—and persists that same
selection for CLI, LiveKit, and configured Discord. It adds `hermes-livekit`
and removes the old `no_mcp` sentinel, so globally enabled MCP servers follow
Hermes's normal platform resolution.
The tourism skill is registered for Hermes to load when useful; it is not
concatenated into every voice prompt.

## Hermes YAML

The relevant section of `%LOCALAPPDATA%\hermes\config.yaml` is:

```yaml
platform_toolsets:
  cli: &hermes-conversation-tools
    - browser
    - clarify
    - code_execution
    - computer_use
    - cronjob
    - delegation
    - file
    - image_gen
    - memory
    - session_search
    - skills
    - terminal
    - todo
    - tts
    - vision
    - web
    - hermes-livekit
  livekit: *hermes-conversation-tools
  discord: *hermes-conversation-tools

platforms:
  livekit:
    enabled: true
    group_sessions_per_user: false
    extra:
      url: ${LIVEKIT_URL}
      api_key: ${LIVEKIT_API_KEY}
      api_secret: ${LIVEKIT_API_SECRET}
      room: ${LIVEKIT_ROOM}
      agent_name: ${LIVEKIT_AGENT_NAME}
      audio:
        silence_threshold_seconds: 0.7
        min_speech_duration_seconds: 0.3
        rms_silence_floor: 50
      vision:
        auto_attach: true
        sample_interval_seconds: 1.0
        frame_max_age_seconds: 10
        image_stream_topics:
          - test
          - hermes-image
      acknowledgements:
        enabled: true
      invocation:
        enabled: true
        keyterms:
          - Hermes
          - MiRA
        strip_keyterm: true
        standalone_followup_seconds: 5.0
      transcription:
        history_max_entries: 80
        history_max_chars: 12000
        prompt_max_entries: 12
        prompt_max_chars: 3000
      remote_tools:
        allowed_names: []   # opt in a client-offered tool by name here
        allowed_owner_prefixes:
          - agent-mira-knowledge-worker-

mcp_servers:
  hermes-mira-context:
    command: C:\path\to\services\hermes-mcp\.venv\Scripts\python.exe
    args: ["-m", "hermes_mcp.server"]
    env:
      MIRA_DATABASE_URL: "${MIRA_DATABASE_URL}"
      MIRA_AWARE_DATABASE_HOST: "${MIRA_AWARE_DATABASE_HOST}"
      MIRA_AWARE_DATABASE_PORT: "${MIRA_AWARE_DATABASE_PORT}"
      MIRA_AWARE_DATABASE_NAME: "${MIRA_AWARE_DATABASE_NAME}"
      MIRA_AWARE_DATABASE_USER: "${MIRA_AWARE_DATABASE_USER}"
      MIRA_AWARE_DATABASE_PASSWORD: "${MIRA_AWARE_DATABASE_PASSWORD}"
    enabled: true

tts:
  provider: edge
  edge:
    voice: en-NZ-MollyNeural

voice:
  auto_tts: true

display:
  busy_input_mode: steer
  platforms:
    livekit:
      streaming: false
      interim_assistant_messages: true
      long_running_notifications: true
      tool_progress: off
      busy_ack_detail: false
```

Only secrets and transport values belong in `%LOCALAPPDATA%\hermes\.env`:

```dotenv
LIVEKIT_URL=ws://127.0.0.1:7880
LIVEKIT_API_KEY=replace-me
LIVEKIT_API_SECRET=replace-me
LIVEKIT_ROOM=hermes
LIVEKIT_AGENT_NAME=MiRA
LIVEKIT_ALLOW_ALL_USERS=false
```

New installs deny unpaired users by default. If every participant in an
isolated research room must be accepted, rerun setup with `-AllowAllUsers` after
reviewing the room-token and participant-admission policy. Upgrades preserve an
existing explicit `true` or `false` value.

Windows setup and Linux deployment enable the same conversation policy. Linux
uses `configure_yaml.py --config <home>/config.yaml --conversation-only`, which
preserves models, tools, custom phrases and voices. Profile sync inherits these
settings from the base home.
The setup changes the stock US Edge voice to the New Zealand English Molly
voice, but preserves any custom voice or provider. It does not alter STT.

To route Hermes-selected delegated subtasks and background title/compression
work to the local LM Studio model without putting it in the foreground response
path, run setup with
`-ConfigureAuxiliaryModel`. The defaults target
`qwythos-9b-claude-mythos-5-1m` at `http://127.0.0.1:1234/v1`; override them
with `-AuxiliaryBaseUrl` and `-AuxiliaryModel` when needed.

## Validate

During a portal video call, open **Chat**, choose **Your agent**, and send a
message. The room's agent owner and accounts with shared access can use this
recipient. Typed turns use `client:message` on `hermes-control`, enter the same
conversation/context pipeline as push-to-talk, and reply on `hermes-chat`
without STT or TTS. Replies are visible to the room. **Everyone** retains normal
participant chat and does not invoke the agent. Voice turns still use the saved
voice settings. Both the portal and this adapter must be updated together.

Run the text-turn regression checks with:

```powershell
python -m unittest discover -s .\agents\hermes-livekit\tests -p test_text_chat.py -v
```

```powershell
$hermes = "$env:LOCALAPPDATA\hermes\hermes-agent\venv\Scripts\hermes.exe"
& $hermes config check
& $hermes gateway status
& $hermes tools list --platform discord
& $hermes plugins doctor --ci .\agents\hermes-livekit
python -m unittest discover -s .\agents\hermes-livekit\tests -v
```

The Discord tool listing must show the `hermes-livekit` toolset with all three
MiRA tools enabled. To exercise the same typed-data path used by `/trips`
against a running local room:

```powershell
$python = "$env:LOCALAPPDATA\hermes\hermes-agent\venv\Scripts\python.exe"
& $python .\agents\python-agent\scripts\verify_livekit_chat.py `
  --env-file "$env:LOCALAPPDATA\hermes\.env" `
  --room ECL `
  --message "Plan a relaxed one-day visit to Christchurch"
```

The command prints the Hermes reply as JSON. A transcript entry with no
subsequent Hermes turn usually means the installed adapter predates explicit
typed-chat invocation handling; rerun the setup command and restart the
gateway.

A useful call check is:

1. Ask a question that needs no tool. MiRA should answer directly.
2. Ask a question that requires a tool. An acknowledgement should arrive before
   the result, then MiRA should deliver the answer. During a long delegated task,
   ask a follow-up and confirm the task completes and reports back afterward.
3. Ask a multi-tool question. Hermes should choose and sequence the tools.
4. Speak during playback. MiRA should stop and listen.
5. While MiRA is working or speaking, use **Stop agent** and confirm playback
   stops immediately. Repeat with the microphone muted.
6. Speak without a keyterm. The utterance should appear in the labeled room
   transcript, but no Hermes response turn should be created.
7. Say “MiRA” plus a request. MiRA should answer using relevant context from the
   preceding ambient transcript.
8. Speak again without a keyterm. MiRA should remain quiet; repeat with a
   keyterm and confirm the correct participant name appears in context.
9. With camera and screen share enabled, refer explicitly to each source in
   separate turns. Confirm MiRA selects the current speaker's camera for the
   camera request and the room screen-share for the screen request, and that the
   gateway does not attempt voice transcription on a `.jpg` file.
10. Ask for the current location, local time, itinerary, and a detail from the
    earlier call. Confirm one answer can use all four bounded context sources.

## Runtime files

- `adapter.py` — LiveKit transport, media, voice activity, hooks, and tools.
- `__init__.py` — Hermes plugin registration and lifecycle hooks.
- `speech_stream.py` — sentence splitting for streamed speech and the
  first-response reasoning policy (text logic only).
- `transcript_store.py` — persists finalized meeting speech into the domain
  database (`mira_transcript_segment`) for both the adapter's automatic
  current-room context and the hermes-mira-context MCP server's
  `get_meeting_transcript` tool. It auto-provisions a `mira_session` row for a
  room that has none, so a room entered directly (without a portal session)
  still gets its transcript written.
- `configure_yaml.py` — atomic non-secret behavior configuration, including
  registering the hermes-mira-context MCP server.
- `assets/SOUL.md` — canonical MiRA conversational identity.
- `skills/mira-new-zealand-tourism/SKILL.md` — grounded Aotearoa tourism procedure.
- `plugin.yaml` — plugin metadata.
- `Setup-HermesLiveKit.cmd` — double-click setup for a Hermes Windows host.
- `Setup-HermesLiveKit.ps1` — repeatable Windows install/update and migration.
- `tests/test_adapter.py` — adapter behavior tests.

Personal Kokoro voice choices are managed in the portal's **My Agent** page.
The profile reconciler writes each agent's `tts.openai.voice` in its own
`config.yaml`. The LiveKit adapter keeps the background reply (including
post-handler auto-TTS) inside the routed profile's runtime scope, so concurrent
rooms use their respective voices and credentials.


### Built-in meeting context

Every invoked meeting turn reads the database-backed Android phone snapshot,
saved room itinerary and speaker-labelled meeting transcript before the model
runs. These capabilities are plugin behavior and do not depend on SOUL.md.
Location/time answers use the phone measurement timestamp, accuracy and staleness;
the backend calculates current local time from the GPS coordinates and IANA zone,
including daylight saving. The browser map viewport is never a location source.
A missing or withdrawn phone share stays unavailable; delayed AWARE batches do
not replace it. A stale fix and its timezone describe only the last-known place.

Native `get_local_events`, `get_traveller_location`, `get_confirmed_itinerary` and
`get_meeting_transcript` tools can refresh/expand the context. They take no room,
account or device identifiers: the gateway binds them to the active room for the
entire model/tool loop, including concurrent meetings. Expanded reads are capped
at 12,000 UTF-8 bytes with `offset`, `limit` and snapshot-checked continuation.
Transcript recall covers the latest 500 persisted utterances. The profile reconciler enables the plugin toolset for every
profile, including profiles with a blank or edited SOUL. The MCP location tool
also accepts `room_name` to use the same consent-aware phone snapshot.


The meeting evidence builder also includes current connected people, even when
silent. Historical speakers are not represented as still present. Its byte
budgets cover transcript attribution and JSON serialization; long transcripts
retain labeled older excerpts plus recent speech. Oversized itinerary items
and tags are omitted whole with an explicit marker. Original source rows remain persisted; scoped tools explicitly report rows
too large to fit rather than presenting truncated facts; a compacted excerpt is never a confirmed fact.

`owner_location` is independently resolved by the backend from the registered
room owner's account. `latest_location` continues to describe the room's
freshest shared phone, which can belong to a companion. A missing owner's fix
must never be filled from that companion or an earlier conversation summary.
Both fields preserve measurement time, staleness and GPS-derived local time.


Daily event research can run through Hermes cron while the Tourism backend owns
eligibility, consent, geocoding, daily leases and result storage. Set backend
`MIRA_EVENT_DISCOVERY_EXECUTOR=hermes` to select this path. The deterministic
backend worker remains an alternative (`backend`); it returns without searching
when Hermes is selected. The owner-only web/Android cue stays silent until expanded. `Ask agent`
passes only a suggestion ID; the plugin reloads current server evidence and
responds in text without TTS. See the repository architecture document
`docs/architecture/10-agentic-context-awareness.md` for configuration and rollout.
Managed conversation defaults enable automatic Hermes compression at 50% of the
configured model window, with deterministic fallback if summary generation
fails. Live evidence always supersedes stale memories for mutable facts.


Authorized turns now receive bounded fresh screen/camera context even without
visual keywords, unless media was explicitly selected. At most two automatic
frames are attached, each capped at 1600 pixels on the longest edge. Samples are
rechecked for age after context reads. To retain visual-keyword-only behavior,
set `platforms.livekit.extra.vision.context_on_invoke: false`; the existing
`vision.auto_attach: false` disables automatic attachment entirely.


### Hermes cron event research

Install the updated plugin and configure the Hermes profile with `TAVILY_API_KEY`
in its secret `.env`, `web.search_backend: tavily`, `web.extract_backend: tavily`,
and the `web-tavily` plugin enabled. The backend retains the geocoder credential;
Hermes never needs raw GPS in its web queries. The host profile needs its existing
`MIRA_DATABASE_URL`, `MIRA_BACKEND_URL`, Ed25519 worker signing-key path/key ID and
matching backend issuer/audience. Signing keys stay out of model-visible files.

Run with the Hermes interpreter, from the installed plugin directory:

```text
python configure_event_cron.py --home <existing-host-Hermes-home>
```

This creates/updates one paused job. After migration 14, authenticated backend
connectivity, provider checks and a model-run check pass, use the same command
with `--enable`. The backend must have `MIRA_EVENT_DISCOVERY_ENABLED=true` and
`MIRA_EVENT_DISCOVERY_EXECUTOR=hermes`. Keep the Hermes gateway running. Do not
also enable the Linux/Windows discovery scheduler for this execution path.

The one-minute cron preflight asks the backend to claim one eligible owner/day.
It checks the phone's current timezone and local hour, so it does not rely on a
fixed host timezone or newer per-job-timezone support. No eligible owner means
`wakeAgent:false` and no model call. An interrupted run resumes its current
journal; an expired ten-minute lease can be reclaimed by the backend. Candidate
scans have a cursor, a 50-session limit and a 20-second soft deadline (an in-flight
backend request can take longer). This deployment processes one research task
at a time; large fleets need partitioned host ownership/queues.

The job exposes only four research tools. They wrap Hermes native search and
unprocessed page extraction, cap each at three calls per task, and persist call
counters before requests. All permitted localities must be searched successfully
before publishing. The model chooses at most eight observed source IDs; the
trusted wrapper submits original titles, URLs and excerpts, never model-created
source prose. Each call rechecks consent/location through the backend. Page
inspection can guide ranking, but published sources remain explicitly unverified
leads: no machine-guaranteed event dates or availability are claimed.

`deliver: local` and `[SILENT]` keep cron output out of live chat and TTS. Results
enter the existing quiet cue only through the scoped backend completion route.
The backend accepts `discovery:write` only from a session-bound context worker,
checks lease/owner/day/itinerary/location again, and rejects stale completions.
Do not place this host-wide dispatcher in each traveller's profile.


### Runtime compatibility and packaging

Windows setup and the Linux deployment use `runtime-files.txt` as their shared
plugin package manifest. Both check `check_runtime.py` before changing the host
configuration. The check requires actual profile/secret isolation and cron APIs;
it does not infer compatibility from a version label or weaken isolation when an
API is missing. Run it with the target interpreter and `--runtime-root` before
scheduling an upgrade. The profile used for this read-only probe is disposable.

The cron preflight loads research code as a package, so the plugin's `tools.py`
cannot shadow Hermes's own tools package. Deferred platform discovery registers
the research toolset as well as meeting tools. Internal background completions
retain the originating reply modality without starting a user-turn acknowledgement.


## Private agent interactions

The default is private to the bound owner account. `interaction_privacy.py`
resolves authenticated owner identities and scopes sharing to the current room
occupancy and turn generation. Reply data/events use destination identities;
empty owner resolution drops private data instead of broadcasting. Media
permissions deny non-owners before initial publication. With a Unity renderer,
signed `privacy` relay packets set equivalent audio/video permissions before
playback. Native transcripts and public state attributes do not expose private
agent interactions. Public human conversation can still be persisted as context.

Only the owner may send `client:control / interaction-privacy` with a boolean
`shared`. Collaborator authorization alone is insufficient. Sharing is not
retroactive: private holds capture their permission generation before STT, typed
turns before invocation, and background completions lacking the originating
permission ticket remain private. Private mode requires explicit Hold to talk or
typed agent messages; public-microphone wake phrases are disabled in that mode.

Private holds send `private_audio:true` in `push-to-talk-start`, then bounded
`client:private-audio` packets containing the matching `request_id`, `sample_rate`
48000, and base64 mono s16le PCM. They use a destination-addressed control channel,
never room audio publication. The server validates owner/control permission,
request binding, format and a 60-second byte cap. Public mic teardown does not
clear a private hold. The clients must be updated together with this plugin and
the Unity appearance service; they require privacy protocol version 1.

The earlier text-chat note about replies being visible to the whole room is
superseded by this default. Sharing is an explicit owner choice for new replies.

### Private walking directions

After the owner confirms a walking route, the Beam sends a hermes-control packet
with type client:control, action walking-cue, a fresh 32-character lowercase hex
request_id, and one cue from Start, Left, Right, Straight, Back, Check or Arrived.
Cancel with the same request_id stops just that cue. No route geometry, destination,
or arbitrary speech text is accepted. Only the authorized room owner can use this
control, including in a shared meeting.

The adapter renders the instruction in the current room agent's voice profile
and plays it through the agent's private LiveKit track. These cues do not create
chat turns or enter itinerary memory. The agent:walking-cue event goes back only
to the requesting participant. Its accepted field indicates completed playout.
A canceled, superseded or interrupted request cannot release a later stop.
