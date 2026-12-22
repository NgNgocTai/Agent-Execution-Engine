from datetime import timedelta
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from controllers import chat, runs as routes
from core.auth import Principal, _principal
from core.clock import utcnow
from core.config import settings
from repositories.models import AuditEntry, Base, Conversation, PendingApproval
from repositories.run_models import Run, RunCheckpoint, RunJob
from services.run_configuration import capture_configuration
from services.workflow.state import RunState


def who(subject, *roles, hosts=("*",), services=("*",)):
    return Principal(subject, frozenset(roles), frozenset(hosts), frozenset(services), frozenset())


class ApprovalInboxTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = create_async_engine("sqlite+aiosqlite:///" + Path(directory.name, "inbox.db").as_posix())
        self.addAsyncCleanup(self.db.dispose)
        async with self.db.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.db, expire_on_commit=False)
        self.enterContext(patch.object(routes, "async_session", self.sessions))
        self.enterContext(patch.object(settings, "ssh_allowed_hosts", "node-a,node-b"))
        self.enterContext(patch.object(settings, "ssh_allowed_services", "api"))
        now = utcnow()
        async with self.sessions() as session:
            for cid, owner, deleted in (("conv-a", "alice", None), ("conv-a2", "alice", None), ("conv-b", "bob", None), ("conv-gone", "alice", now)):
                session.add(Conversation(id=cid, provider="mock", owner_id=owner, title=f"title {cid}", deleted_at=deleted))
            await session.flush()

            def approval(cid, call, host, minutes, status="pending", command="docker restart api"):
                session.add(PendingApproval(
                    conversation_id=cid, call_id=call, tool_name="node_health_remediate",
                    arguments=json.dumps({"host": host}), status=status, expires_at=now + timedelta(minutes=minutes),
                    approval_metadata=json.dumps({"host": host, "service": "api", "action": "restart_service", "command": command}),
                ))

            approval("conv-a", "late", "node-a", 9)
            approval("conv-a2", "soon", "node-b", 2, command="docker restart api password=hunter2-secret")
            approval("conv-a", "expired", "node-a", -1)
            approval("conv-a", "done", "node-a", 5, status="approved")
            approval("conv-b", "bobs", "node-a", 3)
            approval("conv-gone", "deleted", "node-a", 4)
            session.add(Run(id="run-a2", conversation_id="conv-a2", actor="alice", provider="mock", user_message="m",
                            status="waiting_approval", idempotency_key="k", request_hash="h", sequence=1))
            await session.commit()

    async def inbox(self, principal):
        token = _principal.set(principal)
        try:
            return (await routes.approval_inbox(limit=100))["approvals"]
        finally:
            _principal.reset(token)

    async def test_owner_sees_live_pending_approvals_soonest_first(self):
        items = [i for i in await self.inbox(who("alice", "approver")) if i["can_open"]]
        self.assertEqual([i["call_id"] for i in items], ["soon", "late"])
        self.assertEqual(items[0]["conversation_title"], "title conv-a2")
        self.assertEqual(items[0]["run_id"], "run-a2")
        self.assertIsNone(items[1]["run_id"])

    async def test_an_approver_sees_other_peoples_requests_only_inside_their_scope(self):
        items = await self.inbox(who("carol", "approver", hosts=("node-a",), services=("api",)))
        self.assertEqual([i["call_id"] for i in items], ["bobs", "late"])  # node-b is out of scope
        for item in items:
            self.assertFalse(item["can_open"])
            self.assertIsNone(item["conversation_title"])
            self.assertTrue(item["actionable"])
        self.assertEqual(await self.inbox(who("dave", "approver", hosts=("node-z",))), [])

    async def test_admin_sees_every_owner_but_never_expired_decided_or_deleted(self):
        items = await self.inbox(who("root", "admin"))
        self.assertEqual([i["call_id"] for i in items], ["soon", "bobs", "late"])

    async def test_actionable_reflects_the_callers_host_scope_and_the_server_allowlist(self):
        items = {i["call_id"]: i for i in await self.inbox(who("alice", "approver", hosts=("node-a",), services=("api",)))}
        self.assertTrue(items["late"]["actionable"])
        self.assertFalse(items["soon"]["actionable"])  # node-b is outside alice's scope
        with patch.object(settings, "ssh_allowed_hosts", "node-b"):
            items = {i["call_id"]: i for i in await self.inbox(who("alice", "approver"))}
        self.assertFalse(items["late"]["actionable"])  # server no longer allows node-a

    async def test_secrets_in_approval_details_are_redacted(self):
        items = await self.inbox(who("alice", "approver"))
        self.assertNotIn("hunter2-secret", json.dumps(items))

    async def test_only_approvers_and_admins_can_open_the_inbox(self):
        for principal in (who("alice", "viewer"), who("alice", "operator")):
            with self.subTest(principal.roles), self.assertRaises(HTTPException) as raised:
                await self.inbox(principal)
            self.assertEqual(raised.exception.status_code, 403)

    async def test_route_is_not_captured_by_the_legacy_approval_route(self):
        import httpx
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(chat.router)
        app.include_router(routes.router)
        token = _principal.set(who("alice", "approver"))
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
                response = await client.get("/api/approvals/pending")
        finally:
            _principal.reset(token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["approvals"]), 3)


class SeparateApproverTest(unittest.IsolatedAsyncioTestCase):
    """Bearer identities: whoever requested a command needs somebody else to approve it."""

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = create_async_engine("sqlite+aiosqlite:///" + Path(directory.name, "decide.db").as_posix())
        self.addAsyncCleanup(self.db.dispose)
        async with self.db.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.db, expire_on_commit=False)

        def entry(subject, roles, hosts):
            digest = hashlib.sha256(subject.encode()).hexdigest()
            return {"subject": subject, "token_sha256": digest, "roles": roles, "hosts": hosts, "services": ["api"]}

        entries = [entry("alice", ["operator", "approver"], ["node-a"]), entry("carol", ["approver"], ["node-a"]),
                   entry("dave", ["approver"], ["node-z"]), entry("root", ["admin"], ["*"])]
        for name, value in (("auth_mode", "bearer"), ("auth_principals_json", json.dumps(entries)),
                            ("ssh_allowed_hosts", "node-a"), ("ssh_allowed_services", "api")):
            self.enterContext(patch.object(settings, name, value))
        self.enterContext(patch.object(routes, "async_session", self.sessions))
        self.enterContext(patch.object(chat, "async_session", self.sessions))
        self.enterContext(patch.object(chat, "engine", object()))
        self.execute = self.enterContext(patch.object(
            chat.NodeHealthRemediateSkill, "execute_approved_command",
            return_value={"executed": True, "command_succeeded": True, "exit_code": 0, "stdout": "api", "stderr": ""},
        ))
        await self.add_request("alice")

    async def add_request(self, requested_by):
        metadata = {"host": "node-a", "service": "api", "action": "restart_service", "command": "docker restart api"}
        if requested_by:
            metadata["requested_by"] = requested_by
        call = {"call_id": "c1", "tool_name": "node_health_remediate", "arguments": {}}
        messages = [{"role": "user", "content": "restart"}, {"role": "assistant", "tool_calls": [call]}]
        state = RunState.model_validate({"version": 1, "messages": messages, "pending_calls": [call], "iteration": 1,
                                         "total_tool_calls": 1, "executed_tools": []}).model_dump_json()
        async with self.sessions() as session:
            session.add(Conversation(id="conv", provider="mock", owner_id="alice", title="private title"))
            await session.flush()
            session.add(Run(id="run", conversation_id="conv", actor="alice", provider="mock", user_message="restart",
                            status="waiting_approval", active_key="conv", idempotency_key="k", request_hash="h",
                            sequence=0, execution_config=capture_configuration("mock")))
            await session.flush()
            session.add_all([
                RunJob(run_id="run", status="waiting_approval", fencing_token=1),
                RunCheckpoint(run_id="run", version=1, state=state),
                PendingApproval(conversation_id="conv", call_id="c1", tool_name="node_health_remediate", arguments="{}",
                                status="pending", expires_at=utcnow() + timedelta(minutes=5),
                                approval_metadata=json.dumps(metadata)),
            ])
            await session.commit()

    async def as_actor(self, subject, action):
        token = _principal.set(Principal(subject, frozenset()))  # roles come from configuration
        try:
            return await action()
        finally:
            _principal.reset(token)

    async def decide(self, subject, approved=True):
        return await self.as_actor(subject, lambda: routes.approve("run", routes.RunApprovalRequest(call_id="c1", approved=approved)))

    async def refused(self, subject, status, approved=True):
        with self.assertRaises(HTTPException) as raised:
            await self.decide(subject, approved)
        self.assertEqual(raised.exception.status_code, status)
        self.execute.assert_not_called()

    async def test_the_requester_cannot_approve_but_another_approver_can(self):
        await self.refused("alice", 403)
        inbox = (await self.as_actor("alice", lambda: routes.approval_inbox(limit=10)))["approvals"]
        self.assertEqual((inbox[0]["actionable"], inbox[0]["blocked_reason"]), (False, "self_approval"))

        inbox = (await self.as_actor("carol", lambda: routes.approval_inbox(limit=10)))["approvals"]
        self.assertTrue(inbox[0]["actionable"])
        self.assertNotIn("private title", json.dumps(inbox))
        result = await self.decide("carol")
        self.assertEqual(result["status"], "queued")
        self.execute.assert_called_once()
        async with self.sessions() as session:
            rows = (await session.scalars(select(AuditEntry).order_by(AuditEntry.id))).all()
        self.assertIn(("alice", "approval.denied"), [(row.actor, row.action) for row in rows])
        self.assertIn(("carol", "approval.claimed"), [(row.actor, row.action) for row in rows])

    async def test_an_approver_gains_the_decision_but_not_the_conversation(self):
        with self.assertRaises(HTTPException) as raised:
            await self.as_actor("carol", lambda: routes.snapshot("run"))
        self.assertEqual(raised.exception.status_code, 404)

    async def test_out_of_scope_approvers_cannot_tell_that_the_request_exists(self):
        await self.refused("dave", 404)
        await self.refused("dave", 404, approved=False)

    async def test_the_requester_may_still_reject_their_own_request(self):
        self.assertEqual((await self.decide("alice", approved=False))["status"], "queued")
        self.execute.assert_not_called()

    async def test_the_single_operator_setting_allows_self_approval(self):
        with patch.object(settings, "approval_allow_self", True):
            self.assertEqual((await self.decide("alice"))["status"], "queued")

    async def test_a_request_without_a_recorded_requester_is_refused(self):
        async with self.sessions() as session:
            row = await session.scalar(select(PendingApproval))
            metadata = json.loads(row.approval_metadata)
            del metadata["requested_by"]
            row.approval_metadata = json.dumps(metadata)
            await session.commit()
        await self.refused("root", 403)


if __name__ == "__main__":
    unittest.main()
