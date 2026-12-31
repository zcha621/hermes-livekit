"""hermes-livekit — LiveKit voice gateway plugin for hermes-agent.

Registers a ``livekit`` platform via the ``hermes_agent.plugins`` entry
point. No core hermes-agent edits are required — every integration touch
point uses an existing ``register_platform()`` hook.
"""

import json
import logging
import os

try:
    from gateway.platforms._shared import get_scoped_secret as _getenv
except ImportError:  # Hermes releases before profile-scoped credentials.
    _getenv = os.getenv
import re
import uuid
from pathlib import Path
from typing import Optional

try:
    from .adapter import (  # type: ignore[import-not-found]  # noqa: E402
        LIVE_ADAPTERS,
        active_room,
        active_turn,
        LiveKitAdapter,
        MultiRoomLiveKitAdapter,
        check_livekit_requirements,
    )
    from .runtime_context import remember_session_context, session_context, set_request_context_ready
    from .speech_stream import (
        changed_request_parts, first_response_request, known_arguments_request, last_user_text,
        live_context_request, request_parts, service_tier_request,
    )
except ImportError:  # Direct-file test and legacy entry-point compatibility.
    from adapter import (  # noqa: E402
        LIVE_ADAPTERS,
        active_room,
        active_turn,
        LiveKitAdapter,
        MultiRoomLiveKitAdapter,
        check_livekit_requirements,
    )
    from runtime_context import remember_session_context, session_context, set_request_context_ready
    from speech_stream import (
        changed_request_parts, first_response_request, known_arguments_request, last_user_text,
        live_context_request, request_parts, service_tier_request,
    )

logger = logging.getLogger("gateway.platforms.livekit")

__all__ = ["register", "LiveKitAdapter", "check_livekit_requirements"]

_PLUGIN_ROOT = Path(__file__).resolve().parent
_TOURISM_SKILL_PATH = (
    _PLUGIN_ROOT / "skills" / "mira-new-zealand-tourism" / "SKILL.md"
)

_TEXT_TOOL_CALL_RE = re.compile(
    r"<tool_call>\s*(\{.*?\})\s*</tool_call>",
    re.IGNORECASE | re.DOTALL,
)


def _qwen_realtime_request_middleware(**kwargs):
    """Put Spark's native non-thinking flag on realtime LiveKit requests."""
    if str(kwargs.get("platform") or "").lower() != "livekit":
        return None
    if "qwen3" not in str(kwargs.get("model") or "").lower():
        return None
    request = kwargs.get("request")
    if not isinstance(request, dict):
        return None
    updated = dict(request)
    current_extra_body = updated.get("extra_body")
    extra_body = (
        dict(current_extra_body) if isinstance(current_extra_body, dict) else {}
    )
    extra_body["enable_thinking"] = False
    updated["extra_body"] = extra_body

    messages = updated.get("messages")
    if isinstance(messages, list):
        rewritten_messages = list(messages)
        for index in range(len(rewritten_messages) - 1, -1, -1):
            message = rewritten_messages[index]
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            rewritten = dict(message)
            content = rewritten.get("content")
            if isinstance(content, str):
                if "/no_think" not in content:
                    rewritten["content"] = content.rstrip() + "\n\n/no_think"
            elif isinstance(content, list):
                parts = list(content)
                parts.append({"type": "text", "text": "/no_think"})
                rewritten["content"] = parts
            rewritten_messages[index] = rewritten
            break
        updated["messages"] = rewritten_messages
    return {
        "request": updated,
        "reason": "livekit_qwen_realtime_nonthinking",
    }


# Tools a meeting turn calls most, with their arguments in short form: the model
# may invoke them through the tool bridge without first loading their schemas.
KNOWN_TOOL_ARGUMENTS = {
    "search_destination_knowledge": '{"query": "what the traveller wants, naming the destination"}',
}


def _supported_reasoning_efforts(kwargs):
    """Reasoning levels the turn's model route is known to accept, or ``None``."""
    if str(kwargs.get("provider") or "").strip().lower() != "openai-codex":
        return None
    try:
        from agent.reasoning_effort import codex_supported_efforts
        return tuple(codex_supported_efforts(kwargs.get("model")))
    except Exception:
        return None


def _turn_live_context(adapter, turn, request, session_id) -> str:
    """The live meeting context that a LiveKit model request carries."""
    context = ""
    if turn is not None:
        pick = getattr(adapter, "live_context_for", None)
        context = (pick(turn, last_user_text(request)) if callable(pick)
                   else str(getattr(turn, "_livekit_live_context", "") or ""))
    session_id = str(session_id or "")
    if context and session_id:
        remember_session_context(session_id, context)
    elif turn is None and session_id:
        # A turn that Hermes starts by itself keeps the context of the last turn a participant started.
        context = session_context(session_id)
    return context


# The parts of the last model request of each recent conversation.
_REQUEST_PARTS: dict[str, list] = {}
_REQUEST_PARTS_KEPT = 16


def _note_request_prefix(session_id, request) -> None:
    """Log where a conversation's request stopped repeating the one before it.

    The provider bills and computes a repeated start of a request at a
    fraction of the cost, so a part that changes early in the prompt makes
    every turn slower. The log names that part; it is silent while requests
    only grow. The request is compared as Hermes built it: the live context
    that this plugin adds moves to the newest message on every turn. The
    provider reuses only the instructions and tools for the first request of
    a turn (8,704 of 13,900 to 21,300 tokens in January 2027, about 0.04 s
    of first-token time per 1,000 tokens), probably for that reason.
    """
    session_id = str(session_id or "")
    if not session_id:
        return
    try:
        parts = request_parts(request)
        before = _REQUEST_PARTS.pop(session_id, None)
        _REQUEST_PARTS[session_id] = parts
        while len(_REQUEST_PARTS) > _REQUEST_PARTS_KEPT:
            _REQUEST_PARTS.pop(next(iter(_REQUEST_PARTS)))
        changes = changed_request_parts(before, parts) if before else []
    except Exception:
        logger.debug("LiveKit request comparison failed", exc_info=True)
        return
    if changes:
        logger.info("[Livekit] Model request stopped repeating the previous one at %s", "; ".join(changes))


def _voice_first_response_middleware(**kwargs):
    """Shorten the model's part of a LiveKit turn.

    The turn's live meeting context travels with each request, so that the
    system prompt stays the same and Hermes keeps the conversation's agent.

    Every meeting turn may call the destination search without a describe
    step. A spoken turn also keeps its conversational model calls on a light
    effort: the first call is what the traveller waits on, since it either
    answers directly or picks a tool, and calls that follow only lookups are
    the same kind of work. A turn that uses any other tool, a speaker who
    asks for careful thought, typed chat and every other platform keep the
    configured effort.
    """
    if str(kwargs.get("platform") or "").lower() != "livekit":
        return None
    adapter, turn = active_room.get(), active_turn.get()
    request, reasons = kwargs.get("request"), []
    _note_request_prefix(kwargs.get("session_id"), request)
    placed = live_context_request(request, _turn_live_context(adapter, turn, request, kwargs.get("session_id")))
    if placed is not None:
        request = placed
        reasons.append("livekit_live_context")
    if adapter is None or turn is None:
        return {"request": request, "reason": "+".join(reasons)} if reasons else None
    described = known_arguments_request(request, KNOWN_TOOL_ARGUMENTS)
    if described is not None:
        request = described
        reasons.append("livekit_known_tool_arguments")
    if not getattr(turn, "_livekit_text_only", False):
        lowered = first_response_request(
            request,
            api_call_count=kwargs.get("api_call_count") or 0,
            effort=adapter.first_response_effort(),
            user_text=str(getattr(turn, "text", "") or ""),
            supported=_supported_reasoning_efforts(kwargs),
        )
        if lowered is not None:
            request = lowered
            reasons.append("livekit_voice_first_response_effort")
        tier = getattr(adapter, "voice_service_tier", None)
        faster = service_tier_request(
            request, tier() if callable(tier) else "", provider=kwargs.get("provider"),
            api_call_count=kwargs.get("api_call_count") or 0,
        )
        if faster is not None:
            request = faster
            reasons.append("livekit_voice_service_tier")
    if not reasons:
        return None
    return {"request": request, "reason": "+".join(reasons)}


def _on_stream_delta_hook(**kwargs) -> None:
    """Speak a LiveKit reply sentence by sentence while the model writes it."""
    if kwargs.get("kind") != "text" or str(kwargs.get("surface") or "").lower() != "livekit":
        return
    adapter, turn = active_room.get(), active_turn.get()
    if adapter is not None and turn is not None:
        adapter.schedule_reply_text(turn, kwargs.get("iteration"), str(kwargs.get("delta") or ""))


def _on_post_api_request_hook(**kwargs) -> None:
    """Normalize Qwen's text-encoded tool decision before Hermes dispatch.

    The Spark Qwen3-VL chat template can emit a correct ``<tool_call>`` JSON
    block while its OpenAI-compatible server leaves ``message.tool_calls``
    empty. Hermes otherwise strips the block as non-user-facing markup and
    retries the whole model request. This hook translates only that existing
    model decision into Hermes's canonical response type; tool selection,
    registry validation, approval, and execution remain owned by Hermes.
    """
    if str(kwargs.get("platform") or "").lower() not in {"livekit", "discord"}:
        return
    if "qwen3" not in str(kwargs.get("model") or "").lower():
        return
    assistant_message = kwargs.get("assistant_message")
    if assistant_message is None or getattr(assistant_message, "tool_calls", None):
        return
    content = getattr(assistant_message, "content", None)
    if not isinstance(content, str) or "<tool_call>" not in content.lower():
        return

    try:
        from agent.transports.types import ToolCall
    except Exception:
        logger.debug("Qwen text tool-call compatibility type unavailable", exc_info=True)
        return

    tool_calls = []
    valid_matches = []
    for match in _TEXT_TOOL_CALL_RE.finditer(content):
        try:
            payload = json.loads(match.group(1))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        name = str(payload.get("name") or "").strip()
        arguments = payload.get("arguments")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]{0,127}", name):
            continue
        if not isinstance(arguments, dict):
            continue
        tool_calls.append(
            ToolCall(
                id=f"call_{uuid.uuid4().hex[:24]}",
                name=name,
                arguments=json.dumps(arguments, ensure_ascii=False),
            )
        )
        valid_matches.append(match)

    if not tool_calls:
        return
    visible = content
    for match in reversed(valid_matches):
        visible = visible[: match.start()] + visible[match.end() :]
    assistant_message.content = visible.strip() or None
    assistant_message.tool_calls = tool_calls
    assistant_message.finish_reason = "tool_calls"
    logger.info(
        "normalized %d Qwen text tool call(s) for %s",
        len(tool_calls),
        str(kwargs.get("platform") or "?"),
    )

def _on_pre_tool_call_hook(**kwargs) -> None:
    """Acknowledge the first tool only in the originating LiveKit turn."""
    adapter = active_room.get()
    if adapter is not None:
        adapter.pause_reply_stream(active_turn.get())
        adapter.bind_tool_acknowledgement_session(str(kwargs.get("session_id") or ""))
        adapter.schedule_tool_acknowledgement(
            session_id=str(kwargs.get("session_id") or ""),
            turn_id=str(kwargs.get("turn_id") or ""),
            tool_call_id=str(kwargs.get("tool_call_id") or ""),
        )


def _on_session_finalize_hook(session_id="", **kwargs) -> None:
    """Cancel pending remote tool calls when the user resets the session.

    Hermes fires ``on_session_finalize`` from ``_handle_reset_command`` —
    i.e. when the user issues ``/new``. The adapter's proxy coroutines are
    blocked on per-call futures; without this hook they'd hang until the
    per-call timeout.
    """
    if not session_id:
        return
    for adapter in list(LIVE_ADAPTERS):
        try:
            if adapter._tool_ack_session_id == session_id:
                adapter._finish_tool_acknowledgement_turn()
            n = adapter.cancel_pending_tool_calls_for_session_reset(session_id)
            if n:
                logger.info("session finalize: cancelled %d in-flight remote tool call(s)", n)
        except Exception as exc:
            logger.debug("session-finalize cleanup failed for %s: %s", adapter, exc)


_LIVEKIT_PLATFORM_HINT = """This conversation arrived through LiveKit. Speech is
already transcribed, and a recent camera or shared-screen frame may be attached
when the participant explicitly refers to visual context. Traveller context —
their confirmed itinerary, current location and local time, and earlier speech
from this meeting — is available through the hermes-mira-context MCP server's
tools and built-in get_local_events, get_confirmed_itinerary, get_traveller_location and
get_meeting_transcript tools, alongside Hermes's normal tools, skills, and other
MCP servers. These basic capabilities are independent of SOUL/persona settings.
Fresh database phone GPS, local time and the saved plan are supplied each turn.
For explicit location or time questions, use that fresh database result or call
get_traveller_location again. Never infer the traveller's location from a browser
map viewport, camera, persona or past conversation. Distinguish the on-site phone
participant from the remote speaker; report stale fixes as last known and missing
GPS as unavailable. Refer to the saved itinerary for planning and use the
speaker-labelled meeting transcript to recall what participants said.
Answer directly when fresh evidence suffices. Open a spoken answer with a
complete sentence of two to six words that already gives the answer or your
view, never a stock filler; it is spoken while you write the rest. When a spoken request needs a
lookup, do not keep the speaker waiting for it. Start your first step with one
sentence of under fifteen words: your likely answer or pick when you already
have one, with what you are confirming ("I'd take the coast road; let me check
it's open."), or else what you are checking, specific to the request. Make
exactly one tool call in that first step, search_destination_knowledge when it
fits: more calls in that step delay the sentence. Make the other lookups
together in the next step. After the lookups do not say the pick again: start
with what you found ("Yes, it's open all day.") or with the correction, then
add only what is new.
Keep a spoken request to quick lookups, destination knowledge and web
searches, unless the speaker asks you to check carefully, research or plan: do
not open web pages or run code for it. Say what you could not confirm and
offer to look further.
search_destination_knowledge needs only {"query": "..."}: call it without
describing it first.
For longer searches, give one useful update when a finding changes the options.
Never read out a research log.
For lengthy independent work, use delegate_task when available. Follow its
background-delivery instructions: once dispatched, give a short status and end
your turn so you can respond to the user while the work continues. Handle the
completion message and update the user; never claim success before the result.
Answer follow-up questions naturally and preserve unfinished work unless the
user explicitly asks to stop it. Do not narrate internal tool names or reasoning.
For this realtime Qwen route, respond without extended reasoning so a selected
tool can start immediately.
/no_think"""


def _env_enablement() -> Optional[dict]:
    """Seed ``PlatformConfig.extra`` from env vars during gateway config load.

    Called by the platform registry BEFORE the adapter is constructed, so
    ``hermes gateway status`` reflects env-only configuration without
    instantiating the LiveKit SDK. Returns ``None`` when LiveKit isn't
    minimally configured; the caller skips auto-enabling.
    """
    url = (_getenv("LIVEKIT_URL") or "").strip()
    api_key = (_getenv("LIVEKIT_API_KEY") or "").strip()
    api_secret = (_getenv("LIVEKIT_API_SECRET") or "").strip()
    if not (url and api_key and api_secret):
        return None

    room = _getenv("LIVEKIT_ROOM", "hermes")
    seed: dict = {
        "url": url,
        "api_key": api_key,
        "api_secret": api_secret,
        "room": room,
        "agent_avatar": _getenv("LIVEKIT_AGENT_AVATAR", ""),
    }

    # Do not seed agent_name here. Hermes applies this mapping with
    # ``PlatformConfig.extra.update()``, so an environment fallback would
    # overwrite the explicit platforms.livekit.extra.agent_name saved by the
    # MiRA portal. LiveKitAdapter already falls back to LIVEKIT_AGENT_NAME when
    # no configured value exists.

    # LiveKit's adapter only ever joins one room, so the room IS the home
    # channel by definition. Default LIVEKIT_HOME_CHANNEL to LIVEKIT_ROOM
    # unless explicitly overridden — keeps cron / cross-platform delivery
    # sensible without requiring the user to duplicate the value.
    home = (_getenv("LIVEKIT_HOME_CHANNEL") or room).strip()
    if home:
        os.environ.setdefault("LIVEKIT_HOME_CHANNEL", home)
        seed["home_channel"] = {
            "chat_id": home,
            "name": _getenv("LIVEKIT_HOME_CHANNEL_NAME", "Home"),
        }
    return seed


def _is_connected(cfg) -> bool:
    """True when the gateway should consider LiveKit configured.

    Mirrors the ``cfg.extra.get(

url)`` check that the kortexa branch
    inlined in ``_PLATFORM_CONNECTED_CHECKERS``. The url is the load-bearing
    field — without it, neither the SDK nor presence polling can run.
    """
    try:
        return bool((cfg.extra or {}).get("url"))
    except Exception:
        return False


def _interactive_setup() -> None:
    """Prompt the user for LiveKit credentials and persist to .env.

    Minimal first-pass setup — falls back to instructions when the
    interactive helpers aren't importable. The standalone-platform
    setup wizard in ``hermes_cli/gateway.py`` covers most env-driven
    setups; this is a plugin-side fallback for ``hermes config`` flows
    that bypass that wizard.
    """
    try:
        from hermes_cli.config import set_env_value
    except Exception:
        print("LiveKit interactive setup requires a hermes-agent install.")
        print("Set these env vars manually in your .env:")
        print("  LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET")
        print("  LIVEKIT_ROOM (default: hermes)")
        return

    print("\\nLiveKit setup (press Enter to skip a value)")
    url = input("  LIVEKIT_URL (wss://...): ").strip()
    if url:
        set_env_value("LIVEKIT_URL", url)
    api_key = input("  LIVEKIT_API_KEY: ").strip()
    if api_key:
        set_env_value("LIVEKIT_API_KEY", api_key)
    api_secret = input("  LIVEKIT_API_SECRET: ").strip()
    if api_secret:
        set_env_value("LIVEKIT_API_SECRET", api_secret)
    room = input("  LIVEKIT_ROOM (default: hermes): ").strip()
    if room:
        set_env_value("LIVEKIT_ROOM", room)
    print("LiveKit settings saved.")


def _create_livekit_adapter(config):
    """The process home owns transport; routed profiles expose tools only."""
    from hermes_constants import get_hermes_home, get_process_hermes_home
    if get_hermes_home().resolve() != get_process_hermes_home().resolve():
        return None
    return MultiRoomLiveKitAdapter(config)


def register(ctx) -> None:
    """Plugin entry point — called by the hermes-agent plugin loader.

    Registers a ``livekit`` platform that can be enabled in
    ``~/.hermes/config.yaml`` (``platforms.livekit.enabled: true``) and
    auto-configures from ``LIVEKIT_URL`` / ``LIVEKIT_API_KEY`` /
    ``LIVEKIT_API_SECRET`` env vars.
    """
    ctx.register_platform(
        name="livekit",
        label="LiveKit",
        adapter_factory=_create_livekit_adapter,
        check_fn=check_livekit_requirements,
        is_connected=_is_connected,
        required_env=["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"],
        install_hint="pip install hermes-livekit  # adds livekit + livekit-api SDKs",
        setup_fn=_interactive_setup,
        # Env-driven auto-config: seeds PlatformConfig.extra + home_channel
        # from LIVEKIT_* env vars, so env-only setups show up in
        # `hermes gateway status` without instantiating the adapter.
        env_enablement_fn=_env_enablement,
        # Cron home-channel delivery support.
        cron_deliver_env_var="LIVEKIT_HOME_CHANNEL",
        # Auth env vars
        allowed_users_env="LIVEKIT_ALLOWED_USERS",
        allow_all_env="LIVEKIT_ALLOW_ALL_USERS",
        # Display
        emoji="🤖‍♂️",
        # LiveKit identities are not phone numbers / emails
        pii_safe=False,
        # /update from a voice channel makes no sense
        allow_update_command=False,
        # LLM guidance — delivered to run_agent.py via PlatformEntry.platform_hint
        platform_hint=_LIVEKIT_PLATFORM_HINT,
    )

    # Register the domain guidance as a normal Hermes skill. It is deliberately
    # not injected into every LiveKit prompt: Hermes decides when to load it.
    try:
        ctx.register_skill("mira-new-zealand-tourism", _TOURISM_SKILL_PATH)
    except Exception as exc:
        logger.debug("tourism skill registration failed: %s", exc)

    # Itinerary save/confirm as native tools, not MCP: this deployment's
    # model has never once successfully invoked an MCP-prefixed tool, while
    # natively-registered tools are called reliably (see itinerary_tools.py's
    # docstring for the evidence).
    try:
        try:
            from .itinerary_tools import register_tools
        except ImportError:
            from itinerary_tools import register_tools
        register_tools(ctx)
    except Exception:
        logger.exception("could not register the itinerary save/confirm tools")

    try:
        from .context_tools import register_tools as register_context_tools
    except ImportError:
        from context_tools import register_tools as register_context_tools
    register_context_tools(ctx)
    try:
        from .destination_knowledge import register_tools as register_knowledge_tools
    except ImportError:
        from destination_knowledge import register_tools as register_knowledge_tools
    register_knowledge_tools(ctx)
    try:
        from .event_research import register_tools as register_research_tools
    except ImportError:
        from event_research import register_tools as register_research_tools
    register_research_tools(ctx)

    # The adapter supplies fresh database context independently of tool choice.
    # Hermes owns the normal model/tool loop. The post-API hook normalizes the
    # configured Qwen server's text-encoded tool-call wire format; the lifecycle
    # hook releases in-flight futures during reset.
    try:
        ctx.register_middleware("llm_request", _qwen_realtime_request_middleware)
        ctx.register_middleware("llm_request", _voice_first_response_middleware)
        set_request_context_ready()
        ctx.register_hook("on_stream_delta", _on_stream_delta_hook)
        ctx.register_hook("pre_tool_call", _on_pre_tool_call_hook)
        ctx.register_hook("post_api_request", _on_post_api_request_hook)
        ctx.register_hook("on_session_finalize", _on_session_finalize_hook)
    except Exception as exc:
        logger.debug("hook registration failed: %s", exc)

