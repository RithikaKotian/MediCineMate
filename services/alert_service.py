"""Smart Family Alert & Acknowledgement System, Web Push, and Optional SMS Gateway."""

import json
import logging
import secrets
from datetime import timedelta

import requests
from pywebpush import WebPushException, webpush

from config import Config, android_sms_configured, now_local, to_iso, web_push_configured
from database import get_db

logger = logging.getLogger(__name__)


def log_notification_delivery(
    *,
    recipient_type: str,
    recipient_name: str,
    channel: str,
    success: bool,
    status_label: str,
    detail: str,
    family_alert_id: int | None = None,
    reminder_log_id: int | None = None,
    elderly_user_id: int | None = None,
    caregiver_id: int | None = None,
    db_path: str | None = None,
) -> None:
    """Persist a notification delivery attempt without raising exceptions."""
    try:
        conn = get_db(db_path)
        try:
            conn.execute(
                """
                INSERT INTO notification_deliveries (
                    family_alert_id, reminder_log_id, elderly_user_id, caregiver_id,
                    recipient_type, recipient_name, channel, success, status_label, detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    family_alert_id,
                    reminder_log_id,
                    elderly_user_id,
                    caregiver_id,
                    recipient_type,
                    recipient_name,
                    channel,
                    1 if success else 0,
                    status_label,
                    str(detail)[:500],
                    to_iso(now_local()),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("Failed to write notification_deliveries log")


def send_optional_sms(
    to: str | None,
    body_text: str,
    *,
    recipient_type: str = "caregiver",
    recipient_name: str = "Family",
    family_alert_id: int | None = None,
    reminder_log_id: int | None = None,
    elderly_user_id: int | None = None,
    caregiver_id: int | None = None,
    db_path: str | None = None,
) -> dict:
    """
    Send an SMS via optional Android SMS Gateway if configured.

    Core alerts never fail if Android SMS Gateway is unconfigured.
    """
    if not android_sms_configured():
        return {"attempted": False, "success": False, "detail": "Optional SMS Gateway not configured"}

    to_clean = (to or "").strip()
    if not to_clean:
        return {"attempted": False, "success": False, "detail": "No phone number for recipient"}

    auth = (Config.SMSGATE_USERNAME, Config.SMSGATE_PASSWORD)
    text = body_text[:1500]
    payloads = (
        {"textMessage": {"text": text}, "phoneNumbers": [to_clean]},
        {"message": text, "phoneNumbers": [to_clean]},
    )

    last_err = ""
    try:
        for payload in payloads:
            resp = requests.post(Config.SMSGATE_URL, json=payload, auth=auth, timeout=10)
            if resp.status_code in (200, 201, 202):
                msg_id = None
                try:
                    msg_id = resp.json().get("id")
                except Exception:
                    pass
                detail = f"SMS sent to {to_clean}" + (f" (id: {msg_id})" if msg_id else "")
                log_notification_delivery(
                    recipient_type=recipient_type,
                    recipient_name=recipient_name,
                    channel="sms",
                    success=True,
                    status_label="sent",
                    detail=detail,
                    family_alert_id=family_alert_id,
                    reminder_log_id=reminder_log_id,
                    elderly_user_id=elderly_user_id,
                    caregiver_id=caregiver_id,
                    db_path=db_path,
                )
                return {"attempted": True, "success": True, "detail": detail}
            last_err = f"HTTP {resp.status_code}: {resp.text[:120]}"
            if resp.status_code not in (400, 422):
                break
    except Exception as exc:
        last_err = str(exc)

    detail = f"SMS to {to_clean} failed: {last_err[:150]}"
    log_notification_delivery(
        recipient_type=recipient_type,
        recipient_name=recipient_name,
        channel="sms",
        success=False,
        status_label="failed",
        detail=detail,
        family_alert_id=family_alert_id,
        reminder_log_id=reminder_log_id,
        elderly_user_id=elderly_user_id,
        caregiver_id=caregiver_id,
        db_path=db_path,
    )
    return {"attempted": True, "success": False, "detail": detail}


def _send_web_push_list(subs: list, payload: dict, db_path: str | None = None) -> dict:
    """Send Web Push to a list of push_subscriptions rows; prune expired 404/410 endpoints."""
    if not web_push_configured():
        return {
            "sent": 0,
            "failed": 0,
            "removed": 0,
            "status_label": "not_configured",
            "detail": "VAPID keys not configured",
        }
    if not subs:
        return {
            "sent": 0,
            "failed": 0,
            "removed": 0,
            "status_label": "no_subscription",
            "detail": "No browser push subscriptions registered",
        }

    data_str = json.dumps(payload)
    sent = 0
    failed = 0
    removed = 0
    last_err = ""
    now_iso = to_iso(now_local())

    for sub in subs:
        sub_info = {
            "endpoint": sub["endpoint"],
            "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
        }
        try:
            webpush(
                subscription_info=sub_info,
                data=data_str,
                vapid_private_key=Config.VAPID_PRIVATE_KEY,
                vapid_claims={"sub": Config.VAPID_CLAIMS_EMAIL},
                ttl=300,
            )
            sent += 1
            conn = get_db(db_path)
            try:
                conn.execute(
                    "UPDATE push_subscriptions SET last_used_at = ? WHERE id = ?",
                    (now_iso, sub["id"]),
                )
                conn.commit()
            finally:
                conn.close()
        except WebPushException as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            last_err = str(exc)
            if status_code in (404, 410):
                removed += 1
                conn = get_db(db_path)
                try:
                    conn.execute("DELETE FROM push_subscriptions WHERE id = ?", (sub["id"],))
                    conn.commit()
                finally:
                    conn.close()
            else:
                failed += 1
        except Exception as exc:
            failed += 1
            last_err = str(exc)

    ok = sent > 0
    detail = f"Push sent={sent}, failed={failed}, removed={removed}"
    if last_err and not ok:
        detail += f" ({last_err[:120]})"
    return {
        "sent": sent,
        "failed": failed,
        "removed": removed,
        "status_label": "sent" if ok else "failed",
        "detail": detail,
    }


def send_push_to_elder(
    elderly_user_id: int,
    title: str,
    body: str,
    url: str,
    tag: str = "mm-elder-reminder",
    reminder_log_id: int | None = None,
    db_path: str | None = None,
) -> dict:
    """Send Web Push notification to an elderly user's subscribed devices."""
    conn = get_db(db_path)
    try:
        elder = conn.execute(
            "SELECT id, name, caregiver_id FROM elderly_users WHERE id = ?",
            (elderly_user_id,),
        ).fetchone()
        subs = conn.execute(
            """
            SELECT id, endpoint, p256dh, auth
            FROM push_subscriptions
            WHERE owner_type = 'elderly' AND elderly_user_id = ?
            """,
            (elderly_user_id,),
        ).fetchall()
    finally:
        conn.close()

    res = _send_web_push_list(
        subs,
        {
            "title": title,
            "body": body,
            "url": url,
            "tag": tag,
            "requireInteraction": True,
            "vibrate": [400, 150, 400, 150, 400],
        },
        db_path=db_path,
    )

    if reminder_log_id:
        try:
            conn = get_db(db_path)
            try:
                status_text = (
                    f"Push sent ({res['sent']} device{'s' if res['sent'] != 1 else ''})"
                    if res["sent"] > 0
                    else (
                        "Push skipped (not subscribed)"
                        if res["status_label"] == "no_subscription"
                        else "Push failed"
                    )
                )
                conn.execute(
                    "UPDATE reminder_logs SET last_delivery_result = ? WHERE id = ?",
                    (status_text, reminder_log_id),
                )
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass

    log_notification_delivery(
        recipient_type="elderly",
        recipient_name=elder["name"] if elder else f"Elder #{elderly_user_id}",
        channel="push",
        success=res["sent"] > 0,
        status_label=res["status_label"],
        detail=res["detail"],
        reminder_log_id=reminder_log_id,
        elderly_user_id=elderly_user_id,
        caregiver_id=elder["caregiver_id"] if elder else None,
        db_path=db_path,
    )
    return res


def send_push_to_caregiver(
    caregiver_id: int,
    title: str,
    body: str,
    url: str = "/dashboard",
    tag: str = "mm-caregiver-alert",
    family_alert_id: int | None = None,
    reminder_log_id: int | None = None,
    elderly_user_id: int | None = None,
    db_path: str | None = None,
) -> dict:
    """Send Web Push notification to a caregiver's subscribed devices independently of elderly devices."""
    conn = get_db(db_path)
    try:
        cg = conn.execute(
            "SELECT id, name FROM caregivers WHERE id = ?", (caregiver_id,)
        ).fetchone()
        subs = conn.execute(
            """
            SELECT id, endpoint, p256dh, auth
            FROM push_subscriptions
            WHERE owner_type = 'caregiver' AND caregiver_id = ?
            """,
            (caregiver_id,),
        ).fetchall()
    finally:
        conn.close()

    res = _send_web_push_list(
        subs,
        {
            "title": title,
            "body": body,
            "url": url,
            "tag": tag,
            "requireInteraction": True,
            "vibrate": [300, 120, 300],
        },
        db_path=db_path,
    )

    log_notification_delivery(
        recipient_type="caregiver",
        recipient_name=cg["name"] if cg else f"Caregiver #{caregiver_id}",
        channel="push",
        success=res["sent"] > 0,
        status_label=res["status_label"],
        detail=res["detail"],
        family_alert_id=family_alert_id,
        reminder_log_id=reminder_log_id,
        elderly_user_id=elderly_user_id,
        caregiver_id=caregiver_id,
        db_path=db_path,
    )
    return res


def create_and_dispatch_family_alert(
    *,
    elderly_user_id: int,
    caregiver_id: int,
    alert_type: str,
    message: str,
    reminder_log_id: int | None = None,
    escalation_delay_minutes: int = 15,
    db_path: str | None = None,
) -> int | None:
    """
    Create a family alert idempotently and dispatch Web Push (+ optional SMS) to caregiver.

    Tracks notification delivery status separately from caregiver acknowledgement.
    """
    now = now_local()
    now_iso = to_iso(now)
    next_esc_iso = (
        to_iso(now + timedelta(minutes=max(1, escalation_delay_minutes)))
        if alert_type == "missed_reminder"
        else None
    )

    conn = get_db(db_path)
    try:
        if reminder_log_id is not None:
            existing = conn.execute(
                """
                SELECT id FROM family_alert_logs
                WHERE reminder_log_id = ? AND alert_type = ?
                """,
                (reminder_log_id, alert_type),
            ).fetchone()
            if existing:
                return None

        cg = conn.execute(
            "SELECT id, name, phone FROM caregivers WHERE id = ?", (caregiver_id,)
        ).fetchone()

        ack_token = secrets.token_urlsafe(24)
        cur = conn.execute(
            """
            INSERT INTO family_alert_logs (
                reminder_log_id, elderly_user_id, caregiver_id, alert_type,
                alert_status, current_tier, next_escalation_at, message,
                delivery_channel, delivery_status, ack_token, created_at
            ) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, 'push', 'pending', ?, ?)
            """,
            (
                reminder_log_id,
                elderly_user_id,
                caregiver_id,
                alert_type,
                next_esc_iso,
                message,
                ack_token,
                now_iso,
            ),
        )
        alert_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    # Dispatch Push to Caregiver
    ack_url = f"/family-alert/{ack_token}"
    push_res = send_push_to_caregiver(
        caregiver_id=caregiver_id,
        title="MedicineMate Family Alert",
        body=message,
        url=ack_url,
        tag=f"mm-family-alert-{alert_id}",
        family_alert_id=alert_id,
        reminder_log_id=reminder_log_id,
        elderly_user_id=elderly_user_id,
        db_path=db_path,
    )

    # Optional SMS to Caregiver
    sms_res = {"attempted": False, "success": False, "detail": ""}
    if cg and cg["phone"] and android_sms_configured():
        full_ack_link = f"{Config.BASE_URL}{ack_url}"
        sms_res = send_optional_sms(
            cg["phone"],
            f"MedicineMate Alert: {message} Respond: {full_ack_link}",
            recipient_type="caregiver",
            recipient_name=cg["name"],
            family_alert_id=alert_id,
            reminder_log_id=reminder_log_id,
            elderly_user_id=elderly_user_id,
            caregiver_id=caregiver_id,
            db_path=db_path,
        )

    # Determine accurate delivery status
    if push_res["sent"] > 0 and sms_res["success"]:
        channel = "push+sms"
        del_status = "delivered"
        del_detail = f"Push ({push_res['sent']}) + SMS sent"
    elif push_res["sent"] > 0:
        channel = "push"
        del_status = "delivered"
        del_detail = push_res["detail"]
    elif sms_res["success"]:
        channel = "sms"
        del_status = "delivered"
        del_detail = sms_res["detail"]
    elif push_res["status_label"] in ("no_subscription", "not_configured"):
        channel = "dashboard"
        del_status = "no_subscription"
        del_detail = "Shown on caregiver dashboard (no caregiver push subscription)"
    else:
        channel = "push"
        del_status = "failed"
        del_detail = push_res["detail"]

    conn = get_db(db_path)
    try:
        conn.execute(
            """
            UPDATE family_alert_logs
            SET delivery_channel = ?, delivery_status = ?, delivery_detail = ?,
                delivered_at = CASE WHEN ? = 'delivered' THEN ? ELSE NULL END
            WHERE id = ?
            """,
            (channel, del_status, del_detail, del_status, to_iso(now_local()), alert_id),
        )
        conn.commit()
    finally:
        conn.close()

    return alert_id


def escalate_alert_to_next_contact(alert_id: int, db_path: str | None = None) -> bool:
    """
    Escalate an unacknowledged missed-reminder alert to the next registered backup contact
    in priority order. Stops immediately if acknowledged, handled, or medicine confirmed.
    """
    conn = get_db(db_path)
    try:
        alert = conn.execute(
            """
            SELECT f.*, e.name AS elderly_name, e.escalation_delay_minutes,
                   r.status AS reminder_status, r.label AS slot_label,
                   r.medicine_names, r.scheduled_time
            FROM family_alert_logs f
            JOIN elderly_users e ON e.id = f.elderly_user_id
            LEFT JOIN reminder_logs r ON r.id = f.reminder_log_id
            WHERE f.id = ?
            """,
            (alert_id,),
        ).fetchone()
        if not alert:
            return False
        if alert["acknowledged_at"] or alert["alert_status"] in ("acknowledged", "handled"):
            return False
        if alert["reminder_status"] == "confirmed":
            return False

        contacts = conn.execute(
            """
            SELECT * FROM backup_contacts
            WHERE elderly_user_id = ?
            ORDER BY priority ASC, id ASC
            """,
            (alert["elderly_user_id"],),
        ).fetchall()

        already_notified = {
            int(x)
            for x in (alert["notified_contact_ids"] or "").split(",")
            if x.strip().isdigit()
        }
        remaining_contacts = [c for c in contacts if c["id"] not in already_notified]

        now = now_local()
        if not remaining_contacts:
            # No more backup contacts left; mark reminder missed if still pending and stop timer
            if alert["reminder_log_id"]:
                conn.execute(
                    """
                    UPDATE reminder_logs
                    SET status = 'missed', escalation_level = 2
                    WHERE id = ? AND status = 'pending'
                    """,
                    (alert["reminder_log_id"],),
                )
            conn.execute(
                """
                UPDATE family_alert_logs
                SET alert_status = 'escalated', next_escalation_at = NULL
                WHERE id = ? AND acknowledged_at IS NULL AND alert_status != 'handled'
                """,
                (alert_id,),
            )
            conn.commit()
            return False

        next_contact = remaining_contacts[0]
        new_notified_ids = list(already_notified) + [next_contact["id"]]
        notified_str = ",".join(str(x) for x in new_notified_ids)
        has_more = len(remaining_contacts) > 1
        delay_mins = max(1, int(alert["escalation_delay_minutes"] or 15))
        next_esc_iso = to_iso(now + timedelta(minutes=delay_mins)) if has_more else None

        # Mark reminder missed & alert escalated atomically
        if alert["reminder_log_id"]:
            conn.execute(
                """
                UPDATE reminder_logs
                SET status = 'missed', escalation_level = 2
                WHERE id = ? AND status = 'pending'
                """,
                (alert["reminder_log_id"],),
            )
        cur = conn.execute(
            """
            UPDATE family_alert_logs
            SET alert_status = 'escalated',
                current_tier = current_tier + 1,
                notified_contact_ids = ?,
                next_escalation_at = ?
            WHERE id = ? AND acknowledged_at IS NULL AND alert_status != 'handled'
            """,
            (notified_str, next_esc_iso, alert_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            return False
    finally:
        conn.close()

    # Notify backup contact via optional SMS + notify caregiver push devices of escalation
    ack_url = f"/family-alert/{alert['ack_token']}"
    full_ack_link = f"{Config.BASE_URL}{ack_url}"
    esc_msg = (
        f"Escalated to {next_contact['name']} (Priority #{next_contact['priority']}): "
        f"{alert['elderly_name']} missed {alert['slot_label'] or ''} medicine "
        f"({alert['medicine_names'] or ''})."
    )

    send_push_to_caregiver(
        caregiver_id=alert["caregiver_id"],
        title="MedicineMate Alert Escalated",
        body=esc_msg,
        url=ack_url,
        tag=f"mm-family-alert-{alert_id}",
        family_alert_id=alert_id,
        reminder_log_id=alert["reminder_log_id"],
        elderly_user_id=alert["elderly_user_id"],
        db_path=db_path,
    )

    sms_res = send_optional_sms(
        next_contact["phone"],
        f"MedicineMate Urgent Alert ({next_contact['name']}): {alert['message']} Confirm check: {full_ack_link}",
        recipient_type="backup_contact",
        recipient_name=next_contact["name"],
        family_alert_id=alert_id,
        reminder_log_id=alert["reminder_log_id"],
        elderly_user_id=alert["elderly_user_id"],
        caregiver_id=alert["caregiver_id"],
        db_path=db_path,
    )
    if not sms_res["attempted"]:
        # Record that backup contact escalation was logged on the dashboard/push system
        log_notification_delivery(
            recipient_type="backup_contact",
            recipient_name=next_contact["name"],
            channel="push",
            success=True,
            status_label="escalated_in_app",
            detail=f"Escalated to {next_contact['name']} ({next_contact['phone']}); dashboard & caregiver push notified.",
            family_alert_id=alert_id,
            reminder_log_id=alert["reminder_log_id"],
            elderly_user_id=alert["elderly_user_id"],
            caregiver_id=alert["caregiver_id"],
            db_path=db_path,
        )

    return True


def acknowledge_family_alert(
    alert_id: int,
    actor_name: str,
    actor_role: str = "caregiver",
    db_path: str | None = None,
) -> bool:
    """Record family acknowledgement ('I Will Check') and stop further escalation."""
    now_iso = to_iso(now_local())
    conn = get_db(db_path)
    try:
        cur = conn.execute(
            """
            UPDATE family_alert_logs
            SET alert_status = CASE WHEN alert_status = 'handled' THEN 'handled' ELSE 'acknowledged' END,
                acknowledged_by = COALESCE(acknowledged_by, ?),
                acknowledged_role = COALESCE(acknowledged_role, ?),
                acknowledged_at = COALESCE(acknowledged_at, ?),
                next_escalation_at = NULL
            WHERE id = ?
            """,
            (actor_name, actor_role, now_iso, alert_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def mark_alert_handled(
    alert_id: int,
    caregiver_id: int,
    actor_name: str,
    db_path: str | None = None,
) -> bool:
    """Mark an alert as handled by its owning caregiver."""
    now_iso = to_iso(now_local())
    conn = get_db(db_path)
    try:
        cur = conn.execute(
            """
            UPDATE family_alert_logs
            SET alert_status = 'handled',
                acknowledged_by = COALESCE(acknowledged_by, ?),
                acknowledged_role = COALESCE(acknowledged_role, 'caregiver'),
                acknowledged_at = COALESCE(acknowledged_at, ?),
                handled_by = ?,
                handled_at = ?,
                next_escalation_at = NULL
            WHERE id = ? AND caregiver_id = ?
            """,
            (actor_name, now_iso, actor_name, now_iso, alert_id, caregiver_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def resolve_alerts_on_elder_confirm(
    reminder_log_id: int,
    elder_name: str,
    slot_label: str,
    db_path: str | None = None,
) -> None:
    """When an elderly user confirms late, stop escalation and mark open alerts handled."""
    now_iso = to_iso(now_local())
    conn = get_db(db_path)
    try:
        open_alerts = conn.execute(
            """
            SELECT id, caregiver_id FROM family_alert_logs
            WHERE reminder_log_id = ? AND alert_status IN ('pending', 'escalated')
            """,
            (reminder_log_id,),
        ).fetchall()
        if not open_alerts:
            return
        conn.execute(
            """
            UPDATE family_alert_logs
            SET alert_status = 'handled',
                handled_by = ?,
                handled_at = ?,
                next_escalation_at = NULL
            WHERE reminder_log_id = ? AND alert_status IN ('pending', 'escalated')
            """,
            (f"{elder_name} (confirmed medicine)", now_iso, reminder_log_id),
        )
        conn.commit()
    finally:
        conn.close()
       

    for a in open_alerts:
        send_push_to_caregiver(
            caregiver_id=a["caregiver_id"],
            title="MedicineMate Update",
            body=f"{elder_name} confirmed their {slot_label} medicine.",
            url="/dashboard",
            tag=f"mm-family-alert-{a['id']}",
            family_alert_id=a["id"],
            reminder_log_id=reminder_log_id,
            db_path=db_path,
        )
