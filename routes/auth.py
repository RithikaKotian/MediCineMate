"""Caregiver authentication, profile, password, and notification settings routes."""

import hashlib
import secrets
from datetime import timedelta

from flask import Blueprint, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from config import Config, android_sms_configured, from_iso, now_local, to_iso, web_push_configured
from database import get_db
from models.queries import compute_device_status
from routes.helpers import is_valid_email, login_required, normalize_phone, require_owned_elder
from services.alert_service import send_optional_sms, send_push_to_caregiver
from services.qr_service import generate_qr_png_data_uri, resolve_public_base_url

auth_bp = Blueprint("auth", __name__)


@auth_bp.route("/")
def index():
    if g.caregiver:
        return redirect(url_for("caregiver.dashboard"))
    return redirect(url_for("auth.login"))


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    if g.caregiver:
        return redirect(url_for("caregiver.dashboard"))

    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        phone, phone_err = normalize_phone(request.form.get("phone"))
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        error = None
        if len(name) < 2:
            error = "Full name must be at least 2 characters."
        elif not is_valid_email(email):
            error = "Please enter a valid email address."
        elif phone_err:
            error = phone_err
        elif len(password) < 6:
            error = "Password must be at least 6 characters."
        elif confirm_password and password != confirm_password:
            error = "Passwords do not match."

        if error is None:
            db_path = current_app.config["DATABASE_PATH"]
            conn = get_db(db_path)
            try:
                existing = conn.execute(
                    "SELECT id FROM caregivers WHERE email = ?", (email,)
                ).fetchone()
                if existing:
                    error = "An account with this email already exists."
                else:
                    now_iso = to_iso(now_local())
                    cur = conn.execute(
                        """
                        INSERT INTO caregivers (name, email, password_hash, phone, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (name, email, generate_password_hash(password), phone, now_iso, now_iso),
                    )
                    conn.commit()
                    session.clear()
                    session["caregiver_id"] = cur.lastrowid
                    flash("Account created. Welcome to MedicineMate.", "success")
                    return redirect(url_for("caregiver.dashboard"))
            finally:
                conn.close()

        flash(error, "danger")

    return render_template("auth/register.html")


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if g.caregiver:
        return redirect(url_for("caregiver.dashboard"))

    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""

        conn = get_db(current_app.config["DATABASE_PATH"])
        try:
            user = conn.execute(
                "SELECT * FROM caregivers WHERE email = ?", (email,)
            ).fetchone()
        finally:
            conn.close()

        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["caregiver_id"] = user["id"]
            flash(f"Welcome back, {user['name']}.", "success")
            return redirect(url_for("caregiver.dashboard"))

        flash("Invalid email or password.", "danger")

    return render_template("auth/login.html")


@auth_bp.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    db_path = current_app.config["DATABASE_PATH"]

    if request.method == "POST":
        action = request.form.get("action", "profile")
        if action == "password":
            current_pw = request.form.get("current_password") or ""
            new_pw = request.form.get("new_password") or ""
            confirm_pw = request.form.get("confirm_password") or ""

            conn = get_db(db_path)
            try:
                user = conn.execute(
                    "SELECT password_hash FROM caregivers WHERE id = ?",
                    (g.caregiver["id"],),
                ).fetchone()
                if not user or not check_password_hash(user["password_hash"], current_pw):
                    flash("Current password is incorrect.", "danger")
                elif len(new_pw) < 6:
                    flash("New password must be at least 6 characters.", "danger")
                elif new_pw != confirm_pw:
                    flash("New passwords do not match.", "danger")
                else:
                    conn.execute(
                        "UPDATE caregivers SET password_hash = ?, updated_at = ? WHERE id = ?",
                        (generate_password_hash(new_pw), to_iso(now_local()), g.caregiver["id"]),
                    )
                    conn.commit()
                    flash("Password updated.", "success")
                    return redirect(url_for("auth.settings"))
            finally:
                conn.close()
        else:
            name = (request.form.get("name") or "").strip()
            phone, phone_err = normalize_phone(request.form.get("phone"))
            if len(name) < 2:
                flash("Name must be at least 2 characters.", "danger")
            elif phone_err:
                flash(phone_err, "danger")
            else:
                conn = get_db(db_path)
                try:
                    conn.execute(
                        "UPDATE caregivers SET name = ?, phone = ?, updated_at = ? WHERE id = ?",
                        (name, phone, to_iso(now_local()), g.caregiver["id"]),
                    )
                    conn.commit()
                finally:
                    conn.close()
                flash("Profile settings saved.", "success")
                return redirect(url_for("auth.settings"))

    conn = get_db(db_path)
    try:
        push_subs = conn.execute(
            """
            SELECT id, device_label, created_at, last_used_at
            FROM push_subscriptions
            WHERE owner_type = 'caregiver' AND caregiver_id = ?
            ORDER BY id DESC
            """,
            (g.caregiver["id"],),
        ).fetchall()
        deliveries = conn.execute(
            """
            SELECT d.*, e.name AS elderly_name
            FROM notification_deliveries d
            LEFT JOIN elderly_users e ON e.id = d.elderly_user_id
            WHERE d.caregiver_id = ?
            ORDER BY d.id DESC
            LIMIT 20
            """,
            (g.caregiver["id"],),
        ).fetchall()
        members = conn.execute(
            """
            SELECT e.id, e.name, e.last_seen,
                   (SELECT COUNT(*) FROM push_subscriptions p
                     WHERE p.owner_type = 'elderly' AND p.elderly_user_id = e.id) AS push_count
            FROM elderly_users e
            WHERE e.caregiver_id = ?
            ORDER BY e.name ASC
            """,
            (g.caregiver["id"],),
        ).fetchall()
    finally:
        conn.close()

    members = [
        {
            "id": m["id"],
            "name": m["name"],
            "is_connected": compute_device_status(m["last_seen"], m["push_count"])["is_connected"],
        }
        for m in members
    ]

    return render_template(
        "auth/settings.html",
        members=members,
        push_subs=push_subs,
        deliveries=deliveries,
        vapid_public_key=Config.VAPID_PUBLIC_KEY,
        push_configured=web_push_configured(),
        sms_configured=android_sms_configured(),
    )


@auth_bp.route("/api/caregiver/push/subscribe", methods=["POST"])
@login_required
def caregiver_push_subscribe():
    data = request.get_json(silent=True) or {}
    endpoint = (data.get("endpoint") or "").strip()
    keys = data.get("keys") or {}
    p256dh = (keys.get("p256dh") or "").strip()
    auth = (keys.get("auth") or "").strip()
    device_label = (data.get("device_label") or request.headers.get("User-Agent", "Browser")[:60]).strip()

    if not endpoint or not p256dh or not auth:
        return jsonify({"error": "Invalid push subscription payload"}), 400

    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        conn.execute(
            """
            INSERT INTO push_subscriptions (
                owner_type, elderly_user_id, caregiver_id, device_label, endpoint, p256dh, auth, created_at
            ) VALUES ('caregiver', NULL, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                owner_type = 'caregiver',
                elderly_user_id = NULL,
                caregiver_id = excluded.caregiver_id,
                device_label = excluded.device_label,
                p256dh = excluded.p256dh,
                auth = excluded.auth
            """,
            (g.caregiver["id"], device_label, endpoint, p256dh, auth, to_iso(now_local())),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"ok": True})


@auth_bp.route("/api/caregiver/push/unsubscribe", methods=["POST"])
@login_required
def caregiver_push_unsubscribe():
    data = request.get_json(silent=True) or {}
    sub_id = data.get("id")
    endpoint = (data.get("endpoint") or "").strip()

    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        if sub_id:
            conn.execute(
                "DELETE FROM push_subscriptions WHERE id = ? AND owner_type = 'caregiver' AND caregiver_id = ?",
                (sub_id, g.caregiver["id"]),
            )
        elif endpoint:
            conn.execute(
                "DELETE FROM push_subscriptions WHERE endpoint = ? AND owner_type = 'caregiver' AND caregiver_id = ?",
                (endpoint, g.caregiver["id"]),
            )
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@auth_bp.route("/settings/test-alert", methods=["POST"])
@login_required
def test_caregiver_alert():
    db_path = current_app.config["DATABASE_PATH"]
    push_res = send_push_to_caregiver(
        caregiver_id=g.caregiver["id"],
        title="MedicineMate Test Alert",
        body=f"Hi {g.caregiver['name']}, caregiver notifications are active.",
        url="/settings",
        tag="mm-caregiver-test",
        db_path=db_path,
    )
    parts = [f"Browser Push: {push_res['detail']}"]

    if g.caregiver.get("phone") and android_sms_configured():
        sms_res = send_optional_sms(
            g.caregiver["phone"],
            f"MedicineMate Test: Hi {g.caregiver['name']}, SMS alerts are working.",
            recipient_type="caregiver",
            recipient_name=g.caregiver["name"],
            caregiver_id=g.caregiver["id"],
            db_path=db_path,
        )
        parts.append(f"SMS: {sms_res['detail']}")

    ok = push_res["sent"] > 0
    flash(" | ".join(parts), "success" if ok else "warning")
    return redirect(url_for("auth.settings"))


# ------------------------------------------------------------------
# Caregiver (family member) "Open on phone" QR  ->  full MedicineMate app
# ------------------------------------------------------------------
def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@auth_bp.route("/api/caregiver/mobile-link", methods=["POST"])
@login_required
def caregiver_mobile_link():
    """Create a short-lived, single-use QR login link for the signed-in caregiver.

    Only one link is active at a time: generating a new one voids the previous one.
    """
    ttl = int(current_app.config.get("MOBILE_LINK_TTL_MINUTES", 10))
    now = now_local()
    token = secrets.token_urlsafe(32)

    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        # Void earlier unused links and tidy up old rows.
        conn.execute(
            "DELETE FROM caregiver_access_tokens WHERE caregiver_id = ? AND used_at IS NULL",
            (g.caregiver["id"],),
        )
        conn.execute(
            "DELETE FROM caregiver_access_tokens WHERE expires_at < ?",
            (to_iso(now - timedelta(days=1)),),
        )
        conn.execute(
            """
            INSERT INTO caregiver_access_tokens (caregiver_id, token_hash, created_at, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (g.caregiver["id"], _hash_token(token), to_iso(now), to_iso(now + timedelta(minutes=ttl))),
        )
        conn.commit()
    finally:
        conn.close()

    base, lan_ip, reachable = resolve_public_base_url(request.host_url, Config.BASE_URL)
    url = f"{base}{url_for('auth.mobile_login', token=token)}"
    return jsonify(
        {
            "ok": True,
            "url": url,
            "qr_data_uri": generate_qr_png_data_uri(url),
            "expires_in": ttl * 60,
            "base_url": base,
            "reachable": reachable,
        }
    )


@auth_bp.route("/m/<token>")
def mobile_login(token: str):
    """Landing page for the caregiver QR: signs this phone in and opens the app."""
    now = now_local()
    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        row = conn.execute(
            "SELECT id, caregiver_id, expires_at, used_at FROM caregiver_access_tokens WHERE token_hash = ?",
            (_hash_token(token),),
        ).fetchone()
        valid = bool(
            row
            and row["used_at"] is None
            and from_iso(row["expires_at"]) is not None
            and from_iso(row["expires_at"]) > now
        )
        if valid:
            # Atomic single-use guard: only one request can flip used_at.
            cur = conn.execute(
                "UPDATE caregiver_access_tokens SET used_at = ?, used_device = ? WHERE id = ? AND used_at IS NULL",
                (to_iso(now), (request.headers.get("User-Agent", "Phone") or "Phone")[:120], row["id"]),
            )
            conn.commit()
            valid = cur.rowcount == 1
    finally:
        conn.close()

    if not valid:
        return (
            render_template(
                "errors/error.html",
                code=403,
                title="QR Code Expired",
                message=(
                    "This QR code has expired or was already used. On your laptop, open "
                    "Settings and scan the fresh QR code shown under \u201cOpen MedicineMate on Your Phone\u201d."
                ),
            ),
            403,
        )

    session.clear()
    session["caregiver_id"] = row["caregiver_id"]
    session.permanent = True
    flash("Phone connected. You are signed in on this device.", "success")
    return redirect(url_for("caregiver.dashboard"))


# ------------------------------------------------------------------
# Elderly device QR (unchanged logic from Device Setup, shown inside Settings)
# ------------------------------------------------------------------
@auth_bp.route("/api/settings/elder-qr")
@login_required
def settings_elder_qr():
    elder = require_owned_elder(request.args.get("elderly_user_id", type=int) or 0)
    mode = request.args.get("mode", "auto")

    if mode == "browser":
        base = request.host_url.rstrip("/")
        reachable = True
    else:
        base, _lan, reachable = resolve_public_base_url("", Config.BASE_URL)

    setup_url = f"{base}/setup/{elder['token']}"
    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        push_count = conn.execute(
            "SELECT COUNT(*) FROM push_subscriptions WHERE owner_type = 'elderly' AND elderly_user_id = ?",
            (elder["id"],),
        ).fetchone()[0]
    finally:
        conn.close()
    dev = compute_device_status(elder["last_seen"], push_count)
    return jsonify(
        {
            "id": elder["id"],
            "name": elder["name"],
            "setup_url": setup_url,
            "qr_data_uri": generate_qr_png_data_uri(setup_url),
            "reachable": reachable,
            "base_url": base,
            "setup_page_url": f"/setup/{elder['token']}",
            "is_connected": dev["is_connected"],
            "status_label": dev["status_label"],
            "push_count": push_count,
            "last_seen_display": dev["last_seen_display"],
        }
    )
