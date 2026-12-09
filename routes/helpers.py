"""Shared route helpers: auth decorators, CSRF tokens, input validation, and phone normalization."""

import functools
import re
import secrets
from flask import abort, current_app, flash, g, jsonify, redirect, request, session, url_for

from config import Config
from models.queries import get_owned_elder, get_owned_medicine

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def get_csrf_token() -> str:
    """Return or create the per-session CSRF token."""
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def validate_csrf() -> None:
    """Validate CSRF token on state-changing requests unless exempted."""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return
    if not current_app.config.get("WTF_CSRF_ENABLED", True):
        return
    # Token-authenticated elderly / QR / family-ack endpoints use cryptographic per-resource tokens
    if (
        request.path.startswith("/api/elder/")
        or request.path.startswith("/api/setup/")
        or request.path.startswith("/family-alert/")
    ):
        return

    expected = session.get("_csrf_token")
    supplied = (
        request.form.get("csrf_token")
        or request.headers.get("X-CSRFToken")
        or (request.get_json(silent=True) or {}).get("csrf_token")
    )
    if not expected or not supplied or not secrets.compare_digest(str(expected), str(supplied)):
        if request.path.startswith("/api/"):
            abort(403, description="Invalid or missing CSRF token.")
        abort(403, description="Session security check failed. Please refresh and try again.")


def login_required(view):
    """Require an authenticated caregiver session."""

    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.caregiver is None:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required"}), 401
            flash("Please sign in to continue.", "warning")
            return redirect(url_for("auth.login"))
        return view(*args, **kwargs)

    return wrapped


def require_owned_elder(elderly_user_id: int) -> dict:
    """Fetch elderly user owned by logged-in caregiver or abort 404."""
    elder = get_owned_elder(
        elderly_user_id,
        g.caregiver["id"],
        db_path=current_app.config["DATABASE_PATH"],
    )
    if elder is None:
        abort(404)
    return elder


def require_owned_medicine(med_id: int) -> dict:
    """Fetch medicine owned by logged-in caregiver or abort 404."""
    med = get_owned_medicine(
        med_id,
        g.caregiver["id"],
        db_path=current_app.config["DATABASE_PATH"],
    )
    if med is None:
        abort(404)
    return med


def is_valid_email(value: str) -> bool:
    """Validate email address format."""
    return bool(EMAIL_RE.match((value or "").strip()))


def normalize_phone(raw: str | None) -> tuple[str | None, str | None]:
    """Normalize local 10-digit or international phone numbers into E.164 format."""
    cleaned = re.sub(r"[\s\-()]+", "", (raw or "").strip())
    if not cleaned:
        return None, None
    if not cleaned.startswith("+"):
        if cleaned.startswith("0") and len(cleaned) == 11 and cleaned[1:].isdigit():
            cleaned = f"{Config.DEFAULT_COUNTRY_CODE}{cleaned[1:]}"
        elif len(cleaned) == 10 and cleaned.isdigit():
            cleaned = f"{Config.DEFAULT_COUNTRY_CODE}{cleaned}"
    if not PHONE_E164_RE.match(cleaned):
        return (
            None,
            "Enter a valid 10-digit mobile number or international number (e.g. 9876543210 or +919876543210).",
        )
    return cleaned, None


def parse_int(value, name: str, min_val: int, max_val: int) -> int:
    """Parse and range-check an integer field."""
    try:
        num = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a whole number.")
    if num < min_val or num > max_val:
        raise ValueError(f"{name} must be between {min_val} and {max_val}.")
    return num
