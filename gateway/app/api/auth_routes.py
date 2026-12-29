"""API key management and auth routes."""

import secrets
import hashlib

from flask import Blueprint, current_app, jsonify, request, g

from app.models.base import db, utcnow
from app.models.api_key import ApiKey
from app.services.auth_service import require_auth, hash_api_key
from app.services.audit_service import log_event

bp = Blueprint("auth_api", __name__, url_prefix="/api/v1/auth")


# ---------------------------------------------------------------------------
# QC DEBT-41: key management is an SU act.
#
# Before, any `@require_auth` caller -- any professional with an eps users
# row, or any service key -- could mint a key with arbitrary scopes, list
# every key, and revoke or rotate anybody's. Now:
#
#   * create / list            SU only (SSO `is_su_admin`, or a local
#                              superuser row on the Bearer path)
#   * revoke / rotate          SU, or the OWNER of the key (Bearer caller
#                              whose user guid is the key's user_guid)
#   * any ApiKey caller        403: a machine does not manage keys
#   * scopes on create         a list drawn from KNOWN_EPS_SCOPES, else 400.
#                              `[]` stays allowed: it is the legacy
#                              unscoped service key the platform runs on.
# AUTH_DISABLED (tests/dev) acts as SU, like every other gate here.
# ---------------------------------------------------------------------------

def _forbidden(message):
    return jsonify({"error": "forbidden", "message": message}), 403


def _caller_is_su() -> bool:
    if current_app.config.get("AUTH_DISABLED"):
        return True
    if getattr(g, "api_key", None) is not None:
        return False
    blob = getattr(g, "access_blob", None)
    if isinstance(blob, dict) and blob.get("is_su_admin") is True:
        return True
    user = getattr(g, "current_user", None)
    return bool(user is not None and getattr(user, "is_superuser", False))


def _caller_owns(api_key) -> bool:
    if getattr(g, "api_key", None) is not None:
        return False
    user = getattr(g, "current_user", None)
    owner = getattr(api_key, "user_guid", None)
    return bool(user is not None and owner is not None
                and getattr(user, "guid", None) == owner)


def _validate_scopes(raw):
    """(scopes, error) -- scopes a list of known scope strings."""
    from app.services.patient_read_scope import KNOWN_EPS_SCOPES
    if raw is None:
        return [], None
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        return None, "scopes must be a list of strings"
    unknown = sorted(set(raw) - KNOWN_EPS_SCOPES)
    if unknown:
        return None, ("unknown scope(s): " + ", ".join(unknown)
                      + "; allowed: " + ", ".join(sorted(KNOWN_EPS_SCOPES)))
    return sorted(set(raw)), None


@bp.route("/keys", methods=["POST"])
@require_auth
def create_key():
    """Create a new API key. The plaintext is returned exactly once. SU only."""
    if not _caller_is_su():
        return _forbidden("Only an SU admin may create API keys")
    data = request.get_json(silent=True) or {}
    scopes, err = _validate_scopes(data.get("scopes"))
    if err:
        return jsonify({"error": "invalid_scopes", "message": err}), 400

    raw_key = secrets.token_urlsafe(48)
    prefix = raw_key[:8]
    key_hash = hash_api_key(raw_key)

    api_key = ApiKey(
        user_guid=getattr(g.current_user, "guid", None),
        key_hash=key_hash,
        label=data.get("label", ""),
        prefix=prefix,
        scopes=scopes,
        expires_at=data.get("expires_at"),
    )
    db.session.add(api_key)
    log_event("api_key_create", resource_guid=api_key.guid)
    db.session.commit()

    result = api_key.to_dict()
    result["key"] = raw_key  # Shown once only
    return jsonify(result), 201


@bp.route("/keys", methods=["GET"])
@require_auth
def list_keys():
    """List API keys (prefix and metadata only — never the hash). SU only."""
    if not _caller_is_su():
        return _forbidden("Only an SU admin may list API keys")
    keys = db.session.query(ApiKey).order_by(ApiKey.created_at.desc()).all()
    return jsonify([k.to_dict() for k in keys])


@bp.route("/keys/<guid>", methods=["DELETE"])
@require_auth
def revoke_key(guid):
    """Revoke an API key immediately."""
    if getattr(g, "api_key", None) is not None and not current_app.config.get("AUTH_DISABLED"):
        return _forbidden("API keys cannot be managed with an API key")
    api_key = db.session.query(ApiKey).filter_by(guid=guid).first()
    if not api_key:
        return jsonify({"error": "API key not found"}), 404
    if not (_caller_is_su() or _caller_owns(api_key)):
        return _forbidden("Only an SU admin or the key's owner may revoke it")

    api_key.is_active = False
    api_key.revoked_at = utcnow()
    log_event("api_key_revoke", resource_guid=api_key.guid)
    db.session.commit()
    return jsonify(api_key.to_dict())


@bp.route("/keys/<guid>/rotate", methods=["POST"])
@require_auth
def rotate_key(guid):
    """Rotate: revoke old key, issue new one."""
    if getattr(g, "api_key", None) is not None and not current_app.config.get("AUTH_DISABLED"):
        return _forbidden("API keys cannot be managed with an API key")
    old_key = db.session.query(ApiKey).filter_by(guid=guid).first()
    if not old_key:
        return jsonify({"error": "API key not found"}), 404
    if not (_caller_is_su() or _caller_owns(old_key)):
        return _forbidden("Only an SU admin or the key's owner may rotate it")

    # Revoke old
    old_key.is_active = False
    old_key.revoked_at = utcnow()
    log_event("api_key_revoke", resource_guid=old_key.guid, detail={"reason": "rotation"})

    # Create new
    raw_key = secrets.token_urlsafe(48)
    prefix = raw_key[:8]
    key_hash = hash_api_key(raw_key)

    new_key = ApiKey(
        user_guid=old_key.user_guid,
        key_hash=key_hash,
        label=old_key.label,
        prefix=prefix,
        scopes=old_key.scopes,
        expires_at=old_key.expires_at,
    )
    db.session.add(new_key)
    log_event("api_key_create", resource_guid=new_key.guid, detail={"rotated_from": str(old_key.guid)})
    db.session.commit()

    result = new_key.to_dict()
    result["key"] = raw_key
    return jsonify(result), 201
