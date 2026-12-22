import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import FastAPI, HTTPException
import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from controllers import runs as routes, chat
from core.config import settings
from core.schemas import NormalizedResponse, NormalizedToolCall
from repositories.models import Base, PendingApproval
from repositories.run_models import Run, RunJob, RunCheckpoint, ToolExecution
from services.agent_service import AgentEngine
from services.job_service import claim, fence, LeaseLost, recover_expired
from services.run_worker import RunWorker
from services.run_service import create_run, cancel_run
from services.skills.base import BaseSkill, SkillResult, SkillStatus
from services.skills.registry import SkillRegistry
from services.tool_executor import ToolExecutor


class RunTest(unittest.IsolatedAsyncioTestCase):
    use_postgres = False
    async def asyncSetUp(self):
        # unittest turns asyncio debug on; it records a stack per callback, which makes
        # these database tests over ten times slower and their timeouts unreliable.
        asyncio.get_running_loop().set_debug(False)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        if self.use_postgres:
            from postgres_fixture import postgres_database
            self.db = await self.enterAsyncContext(postgres_database())
        else:
            self.db = create_async_engine("sqlite+aiosqlite:///" + Path(self.directory.name, "runs.db").as_posix())
            self.addAsyncCleanup(self.db.dispose)
        async with self.db.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.db, expire_on_commit=False)
        self.registry = SkillRegistry()
        self.engine = AgentEngine(ToolExecutor(self.registry), self.registry)
        self.enterContext(patch.object(routes, "async_session", self.sessions))
        self.enterContext(patch.object(chat, "async_session", self.sessions))
        self.enterContext(patch.object(chat, "engine", self.engine))
        self.enterContext(patch.object(settings, "ssh_allowed_hosts", "node-a"))
        self.enterContext(patch.object(settings, "ssh_allowed_services", "api"))

    async def create(self, key="test-key", conversation_id=None):
        async with self.sessions() as session:
            return await create_run(session, message="hello", provider="mock", conversation_id=conversation_id, idempotency_key=key)

    async def test_idempotency_and_active_run_conflicts(self):
        first = await self.create()
        repeated = await self.create()
        self.assertEqual(first.id, repeated.id)
        with self.assertRaises(HTTPException) as raised:
            await self.create("other", first.conversation_id)
        self.assertEqual(raised.exception.status_code, 409)
        async with self.sessions() as session:
            with self.assertRaises(HTTPException):
                await create_run(session, message="different", provider="mock", conversation_id=None, idempotency_key="test-key")

    async def test_two_workers_cannot_claim_same_job(self):
        await self.create()
        async def attempt(name):
            async with self.sessions() as session:
                return await claim(session, name)
        results = await asyncio.gather(attempt("one"), attempt("two"))
        self.assertEqual(sum(result is not None for result in results), 1)

    async def test_actor_admission_limit_is_atomic(self):
        with patch.object(settings, "max_active_runs_per_actor", 1):
            results = await asyncio.gather(self.create("first"), self.create("second"), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, Run) for result in results), 1)
        errors = [result for result in results if isinstance(result, HTTPException)]
        self.assertEqual([error.status_code for error in errors], [429])

    async def test_cancellation_fences_old_worker(self):
        run = await self.create()
        async with self.sessions() as session:
            _, token = await claim(session, "worker")
            await cancel_run(session, run.id)
        async with self.sessions() as session:
            with self.assertRaises(LeaseLost):
                await fence(session, run.id, token)

    async def test_waiting_checkpoint_version_mismatch_blocks_resume_explicitly(self):
        from services.approval_resume import queue_resolved_approval

        run = await self.create()
        async with self.sessions() as session:
            await session.execute(update(Run).where(Run.id == run.id).values(status="waiting_approval"))
            await session.execute(update(RunJob).where(RunJob.run_id == run.id).values(status="waiting_approval"))
            session.add(RunCheckpoint(run_id=run.id, version=99, state="{}"))
            await session.commit()
            self.assertTrue(await queue_resolved_approval(session, run.id))
        snapshot = await routes.snapshot(run.id)
        self.assertEqual(snapshot["status"], "unknown")
        self.assertEqual(snapshot["error_code"], "CHECKPOINT_INCOMPATIBLE")
        async with self.sessions() as session:
            self.assertIsNone(await claim(session, "new-worker"))

    async def test_worker_commits_final_messages_and_replay_survives_detach(self):
        class Provider:
            async def chat_completion(self, messages, tools):
                yield NormalizedResponse(text_content="Final answer")
        run = await self.create()
        async with self.sessions() as session:
            job = await claim(session, "worker")
        await RunWorker(self.engine, self.sessions, lambda name: Provider()).process(*job)
        snapshot = await routes.snapshot(run.id)
        self.assertEqual(snapshot["status"], "succeeded")
        self.assertEqual(snapshot["messages"][-1]["content"], "Final answer")
        app = FastAPI()
        app.include_router(routes.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            first = await client.get(f"/api/runs/{run.id}/events?after=0")
            replay = await client.get(f"/api/runs/{run.id}/events?after=1")
            self.assertEqual(first.status_code, 200)
            self.assertIn("id: 1", first.text)
            self.assertNotIn("id: 1\n", replay.text)
            ahead = await client.get(f"/api/runs/{run.id}/events?after=999")
            self.assertEqual(ahead.status_code, 409)

    async def test_expired_write_is_unknown_and_not_requeued(self):
        run = await self.create()
        async with self.sessions() as session:
            await claim(session, "dead-worker")
            await session.execute(update(RunJob).where(RunJob.run_id == run.id).values(lease_until=datetime.utcnow() - timedelta(seconds=1)))
            session.add(ToolExecution(id="execution", run_id=run.id, call_id="call", tool_name="write", arguments="{}", status="running", is_write=True))
            await session.commit()
            await recover_expired(session)
            saved = await session.get(Run, run.id)
            self.assertEqual(saved.status, "unknown")
            self.assertIsNone(await claim(session, "new-worker"))

    async def test_resume_keeps_other_calls_in_pending_batch(self):
        from services.run_configuration import execution_settings
        seen_models = []
        class Skill(BaseSkill):
            name = "write_fixture"
            description = "Fixture"
            parameters_schema = {"type": "object"}
            async def execute(self, **kwargs):
                return SkillResult(status=SkillStatus.SUCCESS, data={}, needs_approval=True,
                    approval_metadata={"host": "node-a", "service": "api", "action": "restart_service", "command": "docker restart api"})
        class Provider:
            async def chat_completion(self, messages, tools):
                if any(message.role == "tool" for message in messages):
                    seen_models.append(execution_settings().openai_model)
                    yield NormalizedResponse(text_content="Completed all calls")
                else:
                    yield NormalizedResponse(tool_calls=[NormalizedToolCall(call_id="one", tool_name="node_health_remediate", arguments={"host": "node-a", "service": "api", "dry_run": False}),
                        NormalizedToolCall(call_id="two", tool_name="read_fixture", arguments={})])
        class Read(Skill):
            name = "read_fixture"
            async def execute(self, **kwargs):
                return SkillResult(status=SkillStatus.SUCCESS, data={"read": True})
        skill = Skill()
        skill.name = "node_health_remediate"
        self.registry.register(skill)
        self.registry.register(Read())
        run = await self.create()
        worker = RunWorker(self.engine, self.sessions, lambda name: Provider())
        async with self.sessions() as session:
            job = await claim(session, "worker")
        await worker.process(*job)
        self.assertEqual((await routes.snapshot(run.id))["status"], "waiting_approval")
        config = json.loads(run.execution_config)
        self.enterContext(patch.object(settings, "openai_model", "changed-while-awaiting-approval"))
        accepted = await routes.intervene(run.id, routes.InterventionRequest(message="Include a clear follow-up recommendation"))
        self.assertTrue(accepted["intervention_id"])
        waiting = (await routes.snapshot(run.id))["interventions"]
        self.assertEqual([(i["id"], i["status"], i["delivered_at"]) for i in waiting], [(accepted["intervention_id"], "pending", None)])
        async with self.sessions() as session:
            original = await session.scalar(select(PendingApproval).where(PendingApproval.conversation_id == run.conversation_id))
            self.assertEqual(json.loads(original.approval_metadata)["command"], "docker restart api")
        with patch.object(chat.NodeHealthRemediateSkill, "execute_approved_command", return_value={"executed": True, "command_succeeded": True, "exit_code": 0}):
            # The fixture name is deliberately the supported dispatcher name.
            await routes.approve(run.id, routes.RunApprovalRequest(call_id="one", approved=True))
        async with self.sessions() as session:
            job = await claim(session, "worker")
        await worker.process(*job)
        snapshot = await routes.snapshot(run.id)
        self.assertEqual(snapshot["status"], "succeeded")
        self.assertEqual(snapshot["messages"][-1]["content"], "Completed all calls")
        self.assertEqual(seen_models, [config["options"]["openai_model"]])
        async with self.sessions() as session:
            executions = (await session.scalars(select(ToolExecution).where(ToolExecution.run_id == run.id))).all()
            self.assertEqual({execution.call_id for execution in executions}, {"one", "two"})
        self.assertTrue(any("Operator intervention" in (message.get("content") or "") for message in snapshot["messages"]))
        self.assertEqual([(i["status"], i["delivered_at"] is not None) for i in snapshot["interventions"]], [("delivered", True)])

    async def run_worker_until(self, worker, done, seconds=20):
        task = asyncio.create_task(worker.run_forever())
        try:
            async with asyncio.timeout(seconds):
                while not await done():
                    self.assertFalse(task.done())
                    await asyncio.sleep(0.02)
        finally:
            worker.stop.set()
            await asyncio.wait_for(task, timeout=10)

    async def statuses(self):
        async with self.sessions() as session:
            return [status for status in await session.scalars(select(Run.status))]

    async def test_worker_runs_several_jobs_at_once_up_to_the_limit(self):
        started, release, full = asyncio.Semaphore(0), asyncio.Event(), asyncio.Event()

        class Provider:
            async def chat_completion(self, messages, tools):
                started.release()
                await release.wait()
                yield NormalizedResponse(text_content="Answer")

        class Watched(RunWorker):
            async def _poll(self, accept):
                if not accept:
                    full.set()
                return await super()._poll(accept)

        for index in range(3):
            await self.create(f"job-{index}")
        worker = Watched(self.engine, self.sessions, lambda name: Provider())

        async def finished():
            if not release.is_set():
                await started.acquire()
                await started.acquire()  # both run at the same time
                await full.wait()  # and the worker keeps polling without claiming a third
                self.assertEqual(sorted(await self.statuses()), ["queued", "running", "running"])
                release.set()
            return set(await self.statuses()) == {"succeeded"}

        with patch.object(settings, "worker_concurrency", 2):
            await self.run_worker_until(worker, finished)

    async def test_one_crashing_run_leaves_the_worker_and_the_others_alone(self):
        from services import run_worker

        bad, good = await self.create("bad"), await self.create("good")

        class Provider:
            async def chat_completion(self, messages, tools):
                yield NormalizedResponse(text_content="Answer")

        original = RunWorker.process

        async def process(worker, run_id, token):
            if run_id == bad.id:
                raise RuntimeError("lost database")
            await original(worker, run_id, token)

        async def finished():
            return (await routes.snapshot(good.id))["status"] == "succeeded"

        with patch.object(RunWorker, "process", process), self.assertLogs(run_worker.logger, "ERROR"):
            await self.run_worker_until(RunWorker(self.engine, self.sessions, lambda name: Provider()), finished)

    async def test_cancelling_the_worker_records_every_active_run(self):
        started = asyncio.Semaphore(0)

        class Provider:
            async def chat_completion(self, messages, tools):
                started.release()
                await asyncio.sleep(60)
                yield NormalizedResponse(text_content="Never")

        await self.create("a")
        await self.create("b")
        task = asyncio.create_task(RunWorker(self.engine, self.sessions, lambda name: Provider()).run_forever())
        async with asyncio.timeout(20):
            await started.acquire()
            await started.acquire()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(await self.statuses(), ["failed", "failed"])

    async def test_instructions_reach_a_running_model_between_steps_and_after_its_answer(self):
        seen, accepted = [], []

        class Read(BaseSkill):
            name = "read_fixture"
            description = "Fixture"
            parameters_schema = {"type": "object"}

            async def execute(self, **kwargs):
                # Arrives while the tool batch is running.
                accepted.append(await routes.intervene(run.id, routes.InterventionRequest(message="Only core sites")))
                return SkillResult(status=SkillStatus.SUCCESS, data={"read": True})

        class Provider:
            async def chat_completion(self, messages, tools):
                seen.append([(m.role, m.content) for m in messages[1:]])
                if len(seen) == 1:
                    yield NormalizedResponse(tool_calls=[NormalizedToolCall(call_id="one", tool_name="read_fixture", arguments={})])
                elif len(seen) == 2:
                    # Arrives while the answer is being written.
                    accepted.append(await routes.intervene(run.id, routes.InterventionRequest(message="Answer in English")))
                    yield NormalizedResponse(text_content="First answer")
                else:
                    yield NormalizedResponse(text_content="Second answer")

        self.registry.register(Read())
        run = await self.create()
        async with self.sessions() as session:
            job = await claim(session, "worker")
        await RunWorker(self.engine, self.sessions, lambda name: Provider()).process(*job)
        snapshot = await routes.snapshot(run.id)
        self.assertEqual((snapshot["status"], snapshot["messages"][-1]["content"]), ("succeeded", "Second answer"))
        self.assertEqual([message[0] for message in seen[1]], ["user", "assistant", "tool", "user"])
        self.assertEqual(seen[1][-1][1], "Operator intervention: Only core sites")
        self.assertEqual([message[1] for message in seen[2][-2:]], ["First answer", "Operator intervention: Answer in English"])
        self.assertEqual([i["status"] for i in snapshot["interventions"]], ["delivered", "delivered"])
        with self.assertRaises(HTTPException) as raised:
            await routes.intervene(run.id, routes.InterventionRequest(message="Too late"))
        self.assertEqual(raised.exception.status_code, 409)

    async def test_restart_service_runs_only_the_approved_command_after_approval(self):
        from connectors.ssh import SSHResult
        from services.skills.node_health_remediate import NodeHealthRemediateSkill, RestartServiceSkill

        commands = []

        def ssh(skill, host, command):
            commands.append((host, command))
            if "State.Status" in command:
                return SSHResult(0, "exited", "")
            if "State.Running" in command:
                return SSHResult(0, "true", "")
            return SSHResult(0, "api" if command.startswith("docker restart") else '{"cpu_pct": 5.0, "mem_pct": 9.0}', "")

        class Provider:
            async def chat_completion(self, messages, tools):
                if messages[-1].role == "tool":
                    yield NormalizedResponse(text_content="Restarted")
                else:
                    yield NormalizedResponse(tool_calls=[NormalizedToolCall(call_id="one", tool_name="restart_service", arguments={"host": "node-a", "service": "api"})])

        self.registry.register(RestartServiceSkill())
        run = await self.create()
        worker = RunWorker(self.engine, self.sessions, lambda name: Provider())
        with patch.object(NodeHealthRemediateSkill, "_ssh_exec", ssh):
            async with self.sessions() as session:
                job = await claim(session, "worker")
            await worker.process(*job)
            self.assertEqual((await routes.snapshot(run.id))["status"], "waiting_approval")
            self.assertFalse(any("docker restart" in command for _, command in commands))
            await routes.approve(run.id, routes.RunApprovalRequest(call_id="one", approved=True))
            async with self.sessions() as session:
                job = await claim(session, "worker")
            await worker.process(*job)
        snapshot = await routes.snapshot(run.id)
        self.assertEqual((snapshot["status"], snapshot["messages"][-1]["content"]), ("succeeded", "Restarted"))
        self.assertEqual([item for item in commands if "docker restart" in item[1]], [("node-a", "docker restart api")])
        result = json.loads(next(m["content"] for m in snapshot["messages"] if m["role"] == "tool"))
        self.assertIn("recovered", json.dumps(result))

    async def test_only_shown_instructions_are_marked_delivered_and_the_queue_is_bounded(self):
        from services.interventions import mark_delivered

        run = await self.create()  # still queued
        ids = [(await routes.intervene(run.id, routes.InterventionRequest(message=f"Note {n}")))["intervention_id"] for n in range(5)]
        with self.assertRaises(HTTPException) as raised:
            await routes.intervene(run.id, routes.InterventionRequest(message="One too many"))
        self.assertEqual(raised.exception.status_code, 429)
        async with self.sessions() as session:
            self.assertEqual(await mark_delivered(session, run.id, ids[:1]), 1)
            await session.commit()
        listed = {i["id"]: i["status"] for i in (await routes.snapshot(run.id))["interventions"]}
        self.assertEqual(sorted(listed.values()), ["delivered"] + ["pending"] * 4)
        self.assertEqual(listed[ids[0]], "delivered")

    async def test_intervention_of_a_cancelled_run_is_reported_undelivered(self):
        from services.interventions import effective_status, settle
        from repositories.run_models import RunIntervention
        run = await self.create()
        async with self.sessions() as session:
            run_row = await session.get(Run, run.id)
            run_row.status = "waiting_approval"
            await session.execute(update(RunJob).where(RunJob.run_id == run.id).values(status="waiting_approval"))
            session.add(RunCheckpoint(run_id=run.id, version=1, state=json.dumps({"version": 1, "messages": [], "pending_calls": [{"call_id": "c", "tool_name": "t", "arguments": {}}], "iteration": 1, "total_tool_calls": 0, "executed_tools": [], "interventions": [], "budget": {}})))
            await session.commit()
        accepted = await routes.intervene(run.id, routes.InterventionRequest(message="Please also check the neighbours"))
        self.assertEqual((await routes.snapshot(run.id))["interventions"][0]["status"], "pending")
        async with self.sessions() as session:
            await cancel_run(session, run.id)
            await session.commit()
        listed = (await routes.snapshot(run.id))["interventions"]
        self.assertEqual([(i["id"], i["status"], i["delivered_at"]) for i in listed], [(accepted["intervention_id"], "undelivered", None)])
        async with self.sessions() as session:
            self.assertEqual(await settle(session, run.id), 0)  # idempotent
            stored = await session.scalar(select(RunIntervention.status).where(RunIntervention.id == accepted["intervention_id"]))
            self.assertEqual(stored, "undelivered")
        # A stuck pending row of a finished run is never presented as pending.
        self.assertEqual(effective_status(type("Row", (), {"status": "pending"})(), "failed"), "undelivered")
        self.assertEqual(effective_status(type("Row", (), {"status": "pending"})(), "running"), "pending")
        self.assertEqual(effective_status(type("Row", (), {"status": "delivered"})(), "failed"), "delivered")


@unittest.skipUnless(os.environ.get("APPROVAL_TEST_POSTGRES_URL"), "Disposable PostgreSQL URL is not configured")
class PostgresRunTest(RunTest):
    use_postgres = True
