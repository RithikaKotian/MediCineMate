"""Caregiver dashboard, family member, medicine, contact, alert, history, and analytics routes."""

import re
import secrets
from datetime import timedelta
from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, url_for

from config import Config, now_local, to_iso
from database import get_db
from models.queries import (
    VALID_LABELS,
    compute_device_status,
    enrich_medicine_row,
)
from routes.helpers import (
    TIME_RE,
    login_required,
    normalize_phone,
    parse_int,
    require_owned_elder,
    require_owned_medicine,
)
from services.alert_service import (
    acknowledge_family_alert,
    mark_alert_handled,
    send_push_to_elder,
)
from services.analytics_service import analyze_elderly_history
from services.qr_service import detect_lan_ip, generate_qr_png_data_uri, is_localhost_url
from services.stock_service import record_stock_transaction, refill_medicine_stock
from services.voice_service import pregenerate_for_elderly

caregiver_bp = Blueprint("caregiver", __name__)


# ------------------------------------------------------------------
# Dashboard
# ------------------------------------------------------------------
@caregiver_bp.route("/dashboard")
@login_required
def dashboard():
    db_path = current_app.config["DATABASE_PATH"]
    today_str = now_local().strftime("%Y-%m-%d")
    week_ago_str = (now_local() - timedelta(days=6)).strftime("%Y-%m-%d")

    conn = get_db(db_path)
    try:
        today_rows = conn.execute(
            """
            SELECT r.status
            FROM reminder_logs r
            JOIN elderly_users e ON e.id = r.elderly_user_id
            WHERE e.caregiver_id = ? AND r.scheduled_date = ?
            """,
            (g.caregiver["id"], today_str),
        ).fetchall()

        today_total = len(today_rows)
        today_confirmed = sum(1 for r in today_rows if r["status"] == "confirmed")
        today_missed = sum(1 for r in today_rows if r["status"] == "missed")

        week_rows = conn.execute(
            """
            SELECT r.status
            FROM reminder_logs r
            JOIN elderly_users e ON e.id = r.elderly_user_id
            WHERE e.caregiver_id = ?
              AND r.scheduled_date >= ?
              AND r.status IN ('confirmed', 'missed')
            """,
            (g.caregiver["id"], week_ago_str),
        ).fetchall()
        week_total = len(week_rows)
        week_confirmed = sum(1 for r in week_rows if r["status"] == "confirmed")
        week_rate = round((week_confirmed / week_total) * 100, 1) if week_total else 0.0

        elders_raw = conn.execute(
            "SELECT * FROM elderly_users WHERE caregiver_id = ? ORDER BY name ASC",
            (g.caregiver["id"],),
        ).fetchall()

        elder_cards = []
        low_stock_warnings = []
        for e in elders_raw:
            push_count = conn.execute(
                """
                SELECT COUNT(*) FROM push_subscriptions
                WHERE owner_type = 'elderly' AND elderly_user_id = ?
                """,
                (e["id"],),
            ).fetchone()[0]
            dev = compute_device_status(e["last_seen"], push_count)

            meds = conn.execute(
                "SELECT * FROM medicines WHERE elderly_user_id = ? AND active = 1 ORDER BY scheduled_time ASC",
                (e["id"],),
            ).fetchall()
            for m in meds:
                enriched = enrich_medicine_row(m)
                if enriched["is_low_stock"]:
                    low_stock_warnings.append(
                        {
                            "medicine_id": m["id"],
                            "medicine_name": m["name"],
                            "elderly_user_id": e["id"],
                            "elderly_name": e["name"],
                            "stock_count": m["stock_count"],
                            "low_stock_threshold": m["low_stock_threshold"],
                            "days_left": enriched["days_left"],
                        }
                    )

            elder_cards.append(
                {
                    **dict(e),
                    "med_count": len(meds),
                    **dev,
                }
            )

        open_alerts = conn.execute(
            """
            SELECT f.*, e.name AS elderly_name, r.scheduled_date, r.scheduled_time, r.label AS slot_label
            FROM family_alert_logs f
            JOIN elderly_users e ON e.id = f.elderly_user_id
            LEFT JOIN reminder_logs r ON r.id = f.reminder_log_id
            WHERE f.caregiver_id = ? AND f.alert_status IN ('pending', 'escalated', 'acknowledged')
            ORDER BY CASE f.alert_status
                WHEN 'escalated' THEN 1
                WHEN 'pending' THEN 2
                ELSE 3
            END, f.id DESC
            LIMIT 12
            """,
            (g.caregiver["id"],),
        ).fetchall()

        recent_activity = conn.execute(
            """
            SELECT r.*, e.name AS elderly_name,
                   f.alert_status, f.acknowledged_by
            FROM reminder_logs r
            JOIN elderly_users e ON e.id = r.elderly_user_id
            LEFT JOIN family_alert_logs f
              ON f.reminder_log_id = r.id AND f.alert_type = 'missed_reminder'
            WHERE e.caregiver_id = ?
            ORDER BY r.scheduled_date DESC, r.scheduled_time DESC, r.id DESC
            LIMIT 8
            """,
            (g.caregiver["id"],),
        ).fetchall()

        caregiver_push_count = conn.execute(
            """
            SELECT COUNT(*) FROM push_subscriptions
            WHERE owner_type = 'caregiver' AND caregiver_id = ?
            """,
            (g.caregiver["id"],),
        ).fetchone()[0]
    finally:
        conn.close()

    pending_alert_count = sum(
        1 for a in open_alerts if a["alert_status"] in ("pending", "escalated")
    )

    stats = {
        "today_total": today_total,
        "today_confirmed": today_confirmed,
        "today_missed": today_missed,
        "week_rate": week_rate,
        "pending_alerts": pending_alert_count,
        "low_stock_count": len(low_stock_warnings),
    }
    return render_template(
        "dashboard/index.html",
        stats=stats,
        elderly_users=elder_cards,
        open_alerts=open_alerts,
        low_stock_warnings=low_stock_warnings,
        recent_activity=recent_activity,
        caregiver_push_count=caregiver_push_count,
    )


@caregiver_bp.route("/api/dashboard/live")
@login_required
def api_dashboard_live():
    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        elders = conn.execute(
            "SELECT id, name, last_seen FROM elderly_users WHERE caregiver_id = ?",
            (g.caregiver["id"],),
        ).fetchall()
        devices = []
        for e in elders:
            push_count = conn.execute(
                """
                SELECT COUNT(*) FROM push_subscriptions
                WHERE owner_type = 'elderly' AND elderly_user_id = ?
                """,
                (e["id"],),
            ).fetchone()[0]
            dev = compute_device_status(e["last_seen"], push_count)
            devices.append({"id": e["id"], **dev})

        pending_alerts = conn.execute(
            """
            SELECT COUNT(*) FROM family_alert_logs
            WHERE caregiver_id = ? AND alert_status IN ('pending', 'escalated')
            """,
            (g.caregiver["id"],),
        ).fetchone()[0]
    finally:
        conn.close()
    return jsonify({"devices": devices, "pending_alerts": pending_alerts})


# ------------------------------------------------------------------
# Family Alerts Acknowledgement & Handling
# ------------------------------------------------------------------
@caregiver_bp.route("/alerts/<int:alert_id>/acknowledge", methods=["POST"])
@login_required
def alert_acknowledge(alert_id: int):
    db_path = current_app.config["DATABASE_PATH"]
    conn = get_db(db_path)
    try:
        row = conn.execute(
            "SELECT id FROM family_alert_logs WHERE id = ? AND caregiver_id = ?",
            (alert_id, g.caregiver["id"]),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        abort(404)

    acknowledge_family_alert(
        alert_id, actor_name=g.caregiver["name"], actor_role="caregiver", db_path=db_path
    )
    flash("Alert acknowledged. Further escalation stopped.", "success")
    return redirect(request.referrer or url_for("caregiver.dashboard"))


@caregiver_bp.route("/alerts/<int:alert_id>/handle", methods=["POST"])
@login_required
def alert_handle(alert_id: int):
    ok = mark_alert_handled(
        alert_id,
        caregiver_id=g.caregiver["id"],
        actor_name=g.caregiver["name"],
        db_path=current_app.config["DATABASE_PATH"],
    )
    if not ok:
        abort(404)
    flash("Alert marked as handled.", "info")
    return redirect(request.referrer or url_for("caregiver.dashboard"))


# ------------------------------------------------------------------
# Family Members Directory & Elderly CRUD
# ------------------------------------------------------------------
@caregiver_bp.route("/family")
@login_required
def family_list():
    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        rows = conn.execute(
            "SELECT * FROM elderly_users WHERE caregiver_id = ? ORDER BY name ASC",
            (g.caregiver["id"],),
        ).fetchall()
        members = []
        for e in rows:
            push_count = conn.execute(
                """
                SELECT COUNT(*) FROM push_subscriptions
                WHERE owner_type = 'elderly' AND elderly_user_id = ?
                """,
                (e["id"],),
            ).fetchone()[0]
            med_count = conn.execute(
                "SELECT COUNT(*) FROM medicines WHERE elderly_user_id = ? AND active = 1",
                (e["id"],),
            ).fetchone()[0]
            contact_count = conn.execute(
                "SELECT COUNT(*) FROM backup_contacts WHERE elderly_user_id = ?",
                (e["id"],),
            ).fetchone()[0]
            dev = compute_device_status(e["last_seen"], push_count)
            members.append(
                {
                    **dict(e),
                    **dev,
                    "med_count": med_count,
                    "contact_count": contact_count,
                }
            )
    finally:
        conn.close()
    return render_template("elderly/list.html", members=members)


def _validate_elder_form(form) -> tuple[dict | None, str | None]:
    name = (form.get("name") or "").strip()
    phone, phone_err = normalize_phone(form.get("phone"))
    device_type = (form.get("device_type") or "smartphone").strip()
    language = (form.get("language") or "en").strip()
    notes = (form.get("notes") or "").strip() or None
    age_raw = (form.get("age") or "").strip()

    if len(name) < 2:
        return None, "Name must be at least 2 characters."
    if phone_err:
        return None, phone_err
    if language not in ("en", "kn"):
        return None, "Language must be English or Kannada."
    if device_type not in ("smartphone", "basic_phone"):
        return None, "Select a valid device type."
    if device_type == "basic_phone" and not phone:
        return None, "A phone number is required for SMS reminders."

    try:
        age = parse_int(age_raw, "Age", 1, 130) if age_raw != "" else None
        time_limit = parse_int(form.get("time_limit_minutes", 15), "Alert wait time", 1, 180)
        repeat_interval = parse_int(form.get("repeat_interval_minutes", 5), "Repeat interval", 1, 60)
        max_snoozes = parse_int(form.get("max_snoozes", 2), "Max snoozes", 0, 10)
        snooze_mins = parse_int(form.get("snooze_minutes", 10), "Snooze minutes", 1, 60)
        esc_delay = parse_int(form.get("escalation_delay_minutes", 15), "Escalation delay", 1, 180)
    except ValueError as exc:
        return None, str(exc)

    smart_early = 1 if form.get("smart_early_reminder") == "on" else 0
    return {
        "name": name,
        "age": age,
        "phone": phone,
        "device_type": device_type,
        "language": language,
        "notes": notes,
        "time_limit_minutes": time_limit,
        "repeat_interval_minutes": repeat_interval,
        "max_snoozes": max_snoozes,
        "snooze_minutes": snooze_mins,
        "escalation_delay_minutes": esc_delay,
        "smart_early_reminder": smart_early,
    }, None


@caregiver_bp.route("/elderly/new", methods=["GET", "POST"])
@login_required
def elderly_new():
    if request.method == "POST":
        data, err = _validate_elder_form(request.form)
        if err:
            flash(err, "danger")
            return render_template("elderly/form.html", elder=None, form_data=request.form)

        token = secrets.token_urlsafe(24)
        conn = get_db(current_app.config["DATABASE_PATH"])
        try:
            cur = conn.execute(
                """
                INSERT INTO elderly_users (
                    caregiver_id, name, age, phone, device_type, language, notes,
                    time_limit_minutes, repeat_interval_minutes, max_snoozes,
                    snooze_minutes, escalation_delay_minutes, smart_early_reminder,
                    token, last_seen, offline_alert_sent, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?)
                """,
                (
                    g.caregiver["id"],
                    data["name"],
                    data["age"],
                    data["phone"],
                    data["device_type"],
                    data["language"],
                    data["notes"],
                    data["time_limit_minutes"],
                    data["repeat_interval_minutes"],
                    data["max_snoozes"],
                    data["snooze_minutes"],
                    data["escalation_delay_minutes"],
                    data["smart_early_reminder"],
                    token,
                    to_iso(now_local()),
                ),
            )
            conn.commit()
            new_id = cur.lastrowid
        finally:
            conn.close()

        flash(f"Added {data['name']}.", "success")
        return redirect(url_for("caregiver.medicines_page", elderly_user_id=new_id))

    return render_template("elderly/form.html", elder=None, form_data=None)


@caregiver_bp.route("/elderly/<int:elderly_user_id>/edit", methods=["GET", "POST"])
@login_required
def elderly_edit(elderly_user_id: int):
    elder = require_owned_elder(elderly_user_id)
    if request.method == "POST":
        data, err = _validate_elder_form(request.form)
        if err:
            flash(err, "danger")
            return render_template("elderly/form.html", elder=elder, form_data=request.form)

        lang_changed = data["language"] != elder["language"]
        conn = get_db(current_app.config["DATABASE_PATH"])
        try:
            conn.execute(
                """
                UPDATE elderly_users
                SET name = ?, age = ?, phone = ?, device_type = ?, language = ?, notes = ?,
                    time_limit_minutes = ?, repeat_interval_minutes = ?,
                    max_snoozes = ?, snooze_minutes = ?, escalation_delay_minutes = ?,
                    smart_early_reminder = ?
                WHERE id = ? AND caregiver_id = ?
                """,
                (
                    data["name"],
                    data["age"],
                    data["phone"],
                    data["device_type"],
                    data["language"],
                    data["notes"],
                    data["time_limit_minutes"],
                    data["repeat_interval_minutes"],
                    data["max_snoozes"],
                    data["snooze_minutes"],
                    data["escalation_delay_minutes"],
                    data["smart_early_reminder"],
                    elderly_user_id,
                    g.caregiver["id"],
                ),
            )
            conn.commit()
        finally:
            conn.close()

        if lang_changed:
            pregenerate_for_elderly(elderly_user_id, db_path=current_app.config["DATABASE_PATH"])

        flash(f"Updated {data['name']}.", "success")
        return redirect(url_for("caregiver.family_list"))

    return render_template("elderly/form.html", elder=elder, form_data=elder)


@caregiver_bp.route("/elderly/<int:elderly_user_id>/delete", methods=["POST"])
@login_required
def elderly_delete(elderly_user_id: int):
    elder = require_owned_elder(elderly_user_id)
    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        conn.execute(
            "DELETE FROM elderly_users WHERE id = ? AND caregiver_id = ?",
            (elderly_user_id, g.caregiver["id"]),
        )
        conn.commit()
    finally:
        conn.close()
    flash(f"Removed {elder['name']}.", "info")
    return redirect(url_for("caregiver.family_list"))


# ------------------------------------------------------------------
# Backup Contacts
# ------------------------------------------------------------------
def _validate_contact_form(form) -> tuple[dict | None, str | None]:
    name = (form.get("name") or "").strip()
    relationship = (form.get("relationship") or "").strip() or None
    phone, phone_err = normalize_phone(form.get("phone"))
    if len(name) < 2:
        return None, "Contact name must be at least 2 characters."
    if phone_err:
        return None, phone_err
    if not phone:
        return None, "Contact phone number is required."
    try:
        priority = parse_int(form.get("priority", 1), "Priority", 1, 20)
    except ValueError as exc:
        return None, str(exc)
    return {
        "name": name,
        "relationship": relationship,
        "phone": phone,
        "priority": priority,
    }, None


@caregiver_bp.route("/elderly/<int:elderly_user_id>/contacts")
@login_required
def contacts_page(elderly_user_id: int):
    elder = require_owned_elder(elderly_user_id)
    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        contacts = conn.execute(
            "SELECT * FROM backup_contacts WHERE elderly_user_id = ? ORDER BY priority ASC, id ASC",
            (elderly_user_id,),
        ).fetchall()
    finally:
        conn.close()
    return render_template("contacts/list.html", elder=elder, contacts=contacts)


@caregiver_bp.route("/elderly/<int:elderly_user_id>/contacts/add", methods=["POST"])
@login_required
def contact_add(elderly_user_id: int):
    require_owned_elder(elderly_user_id)
    data, err = _validate_contact_form(request.form)
    if err:
        flash(err, "danger")
        return redirect(url_for("caregiver.contacts_page", elderly_user_id=elderly_user_id))

    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        conn.execute(
            """
            INSERT INTO backup_contacts (elderly_user_id, name, relationship, phone, priority, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                elderly_user_id,
                data["name"],
                data["relationship"],
                data["phone"],
                data["priority"],
                to_iso(now_local()),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    flash(f"Added backup contact {data['name']}.", "success")
    return redirect(url_for("caregiver.contacts_page", elderly_user_id=elderly_user_id))


@caregiver_bp.route("/elderly/<int:elderly_user_id>/contacts/<int:contact_id>/edit", methods=["POST"])
@login_required
def contact_edit(elderly_user_id: int, contact_id: int):
    require_owned_elder(elderly_user_id)
    data, err = _validate_contact_form(request.form)
    if err:
        flash(err, "danger")
        return redirect(url_for("caregiver.contacts_page", elderly_user_id=elderly_user_id))

    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        cur = conn.execute(
            """
            UPDATE backup_contacts
            SET name = ?, relationship = ?, phone = ?, priority = ?
            WHERE id = ? AND elderly_user_id = ?
            """,
            (
                data["name"],
                data["relationship"],
                data["phone"],
                data["priority"],
                contact_id,
                elderly_user_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    if cur.rowcount == 0:
        abort(404)
    flash(f"Updated {data['name']}.", "success")
    return redirect(url_for("caregiver.contacts_page", elderly_user_id=elderly_user_id))


@caregiver_bp.route("/elderly/<int:elderly_user_id>/contacts/<int:contact_id>/delete", methods=["POST"])
@login_required
def contact_delete(elderly_user_id: int, contact_id: int):
    require_owned_elder(elderly_user_id)
    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        conn.execute(
            "DELETE FROM backup_contacts WHERE id = ? AND elderly_user_id = ?",
            (contact_id, elderly_user_id),
        )
        conn.commit()
    finally:
        conn.close()
    flash("Backup contact removed.", "info")
    return redirect(url_for("caregiver.contacts_page", elderly_user_id=elderly_user_id))


# ------------------------------------------------------------------
# Medicines CRUD, Toggle, Refill & Stock History
# ------------------------------------------------------------------
def _validate_medicine_form(form) -> tuple[dict | None, str | None]:
    name = (form.get("name") or "").strip()
    label = (form.get("label") or "").strip()
    scheduled_time = (form.get("scheduled_time") or "").strip()
    dosage_info = (form.get("dosage_info") or "").strip() or "1 tablet"
    instruction = (form.get("instruction") or "").strip() or None
    days = form.getlist("days_of_week")
    active = 1 if form.get("active") == "on" else 0

    if len(name) < 2:
        return None, "Medicine name must be at least 2 characters."
    if label not in VALID_LABELS:
        return None, "Select Morning, Afternoon, Evening, or Night."
    if not TIME_RE.match(scheduled_time):
        return None, "Scheduled time must be in HH:MM format."
    valid_days = [d for d in days if d in {"0", "1", "2", "3", "4", "5", "6"}]
    if not valid_days:
        return None, "Select at least one day of the week."

    try:
        tablets_per_dose = parse_int(form.get("tablets_per_dose", 1), "Dose quantity", 1, 20)
        low_stock_threshold = parse_int(
            form.get("low_stock_threshold", 5), "Low-stock threshold", 1, 500
        )
        stock_raw = (form.get("stock_count") or "").strip()
        stock_count = parse_int(stock_raw, "Available stock", 0, 5000) if stock_raw != "" else None
    except ValueError as exc:
        return None, str(exc)

    return {
        "name": name,
        "label": label,
        "scheduled_time": scheduled_time,
        "dosage_info": dosage_info,
        "tablets_per_dose": tablets_per_dose,
        "instruction": instruction,
        "days_of_week": ",".join(sorted(set(valid_days), key=int)),
        "active": active,
        "stock_count": stock_count,
        "low_stock_threshold": low_stock_threshold,
    }, None


@caregiver_bp.route("/medicines")
@caregiver_bp.route("/elderly/<int:elderly_user_id>/medicines")
@login_required
def medicines_page(elderly_user_id: int | None = None):
    filter_elder_id = elderly_user_id
    if filter_elder_id is None:
        raw_arg = (request.args.get("elderly_user_id") or "").strip()
        if raw_arg.isdigit():
            filter_elder_id = int(raw_arg)

    if filter_elder_id is not None:
        require_owned_elder(filter_elder_id)

    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        elders = conn.execute(
            "SELECT * FROM elderly_users WHERE caregiver_id = ? ORDER BY name ASC",
            (g.caregiver["id"],),
        ).fetchall()

        sql = """
            SELECT m.*, e.name AS elderly_name
            FROM medicines m
            JOIN elderly_users e ON e.id = m.elderly_user_id
            WHERE e.caregiver_id = ?
        """
        params: list = [g.caregiver["id"]]
        if filter_elder_id is not None:
            sql += " AND m.elderly_user_id = ?"
            params.append(filter_elder_id)
        sql += " ORDER BY e.name ASC, m.scheduled_time ASC, m.id ASC"

        rows = conn.execute(sql, params).fetchall()
        stock_tx = conn.execute(
            """
            SELECT s.*, m.name AS medicine_name, e.name AS elderly_name
            FROM stock_transactions s
            JOIN medicines m ON m.id = s.medicine_id
            JOIN elderly_users e ON e.id = s.elderly_user_id
            WHERE e.caregiver_id = ?
            ORDER BY s.id DESC
            LIMIT 15
            """,
            (g.caregiver["id"],),
        ).fetchall()
    finally:
        conn.close()

    medicines = [enrich_medicine_row(r) for r in rows]
    selected_elder = next((dict(e) for e in elders if e["id"] == filter_elder_id), None)
    return render_template(
        "medicines/list.html",
        elders=elders,
        selected_elder=selected_elder,
        medicines=medicines,
        stock_tx=stock_tx,
    )


@caregiver_bp.route("/medicines/add", methods=["POST"])
@login_required
def medicine_add():
    raw_elder_id = (request.form.get("elderly_user_id") or "").strip()
    if not raw_elder_id.isdigit():
        flash("Please select a family member.", "danger")
        return redirect(url_for("caregiver.medicines_page"))

    elderly_user_id = int(raw_elder_id)
    require_owned_elder(elderly_user_id)

    data, err = _validate_medicine_form(request.form)
    if err:
        flash(err, "danger")
        return redirect(url_for("caregiver.medicines_page", elderly_user_id=elderly_user_id))

    db_path = current_app.config["DATABASE_PATH"]
    conn = get_db(db_path)
    try:
        cur = conn.execute(
            """
            INSERT INTO medicines (
                elderly_user_id, name, label, scheduled_time, dosage_info,
                tablets_per_dose, instruction, days_of_week, active,
                stock_count, low_stock_threshold, low_stock_alert_sent, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                elderly_user_id,
                data["name"],
                data["label"],
                data["scheduled_time"],
                data["dosage_info"],
                data["tablets_per_dose"],
                data["instruction"],
                data["days_of_week"],
                data["active"],
                data["stock_count"],
                data["low_stock_threshold"],
                to_iso(now_local()),
            ),
        )
        med_id = cur.lastrowid
        if data["stock_count"] is not None:
            record_stock_transaction(
                conn,
                medicine_id=med_id,
                elderly_user_id=elderly_user_id,
                transaction_type="initial",
                quantity_change=data["stock_count"],
                stock_before=0,
                stock_after=data["stock_count"],
                note="Initial stock",
            )
        conn.commit()
    finally:
        conn.close()

    pregenerate_for_elderly(elderly_user_id, db_path=db_path)
    flash(f"Added {data['name']} at {data['scheduled_time']}.", "success")
    return redirect(url_for("caregiver.medicines_page", elderly_user_id=elderly_user_id))


@caregiver_bp.route("/medicines/<int:med_id>/edit", methods=["POST"])
@login_required
def medicine_edit(med_id: int):
    existing = require_owned_medicine(med_id)
    data, err = _validate_medicine_form(request.form)
    if err:
        flash(err, "danger")
        return redirect(
            url_for("caregiver.medicines_page", elderly_user_id=existing["elderly_user_id"])
        )

    db_path = current_app.config["DATABASE_PATH"]
    conn = get_db(db_path)
    try:
        conn.execute(
            """
            UPDATE medicines
            SET name = ?, label = ?, scheduled_time = ?, dosage_info = ?,
                tablets_per_dose = ?, instruction = ?, days_of_week = ?,
                active = ?, stock_count = ?, low_stock_threshold = ?, low_stock_alert_sent = 0
            WHERE id = ? AND elderly_user_id = ?
            """,
            (
                data["name"],
                data["label"],
                data["scheduled_time"],
                data["dosage_info"],
                data["tablets_per_dose"],
                data["instruction"],
                data["days_of_week"],
                data["active"],
                data["stock_count"],
                data["low_stock_threshold"],
                med_id,
                existing["elderly_user_id"],
            ),
        )
        if data["stock_count"] is not None and data["stock_count"] != existing["stock_count"]:
            before = int(existing["stock_count"] or 0)
            record_stock_transaction(
                conn,
                medicine_id=med_id,
                elderly_user_id=existing["elderly_user_id"],
                transaction_type="adjustment",
                quantity_change=data["stock_count"] - before,
                stock_before=before,
                stock_after=data["stock_count"],
                note="Updated in medicine settings",
            )
        conn.commit()
    finally:
        conn.close()

    pregenerate_for_elderly(existing["elderly_user_id"], db_path=db_path)
    flash(f"Updated {data['name']}.", "success")
    return redirect(
        url_for("caregiver.medicines_page", elderly_user_id=existing["elderly_user_id"])
    )


@caregiver_bp.route("/medicines/<int:med_id>/toggle", methods=["POST"])
@login_required
def medicine_toggle(med_id: int):
    existing = require_owned_medicine(med_id)
    new_state = 0 if existing["active"] else 1
    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        conn.execute(
            "UPDATE medicines SET active = ? WHERE id = ?",
            (new_state, med_id),
        )
        conn.commit()
    finally:
        conn.close()
    flash(
        f"{existing['name']} {'activated' if new_state else 'paused'}.",
        "info",
    )
    return redirect(
        request.referrer
        or url_for("caregiver.medicines_page", elderly_user_id=existing["elderly_user_id"])
    )


@caregiver_bp.route("/medicines/<int:med_id>/refill", methods=["POST"])
@login_required
def medicine_refill(med_id: int):
    existing = require_owned_medicine(med_id)
    try:
        amount = parse_int(request.form.get("refill_amount"), "Refill quantity", 1, 2000)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(
            request.referrer
            or url_for("caregiver.medicines_page", elderly_user_id=existing["elderly_user_id"])
        )

    new_stock = refill_medicine_stock(
        med_id,
        existing["elderly_user_id"],
        amount,
        note=f"Refilled +{amount} by {g.caregiver['name']}",
        db_path=current_app.config["DATABASE_PATH"],
    )
    flash(f"Refilled {existing['name']} (+{amount}). Estimated stock: {new_stock}.", "success")
    return redirect(
        request.referrer
        or url_for("caregiver.medicines_page", elderly_user_id=existing["elderly_user_id"])
    )


@caregiver_bp.route("/medicines/<int:med_id>/delete", methods=["POST"])
@login_required
def medicine_delete(med_id: int):
    existing = require_owned_medicine(med_id)
    db_path = current_app.config["DATABASE_PATH"]
    conn = get_db(db_path)
    try:
        conn.execute(
            "DELETE FROM medicines WHERE id = ? AND elderly_user_id = ?",
            (med_id, existing["elderly_user_id"]),
        )
        conn.commit()
    finally:
        conn.close()
    pregenerate_for_elderly(existing["elderly_user_id"], db_path=db_path)
    flash(f"Deleted {existing['name']}.", "info")
    return redirect(
        url_for("caregiver.medicines_page", elderly_user_id=existing["elderly_user_id"])
    )


# ------------------------------------------------------------------
# Device Setup (QR Code) & Test Elderly Notification
# ------------------------------------------------------------------
@caregiver_bp.route("/elderly/<int:elderly_user_id>/setup")
@login_required
def device_setup(elderly_user_id: int):
    elder = require_owned_elder(elderly_user_id)
    base_url = Config.BASE_URL.rstrip("/")
    is_local = is_localhost_url(base_url)

    effective_base = base_url
    lan_ip = None
    if is_local:
        lan_ip = detect_lan_ip()
        if lan_ip:
            effective_base = f"http://{lan_ip}:5000"

    setup_url = f"{effective_base}/setup/{elder['token']}"
    elder_url = f"{effective_base}/elder/{elder['id']}?token={elder['token']}"
    qr_data_uri = generate_qr_png_data_uri(setup_url)

    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        push_count = conn.execute(
            """
            SELECT COUNT(*) FROM push_subscriptions
            WHERE owner_type = 'elderly' AND elderly_user_id = ?
            """,
            (elderly_user_id,),
        ).fetchone()[0]
    finally:
        conn.close()

    dev = compute_device_status(elder["last_seen"], push_count)
    return render_template(
        "elderly/device_setup.html",
        elder=elder,
        setup_url=setup_url,
        elder_url=elder_url,
        qr_data_uri=qr_data_uri,
        is_localhost=is_local,
        lan_ip=lan_ip,
        **dev,
    )


@caregiver_bp.route("/elderly/<int:elderly_user_id>/test-reminder", methods=["POST"])
@login_required
def test_elder_reminder(elderly_user_id: int):
    elder = require_owned_elder(elderly_user_id)
    res = send_push_to_elder(
        elderly_user_id=elder["id"],
        title="MedicineMate Test Reminder",
        body=f"Hello {elder['name']}, this is a test reminder notification.",
        url=f"/elder/{elder['id']}?token={elder['token']}",
        tag=f"mm-test-{elder['id']}",
        db_path=current_app.config["DATABASE_PATH"],
    )
    flash(res["detail"], "success" if res["sent"] > 0 else "warning")
    return redirect(request.referrer or url_for("caregiver.device_setup", elderly_user_id=elder["id"]))


# ------------------------------------------------------------------
# History & Analytics Insights
# ------------------------------------------------------------------
@caregiver_bp.route("/history")
@login_required
def history():
    elder_id_filter = (request.args.get("elderly_user_id") or "").strip()
    status_filter = (request.args.get("status") or "").strip()
    start_date = (request.args.get("start_date") or "").strip()
    end_date = (request.args.get("end_date") or "").strip()

    conn = get_db(current_app.config["DATABASE_PATH"])
    try:
        elders = conn.execute(
            "SELECT id, name FROM elderly_users WHERE caregiver_id = ? ORDER BY name ASC",
            (g.caregiver["id"],),
        ).fetchall()

        sql = """
            SELECT r.*, e.name AS elderly_name,
                   f.alert_status, f.acknowledged_by, f.acknowledged_at, f.delivery_status
            FROM reminder_logs r
            JOIN elderly_users e ON e.id = r.elderly_user_id
            LEFT JOIN family_alert_logs f
              ON f.reminder_log_id = r.id AND f.alert_type = 'missed_reminder'
            WHERE e.caregiver_id = ?
        """
        params: list = [g.caregiver["id"]]

        if elder_id_filter.isdigit():
            sql += " AND r.elderly_user_id = ?"
            params.append(int(elder_id_filter))
        if status_filter in ("confirmed", "missed", "pending"):
            sql += " AND r.status = ?"
            params.append(status_filter)
        if re.match(r"^\d{4}-\d{2}-\d{2}$", start_date):
            sql += " AND r.scheduled_date >= ?"
            params.append(start_date)
        if re.match(r"^\d{4}-\d{2}-\d{2}$", end_date):
            sql += " AND r.scheduled_date <= ?"
            params.append(end_date)

        sql += " ORDER BY r.scheduled_date DESC, r.scheduled_time DESC, r.id DESC LIMIT 300"
        logs = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    if request.args.get("format") == "json":
        return jsonify({"logs": [dict(r) for r in logs]})

    return render_template(
        "history/index.html",
        elders=elders,
        logs=logs,
        filters={
            "elderly_user_id": elder_id_filter,
            "status": status_filter,
            "start_date": start_date,
            "end_date": end_date,
        },
    )


@caregiver_bp.route("/insights")
@login_required
def insights():
    db_path = current_app.config["DATABASE_PATH"]
    conn = get_db(db_path)
    try:
        elders = conn.execute(
            "SELECT id, name, smart_early_reminder FROM elderly_users WHERE caregiver_id = ? ORDER BY name ASC",
            (g.caregiver["id"],),
        ).fetchall()
    finally:
        conn.close()

    selected_elder = None
    analysis_data = None
    req_id = (request.args.get("elderly_user_id") or "").strip()
    if elders:
        if req_id.isdigit():
            for e in elders:
                if e["id"] == int(req_id):
                    selected_elder = dict(e)
                    break
        if selected_elder is None:
            selected_elder = dict(elders[0])
        analysis_data = analyze_elderly_history(selected_elder["id"], db_path=db_path)

    if request.args.get("format") == "json":
        return jsonify({"elder": selected_elder, "analysis": analysis_data})

    return render_template(
        "insights/index.html",
        elders=elders,
        selected_elder=selected_elder,
        analysis=analysis_data,
    )
