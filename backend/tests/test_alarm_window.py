from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from repositories.clickhouse_repo import AlarmRepository
from services.evidence import evidence
from services.skills.alarm_statistics import AlarmStatisticsSkill
from services.skills.base import SkillStatus
from services.skills.noc_alarm_enrichment import NocAlarmEnrichmentSkill

JUNE = datetime(2026, 6, 30, 23, 59, 0, 250000)  # naive, as ClickHouse returns it


class Alarms:
    def __init__(self, newest=JUNE, rows=()):
        self.newest, self.rows, self.queries = newest, list(rows), []

    def newest_alarm_time(self):
        return self.newest

    def count_alarms(self, where, params):
        self.queries.append((where, params))
        return 7

    def group_alarms(self, column, where, params, limit=0):
        return []

    def get_alarms(self, code, window_min=10, limit=50, until=None):
        self.queries.append((code, until))
        return self.rows, len(self.rows)


class Devices:
    async def get_error_by_code(self, code):
        return None

    async def get_device_with_details(self, device_id=None, device_name=None):
        return None

    async def get_error_by_name(self, name):
        return {"error_code": "E1", "name": name}

    async def get_devices_by_names(self, names):
        return []


class StatisticsWindowTest(unittest.IsolatedAsyncioTestCase):
    async def test_latest_alarm_moves_the_window_and_states_its_age(self):
        repo = Alarms()
        result = await AlarmStatisticsSkill(repo, Devices()).execute(window_min=60, window_end="latest_alarm")
        self.assertEqual(result.status, SkillStatus.SUCCESS)
        where, params = repo.queries[0]
        self.assertIn("time_created <= %(until)s", where)
        # Whole-second parameters must not exclude the newest record (…:00.25).
        self.assertEqual(params["until"], datetime(2026, 6, 30, 23, 59, 1, tzinfo=timezone.utc))
        self.assertEqual(params["since"], JUNE.replace(tzinfo=timezone.utc) - timedelta(minutes=60))
        window = result.data["window"]
        self.assertEqual((window["end_basis"], window["end"]), ("latest_alarm", "2026-06-30T23:59:00.250000+00:00"))
        self.assertIn("không phải tình trạng hiện tại", window["note"])
        record = evidence(AlarmStatisticsSkill(repo, Devices()), {}, result.data)
        self.assertEqual(record["observed_at"], window["end"])
        self.assertTrue(any("day(s) old" in warning for warning in record["warnings"]))

    async def test_default_window_still_ends_now_without_an_upper_bound(self):
        repo = Alarms()
        result = await AlarmStatisticsSkill(repo, Devices()).execute(window_min=60)
        self.assertNotIn("until", repo.queries[0][1])
        self.assertEqual(result.data["window"]["end_basis"], "now")
        self.assertNotIn("note", result.data["window"])

    async def test_empty_source_is_an_error_and_future_records_do_not_move_the_end(self):
        result = await AlarmStatisticsSkill(Alarms(newest=None), Devices()).execute(window_end="latest_alarm")
        self.assertEqual(result.status, SkillStatus.BUSINESS_ERROR)
        future = datetime.now(timezone.utc) + timedelta(days=2)
        result = await AlarmStatisticsSkill(Alarms(newest=future), Devices()).execute(window_end="latest_alarm")
        self.assertLess(datetime.fromisoformat(result.data["window"]["end"]), future - timedelta(days=1))

    def test_only_the_two_documented_ends_are_accepted(self):
        skill = AlarmStatisticsSkill(None, None)
        self.assertEqual(skill.parameters_schema["properties"]["window_end"]["enum"], ["now", "latest_alarm"])
        offered = skill.get_tool_schema().parameters["properties"]["window_end"]
        self.assertIn("latest_alarm", offered["description"])  # what the model reads
        with self.assertRaises(ValueError):
            skill.input_model.model_validate({"window_end": "yesterday"})


class EnrichmentWindowTest(unittest.IsolatedAsyncioTestCase):
    async def test_latest_alarm_is_passed_to_the_query_and_described(self):
        row = {"alarm_id": "1", "device_id": "d", "severity": "Major", "status": "active", "time_created": "2026-06-30 23:58:00", "raw_log": "x"}
        repo = Alarms(rows=[row])
        result = await NocAlarmEnrichmentSkill(repo, Devices()).execute("LINK_DOWN", window_end="latest_alarm")
        self.assertEqual(repo.queries[0][1], datetime(2026, 6, 30, 23, 59, 1, tzinfo=timezone.utc))
        self.assertEqual(result.data["window"]["end_basis"], "latest_alarm")

    async def test_an_empty_current_window_reports_where_the_source_ends(self):
        result = await NocAlarmEnrichmentSkill(Alarms(), Devices()).execute("LINK_DOWN")
        self.assertIn("2026-06-30T23:59:00", result.error)
        self.assertIn("window_end='latest_alarm'", result.error)
        recent = datetime.now(timezone.utc) - timedelta(minutes=1)
        result = await NocAlarmEnrichmentSkill(Alarms(newest=recent), Devices()).execute("LINK_DOWN")
        self.assertEqual(result.error, "Không có cảnh báo 'LINK DOWN' trong 10 phút qua.")


class QueryTest(unittest.TestCase):
    def test_both_queries_share_the_same_bounds(self):
        seen = []

        class Result:
            result_rows = [[0]]

        repo = AlarmRepository.__new__(AlarmRepository)
        repo._query = lambda query, parameters: seen.append((query, parameters)) or (Result if "count" in query else type("R", (), {"result_rows": []}))
        until = datetime(2026, 6, 30, tzinfo=timezone.utc)
        repo.get_alarms("E1", 60, until=until)
        for query, parameters in seen:
            self.assertIn("time_created <= %(until)s", query)
            self.assertEqual(parameters["since"], until - timedelta(minutes=60))
        seen.clear()
        repo.get_alarms("E1", 60)
        self.assertTrue(all("until" not in query and "until" not in parameters for query, parameters in seen))


if __name__ == "__main__":
    unittest.main()
