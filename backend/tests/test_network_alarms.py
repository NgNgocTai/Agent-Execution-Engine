"""Network-wide active alarms, and counts that survive an inventory outage."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from datetime import datetime

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.auth import Principal, _principal
from services.connectors import ConnectorUnavailable
from services.skills.alarm_statistics import AlarmStatisticsSkill
from services.skills.base import SkillStatus
from services.skills.registry import SkillRegistry
from services.skills.site_capabilities import NetworkAlarmOverviewSkill
from services.tool_executor import ToolExecutor
from evals.runner import FakeAlarmRepo


class Alarms:
    def __init__(self):
        self.calls = 0

    def summarize_active_alarms(self, severity, top_n, limit, max_devices):
        self.calls += 1
        return {
            "total": 60, "device_total": 4,
            "oldest": datetime(2026, 6, 1), "newest": datetime(2026, 6, 30),
            "by_severity": [("Major", 40), ("Critical", 20)],
            "by_error_code": [("E1", 45), ("E2", 15)],
            "by_device": [("d1", 25), ("d2", 20), ("d3", 10), ("ghost", 5)],
            "latest": [{"alarm_id": "a", "error_code": "E1", "device_id": "d1", "severity": "Major", "time_created": "2026-06-30 00:00:00"}],
        }


class Devices:
    async def get_error_by_code(self, code):
        return {"name": "Link down"} if code == "E1" else None

    async def device_stations(self, ids):
        site = {"d1": "S1", "d2": "S2", "d3": "S2"}
        return {d: {"name": d.upper(), "station_id": site[d], "station_name": "Site " + site[d]} for d in ids if d in site}


class Down:
    calls = 0

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            Down.calls += 1
            raise ConnectorUnavailable("inventory", "connection failed")
        return call


async def overview(devices, alarms=None):
    registry = SkillRegistry()
    registry.register(NetworkAlarmOverviewSkill(SimpleNamespace(alarms=alarms or Alarms(), devices=devices)))
    return await ToolExecutor(registry).execute("network_alarm_overview", {"top_n": 2})


class NetworkAlarmTest(unittest.IsolatedAsyncioTestCase):
    async def test_sites_are_ranked_over_all_devices_not_only_the_top_ones(self):
        result = await overview(Devices())
        self.assertEqual(result.data["active_alarm_count"], 60)
        self.assertEqual(result.data["by_severity_pct"], {"Major": 66.7, "Critical": 33.3})
        self.assertEqual([d["device_id"] for d in result.data["top_devices"]], ["d1", "d2"])
        # S2 leads only when d3, outside the device ranking, is counted too.
        self.assertEqual([(s["station_id"], s["count"]) for s in result.data["top_sites"]], [("S2", 30), ("S1", 25)])
        self.assertEqual(result.data["alarms_without_known_site"], 5)
        self.assertTrue(any("day(s) old" in warning for warning in result.evidence["warnings"]))

    async def test_inventory_outage_keeps_the_counts_and_says_what_is_missing(self):
        Down.calls = 0
        result = await overview(Down())
        self.assertEqual(result.status, SkillStatus.SUCCESS)
        self.assertEqual(result.data["active_alarm_count"], 60)
        self.assertIsNone(result.data["top_sites"])
        self.assertEqual(result.data["inventory_source"], "unavailable")
        self.assertEqual(Down.calls, 1)

    async def test_site_restricted_principals_are_refused_before_any_query(self):
        alarms = Alarms()
        token = _principal.set(Principal("op", frozenset({"operator"}), frozenset({"*"}), frozenset({"*"}), frozenset({"s1"})))
        try:
            result = await overview(Devices(), alarms)
        finally:
            _principal.reset(token)
        self.assertEqual(result.data["error_code"], "SITE_FORBIDDEN")
        self.assertEqual(alarms.calls, 0)

    async def test_statistics_survive_an_inventory_outage(self):
        skill = AlarmStatisticsSkill(FakeAlarmRepo(), Down())
        result = await skill.execute()
        self.assertEqual((result.status, result.data["total_alarms"]), (SkillStatus.SUCCESS, 10))
        self.assertEqual(result.data["inventory_source"], "unavailable")
        self.assertEqual(result.data["top_devices"][0], {"device_id": "DEV-001", "name": "DEV-001", "count": 4})
        # A domain filter needs the catalog: an outage is not "no such codes".
        filtered = await skill.execute(domain="Core")
        self.assertEqual(filtered.status, SkillStatus.SYSTEM_ERROR)
        self.assertIn("unavailable", filtered.error)


if __name__ == "__main__":
    unittest.main()
