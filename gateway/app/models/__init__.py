"""SQLAlchemy models for IPS Server."""

from app.models.base import db
from app.models.user import User
from app.models.clinic import Clinic, UserClinicAssignment
from app.models.api_key import ApiKey
from app.models.fhir_resource import FhirResource
from app.models.patient_index import PatientIndex, PatientClinicAssignment
from app.models.patient_state import PatientStateFact, FACT_TYPES
from app.models.ips_card import IpsCard
from app.models.ips_snapshot import IpsSnapshot
from app.models.push_destination import PushDestination
from app.models.push_job import PushJob
from app.models.audit_log import AuditLog
from app.models.capability_statement import CapabilityStatement
from app.models.patient_block import PatientBlock
from app.models.patient_consent import PatientConsent
from app.models.emergency_access import EmergencyAccess
from app.models.patient_proxy_grant import (
    PatientProxyGrant, PROXY_SCOPES,
)
# EPS C3b (#1101): a patient-minted invite (QR/OCR) that becomes a grant on
# redemption, for inviting a relative who has no account yet.
from app.models.patient_proxy_invite import PatientProxyInvite
from app.models.host_usage import HostUsage  # #1017

__all__ = [
    "db",
    "User",
    "Clinic",
    "UserClinicAssignment",
    "ApiKey",
    "FhirResource",
    "PatientIndex",
    "PatientClinicAssignment",
    "PatientStateFact",
    "FACT_TYPES",
    "IpsCard",
    "IpsSnapshot",
    "PushDestination",
    "PushJob",
    "AuditLog",
    "CapabilityStatement",
    "PatientBlock",
    "PatientConsent",
    "EmergencyAccess",
    "PatientProxyGrant",
    "PROXY_SCOPES",
    "PatientProxyInvite",
    "HostUsage",
]
