import json
from datetime import datetime, timezone, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from repositories.models import PendingApproval, RemediationGuard
from core.config import settings


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ApprovalRepository:
    def __init__(self, session: AsyncSession, *, commit_on_create: bool = True) -> None:
        self.session = session
        self.commit_on_create = commit_on_create

    async def create_pending(
        self,
        conversation_id: str,
        call_id: str,
        tool_name: str,
        arguments: dict,
        approval_metadata: dict,
        expires_at: datetime,
    ) -> PendingApproval:
        approval = PendingApproval(
            conversation_id=conversation_id,
            call_id=call_id,
            tool_name=tool_name,
            arguments=json.dumps(arguments, ensure_ascii=False),
            approval_metadata=json.dumps(approval_metadata, ensure_ascii=False),
            status="pending",
            expires_at=expires_at,
        )
        self.session.add(approval)
        if self.commit_on_create:
            await self.session.commit()
        else:
            await self.session.flush()
        return approval

    async def get(self, conversation_id: str, call_id: str) -> PendingApproval | None:
        result = await self.session.execute(
            select(PendingApproval)
            .where(
                PendingApproval.conversation_id == conversation_id,
                PendingApproval.call_id == call_id,
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def claim_pending(self, approval: PendingApproval, *, approved: bool) -> bool:
        """Commit ownership before any remote side effect, including across workers."""
        if approved:
            host = json.loads(approval.approval_metadata).get("host", "").lower()
            if self.session.bind.dialect.name == "postgresql":
                from sqlalchemy.dialects.postgresql import insert
            elif self.session.bind.dialect.name == "sqlite":
                from sqlalchemy.dialects.sqlite import insert
            else:
                raise RuntimeError("Remediation claims require PostgreSQL or SQLite")
            created = await self.session.execute(insert(RemediationGuard).values(
                host=host, approval_id=approval.id, available_after=None,
            ).on_conflict_do_nothing(index_elements=["host"]))
            if not created.rowcount:
                renewed = await self.session.execute(update(RemediationGuard).where(
                    RemediationGuard.host == host, RemediationGuard.available_after <= _utcnow(),
                ).values(approval_id=approval.id, available_after=None))
                if not renewed.rowcount:
                    await self.session.rollback()
                    return False
        result = await self.session.execute(
            update(PendingApproval)
            .where(
                PendingApproval.id == approval.id,
                PendingApproval.status == "pending",
                PendingApproval.expires_at > _utcnow(),
                # Bind the claim to the exact action the caller inspected.
                PendingApproval.approval_metadata == approval.approval_metadata,
                PendingApproval.tool_name == approval.tool_name,
            )
            .values(status="executing" if approved else "rejecting")
            .execution_options(synchronize_session="fetch")
        )
        claimed = result.rowcount == 1
        if claimed:
            await self.session.commit()
        else:
            await self.session.rollback()
        return claimed

    async def get_pending(
        self,
        conversation_id: str,
        call_id: str,
    ) -> PendingApproval | None:
        result = await self.session.execute(
            select(PendingApproval).where(
                PendingApproval.conversation_id == conversation_id,
                PendingApproval.call_id == call_id,
                PendingApproval.status == "pending",
            )
        )
        return result.scalar_one_or_none()

    async def list_pending(self, conversation_id: str) -> list[dict]:
        now = _utcnow()
        result = await self.session.execute(
            select(PendingApproval)
            .where(
                PendingApproval.conversation_id == conversation_id,
                PendingApproval.status == "pending",
                PendingApproval.expires_at > now,
            )
            .order_by(PendingApproval.created_at)
        )
        return [self.to_dict(approval) for approval in result.scalars()]

    async def list_pending_for_actor(self, limit: int = 100) -> list[dict]:
        """Live approvals the caller owns or whose target is in their scope.

        Soonest expiry first. Another person's request exposes only the action to
        decide on, not their conversation or its title. actionable and
        blocked_reason are hints; the decision endpoint checks them again.
        """
        from core.auth import principal
        from core.policy import self_approval, target_allowed
        from repositories.models import Conversation
        from repositories.run_models import Run

        actor = principal()
        query = (
            select(PendingApproval, Conversation.title, Conversation.owner_id)
            .join(Conversation, Conversation.id == PendingApproval.conversation_id)
            .where(
                PendingApproval.status == "pending",
                PendingApproval.expires_at > _utcnow(),
                Conversation.deleted_at.is_(None),
            )
            .order_by(PendingApproval.expires_at, PendingApproval.id)
            # The scope lives in JSON, so it is filtered below. Requests expire
            # within minutes; the cap only bounds a pathological backlog.
            .limit(1000)
        )
        rows = []
        for approval, title, owner in (await self.session.execute(query)).all():
            metadata = json.loads(approval.approval_metadata)
            in_scope = target_allowed(
                metadata.get("host", ""), metadata.get("service", ""), write=True
            )
            can_open = "admin" in actor.roles or owner == actor.subject
            if can_open or in_scope:
                rows.append((approval, title if can_open else None, can_open, in_scope))
        rows = rows[:limit]
        runs = {}
        if rows:
            waiting = await self.session.execute(
                select(Run.conversation_id, Run.id).where(
                    Run.conversation_id.in_({row[0].conversation_id for row in rows}),
                    Run.status == "waiting_approval",
                )
            )
            runs = dict(waiting.all())
        items = []
        for approval, title, can_open, in_scope in rows:
            item = self.to_dict(approval)
            blocked = (
                "scope"
                if not in_scope
                else "self_approval"
                if self_approval(item["approval"])
                else None
            )
            item.update(
                conversation_title=title,
                run_id=runs.get(approval.conversation_id),
                can_open=can_open,
                actionable=blocked is None,
                blocked_reason=blocked,
            )
            items.append(item)
        return items

    async def in_scope_for_actor(self, conversation_id: str, call_id: str) -> bool:
        """Whether an approver may decide a request made in someone else's conversation."""
        from core.policy import target_allowed
        from repositories.models import Conversation

        raw = await self.session.scalar(
            select(PendingApproval.approval_metadata)
            .join(Conversation, Conversation.id == PendingApproval.conversation_id)
            .where(
                PendingApproval.conversation_id == conversation_id,
                PendingApproval.call_id == call_id,
                Conversation.deleted_at.is_(None),
            )
        )
        if raw is None:
            return False
        metadata = json.loads(raw)
        return target_allowed(
            metadata.get("host", ""), metadata.get("service", ""), write=True
        )

    async def resolve(
        self,
        approval: PendingApproval,
        status: str,
        result: dict | None = None,
        error: str | None = None,
        *,
        commit: bool = True,
    ) -> bool:
        expected_status = {
            "approved": "executing",
            "rejected": "rejecting",
            "unknown": "executing",
            "expired": "pending",
        }.get(status)
        if expected_status is None:
            raise ValueError(f"Unsupported approval resolution: {status}")

        now = _utcnow()
        conditions = [
            PendingApproval.id == approval.id,
            PendingApproval.status == expected_status,
        ]
        if status == "expired":
            conditions.append(PendingApproval.expires_at <= now)
        resolution = await self.session.execute(
            update(PendingApproval)
            .where(*conditions)
            .values(
                status=status,
                resolved_at=now,
                result=json.dumps(result, ensure_ascii=False) if result is not None else None,
                error=error,
            )
            .execution_options(synchronize_session="fetch")
        )
        changed = resolution.rowcount == 1
        if changed and status == "approved":
            await self.session.execute(update(RemediationGuard).where(RemediationGuard.approval_id == approval.id).values(
                available_after=now + timedelta(seconds=settings.remediation_cooldown_seconds)))
        if commit:
            await self.session.commit()
        return changed

    @staticmethod
    def to_dict(approval: PendingApproval) -> dict:
        return {
            "id": approval.id,
            "conversation_id": approval.conversation_id,
            "call_id": approval.call_id,
            "tool_name": approval.tool_name,
            "arguments": json.loads(approval.arguments),
            "approval": json.loads(approval.approval_metadata),
            "status": approval.status,
            "created_at": approval.created_at.isoformat(),
            "expires_at": approval.expires_at.isoformat(),
        }
