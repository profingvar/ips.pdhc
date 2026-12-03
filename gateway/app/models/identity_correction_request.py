"""IdentityCorrectionRequest — the patient asks for her personal data to be
corrected (operator 2026-12-03, "alternativ 1, patienten ber om rättelse").

The patient changes NOTHING. She names which identity fields are wrong and
writes what is right; an SU admin decides, and makes any change through the
existing SU-only identity edit (``admin.edit_patient_identity``), which is
where the audit of the change itself lives. This row is only the request and
its outcome: ``open`` until an SU marks it ``done`` or ``rejected``.

``fields`` is a JSON list, a subset of :data:`CORRECTION_FIELDS`. The message
is the patient's own words and may contain a personnummer, so it is never
copied into an audit row (the audit names the fields only).
"""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import GUID, JSONB, db, new_uuid, utcnow

#: What a patient may ask to have corrected. The same four the SU edit
#: covers (name = given + family).
CORRECTION_FIELDS = ("name", "personnummer", "birth_date", "gender")

STATUS_OPEN = "open"
STATUS_DONE = "done"
STATUS_REJECTED = "rejected"
CORRECTION_STATUSES = (STATUS_OPEN, STATUS_DONE, STATUS_REJECTED)

MESSAGE_MAX = 1000
NOTE_MAX = 500
#: More than this many OPEN requests per patient is refused (409).
MAX_OPEN_PER_PATIENT = 3


class IdentityCorrectionRequest(db.Model):
    __tablename__ = "identity_correction_requests"
    __table_args__ = (
        Index("ix_identity_correction_requests_patient", "patient_guid"),
        Index("ix_identity_correction_requests_status", "status"),
    )

    guid: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=new_uuid)
    # patient_index.guid. Not FK'd on purpose: the request is a record of
    # what the patient asked, and outlives nothing it should not.
    patient_guid: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    fields: Mapped[list] = mapped_column(JSONB(), nullable=False)
    message: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=STATUS_OPEN)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The SU's sso users.guid and name. Never shown to the patient.
    handled_by_guid: Mapped[uuid.UUID | None] = mapped_column(GUID())
    handled_by_name: Mapped[str | None] = mapped_column(String(255))
    handled_note: Mapped[str | None] = mapped_column(Text)

    def patient_view(self) -> dict:
        """What the patient sees: her own words and the outcome, never who
        handled it."""
        return {
            "guid": str(self.guid),
            "status": self.status,
            "fields": list(self.fields or []),
            "message": self.message,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "handled_at": self.handled_at.isoformat() if self.handled_at else None,
            "handled_note": self.handled_note,
        }
