"""Elderly user screen, QR onboarding, Web Push, PWA files, and family-alert token endpoints."""

import json
import os
from datetime import timedelta
from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, send_from_directory, url_for

from config import BASE_DIR, Config, combine_date_time, format_time_12h, from_iso, now_local, to_iso
from database import get_db
from models.queries import get_elder_by_token, get_next_upcoming_medicine
from scheduler.reminder_scheduler import get_scheduler_health
from services.alert_service import acknowledge_family_alert, resolve_alerts_on_elder_confirm
from services.stock_service import deduct_stock_on_confirm
from services.voice_service import build_reminder_message, get_or_generate_audio_url

elder_bp = Blueprint("elder", __name__)


# ------------------------------------------------------------------
# Health & PWA Manifest / Service Worker
# ------------------------------------------------------------------
@elder_bp.route("/health")
def health():
    data = get_scheduler_health()
    data["timezone"] = Config.TIMEZONE
    data["server_time"] = to_iso(now_local())
    return jsonify(data), 200


@elder_bp.route("/sw.js")
def service_worker():
    resp = send_from_directory(
        os.path.join(BASE_DIR, "static"), "sw.js", mimetype="application/javascript"
    )
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@elder_bp.route("/manifest.json")
def default_manifest():
    return send_from_directory(
        os.path.join(BASE_DIR, "static"),
        "manifest.json",
        mimetype="application/manifest+json",
    )


@elder_bp.route("/manifest/<token>.json")
def elder_manifest(token: str):
    elder = get_elder_by_token(token, db_path=current_app.config["DATABASE_PATH"])
    if not elder:
        abort(404)
    manifest = {
        "name": f"MedicineMate - {elder['name']}",
        "short_name": "MedicineMate",
        "description": "Medicine reminder screen",
        "start_url": f"/elder/{elder['id']}?token={elder['token']}",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
        ],
    }
    return Response(json.dumps(manifest), mimetype="application/manifest+json")


# ------------------------------------------------------------------
# QR Setup & Elderly Push Registration
# ------------------------------------------------------------------
@elder_bp.route("/setup/<token>")
def setup_push_page(token: str):
    elder = get_elder_by_token(token, db_path=current_app.config["DATABASE_PATH"])
    if not elder:
        return render_template("elderly/setup_push.html", invalid_token=True, elder=None), 403
    return render_template(
        "elderly/setup_push.html",
        invalid_token=False,
        elder=elder,
        vapid_public_key=Config.VAPID_PUBLIC_KEY,
        elder_screen_url=url_for("elder.elder_screen", elderly_user_id=elder["id"], token=elder["token"]),
    )


@elder_bp.route("/api/setup/<token>/subscribe", methods=["POST"])
def api_setup_subscribe(token: str):
    db_path = current_app.config["DATABASE_PATH"]
    elder = get_elder_by_token(token, db_path=db_path)
    if not elder:
        return jsonify({"error": "Invalid setup token"}), 403

    data = request.get_json(silent=True) or {}
    endpoint = (data.get("endpoint") or "").strip()
    keys = data.get("keys") or {}
    p256dh = (keys.get("p256dh") or "").strip()
    auth = (keys.get("auth") or "").strip()
    device_label = (request.headers.get("User-Agent", "Smartphone")[:60]).strip()

    if not endpoint or not p256dh or not auth:
        return jsonify({"error": "Invalid push subscription payload"}), 400

    now_iso = to_iso(now_local())
    conn = get_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO push_subscriptions (
                owner_type, elderly_user_id, caregiver_id, device_label,
                endpoint, p256dh, auth, created_at
            ) VALUES ('elderly', ?, NULL, ?, ?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                owner_type = 'elderly',
                elderly_user_id = excluded.elderly_user_id,
                caregiver_id = NULL,
                device_label = excluded.device_label,
                p256dh = excluded.p256dh,
                auth = excluded.auth
            """,
            (elder["id"], device_label, endpoint, p256dh, auth, now_iso),
        )
        conn.execute(
            "UPDATE elderly_users SET last_seen = ?, offline_alert_sent = 0 WHERE id = ?",
            (now_iso, elder["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"ok": True, "elder_id": elder["id"]})


# ------------------------------------------------------------------
# Elderly Reminder Interface & APIs
# ------------------------------------------------------------------
@elder_bp.route("/elder/<int:elderly_user_id>")
def elder_screen(elderly_user_id: int):
    token = request.args.get("token")
    elder = get_elder_by_token(
        token, elderly_user_id=elderly_user_id, db_path=current_app.config["DATABASE_PATH"]
    )
    if not elder:
        return render_template("elderly/elder_screen.html", invalid_token=True, elder=None), 403
    return render_template("elderly/elder_screen.html", invalid_token=False, elder=elder)


@elder_bp.route("/api/elder/<int:elderly_user_id>/status")
def api_elder_status(elderly_user_id: int):
    db_path = current_app.config["DATABASE_PATH"]
    token = request.args.get("token")
    elder = get_elder_by_token(token, elderly_user_id=elderly_user_id, db_path=db_path)
    if not elder:
        return jsonify({"error": "Invalid or missing device token"}), 403

    now = now_local()
    now_iso = to_iso(now)
    today_str = now.strftime("%Y-%m-%d")
    lang = elder["language"] or "en"

    conn = get_db(db_path)
    try:
        conn.execute(
            "UPDATE elderly_users SET last_seen = ?, offline_alert_sent = 0 WHERE id = ?",
            (now_iso, elderly_user_id),
        )
        conn.commit()

        pending_rows = conn.execute(
            """
            SELECT * FROM reminder_logs
            WHERE elderly_user_id = ? AND status = 'pending' AND scheduled_date = ?
            ORDER BY scheduled_time ASC
            """,
            (elderly_user_id, today_str),
        ).fetchall()

        active_log = None
        early_payload = None

        for row in pending_rows:
            sched_dt = combine_date_time(row["scheduled_date"], row["scheduled_time"])
            if now < sched_dt:
                if (
                    int(row["early_reminder_sent"]) >= 1
                    and (sched_dt - now) <= timedelta(minutes=10)
                    and early_payload is None
                ):
                    early_msg = build_reminder_message(lang, row["label"], [], is_early=True)
                    early_payload = {
                        "key": f"early_{row['id']}_{row['scheduled_date']}",
                        "message": early_msg,
                        "audio_url": get_or_generate_audio_url(early_msg, lang),
                        "language": lang,
                    }
                continue

            if row["snoozed_until"]:
                snoozed_dt = from_iso(row["snoozed_until"])
                if snoozed_dt and now < snoozed_dt:
                    continue

            active_log = dict(row)
            break

        upcoming = get_next_upcoming_medicine(conn, elderly_user_id, now)
        upcoming_payload = None
        if upcoming:
            upcoming_payload = {
                "name": upcoming["name"],
                "label": upcoming["label"],
                "scheduled_time": upcoming["scheduled_time"],
                "scheduled_time_12h": format_time_12h(upcoming["scheduled_time"]),
                "dosage_info": upcoming["dosage_info"],
                "instruction": upcoming["instruction"] or "",
                "is_tomorrow_or_later": bool(upcoming.get("is_tomorrow_or_later")),
            }

        if active_log is None:
            return jsonify(
                {
                    "active": False,
                    "language": lang,
                    "elder_name": elder["name"],
                    "upcoming": upcoming_payload,
                    "early_reminder": early_payload,
                    "server_time": now.strftime("%H:%M:%S"),
                }
            )

        med_ids = [
            int(x) for x in (active_log["medicine_ids"] or "").split(",") if x.strip().isdigit()
        ]
        meds_info: list[tuple[str, str | None, str | None]] = []
        if med_ids:
            placeholders = ",".join("?" for _ in med_ids)
            med_rows = conn.execute(
                f"SELECT name, dosage_info, instruction FROM medicines WHERE id IN ({placeholders}) ORDER BY id",
                med_ids,
            ).fetchall()
            meds_info = [(m["name"], m["dosage_info"], m["instruction"]) for m in med_rows]

        if not meds_info:
            meds_info = [(active_log["medicine_names"], None, None)]

        is_snooze = int(active_log["snooze_count"]) > 0
        voice_msg = build_reminder_message(
            lang, active_log["label"], meds_info, is_snooze=is_snooze
        )
        audio_url = get_or_generate_audio_url(voice_msg, lang)
        snoozes_remaining = max(
            0, int(elder["max_snoozes"]) - int(active_log["snooze_count"])
        )

        return jsonify(
            {
                "active": True,
                "log_id": active_log["id"],
                "label": active_log["label"],
                "scheduled_time": active_log["scheduled_time"],
                "scheduled_time_12h": format_time_12h(active_log["scheduled_time"]),
                "medicines": active_log["medicine_names"],
                "dosages": [d for _, d, _ in meds_info if d],
                "instructions": [inst for _, _, inst in meds_info if inst],
                "message": voice_msg,
                "language": lang,
                "audio_url": audio_url,
                "repeat_interval_minutes": int(elder["repeat_interval_minutes"]),
                "snoozes_remaining": snoozes_remaining,
                "snooze_minutes": int(elder["snooze_minutes"]),
                "upcoming": upcoming_payload,
                "early_reminder": None,
                "server_time": now.strftime("%H:%M:%S"),
            }
        )
    finally:
        conn.close()


@elder_bp.route("/api/elder/<int:elderly_user_id>/confirm", methods=["POST"])
def api_elder_confirm(elderly_user_id: int):
    db_path = current_app.config["DATABASE_PATH"]
    token = request.args.get("token")
    elder = get_elder_by_token(token, elderly_user_id=elderly_user_id, db_path=db_path)
    if not elder:
        return jsonify({"error": "Invalid or missing device token"}), 403

    now = now_local()
    today_str = now.strftime("%Y-%m-%d")
    payload = request.get_json(silent=True) or {}
    req_log_id = payload.get("log_id")

    conn = get_db(db_path)
    try:
        target_log = None
        if req_log_id:
            target_log = conn.execute(
                "SELECT * FROM reminder_logs WHERE id = ? AND elderly_user_id = ?",
                (req_log_id, elderly_user_id),
            ).fetchone()
        else:
            rows = conn.execute(
                """
                SELECT * FROM reminder_logs
                WHERE elderly_user_id = ? AND status = 'pending' AND scheduled_date = ?
                ORDER BY scheduled_time ASC
                """,
                (elderly_user_id, today_str),
            ).fetchall()
            for r in rows:
                if now >= combine_date_time(r["scheduled_date"], r["scheduled_time"]):
                    target_log = r
                    break

        if target_log is None:
            return jsonify({"ok": True, "already_confirmed": True, "message": "No active reminder"})

        if target_log["status"] == "confirmed":
            return jsonify({"ok": True, "already_confirmed": True})

        cur = conn.execute(
            """
            UPDATE reminder_logs
            SET status = 'confirmed',
                confirmed_at = ?,
                confirmation_source = 'elder_screen',
                snoozed_until = NULL,
                last_delivery_result = 'Confirmed on elderly screen'
            WHERE id = ? AND status != 'confirmed'
            """,
            (to_iso(now), target_log["id"]),
        )
        conn.commit()
        if cur.rowcount == 0:
            return jsonify({"ok": True, "already_confirmed": True})
    finally:
        conn.close()

    deduct_stock_on_confirm(
        elderly_user_id=elder["id"],
        reminder_log_id=target_log["id"],
        medicine_ids_str=target_log["medicine_ids"],
        db_path=db_path,
    )
    resolve_alerts_on_elder_confirm(
        reminder_log_id=target_log["id"],
        elder_name=elder["name"],
        slot_label=target_log["label"],
        db_path=db_path,
    )
    return jsonify({"ok": True, "already_confirmed": False})


@elder_bp.route("/api/elder/<int:elderly_user_id>/snooze", methods=["POST"])
def api_elder_snooze(elderly_user_id: int):
    db_path = current_app.config["DATABASE_PATH"]
    token = request.args.get("token")
    elder = get_elder_by_token(token, elderly_user_id=elderly_user_id, db_path=db_path)
    if not elder:
        return jsonify({"error": "Invalid or missing device token"}), 403

    now = now_local()
    today_str = now.strftime("%Y-%m-%d")
    payload = request.get_json(silent=True) or {}
    req_log_id = payload.get("log_id")

    conn = get_db(db_path)
    try:
        target_log = None
        if req_log_id:
            target_log = conn.execute(
                """
                SELECT * FROM reminder_logs
                WHERE id = ? AND elderly_user_id = ? AND status = 'pending'
                """,
                (req_log_id, elderly_user_id),
            ).fetchone()
        else:
            rows = conn.execute(
                """
                SELECT * FROM reminder_logs
                WHERE elderly_user_id = ? AND status = 'pending' AND scheduled_date = ?
                ORDER BY scheduled_time ASC
                """,
                (elderly_user_id, today_str),
            ).fetchall()
            for r in rows:
                if now >= combine_date_time(r["scheduled_date"], r["scheduled_time"]):
                    target_log = r
                    break

        if target_log is None:
            return jsonify({"error": "No active pending reminder to snooze"}), 404

        current_snoozes = int(target_log["snooze_count"])
        max_snoozes = int(elder["max_snoozes"])
        if current_snoozes >= max_snoozes:
            return jsonify({"error": "Maximum snoozes reached"}), 400

        snoozed_until_dt = now + timedelta(minutes=int(elder["snooze_minutes"]))
        new_count = current_snoozes + 1
        conn.execute(
            """
            UPDATE reminder_logs
            SET snooze_count = ?, snoozed_until = ?, last_delivery_result = 'Snoozed on screen'
            WHERE id = ? AND status = 'pending'
            """,
            (new_count, to_iso(snoozed_until_dt), target_log["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify(
        {
            "ok": True,
            "snoozes_remaining": max(0, max_snoozes - new_count),
            "snoozed_until": to_iso(snoozed_until_dt),
        }
    )


# ------------------------------------------------------------------
# Family Alert Token Acknowledgement Page (for Push / Backup Contact Links)
# ------------------------------------------------------------------
@elder_bp.route("/family-alert/<ack_token>")
def family_alert_token_view(ack_token: str):
    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        alert = conn.execute(
            """
            SELECT f.*, e.name AS elderly_name, c.name AS caregiver_name
            FROM family_alert_logs f
            JOIN elderly_users e ON e.id = f.elderly_user_id
            JOIN caregivers c ON c.id = f.caregiver_id
            WHERE f.ack_token = ?
            """,
            (ack_token,),
        ).fetchone()
    finally:
        conn.close()

    if not alert:
        abort(404)
    return render_template("elderly/family_alert_ack.html", alert=dict(alert))


@elder_bp.route("/family-alert/<ack_token>/acknowledge", methods=["POST"])
def family_alert_token_ack(ack_token: str):
    db_path = current_app.config["DATABASE_PATH"]
    conn = get_db(db_path)
    try:
        alert = conn.execute(
            """
            SELECT f.id, c.name AS caregiver_name
            FROM family_alert_logs f
            JOIN caregivers c ON c.id = f.caregiver_id
            WHERE f.ack_token = ?
            """,
            (ack_token,),
        ).fetchone()
    finally:
        conn.close()

    if not alert:
        abort(404)

    responder_name = (request.form.get("responder_name") or "").strip() or alert["caregiver_name"]
    acknowledge_family_alert(
        alert["id"],
        actor_name=responder_name,
        actor_role="family_member",
        db_path=db_path,
    )
    flash("Thank you. Escalation has been stopped.", "success")
    return redirect(url_for("elder.family_alert_token_view", ack_token=ack_token))
