"""Sentence streaming and the realtime reasoning policy for LiveKit voice turns.

A spoken reply used to wait for the whole model response and then for the
synthesis of its opening passage. These helpers let the adapter start speaking
the first sentence while the model is still writing the rest, and keep the
first model call of a voice turn on a light reasoning effort.

Pure text logic only: no LiveKit, Hermes, audio or network imports.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Optional

# The first passage decides how soon the traveller hears anything, so it may
# end at a clause; later passages always end at a sentence. A slow synthesizer
# needs half a second plus the length of the passage, so a short opening clause
# ("Pack reef-safe sunscreen;") is worth speaking on its own.
FIRST_CLAUSE_MIN_CHARS = 16
# A cut without punctuation, before a phrase, needs more said before it.
FIRST_PHRASE_MIN_CHARS = 28
# An opening phrase is cut off only from a sentence that runs on at least this far.
FIRST_PHRASE_TAIL_CHARS = 24
SENTENCE_MIN_CHARS = 12
CHUNK_MAX_CHARS = 260
# Letters and digits that identify the end of spoken text inside a changed final reply.
SPOKEN_TAIL_CHARS = 24

_ABBREVIATION_RE = re.compile(
    r"(?:\b(?:[a-z]|dr|mr|mrs|ms|st|mt|rd|ave|prof|vs|etc|no|approx|e\.g|i\.e)\.)$", re.I)
_LIST_NUMBER_RE = re.compile(r"(?:^|\s)\d{1,2}\.$")
# Terminal punctuation, optional closing quotes or brackets, then whitespace
# and the first character of what follows.
_SENTENCE_END_RE = re.compile(r"[.!?…]+[\"'”’)\]]*(\s+)(?=\S)")
# A dash often joins two clauses without spaces ("the Viaduct—it is an easy walk");
# between digits it is a range ("10–12") and never a break.
_CLAUSE_END_RE = re.compile(r"(?:[,;:](?=\s)|(?<!\d)[—–]|[—–](?!\d))(\s*)(?=\S)")
_LINE_END_RE = re.compile(r"[ \t]*\n\s*(?=\S)")
# Words that open a new phrase, where a speaker may pause briefly mid-sentence.
# Words that usually complete the phrase before them ("of", "to", "and") are left out.
_PHRASE_START_RE = re.compile(
    r"(?<=\w)(\s+)(?=(?:from|through|with|near|along|across|between|towards?|because|while|where|which"
    r"|although|until)\s+\S)", re.I)
_ANY_END_RE = re.compile(r"[.!?…,;:—–\n]")
_SENTENCE_CLOSED_RE = re.compile(r"[.!?…]+[\"'”’)\]]*$")
# Material the final-reply sanitizer handles with whole-text rules. Seeing any
# of it stops streaming for the reply; the complete text is spoken afterwards.
_UNSAFE_RE = re.compile(r"```|<|>|\bMEDIA:")
_SPOKEN_END = " \t\r\n.,;:!?…\"'”’)]—–-"

REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
DELIBERATE_REQUEST_RE = re.compile(
    r"\b(?:think(?:ing)?\s+(?:(?:it|this|that|about\s+(?:it|this|that))\s+)?"
    r"(?:through|over|carefully|hard|deeply|step\s+by\s+step)"
    r"|take\s+your\s+time|step[\s-]+by[\s-]+step|in\s+(?:great\s+)?detail"
    r"|(?:detailed|thorough|careful)\s+(?:plan|itinerary|comparison|analysis|answer|research)"
    r"|(?:carefully|thoroughly)\s+(?:plan|compare|consider|analy[sz]e|check|research)"
    r"|deep\s+dive)\b",
    re.I,
)


def speakable(text: str) -> str:
    """Remove visual-only syntax from one passage, as the final-reply path does."""
    text = re.sub(r"`[^`]+`", "", str(text or ""))
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"(?:~|/|[A-Z]:\\)[\w./\\-]+", "", text)
    text = re.sub(r"[*_`#\[\]()]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def is_unsafe(text: str) -> bool:
    return bool(_UNSAFE_RE.search(str(text or "")))


class SentenceStream:
    """Turn text deltas into complete sentences as soon as each one ends."""

    def __init__(self, *, first_clause: bool = True, first_phrase: bool = False) -> None:
        self._pending = ""
        self._first = first_clause
        # Also end the opening at a phrase when the sentence has no earlier pause:
        # for a slow synthesizer, which takes as long as the passage is.
        self._phrase = first_phrase

    def feed(self, delta: str) -> list[str]:
        self._pending = (self._pending + str(delta or "")).lstrip()
        sentences: list[str] = []
        while True:
            cut = self._boundary()
            if cut is None:
                return sentences
            end, resume = cut
            sentence = self._pending[:end].strip()
            self._pending = self._pending[resume:]
            if sentence:
                sentences.append(sentence)
                self._first = False

    def flush(self) -> str:
        tail, self._pending = self._pending.strip(), ""
        return tail

    def take_complete(self) -> str:
        """The pending text when it reads as a whole sentence, else ``""``.

        For a model that has stopped writing text: a sentence it closed is ready
        to speak although nothing follows it yet.
        """
        text = self._pending.strip()
        if (len(text) < SENTENCE_MIN_CHARS or not _SENTENCE_CLOSED_RE.search(text)
                or _ABBREVIATION_RE.search(text.rstrip("\"'”’)]")) or _LIST_NUMBER_RE.search(text)):
            return ""
        self._pending, self._first = "", False
        return text

    def _boundary(self) -> Optional[tuple[int, int]]:
        """Earliest usable (end of sentence, start of the next) in the pending text."""
        text = self._pending
        candidates: list[tuple[int, int]] = []
        for match in _SENTENCE_END_RE.finditer(text):
            opening = text[:match.start(1)]
            if len(opening.strip()) < SENTENCE_MIN_CHARS:
                continue
            # "Mt. Eden" and "e.g. this" continue the sentence; so does a list number.
            if (_ABBREVIATION_RE.search(opening.rstrip("\"'”’)]")) or text[match.end()].islower()
                    or _LIST_NUMBER_RE.search(opening)):
                continue
            candidates.append((match.start(1), match.end()))
            break
        for match in _LINE_END_RE.finditer(text):
            if len(text[:match.start()].strip()) >= SENTENCE_MIN_CHARS:
                candidates.append((match.start(), match.end()))
                break
        if self._first:
            for match in _CLAUSE_END_RE.finditer(text):
                if len(text[:match.start()].strip()) >= FIRST_CLAUSE_MIN_CHARS:
                    candidates.append((match.start(1), match.end()))
                    break
        if self._first and self._phrase:
            for match in _PHRASE_START_RE.finditer(text):
                if len(text[:match.start()].strip()) < FIRST_PHRASE_MIN_CHARS:
                    continue
                # Both halves must be worth saying: the sentence continues a good way
                # past the cut before its next pause.
                rest = text[match.end():]
                pause = _ANY_END_RE.search(rest)
                if (pause.start() if pause else len(rest)) >= FIRST_PHRASE_TAIL_CHARS:
                    candidates.append((match.start(1), match.end()))
                break
        return min(candidates) if candidates else None


def split_long_passage(text: str, limit: int) -> tuple[str, str]:
    """Cut ``text`` at its last clause or phrase pause within ``limit`` characters.

    Returns ``(head, rest)``. ``rest`` is ``""`` when the text fits or has no
    pause that leaves both parts worth saying.
    """
    text = str(text or "").strip()
    if len(text) <= limit:
        return text, ""
    for pattern in (_CLAUSE_END_RE, _PHRASE_START_RE):
        cut = None
        for match in pattern.finditer(text):
            if match.start(1) > limit:
                break
            if (len(text[:match.start(1)].strip()) >= FIRST_PHRASE_MIN_CHARS
                    and len(text) - match.end() >= FIRST_PHRASE_TAIL_CHARS):
                cut = match
        if cut is not None:
            return text[:cut.start(1)].strip(), text[cut.end():].strip()
    return text, ""


def opening_and_rest(text: str) -> tuple[str, str]:
    """Cut finished text after its opening clause or sentence.

    Returns ``(opening, rest)``. ``rest`` is ``""`` when no pause leaves both
    parts worth saying. A synthesizer that takes as long as the passage is
    starts speaking sooner on the opening and prepares the rest meanwhile.
    """
    text = str(text or "").strip()
    stream = SentenceStream()
    parts = stream.feed(text)
    tail = stream.flush()
    if tail:
        parts.append(tail)
    rest = " ".join(parts[1:])
    if len(rest) < FIRST_PHRASE_TAIL_CHARS:
        return text, ""
    return parts[0], rest


def split_passages(text: str, limit: int = CHUNK_MAX_CHARS) -> list[str]:
    """Split finished text at sentence ends into passages of at most ``limit``."""
    stream = SentenceStream(first_clause=False)
    sentences = stream.feed(str(text or ""))
    tail = stream.flush()
    if tail:
        sentences.append(tail)
    passages: list[str] = []
    for sentence in sentences:
        if passages and len(passages[-1]) + 1 + len(sentence) <= limit:
            passages[-1] += " " + sentence
        else:
            passages.append(sentence)
    return passages


def remaining_after(script: str, spoken: str) -> Optional[str]:
    """Return the part of ``script`` that follows ``spoken``.

    Letters and digits are compared, so differences in spacing, markdown and
    punctuation between a streamed passage and the final sanitized script do
    not matter. A late divergence (the final text was edited near the end of
    what was spoken) resumes at the next sentence. If the final text was
    changed earlier but still contains the end of what was spoken, it resumes
    after that, so speech is not repeated. ``None`` means ``script`` does not
    continue ``spoken``.
    """
    script = str(script or "")
    target = [char.lower() for char in str(spoken or "") if char.isalnum()]
    if not target:
        return script
    matched = 0
    for position, char in enumerate(script):
        if not char.isalnum():
            continue
        if char.lower() != target[matched]:
            if matched < 0.8 * len(target):
                break
            following = _SENTENCE_END_RE.search(script, position)
            return script[following.end():] if following else ""
        matched += 1
        if matched == len(target):
            return script[position + 1:].lstrip(_SPOKEN_END)
    else:
        # The script ended first: everything it contains was already spoken.
        return ""
    if len(target) < SPOKEN_TAIL_CHARS:
        return None
    positions = [index for index, char in enumerate(script) if char.isalnum()]
    letters = "".join(script[index].lower() for index in positions)
    found = letters.find("".join(target[-SPOKEN_TAIL_CHARS:]))
    if found < 0:
        return None
    return script[positions[found + SPOKEN_TAIL_CHARS - 1] + 1:].lstrip(_SPOKEN_END)


# Tools that only read. A turn made of these is still conversation; any other
# tool (drafts, confirmations, delegation, code, files) is work to think about.
LOOKUP_TOOLS = frozenset({
    "tool_search", "tool_describe", "skill_view", "skills_list",
    "web_search", "web_extract", "session_search",
})
LOOKUP_TOOL_PREFIXES = ("get_", "search_", "inspect_", "list_", "find_", "read_")
BRIDGE_TOOL_CALL = "tool_call"
# Responses endpoints reserve some tool names; Hermes sends those tools as hermes_<name>.
WIRE_ALIAS_PREFIX = "hermes_"


def _tool_name(name) -> str:
    """A tool's own name, whether or not the request carries it under a wire alias."""
    return str(name or "").removeprefix(WIRE_ALIAS_PREFIX)


def is_lookup_tool(name) -> bool:
    name = _tool_name(name)
    return name in LOOKUP_TOOLS or name.startswith(LOOKUP_TOOL_PREFIXES)


def _called_names(name, arguments) -> list[str]:
    """Tool names behind one call; Hermes's ``tool_call`` bridge carries the real ones."""
    if _tool_name(name) != BRIDGE_TOOL_CALL:
        return [str(name or "")]
    try:
        payload = json.loads(arguments) if isinstance(arguments, str) else arguments
        names = [str(call.get("name") or "") for call in payload["calls"]]
    except (TypeError, ValueError, KeyError, AttributeError):
        return [""]
    return names or [""]


def turn_tool_names(request) -> Optional[list[str]]:
    """Tools called since the last user message; ``None`` for an unknown request shape.

    Reads Responses ``input`` items and Chat Completions ``messages`` alike.
    """
    if not isinstance(request, dict):
        return None
    items = request.get("input") if isinstance(request.get("input"), list) else request.get("messages")
    if not isinstance(items, list):
        return None
    names: list[str] = []
    for item in reversed(items):
        if not isinstance(item, dict):
            return None
        if item.get("role") == "user":
            break
        if item.get("type") == "function_call":
            names += _called_names(item.get("name"), item.get("arguments"))
        for call in item.get("tool_calls") or ():
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict):
                return None
            names += _called_names(function.get("name"), function.get("arguments"))
    return names


BRIDGE_TOOL_SEARCH = "tool_search"
BRIDGE_TOOL_DESCRIBE = "tool_describe"
BRIDGE_DESCRIBE_FIRST = f"go straight to `{BRIDGE_TOOL_DESCRIBE}` when you see the exact name"


def _tool_text(tool) -> tuple[str, str]:
    """Name and description of a tool definition in either request shape."""
    if not isinstance(tool, dict):
        return "", ""
    function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
    return str(function.get("name") or ""), str(function.get("description") or "")


def _described(tool, description: str) -> dict:
    if isinstance(tool.get("function"), dict):
        return {**tool, "function": {**tool["function"], "description": description}}
    return {**tool, "description": description}


def known_arguments_request(request, known: dict) -> Optional[dict]:
    """Let the model call deferred tools whose arguments it is told, without describing them.

    Hermes hides plugin tools behind tool_search, tool_describe and tool_call and sends
    the model to tool_describe for every listed name: one more model round trip before
    the tool runs. ``known`` maps tool names to their arguments in a short form; those
    the bridge lists are added to the tool_describe description as callable directly.
    Returns the replacement request, or ``None`` to send it unchanged.
    """
    tools = request.get("tools") if isinstance(request, dict) else None
    if not isinstance(tools, list) or not known:
        return None
    index = {}
    for position, tool in enumerate(tools):
        index.setdefault(_tool_name(_tool_text(tool)[0]), position)
    if not all(name in index for name in (BRIDGE_TOOL_SEARCH, BRIDGE_TOOL_DESCRIBE, BRIDGE_TOOL_CALL)):
        return None
    listing = _tool_text(tools[index[BRIDGE_TOOL_SEARCH]])[1]
    listed = [name for name in known if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", listing)]
    if not listed:
        return None
    note = (f" The arguments of these tools are known, so invoke them through `{BRIDGE_TOOL_CALL}` "
            "without describing them: " + "; ".join(f"{name} {known[name]}" for name in listed) + ".")
    describe = _tool_text(tools[index[BRIDGE_TOOL_DESCRIBE]])[1]
    if note in describe:
        return None
    updated = list(tools)
    updated[index[BRIDGE_TOOL_DESCRIBE]] = _described(tools[index[BRIDGE_TOOL_DESCRIBE]], describe + note)
    updated[index[BRIDGE_TOOL_SEARCH]] = _described(tools[index[BRIDGE_TOOL_SEARCH]], listing.replace(
        BRIDGE_DESCRIBE_FIRST,
        f"go straight to `{BRIDGE_TOOL_CALL}` when `{BRIDGE_TOOL_DESCRIBE}` gives its arguments, "
        f"and to `{BRIDGE_TOOL_DESCRIBE}` for any other exact name"))
    return {**request, "tools": updated}


REASONING_INCLUDE = "reasoning.encrypted_content"
# Levels below this one switch reasoning off or nearly off; a route that has
# not said it accepts them may reject the request.
LOWEST_COMMON_EFFORT = "low"


def wire_effort(effort: str, supported=None) -> str:
    """The level to send for ``effort`` on a route that accepts ``supported`` levels.

    An unsupported level becomes the next stronger one the route accepts, and
    ``""`` when there is none. ``supported=None`` is a route with no declared
    levels: it gets nothing below ``low``.
    """
    order = REASONING_EFFORTS.index
    if supported is None:
        return max(effort, LOWEST_COMMON_EFFORT, key=order)
    levels = [level for level in (str(item).strip().lower() for item in supported) if level in REASONING_EFFORTS]
    return min((level for level in levels if order(level) >= order(effort)), key=order, default="")


def _message_text(item) -> str:
    """Text of one chat message or Responses input item."""
    content = item.get("content") if isinstance(item, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part["text"] for part in content
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def _last_user_index(items) -> Optional[int]:
    for index in range(len(items) - 1, -1, -1):
        item = items[index]
        if isinstance(item, dict) and item.get("role") == "user" and item.get("type") in (None, "message"):
            return index
    return None


def last_user_text(request) -> str:
    """Text of the newest user message in a model request, or ``""``."""
    for key in ("input", "messages"):
        items = request.get(key) if isinstance(request, dict) else None
        if isinstance(items, list):
            index = _last_user_index(items)
            if index is not None:
                return _message_text(items[index])
    return ""


def request_parts(request) -> list[tuple[str, str, str]]:
    """Name, digest and opening words of each part of a model request.

    A provider reuses its work on the start of a request only as far as that
    start repeats the request before it. Comparing two of these lists shows
    which part of a conversation's prompt stopped repeating.
    """
    parts: list[tuple[str, str, str]] = []

    def add(name: str, value) -> None:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        digest = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]
        parts.append((name, digest, " ".join(text.split())[:48]))

    if not isinstance(request, dict):
        return parts
    for key in ("instructions", "system"):
        prompt = request.get(key)
        if isinstance(prompt, str):
            for number, paragraph in enumerate(prompt.split("\n\n"), 1):
                add(f"{key} paragraph {number}", paragraph)
        elif prompt:
            add(key, prompt)
    tools = request.get("tools")
    for number, tool in enumerate(tools if isinstance(tools, list) else (), 1):
        function = tool.get("function") if isinstance(tool, dict) else None
        name = (tool.get("name") if isinstance(tool, dict) else None) or (
            function.get("name") if isinstance(function, dict) else None) or number
        add(f"tool {name}", tool)
    for key in ("input", "messages"):
        items = request.get(key)
        for number, item in enumerate(items if isinstance(items, list) else (), 1):
            add(f"{key} item {number}", item)
    return parts


def changed_request_parts(before, after, limit: int = 4) -> list[str]:
    """Describe the parts of a request that differ from the request before it.

    Parts that the newer request only adds at its end are not changes. Tools
    are compared by name, since their order is part of the request.
    """
    changes: list[str] = []
    kinds: set[str] = set()
    for position, (old, new) in enumerate(zip(before, after)):
        if old[:2] == new[:2]:
            continue
        kind = new[0].split(" ")[0]
        if kind in kinds:
            continue
        kinds.add(kind)
        was = f", was {old[0]!r}" if old[0] != new[0] else ""
        changes.append(f"{new[0]} ({position + 1} of {len(after)} parts{was}): {new[2]!r}")
        if len(changes) >= limit:
            break
    return changes


def live_context_request(request, context: str) -> Optional[dict]:
    """Send a turn's live context with the request, outside the system prompt.

    Hermes keeps the agent of a conversation for as long as its system prompt
    stays the same and builds a new one when it changes. The meeting context
    changes on every turn, so it is placed just before the newest user message
    of a Responses request: there it reads as the instructions for that
    message, and the request up to it repeats the previous turn's. A request in
    another format gets the context at the end of its system prompt, where
    Hermes itself would have put it. Returns the replacement request, or
    ``None`` to send it unchanged.
    """
    context = str(context or "").strip()
    if not context or not isinstance(request, dict):
        return None
    items = request.get("input")
    index = _last_user_index(items) if isinstance(items, list) else None
    if index is not None:
        if any(isinstance(item, dict) and item.get("role") == "developer" and _message_text(item) == context
               for item in items):
            return None
        note = {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": context}]}
        return {**request, "input": [*items[:index], note, *items[index:]]}
    for key in ("instructions", "system"):
        prompt = request.get(key)
        if isinstance(prompt, str):
            return None if context in prompt else {**request, key: f"{prompt}\n\n{context}".strip()}
        if isinstance(prompt, list):
            if any(isinstance(block, dict) and block.get("text") == context for block in prompt):
                return None
            return {**request, key: [*prompt, {"type": "text", "text": context}]}
    messages = request.get("messages")
    if not isinstance(messages, list):
        return None
    for position, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") not in ("system", "developer"):
            continue
        content = message.get("content")
        if isinstance(content, str):
            if context in content:
                return None
            content = f"{content}\n\n{context}".strip()
        elif isinstance(content, list):
            if any(isinstance(part, dict) and part.get("text") == context for part in content):
                return None
            content = [*content, {"type": "text", "text": context}]
        else:
            continue
        return {**request, "messages": [*messages[:position], {**message, "content": content},
                                        *messages[position + 1:]]}
    return {**request, "messages": [{"role": "system", "content": context}, *messages]}


VOICE_SERVICE_TIERS = ("priority",)


def service_tier_request(request, tier: str, *, provider: str = "", api_call_count: int = 0) -> Optional[dict]:
    """Ask for the provider's faster tier on a conversational model call of a voice turn.

    Only on the ChatGPT Codex route: its backend serves the standard tier to
    an account that does not have the faster one, so the request cannot fail
    for it. The calls are those that ``first_response_request`` keeps light,
    the first one and those that follow only lookups; a turn that does other
    work with tools, and a request that already names a tier, stay as they
    are. Returns the replacement request, or ``None`` to send it unchanged.
    """
    tier = str(tier or "").strip().lower()
    if tier not in VOICE_SERVICE_TIERS or str(provider or "").strip().lower() != "openai-codex":
        return None
    if not isinstance(request, dict) or not isinstance(request.get("input"), list) or request.get("service_tier"):
        return None
    if int(api_call_count or 0) > 1:
        used = turn_tool_names(request)
        if not used or not all(is_lookup_tool(name) for name in used):
            return None
    return {**request, "service_tier": tier}


def first_response_request(
    request: dict, *, api_call_count: int, effort: str, user_text: str = "", supported=None,
) -> Optional[dict]:
    """Lower the reasoning effort of the conversational model calls of a voice turn.

    The opening call decides between answering directly and starting a tool;
    it is what the traveller waits on. Calls that follow only lookups are still
    conversation and stay light. Once the turn has used any other tool, and
    whenever the speaker asks for careful thought, the configured effort applies.
    ``supported`` lists the levels the model's route accepts (see ``wire_effort``).
    Returns the replacement request, or ``None`` to send it unchanged.
    """
    effort = str(effort or "").strip().lower()
    if effort not in REASONING_EFFORTS:
        return None
    effort = wire_effort(effort, supported)
    if not effort:
        return None
    if int(api_call_count or 0) > 1:
        used = turn_tool_names(request)
        if not used or not all(is_lookup_tool(name) for name in used):
            return None
    reasoning = request.get("reasoning") if isinstance(request, dict) else None
    if not isinstance(reasoning, dict):
        return None
    current = str(reasoning.get("effort") or "").strip().lower()
    if current not in REASONING_EFFORTS:
        return None
    if REASONING_EFFORTS.index(current) <= REASONING_EFFORTS.index(effort):
        return None
    if DELIBERATE_REQUEST_RE.search(str(user_text or "")):
        return None
    updated = dict(request)
    if effort == "none":
        # Reasoning switched off, in the form Hermes itself sends: no summary, and no
        # request for reasoning content that will not exist.
        updated["reasoning"] = {"effort": "none"}
        if isinstance(request.get("include"), list):
            updated["include"] = [item for item in request["include"] if item != REASONING_INCLUDE]
    else:
        updated["reasoning"] = {**reasoning, "effort": effort}
    return updated
