"""Sentence streaming and the first-response reasoning policy are pure text logic."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import speech_stream as mod  # noqa: E402


def stream(text, size=3):
    splitter, sentences = mod.SentenceStream(), []
    for start in range(0, len(text), size):
        sentences += splitter.feed(text[start:start + size])
    return sentences, splitter.flush()


class SentenceStreamTests(unittest.TestCase):
    def test_sentences_are_released_as_soon_as_the_next_one_begins(self):
        splitter = mod.SentenceStream()
        self.assertEqual(splitter.feed("Take the ferry to Devonport."), [])
        self.assertEqual(splitter.feed(" It"), ["Take the ferry to Devonport."])
        self.assertEqual(splitter.feed(" is a short crossing. Save Waiheke"), ["It is a short crossing."])
        self.assertEqual(splitter.flush(), "Save Waiheke")
        self.assertEqual(splitter.flush(), "")

    def test_token_sized_deltas_give_the_same_sentences(self):
        text = "Yes. The museum opens at nine today! Would you like the walking route? I can add it."
        for size in (1, 2, 5, 40, len(text)):
            self.assertEqual(stream(text, size), (
                ["Yes. The museum opens at nine today!", "Would you like the walking route?"], "I can add it."))

    def test_first_passage_may_end_at_a_dash_written_without_spaces(self):
        stream = mod.SentenceStream()
        self.assertEqual(
            stream.feed("Spend the afternoon at the Maritime Museum by the Viaduct—it is a cosy way to stay dry. Then"),
            ["Spend the afternoon at the Maritime Museum by the Viaduct—", "it is a cosy way to stay dry."])
        # A range of numbers is not a break, and a comma inside a number is not either.
        stream = mod.SentenceStream()
        self.assertEqual(stream.feed("The gallery is open today from 10–5 and entry costs 1,200 yen for"), [])
        self.assertEqual(stream.feed(" adults. Next"),
                         ["The gallery is open today from 10–5 and entry costs 1,200 yen for adults."])

    def test_first_passage_may_end_at_a_clause_but_later_ones_wait_for_the_sentence(self):
        sentences, tail = stream(
            "Take the ferry over to Devonport; with three hours, you will have time to wander, eat and return. Done")
        self.assertEqual(sentences, [
            "Take the ferry over to Devonport;",
            "with three hours, you will have time to wander, eat and return."])
        self.assertEqual(tail, "Done")
        # A short interjection is not worth a separate synthesis request.
        self.assertEqual(stream("Sure, the gallery is free on Sundays. Next")[0],
                         ["Sure, the gallery is free on Sundays."])

    def test_abbreviations_decimals_and_list_numbers_do_not_end_a_sentence(self):
        text = ("Walk past Mt. Eden and continue another 1.5 km to the cafe, e.g. the one by the park. "
                "Then choose:\n1. The summit track\n2. The garden loop\nBoth are easy.")
        sentences, tail = stream(text)
        self.assertEqual(sentences, [
            "Walk past Mt. Eden and continue another 1.5 km to the cafe,",
            "e.g. the one by the park.",
            "Then choose:",
            "1. The summit track",
            "2. The garden loop",
        ])
        self.assertEqual(tail, "Both are easy.")

    def test_leading_break_after_a_tool_step_is_ignored(self):
        self.assertEqual(stream("\n\nThe ferry leaves at ten past two. Shall I add it?")[0],
                         ["The ferry leaves at ten past two."])

    def test_finished_text_splits_into_bounded_passages(self):
        text = " ".join(["This sentence is exactly forty characters."] * 12)
        passages = mod.split_passages(text, limit=130)
        self.assertEqual(" ".join(passages), text)
        self.assertTrue(all(len(passage) <= 130 for passage in passages))
        self.assertEqual(mod.split_passages("One short answer"), ["One short answer"])
        self.assertEqual(mod.split_passages("  "), [])


class SpokenTextTests(unittest.TestCase):
    def test_visual_syntax_is_removed_and_unsafe_material_is_detected(self):
        self.assertEqual(mod.speakable("**Devonport** is [lovely](https://example.test/x) today."),
                         "Devonport is lovely today.")
        self.assertFalse(mod.is_unsafe("Devonport (the village) is lovely."))
        for text in ("<think>plan", "```python", "MEDIA:/tmp/a.png", "use a > b"):
            self.assertTrue(mod.is_unsafe(text), text)

    def test_remainder_ignores_formatting_differences(self):
        script = "Take the ferry to Devonport; it is a short crossing. Save Waiheke for a longer day."
        self.assertEqual(mod.remaining_after(script, "Take the  ferry to **Devonport**;"),
                         "it is a short crossing. Save Waiheke for a longer day.")
        self.assertEqual(mod.remaining_after(script, "Take the ferry to Devonport; it is a short crossing."),
                         "Save Waiheke for a longer day.")
        self.assertEqual(mod.remaining_after(script, script), "")
        self.assertEqual(mod.remaining_after(script, ""), script)
        # Everything the final text contains was already spoken.
        self.assertEqual(mod.remaining_after("Take the ferry.", "Take the ferry. And more."), "")

    def test_unrelated_text_is_not_a_prefix_but_a_late_edit_resumes_at_the_next_sentence(self):
        script = "The museum opens at nine. Entry is free today."
        self.assertIsNone(mod.remaining_after(script, "Let me check the opening hours."))
        spoken = "The museum opens at nine. Entry is free todya."
        self.assertEqual(mod.remaining_after(script + " Bring a jacket.", spoken), "Bring a jacket.")
        # A final reply that gained an opening still continues after what was spoken.
        self.assertEqual(mod.remaining_after("Good news! " + script + " Bring a jacket.", script), "Bring a jacket.")
        self.assertIsNone(mod.remaining_after("Good news! Opens at nine. Bring a jacket.", "Opens at nine."))


class FirstResponseEffortTests(unittest.TestCase):
    def request(self, effort="medium"):
        return {"model": "gpt-6-sol", "reasoning": {"effort": effort, "summary": "auto"}, "input": []}

    def test_the_first_call_of_a_turn_is_lowered(self):
        request = self.request()
        updated = mod.first_response_request(request, api_call_count=1, effort="low", user_text="Any cafes?")
        self.assertEqual(updated["reasoning"], {"effort": "low", "summary": "auto"})
        self.assertEqual(request["reasoning"]["effort"], "medium")
        self.assertIs(updated["input"], request["input"])
        # A later call with no readable tool history keeps the configured effort.
        self.assertIsNone(mod.first_response_request(request, api_call_count=2, effort="low"))
        self.assertIsNone(mod.first_response_request(
            {"reasoning": {"effort": "medium"}}, api_call_count=7, effort="low"))

    def turn(self, *calls, earlier=()):
        items = [{"role": "user", "content": "earlier question"}]
        items += [{"type": "function_call", "name": name, "arguments": "{}"} for name in earlier]
        items += [{"role": "user", "content": [{"type": "input_text", "text": "Any walks nearby?"}]}]
        for name, arguments in calls:
            items += [{"type": "reasoning", "summary": []},
                      {"type": "function_call", "name": name, "arguments": arguments, "call_id": "c"},
                      {"type": "function_call_output", "call_id": "c", "output": "{}"}]
        return {"reasoning": {"effort": "medium", "summary": "auto"}, "input": items}

    def lowered(self, request, count=3):
        return mod.first_response_request(request, api_call_count=count, effort="low") is not None

    def test_calls_after_lookups_stay_light_and_other_tools_restore_the_configured_effort(self):
        bridge = '{"calls": [{"name": "search_destination_knowledge", "arguments": {"query": "walks"}}]}'
        self.assertTrue(self.lowered(self.turn(
            ("skill_view", "{}"), ("tool_describe", "{}"), ("tool_call", bridge), ("web_search", "{}"))))
        self.assertTrue(self.lowered(self.turn(("get_traveller_location", "{}"))))
        # Work from an earlier turn does not count against this one.
        self.assertTrue(self.lowered(self.turn(("web_search", "{}"), earlier=("save_itinerary_draft",))))
        for name, arguments in (
            ("save_itinerary_draft", "{}"), ("delegate_task", "{}"), ("terminal", "{}"),
            ("tool_call", '{"calls": [{"name": "confirm_itinerary_draft", "arguments": {}}]}'),
            ("tool_call", "not json"), ("", "{}"),
        ):
            self.assertFalse(self.lowered(self.turn(("web_search", "{}"), (name, arguments))), name)

    def test_chat_completions_tool_history_is_read_the_same_way(self):
        def request(name):
            return {"reasoning": {"effort": "medium"}, "messages": [
                {"role": "user", "content": "Any walks nearby?"},
                {"role": "assistant", "tool_calls": [{"function": {"name": name, "arguments": "{}"}}]},
                {"role": "tool", "content": "{}"}]}
        self.assertTrue(self.lowered(request("search_destination_knowledge"), 2))
        self.assertFalse(self.lowered(request("add_confirmed_place_to_itinerary"), 2))
        self.assertEqual(mod.turn_tool_names({"messages": [{"role": "user", "content": "hi"}]}), [])
        self.assertIsNone(mod.turn_tool_names({"prompt": "hi"}))

    def test_effort_is_never_raised_and_unknown_requests_are_left_alone(self):
        self.assertIsNone(mod.first_response_request(self.request("low"), api_call_count=1, effort="low"))
        self.assertIsNone(mod.first_response_request(self.request("none"), api_call_count=1, effort="low"))
        self.assertIsNone(mod.first_response_request(self.request(), api_call_count=1, effort=""))
        self.assertIsNone(mod.first_response_request(self.request(), api_call_count=1, effort="turbo"))
        self.assertIsNone(mod.first_response_request({"messages": []}, api_call_count=1, effort="low"))
        self.assertIsNone(mod.first_response_request(self.request("disabled"), api_call_count=1, effort="low"))
        self.assertEqual(mod.first_response_request(self.request("xhigh"), api_call_count=0, effort="low")
                         ["reasoning"], {"effort": "low", "summary": "auto"})

    def test_reasoning_is_switched_off_only_where_the_route_accepts_it(self):
        codex = ("none", "low", "medium", "high", "xhigh", "max")
        request = {**self.request(), "include": ["reasoning.encrypted_content", "web_search_call.results"]}
        off = mod.first_response_request(request, api_call_count=1, effort="none", supported=codex)
        self.assertEqual(off["reasoning"], {"effort": "none"})
        self.assertEqual(off["include"], ["web_search_call.results"])
        self.assertEqual(request["include"], ["reasoning.encrypted_content", "web_search_call.results"])
        # A model without that level, and a route that declares none, get the next level up.
        for supported in (("low", "medium", "high", "xhigh", "max"), None):
            lowered = mod.first_response_request(request, api_call_count=1, effort="none", supported=supported)
            self.assertEqual(lowered["reasoning"], {"effort": "low", "summary": "auto"}, supported)
            self.assertEqual(lowered["include"], request["include"])
        self.assertIsNone(mod.first_response_request(
            self.request("low"), api_call_count=1, effort="none", supported=("low", "medium")))
        self.assertIsNone(mod.first_response_request(self.request(), api_call_count=1, effort="none", supported=()))
        self.assertEqual(mod.wire_effort("minimal", ("none", "low", "high")), "low")
        self.assertEqual(mod.wire_effort("medium", ("none", "low", "high")), "high")
        self.assertEqual(mod.wire_effort("max", ("none", "low", "high")), "")
        self.assertEqual(mod.wire_effort("high", None), "high")

    def test_a_request_for_careful_thought_keeps_the_configured_effort(self):
        for text in ("Think it through carefully before you answer.", "take your time on this one",
                     "Give me a detailed itinerary for tomorrow", "plan it step by step",
                     "Can you carefully compare the two ferries?"):
            self.assertIsNone(
                mod.first_response_request(self.request(), api_call_count=1, effort="low", user_text=text), text)
        for text in ("What do you think about lunch?", "Is there time for a coffee?", "Plan B sounds fine."):
            self.assertIsNotNone(
                mod.first_response_request(self.request(), api_call_count=1, effort="low", user_text=text), text)


if __name__ == "__main__":
    unittest.main()


class KnownToolArgumentsTests(unittest.TestCase):
    KNOWN = {"search_destination_knowledge": '{"query": "..."}'}
    LISTING = ("Search 19 additional tools that are loaded on demand.\n\nEvery tool listed below exists: "
               "never call it unavailable, and go straight to `tool_describe` when you see the exact name."
               "\n\n- search_destination_knowledge: places\n- save_itinerary_draft: drafts")

    def tools(self, shape, listing=None):
        def tool(name, description):
            if shape == "responses":
                return {"type": "function", "name": name, "description": description, "parameters": {}}
            return {"type": "function", "function": {"name": name, "description": description, "parameters": {}}}
        return [tool("web_search", "Search the web."), tool("tool_search", listing or self.LISTING),
                tool("tool_describe", "Load the full JSON schemas."), tool("tool_call", "Invoke deferred tools.")]

    def test_listed_tools_can_be_called_without_a_describe_step(self):
        for shape in ("responses", "chat"):
            request = {"model": "m", "tools": self.tools(shape)}
            updated = mod.known_arguments_request(request, self.KNOWN)
            texts = dict(mod._tool_text(tool) for tool in updated["tools"])
            self.assertIn('without describing them: search_destination_knowledge {"query": "..."}.',
                          texts["tool_describe"], shape)
            self.assertIn("go straight to `tool_call` when `tool_describe` gives its arguments",
                          texts["tool_search"], shape)
            self.assertNotIn(mod.BRIDGE_DESCRIBE_FIRST, texts["tool_search"])
            self.assertEqual(texts["web_search"], "Search the web.")
            self.assertEqual(mod._tool_text(request["tools"][2])[1], "Load the full JSON schemas.")
            self.assertEqual(updated["model"], "m")
            self.assertIsNone(mod.known_arguments_request(updated, self.KNOWN), shape)

    def test_bridge_tools_sent_under_a_wire_alias_are_recognized(self):
        # The ChatGPT Codex backend reserves tool_search: Hermes sends it as hermes_tool_search.
        tools = self.tools("responses")
        tools[1] = {**tools[1], "name": "hermes_tool_search"}
        updated = mod.known_arguments_request({"tools": tools}, self.KNOWN)
        self.assertEqual(updated["tools"][1]["name"], "hermes_tool_search")
        self.assertIn("go straight to `tool_call`", updated["tools"][1]["description"])
        self.assertIn("without describing them: search_destination_knowledge", updated["tools"][2]["description"])
        self.assertTrue(mod.is_lookup_tool("hermes_tool_search"))
        self.assertTrue(mod.is_lookup_tool("hermes_web_search"))
        self.assertFalse(mod.is_lookup_tool("hermes_save_itinerary_draft"))
        self.assertEqual(mod._called_names("hermes_tool_call", '{"calls": [{"name": "save_itinerary_draft"}]}'),
                         ["save_itinerary_draft"])

    def test_requests_without_the_bridge_or_the_tool_are_left_alone(self):
        self.assertIsNone(mod.known_arguments_request({"tools": self.tools("responses")[:1]}, self.KNOWN))
        self.assertIsNone(mod.known_arguments_request(
            {"tools": self.tools("responses", "Search tools.\n\n- search_destination_knowledge_v2: other")},
            self.KNOWN))
        self.assertIsNone(mod.known_arguments_request({"tools": self.tools("responses")}, {}))
        self.assertIsNone(mod.known_arguments_request({"messages": []}, self.KNOWN))
        self.assertIsNone(mod.known_arguments_request(None, self.KNOWN))


class PhraseOpeningTests(unittest.TestCase):
    LONG = "Try the easy waterfront stroll from the Ferry Building through the Viaduct Harbour to Wynyard Quarter."

    def stream(self, text, size=5, **options):
        stream, out = mod.SentenceStream(**options), []
        for start in range(0, len(text), size):
            out.extend(stream.feed(text[start:start + size]))
        return out, stream.flush()

    def test_a_long_opening_without_a_pause_is_cut_at_a_phrase(self):
        self.assertEqual(self.stream(self.LONG, first_phrase=True), (
            ["Try the easy waterfront stroll"],
            "from the Ferry Building through the Viaduct Harbour to Wynyard Quarter."))
        # Only when asked, and only for the opening of a reply.
        self.assertEqual(self.stream(self.LONG), ([], self.LONG))
        later = "Here is my idea. " + self.LONG
        self.assertEqual(self.stream(later, first_phrase=True), (["Here is my idea."], self.LONG))

    def test_the_opening_phrase_goes_out_before_the_sentence_ends(self):
        stream = mod.SentenceStream(first_phrase=True)
        self.assertEqual(stream.feed("Try the easy waterfront stroll from the Ferry "), [])
        self.assertEqual(stream.feed("Building through"), ["Try the easy waterfront stroll"])

    def test_short_sentences_and_short_remainders_stay_whole(self):
        for text in (
            "Wellington is the capital city of New Zealand.",
            "The museum is a short walk from the wharf.",          # little follows the cut
            "I would start at the Auckland Art Gallery with a coffee, then wander down to the harbour.",
            "Walk from the Ferry Building through the Viaduct Harbour to Wynyard Quarter.",  # opening too short
        ):
            sentences, tail = self.stream(text + " More follows here.", first_phrase=True)
            self.assertNotIn(sentences[0], ("Wellington is the capital city", "The museum is a short walk",
                                            "I would start at the Auckland Art Gallery", "Walk"), text)
        self.assertEqual(self.stream("The museum is a short walk from the wharf. Next.", first_phrase=True)[0],
                         ["The museum is a short walk from the wharf."])
        # A clause mark that comes first still wins.
        self.assertEqual(
            self.stream("If the rain holds off this afternoon, walk along the waterfront to Silo Park.",
                        first_phrase=True)[0][0], "If the rain holds off this afternoon,")


class LongPassageTests(unittest.TestCase):
    LONG = ("It is an easy, roughly twenty-minute stroll, and I like how the harbour views give way "
            "to the lively bars and playgrounds of Wynyard Quarter.")

    def test_a_long_sentence_is_cut_at_its_last_pause_within_the_limit(self):
        self.assertEqual(mod.split_long_passage(self.LONG, 90), (
            "It is an easy, roughly twenty-minute stroll,",
            "and I like how the harbour views give way to the lively bars and playgrounds of Wynyard Quarter."))
        head, rest = mod.split_long_passage(self.LONG, 300)
        self.assertEqual((head, rest), (self.LONG, ""))
        # Without a clause mark in reach, a phrase boundary serves.
        plain = "Try the easy waterfront stroll from the Ferry Building through the Viaduct Harbour to Wynyard Quarter."
        self.assertEqual(mod.split_long_passage(plain, 60), (
            "Try the easy waterfront stroll from the Ferry Building",
            "through the Viaduct Harbour to Wynyard Quarter."))

    def test_text_without_a_usable_pause_stays_whole(self):
        for text in (
            "Supercalifragilistic walks of considerable length await every visitor to this remarkable harbour city.",
            "Yes, the museum is open today and tomorrow and every other day of this week for all visitors.",  # head too short
            "The museum is open today and tomorrow and every other day of this week for all visitors, yes.",  # tail too short
        ):
            self.assertEqual(mod.split_long_passage(text, 60), (text, ""), text)


class OpeningAndRestTests(unittest.TestCase):
    def test_an_update_is_cut_after_its_opening_clause(self):
        self.assertEqual(
            mod.opening_and_rest("I'd pick the Viaduct walk; I'll check the waterfront route."),
            ("I'd pick the Viaduct walk;", "I'll check the waterfront route."),
        )
        self.assertEqual(
            mod.opening_and_rest("The gallery is my pick. I'm checking its holiday hours. Back in a moment."),
            ("The gallery is my pick.", "I'm checking its holiday hours. Back in a moment."),
        )

    def test_a_short_update_stays_whole(self):
        self.assertEqual(mod.opening_and_rest("Still checking."), ("Still checking.", ""))
        # The remainder would be too short to be worth a synthesis of its own.
        self.assertEqual(mod.opening_and_rest("I'm checking the ferry times, one moment."),
                         ("I'm checking the ferry times, one moment.", ""))
        self.assertEqual(mod.opening_and_rest(""), ("", ""))


class CompleteSentenceTests(unittest.TestCase):
    def pending(self, text):
        stream = mod.SentenceStream()
        self.assertEqual(stream.feed(text), [])
        return stream

    def test_closed_sentence_is_taken_once(self):
        stream = self.pending("I'll check the ferry times.")
        self.assertEqual(stream.take_complete(), "I'll check the ferry times.")
        self.assertEqual(stream.take_complete(), "")
        self.assertEqual(stream.flush(), "")
        self.assertEqual(self.pending('She said "go now!" ').take_complete(), 'She said "go now!"')

    def test_a_short_opening_clause_is_spoken_on_its_own(self):
        stream = mod.SentenceStream()
        self.assertEqual(stream.feed("Pack reef-safe sunscreen; there's little shade on a remote island. Take"),
                         ["Pack reef-safe sunscreen;", "there's little shade on a remote island."])
        # Too little to say alone, and only the first passage ends at a clause.
        self.assertEqual(mod.SentenceStream().feed("Sure, here it is: the"), ["Sure, here it is:"])
        self.assertEqual(mod.SentenceStream().feed("Well, yes, of"), [])
        # A cut without punctuation still needs 28 characters before it.
        phrase = mod.SentenceStream(first_phrase=True)
        self.assertEqual(phrase.feed("Take the ferry from the downtown terminal across the harbour to"), [])
        self.assertEqual(mod.FIRST_CLAUSE_MIN_CHARS, 16)
        self.assertEqual(mod.FIRST_PHRASE_MIN_CHARS, 28)

    def test_text_that_may_continue_is_left_pending(self):
        for text in ("I'll check the ferry", "Sure.", "Start from the car park at Mt.", "The options: 1."):
            stream = self.pending(text)
            self.assertEqual(stream.take_complete(), "", text)
            self.assertEqual(stream.flush(), text)
