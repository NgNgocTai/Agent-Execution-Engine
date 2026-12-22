"""ping_node and restart_service: scope, approval, and honest probe results."""

from pathlib import Path
import socket
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from connectors.ssh import SSHExecutionError
from core.auth import Principal, _principal
from core.config import settings
from core.policy import Decision, approved_snapshot, plan
from services.skills import node_ping
from services.skills.base import SkillStatus
from services.skills.node_health_remediate import NodeHealthRemediateSkill, RestartServiceSkill
from services.skills.registry import SkillRegistry
from services.tool_executor import ToolExecutor

LINUX = """PING node-a (10.0.0.1) 56(84) bytes of data.
64 bytes from 10.0.0.1: icmp_seq=1 ttl=64 time=0.5 ms
64 bytes from 10.0.0.1: icmp_seq=3 ttl=64 time=1.5 ms

3 packets transmitted, 2 received, 33.3333% packet loss, time 2003ms
"""
WINDOWS = """Pinging 10.0.0.1 with 32 bytes of data:
Reply from 10.0.0.1: bytes=32 time<1ms TTL=64
Reply from 10.0.0.1: bytes=32 time=3ms TTL=64
"""
WINDOWS_UNREACHABLE = """Reply from 192.168.1.5: Destination host unreachable.
Packets: Sent = 2, Received = 2, Lost = 0 (0% loss),
"""


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(settings, "ssh_allowed_hosts", "node-a"))
        self.enterContext(patch.object(settings, "ssh_allowed_services", "api"))

    def act_as(self, **scope):
        actor = Principal("op", frozenset({"operator"}), **{k: frozenset(v) for k, v in scope.items()})
        token = _principal.set(actor)
        self.addCleanup(_principal.reset, token)


class PingTest(Base):
    def test_only_real_echo_replies_count(self):
        linux = node_ping.parse_ping(LINUX, 3)
        self.assertEqual((linux["received"], linux["loss_pct"]), (2, 33.3))
        self.assertEqual(linux["rtt_ms"], {"min": 0.5, "avg": 1.0, "max": 1.5})
        self.assertEqual(node_ping.parse_ping(WINDOWS, 2)["received"], 2)
        unreachable = node_ping.parse_ping(WINDOWS_UNREACHABLE, 2)
        self.assertEqual((unreachable["status"], unreachable["received"]), ("no_reply", 0))

    async def ping(self, icmp, tcp, host="node-a"):
        registry = SkillRegistry()
        registry.register(node_ping.PingNodeSkill())
        run = patch.object(node_ping.subprocess, "run", **icmp)
        connect = patch.object(node_ping.socket, "create_connection", side_effect=tcp)
        with run as called, connect:
            return await ToolExecutor(registry).execute("ping_node", {"host": host, "count": 2}), called

    async def test_a_missing_ping_program_is_not_a_dead_node(self):
        result, _ = await self.ping({"side_effect": FileNotFoundError()}, ConnectionRefusedError())
        self.assertTrue(result.data["reachable"])
        self.assertEqual(result.data["icmp"], {"status": "unavailable"})
        self.assertEqual(result.data["ssh_port"]["status"], "refused")

    async def test_silence_is_reported_without_claiming_the_node_is_off(self):
        done = subprocess.CompletedProcess([], 1, stdout=b"")
        result, called = await self.ping({"return_value": done}, TimeoutError())
        self.assertFalse(result.data["reachable"])
        self.assertIn("không được kết luận", result.data["note"])
        self.assertIsInstance(called.call_args.args[0], list)  # no shell
        self.assertNotIn("shell", called.call_args.kwargs)

    async def test_unknown_name_is_a_business_error(self):
        result, _ = await self.ping({"side_effect": FileNotFoundError()}, socket.gaierror())
        self.assertEqual(result.data["error_code"], "HOST_NOT_RESOLVED")

    async def test_hosts_outside_the_allowlist_are_never_probed(self):
        result, called = await self.ping({"return_value": None}, None, host="10.0.0.99")
        self.assertEqual(result.data["error_code"], "POLICY_DENIED")
        called.assert_not_called()
        with patch.object(settings, "ssh_allowed_hosts", ""):
            self.assertEqual(plan("ping_node", {"host": "node-a"}), Decision.DENY)
        self.act_as(hosts=("node-b",), services=("*",))
        self.assertEqual(plan("ping_node", {"host": "node-a"}), Decision.DENY)


class RestartTest(Base):
    async def restart(self, answers, service="api"):
        commands = []

        def ssh(skill, host, command):
            commands.append(command)
            answer = answers[len(commands) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

        registry = SkillRegistry()
        registry.register(RestartServiceSkill())
        with patch.object(NodeHealthRemediateSkill, "_ssh_exec", ssh):
            result = await ToolExecutor(registry).execute("restart_service", {"host": "node-a", "service": service})
        return result, commands

    async def test_it_only_reads_and_always_asks(self):
        result, commands = await self.restart([(0, "exited\n", ""), (0, '{"cpu_pct": 12.0, "mem_pct": 30.0}', "")])
        self.assertTrue(result.needs_approval)
        self.assertFalse(any("docker restart" in command for command in commands))
        metadata = result.approval_metadata
        self.assertEqual(metadata["command"], "docker restart api")
        self.assertEqual(metadata["metrics"], {"cpu_pct": 12.0, "mem_pct": 30.0, "container_state": "exited"})
        self.assertTrue(approved_snapshot(metadata))
        # The snapshot belongs to this tool and this command only.
        self.assertFalse(approved_snapshot({**metadata, "command": "docker restart db"}))
        self.assertFalse(approved_snapshot({**metadata, "tool": "node_health_remediate"}))

    async def test_missing_container_or_dead_ssh_never_reaches_an_approver(self):
        missing, _ = await self.restart([(1, "", "No such object: api")])
        self.assertEqual((missing.status, missing.needs_approval), (SkillStatus.BUSINESS_ERROR, False))
        dead, _ = await self.restart([SSHExecutionError("down", code="ssh_connection")])
        self.assertEqual((dead.status, dead.data["error_code"], dead.needs_approval), (SkillStatus.SYSTEM_ERROR, "ssh_connection", False))

    async def test_out_of_scope_targets_are_denied_before_ssh(self):
        for service in ("db", "api;reboot"):
            result, commands = await self.restart([], service)
            self.assertIn(result.data["error_code"], {"POLICY_DENIED", "INVALID_TOOL_INPUT"})
            self.assertEqual(commands, [])
        self.act_as(hosts=("node-a",), services=("db",))
        self.assertEqual(plan("restart_service", {"host": "node-a", "service": "api"}), Decision.DENY)


if __name__ == "__main__":
    unittest.main()
