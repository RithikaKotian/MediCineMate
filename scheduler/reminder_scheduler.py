"""APScheduler background jobs: reminder creation, Web Push, family alerts, escalation, and catch-up."""

import atexit
import logging
from datetime import timedelta
from apscheduler.schedulers.background import BackgroundScheduler

from config import combine_date_time, format_dt_display, from_iso, get_tz, now_local, to_iso
from database import get_db
from services.alert_service import (
    create_and_dispatch_family_alert,
    escalate_alert_to_next_contact,
    send_push_to_elder,
    send_optional_sms,
)
from services.analytics_service import get_slot_miss_probability
from services.voice_service import build_reminder_message

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None
_last_successful_run: str | None = None
_scheduler_running: bool = False


def get_scheduler_health() -> dict:
    """Return scheduler health info for monitoring."""
    running = bool(_scheduler and _scheduler.running and _scheduler_running)
    return {
        "status": "ok" if running else "starting",
        "scheduler_running": running,
        "last_successful_run": _last_successful_run,
    }


def _active_medicines_for_slot(conn, weekday_str: str, time_str: str) -> list[dict]:
    """Fetch active medicines matching HH:MM and weekday."""
    rows = conn.execute(
        """
        SELECT m.*, e.name AS elderly_name, e.caregiver_id, e.time_limit_minutes,
               e.snooze_minutes, e.escalation_delay_minutes, e.smart_early_reminder,
               e.language, e.token, e.repeat_interval_minutes, e.max_snoozes
        FROM medicines m
        JOIN elderly_users e ON e.id = m.elderly_user_id
        WHERE m.active = 1 AND m.scheduled_time = ?
        ORDER BY m.elderly_user_id, m.id
        """,
        (time_str,),
    ).fetchall()

    matched = []
    for r in rows:
        days = [d.strip() for d in (r["days_of_week"] or "").split(",") if d.strip() != ""]
        if weekday_str in days:
            matched.append(dict(r))
    return matched


def _group_by_elderly(med_rows: list[dict]) -> dict[int, list[dict]]:
    """Group medicine dicts by elderly_user_id."""
    grouped: dict[int, list[dict]] = {}
    for row in med_rows:
        grouped.setdefault(row["elderly_user_id"], []).append(row)
    return grouped


def _insert_reminder_log(
    conn,
    elderly_user_id: int,
    scheduled_date: str,
    scheduled_time: str,
    meds: list[dict],
    *,
    status: str = "pending",
    escalation_level: int = 0,
    late_catchup: bool = False,
    early_reminder_sent: int = 0,
    first_triggered_at: str | None = None,
) -> int | None:
    """Idempotently insert one grouped reminder_log row per (elderly_user_id, date, time)."""
    existing = conn.execute(
        """
        SELECT id FROM reminder_logs
        WHERE elderly_user_id = ? AND scheduled_date = ? AND scheduled_time = ?
        """,
        (elderly_user_id, scheduled_date, scheduled_time),
    ).fetchone()
    if existing:
        return None

    labels = []
    for m in meds:
        if m["label"] not in labels:
            labels.append(m["label"])
    label = labels[0] if labels else "Morning"
    med_names = ", ".join(m["name"] for m in meds)
    med_ids = ",".join(str(m["id"]) for m in meds)
    dosage_summary = ", ".join(f"{m['name']} ({m['dosage_info']})" for m in meds)
    now_iso_str = to_iso(now_local())

    cur = conn.execute(
        """
        INSERT INTO reminder_logs (
            elderly_user_id, scheduled_date, scheduled_time, label,
            medicine_names, medicine_ids, dosage_summary, status, snooze_count,
            snoozed_until, escalation_level, first_triggered_at, confirmed_at,
            late_catchup, early_reminder_sent, stock_deducted, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, NULL, ?, ?, 0, ?)
        """,
        (
            elderly_user_id,
            scheduled_date,
            scheduled_time,
            label,
            med_names,
            med_ids,
            dosage_summary,
            status,
            escalation_level,
            first_triggered_at or now_iso_str,
            1 if late_catchup else 0,
            int(early_reminder_sent),
            now_iso_str,
        ),
    )
    return cur.lastrowid


def _load_meds_info_for_log(
    conn, medicine_ids_str: str, fallback_names: str
) -> list[tuple[str, str | None, str | None]]:
    """Load (name, dosage_info, instruction) tuples for a reminder_log row."""
    med_ids = [int(x) for x in (medicine_ids_str or "").split(",") if x.strip().isdigit()]
    if med_ids:
        placeholders = ",".join("?" for _ in med_ids)
        rows = conn.execute(
            f"SELECT name, dosage_info, instruction FROM medicines WHERE id IN ({placeholders}) ORDER BY id",
            med_ids,
        ).fetchall()
        if rows:
            return [(r["name"], r["dosage_info"], r["instruction"]) for r in rows]
    return [(fallback_names, None, None)]


def step_create_reminders(db_path: str | None = None) -> None:
    """Create pending reminder_logs for active medicines matching the current minute."""
    now = now_local()
    today_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H:%M")
    weekday_str = str(now.weekday())

    conn = get_db(db_path)
    try:
        meds = _active_medicines_for_slot(conn, weekday_str, time_str)
        for elder_id, elder_meds in _group_by_elderly(meds).items():
            _insert_reminder_log(
                conn,
                elderly_user_id=elder_id,
                scheduled_date=today_str,
                scheduled_time=time_str,
                meds=elder_meds,
                first_triggered_at=to_iso(now),
            )
        conn.commit()
    finally:
        conn.close()


def step_smart_early_reminders(db_path: str | None = None) -> None:
    """Send a gentle 10-minute early notice for predicted high-risk slots without duplicating logs."""
    now = now_local()
    target_dt = now + timedelta(minutes=10)
    target_date = target_dt.strftime("%Y-%m-%d")
    target_time = target_dt.strftime("%H:%M")
    target_weekday = str(target_dt.weekday())

    conn = get_db(db_path)
    try:
        meds = _active_medicines_for_slot(conn, target_weekday, target_time)
        for elder_id, elder_meds in _group_by_elderly(meds).items():
            if not elder_meds[0]["smart_early_reminder"]:
                continue
            label = elder_meds[0]["label"]
            prob = get_slot_miss_probability(elder_id, label=label, db_path=db_path)
            if prob is not None and prob >= 0.50:
                new_id = _insert_reminder_log(
                    conn,
                    elderly_user_id=elder_id,
                    scheduled_date=target_date,
                    scheduled_time=target_time,
                    meds=elder_meds,
                    early_reminder_sent=1,
                    first_triggered_at=to_iso(target_dt),
                )
                conn.commit()
                if new_id:
                    early_msg = build_reminder_message(
                        elder_meds[0]["language"], label, [], is_early=True
                    )
                    send_push_to_elder(
                        elderly_user_id=elder_id,
                        title=f"MedicineMate: Upcoming {label} Medicine",
                        body=early_msg,
                        url=f"/elder/{elder_id}?token={elder_meds[0]['token']}",
                        tag=f"mm-early-{new_id}",
                        reminder_log_id=new_id,
                        db_path=db_path,
                    )
    finally:
        conn.close()


def step_dispatch_reminders(db_path: str | None = None) -> None:
    """Deliver active pending reminders via Web Push at scheduled time and repeat intervals."""
    now = now_local()
    now_iso_str = to_iso(now)

    conn = get_db(db_path)
    try:
        pending = conn.execute(
            """
            SELECT r.*, e.name AS elderly_name, e.language, e.token, e.phone, e.device_type,
                   e.time_limit_minutes, e.repeat_interval_minutes,
                   e.max_snoozes, e.snooze_minutes
            FROM reminder_logs r
            JOIN elderly_users e ON e.id = r.elderly_user_id
            WHERE r.status = 'pending'
            """
        ).fetchall()

        for row in pending:
            sched_dt = combine_date_time(row["scheduled_date"], row["scheduled_time"])
            if now < sched_dt:
                continue

            snoozed_dt = from_iso(row["snoozed_until"]) if row["snoozed_until"] else None
            if snoozed_dt and now < snoozed_dt:
                continue

            total_snooze_mins = int(row["snooze_count"]) * int(row["snooze_minutes"])
            deadline = sched_dt + timedelta(
                minutes=int(row["time_limit_minutes"]) + total_snooze_mins
            )
            if now >= deadline:
                continue

            repeat_mins = max(1, int(row["repeat_interval_minutes"] or 5))
            last_push_dt = (
                from_iso(row["last_push_sent_at"]) if row["last_push_sent_at"] else None
            )

            should_push = False
            if last_push_dt is None:
                should_push = True
            elif snoozed_dt and last_push_dt < snoozed_dt:
                should_push = True
            elif now >= last_push_dt + timedelta(minutes=repeat_mins):
                should_push = True

            # Basic phones receive one scheduled SMS instead of browser push reminders.
            if row["device_type"] == "basic_phone":
                if row["basic_sms_sent_at"] is None:
                    sms_body = (
                        f"MedicineMate reminder for {row['elderly_name']}: "
                        f"It is time for {row['medicine_names']} ({row['dosage_summary'] or 'follow prescribed dosage'}). "
                        f"Scheduled time: {row['scheduled_time']}."
                    )
                    sms_result = send_optional_sms(
                        row["phone"], sms_body,
                        recipient_type="elderly",
                        recipient_name=row["elderly_name"],
                        reminder_log_id=row["id"],
                        elderly_user_id=row["elderly_user_id"],
                        db_path=db_path,
                    )
                    conn.execute(
                        "UPDATE reminder_logs SET basic_sms_sent_at = ? WHERE id = ? AND basic_sms_sent_at IS NULL",
                        (now_iso_str, row["id"]),
                    )
                    conn.commit()
                    if not sms_result.get("attempted"):
                        logger.warning("Basic-phone SMS was not attempted for reminder %s: %s", row["id"], sms_result.get("detail"))
                continue

            if not should_push:
                continue

            if row["last_push_sent_at"] is None:
                cur = conn.execute(
                    """
                    UPDATE reminder_logs SET last_push_sent_at = ?
                    WHERE id = ? AND status = 'pending' AND last_push_sent_at IS NULL
                    """,
                    (now_iso_str, row["id"]),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE reminder_logs SET last_push_sent_at = ?
                    WHERE id = ? AND status = 'pending' AND last_push_sent_at = ?
                    """,
                    (now_iso_str, row["id"], row["last_push_sent_at"]),
                )
            conn.commit()
            if cur.rowcount > 0:
                meds_info = _load_meds_info_for_log(
                    conn, row["medicine_ids"], row["medicine_names"]
                )
                msg = build_reminder_message(
                    row["language"] or "en",
                    row["label"],
                    meds_info,
                    is_snooze=int(row["snooze_count"]) > 0,
                )
                send_push_to_elder(
                    elderly_user_id=row["elderly_user_id"],
                    title=f"MedicineMate: {row['label']} Medicine",
                    body=msg,
                    url=f"/elder/{row['elderly_user_id']}?token={row['token']}",
                    tag=f"mm-reminder-{row['id']}",
                    reminder_log_id=row["id"],
                    db_path=db_path,
                )
    finally:
        conn.close()


def step_process_family_alerts(db_path: str | None = None) -> None:
    """
    Trigger Smart Family Alerts when reminders exceed their confirmation window,
    and escalate unacknowledged alerts to backup contacts in priority order.
    """
    now = now_local()

    # 1. Create initial caregiver alerts for unconfirmed pending reminders past deadline
    conn = get_db(db_path)
    try:
        overdue = conn.execute(
            """
            SELECT r.*, e.name AS elderly_name, e.caregiver_id, e.time_limit_minutes,
                   e.snooze_minutes, e.escalation_delay_minutes
            FROM reminder_logs r
            JOIN elderly_users e ON e.id = r.elderly_user_id
            WHERE r.status = 'pending' AND r.escalation_level = 0
            """
        ).fetchall()

        to_alert = []
        for row in overdue:
            sched_dt = combine_date_time(row["scheduled_date"], row["scheduled_time"])
            total_snooze_mins = int(row["snooze_count"]) * int(row["snooze_minutes"])
            deadline = sched_dt + timedelta(
                minutes=int(row["time_limit_minutes"]) + total_snooze_mins
            )
            if now >= deadline:
                cur = conn.execute(
                    """
                    UPDATE reminder_logs
                    SET escalation_level = 1
                    WHERE id = ? AND status = 'pending' AND escalation_level = 0
                    """,
                    (row["id"],),
                )
                if cur.rowcount > 0:
                    to_alert.append(dict(row))
        conn.commit()
    finally:
        conn.close()

    for row in to_alert:
        msg = (
            f"{row['elderly_name']} has not confirmed their {row['label']} medicine "
            f"({row['medicine_names']}) scheduled at {row['scheduled_time']}."
        )
        create_and_dispatch_family_alert(
            elderly_user_id=row["elderly_user_id"],
            caregiver_id=row["caregiver_id"],
            alert_type="missed_reminder",
            message=msg,
            reminder_log_id=row["id"],
            escalation_delay_minutes=int(row["escalation_delay_minutes"] or 15),
            db_path=db_path,
        )

    # 2. Escalate unacknowledged alerts whose next_escalation_at has passed
    conn = get_db(db_path)
    try:
        open_alerts = conn.execute(
            """
            SELECT id, next_escalation_at
            FROM family_alert_logs
            WHERE alert_type = 'missed_reminder'
              AND alert_status IN ('pending', 'escalated')
              AND acknowledged_at IS NULL
              AND next_escalation_at IS NOT NULL
            """
        ).fetchall()
    finally:
        conn.close()

    for a in open_alerts:
        esc_dt = from_iso(a["next_escalation_at"])
        if esc_dt and now >= esc_dt:
            escalate_alert_to_next_contact(a["id"], db_path=db_path)


def step_check_offline_devices(db_path: str | None = None) -> None:
    """Alert caregiver if an elderly screen without push subscription goes offline."""
    now = now_local()
    weekday_str = str(now.weekday())
    cutoff = now - timedelta(minutes=15)

    conn = get_db(db_path)
    try:
        elders = conn.execute(
            """
            SELECT e.id, e.name, e.caregiver_id, e.last_seen, e.offline_alert_sent,
                   (SELECT COUNT(*) FROM push_subscriptions p
                    WHERE p.owner_type = 'elderly' AND p.elderly_user_id = e.id) AS push_count
            FROM elderly_users e
            WHERE e.last_seen IS NOT NULL AND e.offline_alert_sent = 0
            """
        ).fetchall()

        alerts_to_send = []
        for elder in elders:
            if int(elder["push_count"] or 0) > 0:
                continue
            last_seen_dt = from_iso(elder["last_seen"])
            if last_seen_dt is None or last_seen_dt >= cutoff:
                continue
            meds = conn.execute(
                "SELECT days_of_week FROM medicines WHERE elderly_user_id = ? AND active = 1",
                (elder["id"],),
            ).fetchall()
            if not any(weekday_str in (m["days_of_week"] or "").split(",") for m in meds):
                continue

            cur = conn.execute(
                """
                UPDATE elderly_users
                SET offline_alert_sent = 1
                WHERE id = ? AND offline_alert_sent = 0
                """,
                (elder["id"],),
            )
            if cur.rowcount > 0:
                alerts_to_send.append(dict(elder))
        conn.commit()
    finally:
        conn.close()

    for elder in alerts_to_send:
        msg = (
            f"{elder['name']}'s reminder screen appears offline "
            f"(last seen {format_dt_display(elder['last_seen'])})."
        )
        create_and_dispatch_family_alert(
            elderly_user_id=elder["id"],
            caregiver_id=elder["caregiver_id"],
            alert_type="device_offline",
            message=msg,
            reminder_log_id=None,
            db_path=db_path,
        )


def run_startup_catchup(db_path: str | None = None) -> None:
    """On app startup, safely catch up missed windows from the last 60 minutes without duplicates."""
    now = now_local()
    today_str = now.strftime("%Y-%m-%d")
    weekday_str = str(now.weekday())
    window_start = now - timedelta(minutes=60)

    conn = get_db(db_path)
    try:
        meds = conn.execute(
            """
            SELECT m.*, e.name AS elderly_name, e.caregiver_id,
                   e.time_limit_minutes, e.escalation_delay_minutes
            FROM medicines m
            JOIN elderly_users e ON e.id = m.elderly_user_id
            WHERE m.active = 1
            ORDER BY m.elderly_user_id, m.scheduled_time, m.id
            """
        ).fetchall()

        slots: dict[tuple[int, str], list[dict]] = {}
        for r in meds:
            days = [d.strip() for d in (r["days_of_week"] or "").split(",") if d.strip() != ""]
            if weekday_str not in days:
                continue
            sched_dt = combine_date_time(today_str, r["scheduled_time"])
            if window_start <= sched_dt < now:
                slots.setdefault((r["elderly_user_id"], r["scheduled_time"]), []).append(dict(r))

        catchup_alerts = []
        for (elder_id, time_str), slot_meds in slots.items():
            existing = conn.execute(
                """
                SELECT id FROM reminder_logs
                WHERE elderly_user_id = ? AND scheduled_date = ? AND scheduled_time = ?
                """,
                (elder_id, today_str, time_str),
            ).fetchone()
            if existing:
                continue

            sched_dt = combine_date_time(today_str, time_str)
            deadline = sched_dt + timedelta(minutes=int(slot_meds[0]["time_limit_minutes"]))
            within_window = now < deadline
            status = "pending" if within_window else "missed"
            esc_level = 0 if within_window else 1

            new_id = _insert_reminder_log(
                conn,
                elderly_user_id=elder_id,
                scheduled_date=today_str,
                scheduled_time=time_str,
                meds=slot_meds,
                status=status,
                escalation_level=esc_level,
                late_catchup=True,
                first_triggered_at=to_iso(now),
            )
            if new_id and not within_window:
                catchup_alerts.append((new_id, slot_meds))

        # Finalize older stuck pending logs from previous days or past escalation window
        stuck = conn.execute(
            """
            SELECT r.*, e.time_limit_minutes, e.snooze_minutes, e.escalation_delay_minutes
            FROM reminder_logs r
            JOIN elderly_users e ON e.id = r.elderly_user_id
            WHERE r.status = 'pending'
            """
        ).fetchall()
        for row in stuck:
            sched_dt = combine_date_time(row["scheduled_date"], row["scheduled_time"])
            total_snooze = int(row["snooze_count"]) * int(row["snooze_minutes"])
            final_deadline = sched_dt + timedelta(
                minutes=int(row["time_limit_minutes"])
                + total_snooze
                + int(row["escalation_delay_minutes"])
            )
            if row["scheduled_date"] < today_str or now >= final_deadline:
                conn.execute(
                    """
                    UPDATE reminder_logs
                    SET status = 'missed',
                        escalation_level = CASE WHEN escalation_level < 1 THEN 1 ELSE escalation_level END,
                        late_catchup = 1
                    WHERE id = ? AND status = 'pending'
                    """,
                    (row["id"],),
                )
        conn.commit()
    finally:
        conn.close()

    for log_id, slot_meds in catchup_alerts:
        first = slot_meds[0]
        med_names = ", ".join(m["name"] for m in slot_meds)
        msg = (
            f"Catch-up alert: {first['elderly_name']}'s {first['label']} medicine "
            f"({med_names}) at {first['scheduled_time']} was missed while server was offline."
        )
        create_and_dispatch_family_alert(
            elderly_user_id=first["elderly_user_id"],
            caregiver_id=first["caregiver_id"],
            alert_type="missed_reminder",
            message=msg,
            reminder_log_id=log_id,
            escalation_delay_minutes=int(first["escalation_delay_minutes"] or 15),
            db_path=db_path,
        )


def run_scheduler_tick(db_path: str | None = None) -> None:
    """Main 30-second scheduler cycle."""
    global _last_successful_run
    steps = [
        step_create_reminders,
        step_smart_early_reminders,
        step_dispatch_reminders,
        step_process_family_alerts,
        step_check_offline_devices,
    ]
    all_ok = True
    for fn in steps:
        try:
            fn(db_path=db_path)
        except Exception:
            all_ok = False
            logger.exception("Scheduler step %s failed", fn.__name__)

    if all_ok:
        _last_successful_run = to_iso(now_local())


def stop_scheduler() -> None:
    """Gracefully stop the background scheduler on shutdown."""
    global _scheduler, _scheduler_running
    if _scheduler is not None:
        try:
            if _scheduler.running:
                _scheduler.shutdown(wait=False)
        except Exception:
            pass
        _scheduler = None
    _scheduler_running = False


def start_scheduler() -> BackgroundScheduler:
    """Start APScheduler BackgroundScheduler once (idempotent) with graceful shutdown."""
    global _scheduler, _scheduler_running
    if _scheduler is not None and _scheduler.running:
        return _scheduler

    try:
        run_startup_catchup()
    except Exception:
        logger.exception("Startup catch-up failed")

    scheduler = BackgroundScheduler(timezone=get_tz())
    scheduler.add_job(
        run_scheduler_tick,
        trigger="interval",
        seconds=30,
        id="medicinemate_main_tick",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _scheduler = scheduler
    _scheduler_running = True
    atexit.register(stop_scheduler)

    try:
        run_scheduler_tick()
    except Exception:
        logger.exception("Initial scheduler tick failed")

    return scheduler
