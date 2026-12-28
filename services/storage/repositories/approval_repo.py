"""Approval repository."""
from typing import List, Optional
from services.storage.db import get_session
from services.storage.models.approval import ApprovalModel
from .base_repo import BaseRepository, utcnow_iso


class ApprovalRepository(BaseRepository[ApprovalModel]):
    model_class = ApprovalModel

    def create(self, action: str, details: dict, risk_level: int,
                task_id: str = None, requested_by: str = "system") -> ApprovalModel:
        if action == "canonical_whatsapp_first_contact_draft":
            raise ValueError("canonical_first_contact_requires_exact_review")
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
            if (not approval or approval.status != "pending"
                    or approval.action == "canonical_whatsapp_first_contact_draft"):
                return None
            approval.status      = status
            approval.resolved_by = resolved_by
            approval.resolved_at = utcnow_iso()
            approval.note        = note
        return approval

    def record_canonical_first_contact_draft(self, details: dict) -> str:
        """Persist an exact draft review with no generic approval/send event.

        A duplicate recipient keeps the same audit ID. A changed draft or
        lead cannot silently replace an existing approval; reconcile first.
        """
        import uuid
        from sqlalchemy.exc import IntegrityError
        action = "canonical_whatsapp_first_contact_draft"
        if details.get("transport_authorized") is not False or not details.get("recipient"):
            raise ValueError("first_contact_draft_only")
        approval_id = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                     "ashbel:canonical_first_contact_draft:" + details["recipient"]))

        def verified(row):
            return (row is not None and row.action == action and row.details == details
                    and row.status == "approved" and row.requested_by == "canonical_first_contact_review"
                    and row.resolved_by == "lead_ops_api" and bool(row.resolved_at))

        try:
            with get_session() as s:
                existing = s.get(ApprovalModel, approval_id)
                if existing is None:
                    s.add(ApprovalModel(id=approval_id, action=action, details=details, risk_level=2,
                                        requested_by="canonical_first_contact_review", status="approved",
                                        resolved_by="lead_ops_api", resolved_at=utcnow_iso(),
                                        note="Exact draft review only; transport not authorized."))
                    s.flush()
                elif not verified(existing):
                    raise ValueError("first_contact_existing_approval_changed")
        except IntegrityError:
            # Another transaction may have created this exact recipient
            # review. Only a verified, identical readback is success.
            pass
        with get_session() as s:
            if not verified(s.get(ApprovalModel, approval_id)):
                raise ValueError("first_contact_approval_readback_unverified")
        return approval_id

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

