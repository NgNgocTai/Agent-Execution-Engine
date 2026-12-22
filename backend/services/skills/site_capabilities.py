"""Site-scoped built-in skills over the backend-owned capabilities."""

from services.connectors import ConnectorUnavailable  # noqa: F401  (propagates)
from services.site_capabilities import (
    network_alarms,
    SiteAmbiguous,
    SiteError,
    site_alarms,
    site_inventory,
    site_list,
)
from services.skills.base import BaseSkill, SkillResult, SkillStatus
from services.skills.input_models import NetworkAlarmInput, SiteInput, SiteListInput


def site_failure(exc: SiteError):
    """Not found / ambiguous / forbidden are business results, never empty data."""
    data = {"error_code": exc.code}
    if isinstance(exc, SiteAmbiguous):
        data.update(exc.detail)
    return SkillResult(status=SkillStatus.BUSINESS_ERROR, data=data, error=str(exc))


class SiteInventorySkill(BaseSkill):
    input_model = SiteInput

    def __init__(self, hub) -> None:
        self.hub = hub

    @property
    def name(self) -> str:
        return "site_inventory"

    @property
    def description(self) -> str:
        return (
            "List the devices of one site (station id or exact name) from the "
            "inventory. Limited to sites the caller is authorized for."
        )

    @property
    def parameters_schema(self) -> dict:
        return SiteInput.model_json_schema()

    async def execute(self, site: str, limit: int = 50, **kwargs) -> SkillResult:
        try:
            data = await site_inventory(self.hub, site, limit)
        except SiteError as exc:
            return site_failure(exc)
        return SkillResult(status=SkillStatus.SUCCESS, data=data)


class SiteAlarmOverviewSkill(BaseSkill):
    input_model = SiteInput

    def __init__(self, hub) -> None:
        self.hub = hub

    @property
    def name(self) -> str:
        return "site_alarm_overview"

    @property
    def description(self) -> str:
        return (
            "Active alarms for all devices of one site (station id or exact "
            "name). Reports no_devices, no_active_alarms, forbidden and source "
            "outages as different results. Limited to authorized sites."
        )

    @property
    def parameters_schema(self) -> dict:
        return SiteInput.model_json_schema()

    async def execute(self, site: str, limit: int = 50, **kwargs) -> SkillResult:
        try:
            data = await site_alarms(self.hub, site, limit)
        except SiteError as exc:
            return site_failure(exc)
        return SkillResult(status=SkillStatus.SUCCESS, data=data)


class NetworkAlarmOverviewSkill(BaseSkill):
    input_model = NetworkAlarmInput

    def __init__(self, hub) -> None:
        self.hub = hub

    @property
    def name(self) -> str:
        return "network_alarm_overview"

    @property
    def description(self) -> str:
        return (
            "Alarms that are active across the whole network, whatever their age: total, by "
            "severity, and the error codes, devices and sites with the most, plus the newest "
            "records. Use it for questions about the network as a whole; use site_alarm_overview "
            "for one site and alarm_statistics for a time window. Needs access to every site."
        )

    @property
    def parameters_schema(self) -> dict:
        return NetworkAlarmInput.model_json_schema()

    async def execute(self, severity: str = "", top_n: int = 10, limit: int = 10, **kwargs) -> SkillResult:
        try:
            data = await network_alarms(self.hub, severity, top_n, limit)
        except SiteError as exc:
            return site_failure(exc)
        return SkillResult(status=SkillStatus.SUCCESS, data=data)


class SiteListSkill(BaseSkill):
    input_model = SiteListInput

    def __init__(self, hub) -> None:
        self.hub = hub

    @property
    def name(self) -> str:
        return "site_list"

    @property
    def description(self) -> str:
        return (
            "List sites (stations) with their device counts, largest first. Use it to "
            "find which sites exist or which has the most devices, then pass a station id "
            "to site_inventory or site_alarm_overview. Limited to authorized sites."
        )

    @property
    def parameters_schema(self) -> dict:
        return SiteListInput.model_json_schema()

    async def execute(self, limit: int = 20, **kwargs) -> SkillResult:
        return SkillResult(status=SkillStatus.SUCCESS, data=await site_list(self.hub, limit))
