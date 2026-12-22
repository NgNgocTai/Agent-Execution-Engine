import asyncio
from pathlib import Path
import random
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.config import settings
from core.redaction import redact
from core.schemas import AgentEventType, NormalizedMessage, NormalizedResponse
from core.text_stream import TextSegmenter, safe_cut
from services.agent_service import AgentEngine
from services.providers.gateway import complete
from services.skills.registry import SkillRegistry

CONFIGURED = "db pass phrase 77"
KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIabc def\nghi jkl\n-----END RSA PRIVATE KEY-----"
TEXTS = [
    "Node ổn định, không có cảnh báo nào trong 30 phút qua. Đã kiểm tra xong.",
    "password = hunter2 rồi token : abc123 và api_key=\n zzz-secret xong",
    'cấu hình "password": "a multi word secret" và secret=\'it\\\'s quoted\' hết',
    "Authorization: Bearer abc.def.ghi tiếp theo Bearer   xyz-123 hết",
    "the password is swordfish and passphrase was open sesame ok",
    "postgresql://user:p4ss@db.local/app và sk-abcdefghijklmnop1234567 hết",
    "trước " + KEY + " sau khoá, thêm chữ",
    "-----BEGIN CERTIFICATE----- công khai -----END CERTIFICATE----- tiếp tục viết",
    f"dùng {CONFIGURED} để đăng nhập, db pass khác thì không",
    'password: " mở ngoặc chưa đóng\ndòng mới bình thường id_token=t0k3n',
]


def pieces(text, sizes):
    segmenter, out, index = TextSegmenter(interval=0), [], 0
    for size in sizes:
        if index >= len(text):
            break
        out.append(segmenter.feed(text[index : index + size]))
        index += size
    out.append(segmenter.feed(text[index:]))
    out.append(segmenter.flush())
    return [piece for piece in out if piece]


class SegmenterTest(unittest.TestCase):
    def test_redacting_pieces_equals_redacting_the_whole_text_for_any_chunking(self):
        rng = random.Random(7)
        with patch.object(settings, "clickhouse_password", CONFIGURED):
            for text in [*TEXTS, " | ".join(TEXTS)]:
                expected = redact(text)
                plans = [[1] * len(text), [2] * len(text)]
                plans += [[rng.randint(1, 25) for _ in text] for _ in range(60)]
                for plan in plans:
                    parts = pieces(text, plan)
                    self.assertEqual("".join(parts), text)
                    self.assertEqual("".join(redact(part) for part in parts), expected, (text, parts))

    def test_ordinary_text_is_sent_early_and_an_open_credential_is_held(self):
        self.assertEqual(safe_cut("Đang kiểm tra node"), len("Đang kiểm tra "))
        self.assertEqual(safe_cut("nối-liền"), 0)
        self.assertEqual(safe_cut("ok password = "), len("ok "))
        self.assertEqual(safe_cut("ok " + KEY[:50]), len("ok "))

    def test_long_backslash_runs_do_not_stall_redaction(self):
        started = time.perf_counter()
        redact('password="' + "\\" * 5000 + "a")
        safe_cut('password="' + "\\" * 5000 + " ")
        self.assertLess(time.perf_counter() - started, 1)

    def test_pieces_are_rate_limited(self):
        now = [0.0]
        segmenter = TextSegmenter(interval=0.15, clock=lambda: now[0])
        self.assertEqual(segmenter.feed("một "), "một ")
        self.assertEqual(segmenter.feed("hai "), "")
        now[0] = 0.2
        self.assertEqual(segmenter.feed("ba "), "hai ba ")


class Scripted:
    model_name = "fixture"

    def __init__(self, chunks, error=False):
        self.chunks, self.error = chunks, error

    async def chat_completion(self, messages, tools):
        for chunk in self.chunks:
            yield NormalizedResponse(text_content=chunk)
        if self.error:
            yield NormalizedResponse(provider_error={"code": "PROVIDER_TRUNCATED"})
        else:
            yield NormalizedResponse(stop_reason="end_turn")


class EngineStreamingTest(unittest.IsolatedAsyncioTestCase):
    async def run_engine(self, provider):
        with patch("services.agent_service.TextSegmenter", lambda: TextSegmenter(interval=0)):
            engine = AgentEngine(None, SkillRegistry())
            return [event async for event in engine.run("conv", "hi", provider, [])]

    async def test_text_arrives_in_order_as_several_events_before_the_final_answer(self):
        events = await self.run_engine(Scripted(["Mọi node ", "đều ", "ổn định."]))
        deltas = [e for e in events if e.type == AgentEventType.TEXT_DELTA]
        self.assertEqual([e.data["content"] for e in deltas], ["Mọi node ", "đều ", "ổn ", "định."])
        self.assertEqual({e.data["iteration"] for e in deltas}, {1})
        self.assertEqual(events[-1].type, AgentEventType.FINAL_ANSWER)

    async def test_held_text_is_dropped_when_the_provider_fails(self):
        events = await self.run_engine(Scripted(["Kết quả: ", "password=", "hun"], error=True))
        text = "".join(e.data["content"] for e in events if e.type == AgentEventType.TEXT_DELTA)
        self.assertEqual(text, "Kết quả: ")
        self.assertEqual(events[-1].type, AgentEventType.ERROR)
        self.assertTrue(events[-1].data["partial"])


class DeadlineTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_deadline_never_cancels_the_consumer(self):
        limits = settings.model_copy(update={"llm_timeout_seconds": 0.05})
        with patch("services.run_configuration.execution_settings", lambda: limits):
            seen = []
            async for response in complete(Scripted(["a ", "b "]), [NormalizedMessage(role="user", content="x")], []):
                seen.append(response)
                await asyncio.sleep(0.1)  # a slow event write outlasts the deadline
        self.assertEqual(seen[0].text_content, "a ")

    async def test_a_silent_provider_still_times_out(self):
        class Silent:
            async def chat_completion(self, messages, tools):
                yield NormalizedResponse(text_content="a ")
                await asyncio.sleep(30)

        limits = settings.model_copy(update={"llm_timeout_seconds": 0.05})
        with patch("services.run_configuration.execution_settings", lambda: limits):
            seen = [r async for r in complete(Silent(), [NormalizedMessage(role="user", content="x")], [])]
        self.assertEqual(seen[-1].provider_error, {"code": "PROVIDER_TIMEOUT"})


if __name__ == "__main__":
    unittest.main()
