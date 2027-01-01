"""Approval repository."""
from typing import List, Optional
import hashlib
import re
import uuid
from services.storage.db import get_session
from services.storage.models.approval import ApprovalModel
from .base_repo import BaseRepository, utcnow_iso


FIRST_DRAFT_ACTION = "canonical_whatsapp_first_contact_draft"
FIRST_TRANSPORT_ACTION = "canonical_whatsapp_first_contact_transport"
EXACT_REVIEW_ACTIONS = frozenset({FIRST_DRAFT_ACTION,FIRST_TRANSPORT_ACTION,
    "canonical_phase2_route_draft_review","canonical_agreed_meeting_calendar"})


def canonical_draft_id(recipient, draft_digest=None):
    suffix = recipient + (":" + draft_digest if draft_digest else "")
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "ashbel:canonical_first_contact_draft:" + suffix))


def canonical_transport_id(recipient, draft_approval_id=None):
    suffix = recipient + (":" + draft_approval_id if draft_approval_id else "")
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "ashbel:canonical_first_contact_transport:" + suffix))


def canonical_attempt_id(recipient):
    # Across all versions and source refreshes: never create another first send.
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "ashbel:whatsapp:first-contact:" + recipient))


def lock_first_contact_recipient(session, recipient):
    """Serialize draft supersession, send review and outbound claim in the
    existing DB, including the race between approval and first claim."""
    from sqlalchemy import text
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        key = int.from_bytes(hashlib.sha256(("ashbel:first-contact:" + recipient).encode()).digest()[:8],
                             byteorder="big", signed=True)
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    elif dialect == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))
    else:
        raise ValueError("first_contact_transaction_serialization_unavailable")


def current_first_contact_draft(session, recipient):
    rows = (session.query(ApprovalModel)
            .filter_by(action=FIRST_DRAFT_ACTION, status="approved")
            .filter(ApprovalModel.details["recipient"].as_string() == recipient).limit(2).all())
    if not rows:
        return None
    row = rows[0]
    details = row.details or {}
    digest = details.get("approval_digest")
    if (len(rows) != 1 or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or row.id not in {canonical_draft_id(recipient), canonical_draft_id(recipient, digest)}
            or row.requested_by != "canonical_first_contact_review"
            or row.resolved_by != "lead_ops_api" or not row.resolved_at
            or details.get("transport_authorized") is not False):
        raise ValueError("first_contact_current_draft_identity_conflict")
    return row


def current_first_contact_transport(session, recipient, draft_approval_id):
    rows = (session.query(ApprovalModel)
            .filter_by(action=FIRST_TRANSPORT_ACTION, status="approved")
            .filter(ApprovalModel.details["recipient"].as_string() == recipient).limit(2).all())
    if not rows:
        return None
    row = rows[0]
    details = row.details or {}
    if (len(rows) != 1 or details.get("draft_approval_id") != draft_approval_id
            or row.id not in {canonical_transport_id(recipient), canonical_transport_id(recipient, draft_approval_id)}
            or row.requested_by != "canonical_first_contact_transport_review"
            or row.resolved_by != "owner" or not row.resolved_at
            or details.get("transport_authorized") is not True):
        raise ValueError("first_contact_current_transport_identity_conflict")
    return row


class ApprovalRepository(BaseRepository[ApprovalModel]):
    model_class = ApprovalModel

    def create(self, action: str, details: dict, risk_level: int,
                task_id: str = None, requested_by: str = "system") -> ApprovalModel:
        if action in EXACT_REVIEW_ACTIONS:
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
                    or approval.action in EXACT_REVIEW_ACTIONS):
                return None
            approval.status      = status
            approval.resolved_by = resolved_by
            approval.resolved_at = utcnow_iso()
            approval.note        = note
        return approval

    def current_canonical_first_contact_draft(self, recipient: str) -> Optional[dict]:
        """Read the single current version; historical approvals cannot authorize transport."""
        with get_session() as s:
            row = current_first_contact_draft(s, recipient)
            return {"id": row.id, "approval_digest": row.details["approval_digest"]} if row else None

    def record_canonical_first_contact_draft(self, details: dict, *, supersedes_approval_id=None) -> str:
        """Review one exact, immutable draft version, only after an explicit CAS.

        A current exact repeat is idempotent. To change an unsent draft the
        owner must review the new digest *and* identify its current predecessor.
        Old approvals and any prior transport review retain their audit history;
        a prior outbound claim (even rejected/unknown) can never be replaced.
        """
        from services.storage.models.message import MessageModel
        from services.integrations.verified_lead_intake import signed_contact_stop_since
        action = FIRST_DRAFT_ACTION
        recipient, draft_digest = details.get("recipient"), details.get("approval_digest")
        if (details.get("transport_authorized") is not False or not recipient
                or not isinstance(draft_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", draft_digest)):
            raise ValueError("first_contact_draft_only")
        approval_id = canonical_draft_id(recipient, draft_digest)
        with get_session() as s:
            lock_first_contact_recipient(s, recipient)
            current = current_first_contact_draft(s, recipient)
            if current and current.details == details:
                # Preserve an already-recorded pre-versioning approval ID.
                approval_id = current.id
            else:
                if s.get(ApprovalModel, approval_id):
                    raise ValueError("first_contact_historical_draft_requires_fresh_review")
                if (current.id if current else None) != supersedes_approval_id:
                    raise ValueError("first_contact_current_draft_changed")
                if s.get(MessageModel, canonical_attempt_id(recipient)):
                    raise ValueError("first_contact_outbound_claim_exists")
                if current:
                    old = current.details
                    if (old.get("lead_id") != details.get("lead_id")
                            or (old.get("phase1_binding") or {}).get("opportunity_id")
                              != (details.get("phase1_binding") or {}).get("opportunity_id")):
                        raise ValueError("first_contact_different_canonical_target")
                    if signed_contact_stop_since(recipient, details.get("phone_id"), 0, db_session=s):
                        raise ValueError("first_contact_signed_stop_requires_review")
                    transport = current_first_contact_transport(s, recipient, current.id)
                    current.status = "superseded"
                    current.note = (current.note or "") + "\nSuperseded by explicitly reviewed draft " + approval_id
                    if transport:
                        transport.status = "superseded"
                        transport.note = (transport.note or "") + "\nDraft superseded before outbound claim by " + approval_id
                s.add(ApprovalModel(id=approval_id, action=action, details=details, risk_level=2,
                                    requested_by="canonical_first_contact_review", status="approved",
                                    resolved_by="lead_ops_api", resolved_at=utcnow_iso(),
                                    note="Exact draft review only; transport not authorized."))
                s.flush()
        with get_session() as s:
            verified = current_first_contact_draft(s, recipient)
            if not verified or verified.id != approval_id or verified.details != details:
                raise ValueError("first_contact_approval_readback_unverified")
        return approval_id

    def record_canonical_first_contact_transport(self, details: dict) -> str:
        """Exact individualized owner transport review for the current version."""
        action = FIRST_TRANSPORT_ACTION
        recipient, draft_approval_id = details.get("recipient"), details.get("draft_approval_id")
        if (details.get("transport_authorized") is not True or not recipient
                or not draft_approval_id or not details.get("phase1_binding")):
            raise ValueError("first_contact_transport_details_unverified")
        approval_id = canonical_transport_id(recipient, draft_approval_id)
        with get_session() as s:
            lock_first_contact_recipient(s, recipient)
            draft = current_first_contact_draft(s, recipient)
            if (not draft or draft.id != draft_approval_id
                    or draft.details.get("approval_digest") != details.get("draft_approval_digest")
                    or draft.details.get("draft_sha256") != details.get("draft_sha256")
                    or draft.details.get("draft_body") != details.get("draft_body")
                    or draft.details.get("lead_id") != details.get("lead_id")
                    or draft.details.get("phase1_binding") != details.get("phase1_binding")):
                raise ValueError("first_contact_current_draft_approval_required")
            existing = current_first_contact_transport(s, recipient, draft_approval_id)
            if existing:
                if existing.details != details:
                    raise ValueError("first_contact_existing_transport_approval_changed")
                approval_id = existing.id
            else:
                if s.get(ApprovalModel, approval_id):
                    raise ValueError("first_contact_transport_review_conflict")
                s.add(ApprovalModel(id=approval_id, action=action, details=details, risk_level=3,
                    requested_by="canonical_first_contact_transport_review", status="approved",
                    resolved_by="owner", resolved_at=utcnow_iso(),
                    note="Exact individualized owner transport approval."))
                s.flush()
        with get_session() as s:
            verified = current_first_contact_transport(s, recipient, draft_approval_id)
            if not verified or verified.id != approval_id or verified.details != details:
                raise ValueError("first_contact_transport_approval_readback_unverified")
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
                    .filter(ApprovalModel.status.in_(["approved", "denied", "superseded"]))
                    .order_by(ApprovalModel.resolved_at.desc())
                    .limit(limit)
                    .all())

