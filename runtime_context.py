"""Task-local meeting bindings shared by separately imported profile plugins.

Hermes gives each profile its own plugin module namespace. The transport and
the routed tool handler must nevertheless read the same ContextVars. Store
only those variables under a stable process module, never credentials or a
process-global current room. Values remain isolated across concurrent tasks.
"""
from collections import OrderedDict
from contextvars import ContextVar
import sys
import threading
from types import ModuleType

_candidate = ModuleType("_mira_livekit_runtime_context_v1")
_candidate.active_room = ContextVar("mira_context_room", default=None)
_candidate.active_turn = ContextVar("mira_context_turn", default=None)
_candidate.service_settings = ContextVar("mira_meeting_service_settings", default=None)
_shared = sys.modules.setdefault(_candidate.__name__, _candidate)

active_room = _shared.active_room
active_turn = _shared.active_turn
service_settings = _shared.service_settings

# Live context that travels with model requests (see speech_stream.live_context_request).
# "ready" says a request middleware is registered to deliver it. "sessions" keeps the
# context last sent for each Hermes session, for the turns Hermes starts by itself.
SESSION_CONTEXTS_MAX = 64
if not hasattr(_shared, "request_context"):
    _shared.request_context = {"ready": False, "sessions": OrderedDict(), "lock": threading.Lock()}
_request_context = _shared.request_context


def request_context_ready() -> bool:
    return bool(_request_context["ready"])


def set_request_context_ready(ready: bool = True) -> None:
    _request_context["ready"] = bool(ready)


def remember_session_context(session_id: str, context: str) -> None:
    with _request_context["lock"]:
        sessions = _request_context["sessions"]
        sessions[session_id] = context
        sessions.move_to_end(session_id)
        while len(sessions) > SESSION_CONTEXTS_MAX:
            sessions.popitem(last=False)


def session_context(session_id: str) -> str:
    with _request_context["lock"]:
        return _request_context["sessions"].get(session_id, "")
