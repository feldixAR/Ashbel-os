"""Approval repository."""
from typing import List, Optional
from services.storage.db import get_session
from services.storage.models.approval import ApprovalModel
from .base_repo import BaseRepository, utcnow_iso


class ApprovalRepository(BaseRepository[ApprovalModel]):
    model_class = ApprovalModel

    def create(self, action: str, details: dict, risk_level: int,
                task_id: str = None, requested_by: str = "system") -> ApprovalModel:
        from services.storage.models.base import new_uuid
        approval = ApprovalModel(
            id=new_uuid(), action=action, details=details,
            risk_level=risk_level, task_id=task_id,
            requested_by=requested_by, status="pending",
        )
        with get_session() as s:
            s.add(approval)
        return approval

    def create_canonical_reply_draft(self, details: dict) -> ApprovalModel:
        """Use the existing approvals table; exact repeat has one approval ID."""
        import uuid
        from sqlalchemy.exc import IntegrityError
        key="ashbel:canonical_reply_draft:"+details["reply_event_id"]+":"+details["draft_sha256"]
        approval_id=str(uuid.uuid5(uuid.NAMESPACE_URL,key))
        try:
            with get_session() as s:
                existing=s.get(ApprovalModel,approval_id)
                if existing:
                    if existing.action!="canonical_whatsapp_reply_draft" or existing.details!=details:
                        raise ValueError("approval_identity_conflict")
                    return existing
                row=ApprovalModel(id=approval_id,action="canonical_whatsapp_reply_draft",details=details,
                                  risk_level=2,requested_by="canonical_reply_review",status="pending")
                s.add(row)
                s.flush()
            return row
        except IntegrityError:
            with get_session() as s:
                existing=s.get(ApprovalModel,approval_id)
                if not existing or existing.action!="canonical_whatsapp_reply_draft" or existing.details!=details:
                    raise ValueError("approval_identity_conflict")
                return existing

    def resolve(self, approval_id: str, status: str,
                 resolved_by: str = "owner", note: str = "") -> Optional[ApprovalModel]:
        with get_session() as s:
            approval = s.get(ApprovalModel, approval_id)
            if not approval or approval.status != "pending":
                return None
            approval.status      = status
            approval.resolved_by = resolved_by
            approval.resolved_at = utcnow_iso()
            approval.note        = note
        return approval

    def get_pending(self) -> List[ApprovalModel]:
        with get_session() as s:
            return (s.query(ApprovalModel)
                    .filter_by(status="pending")
                    .order_by(ApprovalModel.created_at)
                    .all())

    def get_resolved(self, limit: int = 50) -> List[ApprovalModel]:
        with get_session() as s:
            return (s.query(ApprovalModel)
                    .filter(ApprovalModel.status.in_(["approved", "denied"]))
                    .order_by(ApprovalModel.resolved_at.desc())
                    .limit(limit)
                    .all())

