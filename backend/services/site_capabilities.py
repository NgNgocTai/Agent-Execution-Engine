"""Backend-owned, site-scoped data capabilities.

Every capability resolves the site to one canonical station, authorizes the
principal for that station BEFORE any alarm or device query, then runs fixed
parameterized read-only templates with row limits. Not found, ambiguous,
forbidden, source-unavailable and no-data are different outcomes. Sandboxed
skills never receive credentials, SQL or network: the broker below hands them
bounded JSON records produced by these same capabilities.
"""

from datetime import datetime, timezone
import logging

from core.auth import principal

logger = logging.getLogger(__name__)

MAX_DEVICES = 500
CAPABILITIES = ("site_inventory", "site_alarms")


class SiteError(Exception):
    code = "SITE_ERROR"

    def __init__(self, message, **detail):
        super().__init__(message)
        self.detail = detail


class SiteNotFound(SiteError):
    code = "SITE_NOT_FOUND"


class SiteAmbiguous(SiteError):
    code = "SITE_AMBIGUOUS"


class SiteForbidden(SiteError):
    code = "SITE_FORBIDDEN"


def site_allowed(actor, station):
    if "admin" in actor.roles or "*" in actor.sites:
        return True
    return bool(
        {str(station["station_id"]).lower(), str(station["name"]).lower()}
        & actor.sites
    )


async def resolve_site(devices, key, actor=None):
    """Return the one station the actor may read, or raise a distinct SiteError."""
    actor = actor or principal()
    key = (key or "").strip()
    if not key or len(key) > 64:
        raise SiteNotFound("A site id or name is required")
    stations = await devices.find_stations(key)
    if not stations:
        raise SiteNotFound("Site was not found in the inventory")
    allowed = [s for s in stations if site_allowed(actor, s)]
    if not allowed:
        raise SiteForbidden("This principal is not authorized for that site")
    if len(allowed) > 1:
        raise SiteAmbiguous(
            "Several sites match; use an exact station id",
            candidates=[
                {"station_id": s["station_id"], "name": s["name"]} for s in allowed[:20]
            ],
        )
    return allowed[0]


def _provenance(*sources):
    return {
        "sources": list(sources),
        "queried_at": datetime.now(timezone.utc).isoformat(),
        # Alarm times are source-reported event times; retrieval time proves
        # nothing about freshness.
        "observed_at": None,
    }


MAX_SITES = 100


async def site_list(hub, limit=20, actor=None):
    """Sites the actor may read, with device counts, largest first."""
    actor = actor or principal()
    limit = max(1, min(int(limit), MAX_SITES))
    unrestricted = "admin" in actor.roles or "*" in actor.sites
    only = None if unrestricted else sorted(str(site).lower() for site in actor.sites)
    result = {"scope": "all_sites" if unrestricted else "authorized_sites", "order": "device_count_desc"}
    if only == []:
        return {**result, "sites": [], "listed": 0, "site_count_total": 0, "truncated": False,
                "data_status": "no_authorized_sites", "provenance": _provenance("inventory")}
    rows, total = await hub.devices.list_stations(limit, only)
    sites = [
        {"station_id": row["station_id"], "name": row["name"], "device_count": int(row["device_count"])}
        for row in rows
    ]
    return {
        **result,
        "sites": sites,
        "listed": len(sites),
        "site_count_total": total,
        "truncated": total > len(sites),
        "data_status": "ok" if sites else "no_sites",
        "provenance": _provenance("inventory"),
    }


async def site_inventory(hub, key, limit=200, actor=None):
    actor = actor or principal()
    station = await resolve_site(hub.devices, key, actor)
    limit = max(1, min(int(limit), MAX_DEVICES))
    rows = await hub.devices.list_station_devices(station["station_id"], limit + 1)
    devices = [
        {
            "device_id": row["device_id"],
            "name": row["name"],
            "device_type": row["device_type"],
            "ip_address": row["ip_address"],
            "vendor": row.get("vendor_name"),
        }
        for row in rows[:limit]
    ]
    return {
        "site": {"station_id": station["station_id"], "name": station["name"]},
        "devices": devices,
        "device_count": len(devices),
        "truncated": len(rows) > limit,
        "data_status": "ok" if devices else "no_devices",
        "provenance": _provenance("inventory"),
    }


async def site_alarms(hub, key, limit=50, actor=None):
    actor = actor or principal()
    inventory = await site_inventory(hub, key, MAX_DEVICES, actor)
    limit = max(1, min(int(limit), 100))
    result = {
        "site": inventory["site"],
        "device_count": inventory["device_count"],
        "device_scope_truncated": inventory["truncated"],
        "alarms": [],
        "active_alarm_count": 0,
        "alarms_truncated": False,
        "provenance": _provenance("inventory", "alarms"),
    }
    if not inventory["devices"]:
        return {**result, "data_status": "no_devices"}
    # Authorization already happened in resolve_site; only that station's
    # device ids reach the alarm query.
    ids = [device["device_id"] for device in inventory["devices"]]
    alarms, total = await _alarms(hub, ids, limit)
    return {
        **result,
        "alarms": alarms,
        "active_alarm_count": total,
        "alarms_truncated": total > len(alarms),
        "data_status": "ok" if total else "no_active_alarms",
    }


NETWORK_MAX_DEVICES = 20000


async def network_alarms(hub, severity="", top_n=10, limit=10, actor=None):
    """Active alarms of the whole network. Totals cannot be split by site scope, so a
    site-restricted principal is refused before any query."""
    import asyncio
    from collections import Counter

    from services.connectors import ConnectorUnavailable
    from services.skills.alarm_names import INVENTORY_DOWN_NOTE, lookup, shares

    actor = actor or principal()
    if "admin" not in actor.roles and "*" not in actor.sites:
        raise SiteForbidden("Network-wide alarms need access to every site; use site_alarm_overview for one site")
    raw = await asyncio.to_thread(
        hub.alarms.summarize_active_alarms, severity, top_n, limit, NETWORK_MAX_DEVICES
    )
    by_device = raw["by_device"]
    result = {
        "scope": "whole_network",
        "severity_filter": severity or None,
        "active_alarm_count": raw["total"],
        "affected_device_count": raw["device_total"],
        "by_severity": dict(raw["by_severity"]),
        "by_severity_pct": shares(dict(raw["by_severity"]), raw["total"]),
        "oldest_active": str(raw["oldest"]) if raw["oldest"] else None,
        "latest_alarms": raw["latest"],
        "data_status": "ok" if raw["total"] else "no_active_alarms",
        "provenance": _provenance("alarms", "inventory"),
    }
    if raw["newest"]:
        # Read by the evidence layer as the observation time, with its age warning.
        result["newest_active"] = {"time_created": str(raw["newest"])}
    codes = [code for code, _ in raw["by_error_code"]]
    errors, names_ok = await lookup(hub.devices.get_error_by_code, codes)
    devices = {}
    if names_ok and by_device:
        try:
            devices = await hub.devices.device_stations([device for device, _ in by_device])
        except ConnectorUnavailable:
            names_ok = False
    result["top_error_codes"] = [
        {"error_code": code, "name": errors.get(code, {}).get("name"), "count": count}
        for code, count in raw["by_error_code"]
    ]
    result["top_devices"] = [
        {
            "device_id": device,
            "name": devices.get(device, {}).get("name"),
            "station_id": devices.get(device, {}).get("station_id"),
            "count": count,
        }
        for device, count in by_device[:top_n]
    ]
    if not names_ok:
        return {**result, "top_sites": None, "inventory_source": "unavailable", "note": INVENTORY_DOWN_NOTE}
    sites, labels, unmapped = Counter(), {}, 0
    for device, count in by_device:
        station = devices.get(device)
        if station is None:
            unmapped += count
            continue
        sites[station["station_id"]] += count
        labels[station["station_id"]] = station["station_name"]
    result["top_sites"] = [
        {"station_id": station, "name": labels[station], "count": count}
        for station, count in sorted(sites.items(), key=lambda item: (-item[1], str(item[0])))[:top_n]
    ]
    if unmapped:
        result["alarms_without_known_site"] = unmapped
    if raw["device_total"] > len(by_device):
        result["note"] = f"Xếp hạng trạm chỉ tính {len(by_device)} thiết bị nhiều alarm nhất."
    return result


async def _alarms(hub, ids, limit):
    import asyncio

    return await asyncio.to_thread(
        hub.alarms.get_active_alarms_by_devices, ids, limit
    )


class CapabilityBroker:
    """Supplies reviewed scripts with bounded JSON records, nothing else."""

    def __init__(self, hub):
        self.hub = hub

    async def fetch(self, capability, arguments, max_rows):
        if capability not in CAPABILITIES:
            raise ValueError("Unknown data capability")
        site, rows_limit = arguments.get("site", ""), max(1, int(max_rows))
        if capability == "site_inventory":
            data = await site_inventory(self.hub, site, rows_limit)
            return data["devices"], data
        data = await site_alarms(self.hub, site, rows_limit)
        return data["alarms"], data
