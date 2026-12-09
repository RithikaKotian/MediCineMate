"""Caregiver authentication, profile, password, and notification settings routes."""

from flask import Blueprint, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from config import Config, android_sms_configured, now_local, to_iso, web_push_configured
from database import get_db
from routes.helpers import is_valid_email, login_required, normalize_phone
from services.alert_service import send_optional_sms, send_push_to_caregiver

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
    finally:
        conn.close()

    return render_template(
        "auth/settings.html",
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
