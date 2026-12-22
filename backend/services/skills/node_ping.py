"""Reachability of one allow-listed node, seen from the backend. Read-only.

Two independent probes, because either can be blocked on a healthy node: ICMP through
the system `ping` program (absent in some containers) and a TCP connection to the SSH
port. No shell is involved and nothing runs on the node.
"""

import asyncio
from datetime import datetime, timezone
import os
import re
import socket
import subprocess
import time

from core.config import settings
from services.skills.base import BaseSkill, SkillResult, SkillStatus
from services.skills.input_models import PingInput

REPLY_TIMEOUT_SECONDS = 2
TCP_TIMEOUT_SECONDS = 3
_MILLISECONDS = re.compile(r"[=<]\s*(\d+(?:[.,]\d+)?)\s*ms", re.IGNORECASE)


def ping_command(host, count, windows=os.name == "nt"):
    if windows:
        return ["ping", "-n", str(count), "-w", str(REPLY_TIMEOUT_SECONDS * 1000), host]
    return ["ping", "-n", "-c", str(count), "-W", str(REPLY_TIMEOUT_SECONDS), host]


def parse_ping(output, sent):
    """Count replies by their TTL field.

    The summary line is localized on Windows, and there "Destination host unreachable"
    also counts as received with exit code 0. Only a real echo reply carries a TTL.
    """
    replies = [line for line in output.splitlines() if "ttl=" in line.lower()]
    received = min(len(replies), sent)
    times = [float(match[1].replace(",", ".")) for line in replies if (match := _MILLISECONDS.search(line))]
    return {
        "status": "reply" if received else "no_reply",
        "sent": sent,
        "received": received,
        "loss_pct": round(100 * (sent - received) / sent, 1),
        "rtt_ms": {"min": min(times), "avg": round(sum(times) / len(times), 2), "max": max(times)} if times else None,
    }


def icmp_probe(host, count):
    try:
        done = subprocess.run(
            ping_command(host, count),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=count * (REPLY_TIMEOUT_SECONDS + 1) + 2,
        )
    except subprocess.TimeoutExpired as exc:
        return parse_ping((exc.stdout or b"").decode("utf-8", errors="replace"), count)
    except OSError:
        # Not installed, or raw sockets are not permitted here: says nothing about the node.
        return {"status": "unavailable"}
    result = parse_ping(done.stdout.decode("utf-8", errors="replace"), count)
    if not result["received"] and done.returncode not in (0, 1):
        return {"status": "unavailable"}
    return result


def tcp_probe(host, port):
    started = time.monotonic()
    try:
        socket.create_connection((host, port), TCP_TIMEOUT_SECONDS).close()
        outcome = "open"
    except socket.gaierror:
        outcome = "name_not_resolved"
    except ConnectionRefusedError:
        outcome = "refused"  # the node answered: it is up, the service is not
    except OSError:
        outcome = "no_response"
    return {"port": port, "status": outcome, "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}


class PingNodeSkill(BaseSkill):
    input_model = PingInput

    @property
    def name(self) -> str:
        return "ping_node"

    @property
    def description(self) -> str:
        return (
            "Kiểm tra một node có phản hồi không: ping ICMP và thử mở cổng SSH từ máy chủ backend. "
            "Chỉ đọc, không đăng nhập, không chạy lệnh trên node. Dùng khi hỏi node còn sống không "
            "hoặc khi SSH lỗi. Chỉ cho các host trong danh sách cho phép."
        )

    @property
    def parameters_schema(self) -> dict:
        return PingInput.model_json_schema()

    async def execute(self, host: str, count: int = 4, **kwargs) -> SkillResult:
        icmp, tcp = await asyncio.gather(
            asyncio.to_thread(icmp_probe, host, count),
            asyncio.to_thread(tcp_probe, host, settings.ssh_port),
        )
        if tcp["status"] == "name_not_resolved":
            return SkillResult(
                status=SkillStatus.BUSINESS_ERROR,
                data={"error_code": "HOST_NOT_RESOLVED", "host": host},
                error=f"Host name '{host}' could not be resolved",
            )
        reachable = icmp["status"] == "reply" or tcp["status"] in {"open", "refused"}
        data = {
            "host": host,
            "reachable": reachable,
            "icmp": icmp,
            "ssh_port": tcp,
            "observed_from": "backend",
            "as_of": datetime.now(timezone.utc).isoformat(),
        }
        if not reachable:
            data["note"] = (
                "Không có phản hồi từ máy chủ backend. Tường lửa hoặc đường truyền cũng gây ra kết quả này; "
                "không được kết luận là node đã tắt."
            )
        elif icmp["status"] == "unavailable":
            data["note"] = "Không chạy được ping ICMP trên máy chủ backend; kết luận dựa trên cổng SSH."
        return SkillResult(status=SkillStatus.SUCCESS, data=data)
