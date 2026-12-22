from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.schemas import NormalizedMessage, NormalizedResponse, NormalizedToolCall
from core.config import settings
from services.context_manager import prepare_context, estimate, text_tokens, ContextBudgetExceeded
from services.providers.gateway import complete
import json


class ContextTest(unittest.TestCase):
    def test_compaction_drops_complete_old_turns_instead_of_splitting_tools(self):
        messages = [NormalizedMessage(role="system", content="system"),
            NormalizedMessage(role="user", content="old" * 3000),
            NormalizedMessage(role="assistant", tool_calls=[NormalizedToolCall(call_id="call", tool_name="tool", arguments={})]),
            NormalizedMessage(role="tool", tool_call_id="call", content="result"),
            NormalizedMessage(role="user", content="latest")]
        context = prepare_context(messages, [], 3000, 500, 256)
        self.assertEqual([message.content for message in context], ["system", "latest"])
    def test_an_operator_instruction_stays_in_the_turn_it_belongs_to(self):
        from services.interventions import MESSAGE_PREFIX
        messages = [NormalizedMessage(role="user", content="old" * 3000),
            NormalizedMessage(role="assistant", content="old answer"),
            NormalizedMessage(role="user", content="question"),
            NormalizedMessage(role="assistant", tool_calls=[NormalizedToolCall(call_id="call", tool_name="tool", arguments={})]),
            NormalizedMessage(role="tool", tool_call_id="call", content="evidence"),
            NormalizedMessage(role="user", content=MESSAGE_PREFIX + "only core sites")]
        context = prepare_context(messages, [], 3000, 500, 256)
        self.assertEqual([message.content for message in context], ["question", None, "evidence", MESSAGE_PREFIX + "only core sites"])
    def test_oversize_current_turn_fails_before_provider_call(self):
        with self.assertRaises(ContextBudgetExceeded):
            prepare_context([NormalizedMessage(role="user", content="x" * 5000)], [], 2048, 500, 256)
    def test_orphan_historic_call_is_not_sent_to_provider(self):
        messages = [NormalizedMessage(role="user", content="old"),
                    NormalizedMessage(role="assistant", tool_calls=[NormalizedToolCall(call_id="pending", tool_name="write", arguments={})]),
                    NormalizedMessage(role="user", content="new")]
        self.assertEqual([message.content for message in prepare_context(messages, [], 8000, 1000, 256)], ["new"])

    def test_extracts_provenance_and_falls_back_when_summary_fails(self):
        messages = [NormalizedMessage(role="system", content="system"), NormalizedMessage(role="user", content="node-a " + "x" * 20000, source_id="17"), NormalizedMessage(role="user", content="latest", source_id="18")]
        result = prepare_context(messages, [], 5000, 500, 256, summarize=True)
        summary = json.loads(result[1].content)
        self.assertIn("17", summary["source_ids"])
        self.assertIn("node-a", summary["excerpts"][0]["text"])
        with patch("services.context_manager.historical_excerpt", side_effect=RuntimeError("summarizer failed")):
            result = prepare_context(messages, [], 5000, 500, 256, summarize=True)
        self.assertEqual([message.content for message in result], ["system", "latest"])


def alarms(evidence_id, count=50):
    rows = [{"alarm_id": f"a{i}", "severity": "Critical", "time_created": "2026-06-30 23:59:17", "raw_log": "Signal Loss " * 8} for i in range(count)]
    return json.dumps({"data": {"alarms": rows, "total_active_alarms": 4321}, "evidence": {"evidence_id": evidence_id}})


def turn(*results):
    messages = [NormalizedMessage(role="system", content="system"), NormalizedMessage(role="user", content="question")]
    for index, (name, content) in enumerate(results):
        messages += [NormalizedMessage(role="assistant", tool_calls=[NormalizedToolCall(call_id=f"c{index}", tool_name=name, arguments={})]),
                     NormalizedMessage(role="tool", tool_call_id=f"c{index}", tool_name=name, content=content)]
    return messages


class TrimTest(unittest.TestCase):
    def test_older_results_of_the_current_turn_are_shortened_before_the_newest(self):
        messages = turn(("site_alarm_overview", alarms("ev_one")), ("site_alarm_overview", alarms("ev_two")))
        limit = estimate(messages[:2] + messages[4:], []) + 2500
        original = [message.model_copy() for message in messages]
        result = prepare_context(messages, [], limit + 512, 256, 256)
        self.assertLessEqual(estimate(result, []), limit)
        self.assertEqual(result[5].content, messages[5].content)
        body = json.loads(result[3].content)
        self.assertEqual(body["evidence"]["evidence_id"], "ev_one")
        self.assertEqual(body["data"]["total_active_alarms"], 4321)
        self.assertEqual(len(body["data"]["alarms"]) - 1 + body["data"]["alarms"][-1]["omitted_items"], 50)
        self.assertIn("do not report them as absent", body["context_note"])
        self.assertEqual(messages, original)  # the saved history keeps the full result

    def test_the_newest_result_is_shortened_when_nothing_else_is_left(self):
        result = prepare_context(turn(("alarm_statistics", alarms("ev_one"))), [], 2048, 256, 256)
        self.assertIn("omitted_items", result[3].content)

    def test_instructions_are_never_shortened(self):
        with self.assertRaises(ContextBudgetExceeded):
            prepare_context(turn(("load_skill", alarms("ev_one"))), [], 2048, 256, 256)

    def test_plain_text_results_are_cut_with_a_count(self):
        result = prepare_context(turn(("tool", "log line " * 2000)), [], 2048, 256, 256)
        self.assertIn("characters omitted", json.loads(result[3].content)["data"])

    def test_estimate_covers_vietnamese_and_dense_json(self):
        # Reference counts measured with the Claude 2 and cl100k tokenizers.
        self.assertGreaterEqual(text_tokens("Không có cảnh báo nào trong 30 phút qua"), 17)
        self.assertLess(text_tokens(alarms("ev_one")), len(alarms("ev_one")) * 0.65)


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_only_before_first_output(self):
        class Good:
            calls = 0
            async def chat_completion(self, messages, tools):
                self.calls += 1
                yield NormalizedResponse(text_content="fallback")
        class Broken:
            def __init__(self, partial): self.partial = partial
            async def chat_completion(self, messages, tools):
                if self.partial: yield NormalizedResponse(text_content="partial")
                yield NormalizedResponse(provider_error={"error_type": "AuthenticationError"})
        for partial in (False, True):
            good, broken = Good(), Broken(partial)
            broken.fallbacks = [good]
            result = [response async for response in complete(broken, [NormalizedMessage(role="user", content="hello")], [])]
            self.assertEqual(good.calls, 0 if partial else 1)
            self.assertEqual([response.text_content for response in result if response.text_content], ["partial"] if partial else ["fallback"])
    async def test_transient_retry_is_bounded_and_auth_is_not_retried(self):
        class Broken:
            calls = 0
            kind = "RateLimitError"
            async def chat_completion(self, messages, tools):
                self.calls += 1
                yield NormalizedResponse(provider_error={"error_type": self.kind})
        for kind, expected in (("RateLimitError", 2), ("AuthenticationError", 1)):
            provider = Broken(); provider.kind = kind
            with patch.object(settings, "llm_max_attempts", 2):
                result = [item async for item in complete(provider, [NormalizedMessage(role="user", content="hello")], [])]
            self.assertEqual(provider.calls, expected)
            self.assertIsNotNone(result[-1].provider_error)
