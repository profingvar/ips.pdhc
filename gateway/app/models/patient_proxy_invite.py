"""PatientProxyInvite — a patient-minted invitation that becomes a grant on
redemption (EPS C3b / #1101).

EPS C3 (#889) lets a patient grant a proxy privilege to a relative who ALREADY
has an account. This fills the gap the operator named for the Esther sim: the
patient invites a person who does NOT yet have an account, from the patient app,
by generating a scannable code. The relative scans it, logs in / creates a
``relative`` account (sso, #890), and the invite becomes a real
:class:`PatientProxyGrant` bound to that account.

WHY A SEPARATE TABLE FROM THE GRANT. A grant names a concrete ``proxy_user_guid``
(NOT NULL) — it is a relationship between two known parties. An invite is the
step BEFORE the second party exists, so it cannot be a half-filled grant row
without making ``proxy_user_guid`` nullable and every grant reader guard against
a grant that names nobody. The invite is its own thing with its own lifecycle,
and redemption MINTS the grant (plans/eps_relative_identity.md §2).

THE TOKEN IS A BEARER SECRET, stored only as a sha256 hash, exactly as
``api_keys`` and onboard.pdhc's provider invite are (platform CLAUDE.md §11). The
raw token is returned to the patient ONCE, at mint, to put in the QR/OCR code; it
is never stored and never recoverable. A lookup miss is flat, so probing a token
learns nothing.

TWO CLOCKS, deliberately separate (the EPS C1 lesson):
  - ``expires_at`` is the INVITE's own short life (the QR should not work for
    ever). Default 7 days.
  - ``grant_valid_from`` / ``grant_valid_to`` are the interval the MINTED GRANT
    will carry — a patient may invite someone "from next month", and that is the
    grant's clock, not the token's.

LIFECYCLE is single-row with status derived, like the grant: ``pending`` →
``redeemed`` (terminal, carries ``grant_guid``) or ``revoked`` (the patient
"drags the invite back in" from the app before anyone scans it) or ``expired``
(the token's own clock ran out). Only a ``pending`` invite is redeemable.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import String, DateTime, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import db, new_uuid, utcnow, GUID


def _as_aware(dt: datetime) -> datetime:
    """SQLite returns naive datetimes from timezone columns; treat naive as
    UTC so interval comparisons don't blow up. Same helper, same reason, as
    PatientProxyGrant."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


STATUS_PENDING = "pending"
STATUS_REDEEMED = "redeemed"
STATUS_REVOKED = "revoked"
STATUS_EXPIRED = "expired"


class PatientProxyInvite(db.Model):
    __tablename__ = "patient_proxy_invites"
    __table_args__ = (
        Index("ix_patient_proxy_invites_patient", "patient_guid"),
        # The hash is how redemption finds the row. Unique so a collision is a
        # hard error rather than an ambiguous match.
        Index("ix_patient_proxy_invites_token", "token_hash", unique=True),
    )

    guid: Mapped[uuid.UUID] = mapped_column(
        GUID(), primary_key=True, default=new_uuid
    )

    patient_guid: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("patient_index.guid", ondelete="CASCADE"),
        nullable=False,
    )

    # sha256 hex of the raw token. The raw token is never stored.
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    # What the minted grant will authorise. Mirrors PatientProxyGrant.scope.
    scope: Mapped[str] = mapped_column(
        String(32), nullable=False, default="read_as_patient",
    )

    # A label the PATIENT chose for the intended person, e.g. "min mamma". Copied
    # onto the grant at redemption. Not identity data; the trust is the token.
    proxy_label: Mapped[str | None] = mapped_column(String(255))

    # --- the MINTED GRANT's validity interval (applied on redemption).
    grant_valid_from: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    grant_valid_to: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )

    # --- the INVITE token's own life (separate clock).
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )
    created_by_user_guid: Mapped[uuid.UUID | None] = mapped_column(GUID())
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
    )

    # --- redemption (terminal). Set together.
    redeemed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    redeemed_by_user_guid: Mapped[uuid.UUID | None] = mapped_column(GUID())
    grant_guid: Mapped[uuid.UUID | None] = mapped_column(GUID())

    # --- revocation by the patient before anyone redeems ("drag it back in").
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    revoked_by_user_guid: Mapped[uuid.UUID | None] = mapped_column(GUID())

    patient = relationship("PatientIndex")

    # ------------------------------------------------------------------
    def status(self, at: datetime | None = None) -> str:
        """Derived lifecycle state. Terminal states win over expiry so a
        redeemed-then-expired invite still reads 'redeemed'."""
        if self.revoked_at is not None:
            return STATUS_REVOKED
        if self.redeemed_at is not None:
            return STATUS_REDEEMED
        now = _as_aware(at or utcnow())
        if self.expires_at is not None and _as_aware(self.expires_at) <= now:
            return STATUS_EXPIRED
        return STATUS_PENDING

    def is_redeemable(self, at: datetime | None = None) -> bool:
        return self.status(at) == STATUS_PENDING

    def to_dict(self) -> dict:
        """Patient-facing view. NEVER includes the token or its hash."""
        return {
            "guid": str(self.guid),
            "patient_guid": str(self.patient_guid),
            "scope": self.scope,
            "proxy_label": self.proxy_label,
            "status": self.status(),
            "grant_valid_from": (
                self.grant_valid_from.isoformat()
                if self.grant_valid_from else None
            ),
            "grant_valid_to": (
                self.grant_valid_to.isoformat()
                if self.grant_valid_to else None
            ),
            "created_at": (
                self.created_at.isoformat() if self.created_at else None
            ),
            "expires_at": (
                self.expires_at.isoformat() if self.expires_at else None
            ),
            "redeemed_at": (
                self.redeemed_at.isoformat() if self.redeemed_at else None
            ),
            "redeemed_by_user_guid": (
                str(self.redeemed_by_user_guid)
                if self.redeemed_by_user_guid else None
            ),
            "grant_guid": str(self.grant_guid) if self.grant_guid else None,
            "revoked_at": (
                self.revoked_at.isoformat() if self.revoked_at else None
            ),
        }

    def __repr__(self) -> str:
        return (
            f"<PatientProxyInvite {self.guid} patient={self.patient_guid} "
            f"status={self.status()}>"
        )
