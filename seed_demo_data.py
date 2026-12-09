"""Seed realistic demo data for MedicineMate 2.0 (English & Kannada profiles, 60-day history, alerts, stock)."""

import random
import secrets
from datetime import timedelta
from werkzeug.security import generate_password_hash

from config import combine_date_time, now_local, to_iso
from database import get_db, init_db
from services.analytics_service import invalidate_model_cache
from services.stock_service import record_stock_transaction


def seed_demo(db_path: str | None = None) -> dict:
    """Populate demo caregiver, elderly members, medicines, backup contacts, history, and sample alert."""
    init_db(db_path)
    rng = random.Random(42)
    now = now_local()
    now_str = to_iso(now)

    conn = get_db(db_path)
    try:
        demo_email = "demo@medicinemate.local"
        cg = conn.execute(
            "SELECT id FROM caregivers WHERE email = ?", (demo_email,)
        ).fetchone()
        if cg:
            caregiver_id = cg["id"]
        else:
            cur = conn.execute(
                """
                INSERT INTO caregivers (name, email, password_hash, phone, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    "Ramesh Kumar",
                    demo_email,
                    generate_password_hash("DemoPass123!"),
                    "+919876543210",
                    now_str,
                    now_str,
                ),
            )
            caregiver_id = cur.lastrowid

        # Reset demo elders if re-seeding
        for elder_name in ("Lakshmi Devi", "Venkatesh Rao"):
            existing = conn.execute(
                "SELECT id FROM elderly_users WHERE caregiver_id = ? AND name = ?",
                (caregiver_id, elder_name),
            ).fetchone()
            if existing:
                conn.execute("DELETE FROM elderly_users WHERE id = ?", (existing["id"],))

        # 1. Primary Demo Elder (English)
        cur = conn.execute(
            """
            INSERT INTO elderly_users (
                caregiver_id, name, age, phone, language, notes,
                time_limit_minutes, repeat_interval_minutes, max_snoozes,
                snooze_minutes, escalation_delay_minutes, smart_early_reminder,
                token, last_seen, offline_alert_sent, created_at
            ) VALUES (?, 'Lakshmi Devi', 74, '+919876543211', 'en', 'Takes tablets with warm water',
                      15, 5, 2, 10, 15, 1, ?, ?, 0, ?)
            """,
            (caregiver_id, secrets.token_urlsafe(24), to_iso(now - timedelta(seconds=30)), now_str),
        )
        lakshmi_id = cur.lastrowid

        # 2. Second Demo Elder (Kannada)
        cur2 = conn.execute(
            """
            INSERT INTO elderly_users (
                caregiver_id, name, age, phone, language, notes,
                time_limit_minutes, repeat_interval_minutes, max_snoozes,
                snooze_minutes, escalation_delay_minutes, smart_early_reminder,
                token, last_seen, offline_alert_sent, created_at
            ) VALUES (?, 'Venkatesh Rao', 78, '+919876543214', 'kn', 'Kannada voice reminders',
                      15, 5, 2, 10, 15, 0, ?, NULL, 0, ?)
            """,
            (caregiver_id, secrets.token_urlsafe(24), now_str),
        )
        venkatesh_id = cur2.lastrowid

        # Backup Contacts
        conn.execute(
            """
            INSERT INTO backup_contacts (elderly_user_id, name, relationship, phone, priority, created_at)
            VALUES (?, 'Anitha Sharma', 'Daughter', '+919876543212', 1, ?)
            """,
            (lakshmi_id, now_str),
        )
        conn.execute(
            """
            INSERT INTO backup_contacts (elderly_user_id, name, relationship, phone, priority, created_at)
            VALUES (?, 'Suresh Rao', 'Neighbor', '+919876543213', 2, ?)
            """,
            (lakshmi_id, now_str),
        )
        conn.execute(
            """
            INSERT INTO backup_contacts (elderly_user_id, name, relationship, phone, priority, created_at)
            VALUES (?, 'Kavitha Rao', 'Daughter', '+919876543215', 1, ?)
            """,
            (venkatesh_id, now_str),
        )

        # Medicines for Lakshmi Devi
        lakshmi_meds = [
            ("Metformin 500mg", "Morning", "08:00", "1 tablet", 1, "after breakfast", 18, 5),
            ("Amlodipine 5mg", "Afternoon", "13:30", "1 tablet", 1, "after lunch", 24, 5),
            ("Atorvastatin 10mg", "Evening", "18:30", "1 tablet", 1, "after evening tea", 3, 5),
            ("Calcium + D3", "Night", "21:30", "1 tablet", 1, "before sleep", 15, 5),
        ]
        med_ids_by_slot: dict[str, int] = {}
        for name, label, tod, dosage_info, per_dose, inst, stock, threshold in lakshmi_meds:
            m_cur = conn.execute(
                """
                INSERT INTO medicines (
                    elderly_user_id, name, label, scheduled_time, dosage_info,
                    tablets_per_dose, instruction, days_of_week, active,
                    stock_count, low_stock_threshold, low_stock_alert_sent, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '0,1,2,3,4,5,6', 1, ?, ?, ?, ?)
                """,
                (
                    lakshmi_id,
                    name,
                    label,
                    tod,
                    dosage_info,
                    per_dose,
                    inst,
                    stock,
                    threshold,
                    1 if stock <= threshold else 0,
                    now_str,
                ),
            )
            med_id = m_cur.lastrowid
            med_ids_by_slot[label] = med_id
            record_stock_transaction(
                conn,
                medicine_id=med_id,
                elderly_user_id=lakshmi_id,
                transaction_type="initial",
                quantity_change=stock,
                stock_before=0,
                stock_after=stock,
                note="Demo initial stock",
            )

        # Medicines for Venkatesh Rao (Kannada)
        conn.execute(
            """
            INSERT INTO medicines (
                elderly_user_id, name, label, scheduled_time, dosage_info,
                tablets_per_dose, instruction, days_of_week, active,
                stock_count, low_stock_threshold, low_stock_alert_sent, created_at
            ) VALUES (?, 'Aspirin 75mg', 'Morning', '08:30', '1 tablet', 1, 'after breakfast', '0,1,2,3,4,5,6', 1, 20, 5, 0, ?)
            """,
            (venkatesh_id, now_str),
        )

        # 60 days of realistic reminder history for Lakshmi Devi
        slot_miss_rates = {
            "Morning": 0.08,
            "Afternoon": 0.14,
            "Evening": 0.60,
            "Night": 0.22,
        }
        total_logs = 0
        for days_back in range(60, 0, -1):
            day_dt = now - timedelta(days=days_back)
            date_str = day_dt.strftime("%Y-%m-%d")

            for name, label, tod, dosage_info, _per_dose, _inst, _stock, _thr in lakshmi_meds:
                med_id = med_ids_by_slot[label]
                sched_dt = combine_date_time(date_str, tod)
                miss_prob = slot_miss_rates[label]
                if label == "Evening" and day_dt.weekday() in (5, 6):
                    miss_prob = 0.75

                is_missed = rng.random() < miss_prob
                if is_missed:
                    snooze_count = rng.choice([0, 1, 2])
                    esc_level = 2
                    status = "missed"
                    confirmed_at = None
                    delivery_res = "Escalated to family"
                else:
                    snooze_count = rng.choices([0, 1, 2], weights=[0.72, 0.20, 0.08])[0]
                    late_confirm = rng.random() < 0.10
                    esc_level = 1 if late_confirm else 0
                    delay_mins = (
                        rng.randint(16, 25)
                        if late_confirm
                        else rng.randint(1, 10) + snooze_count * 10
                    )
                    status = "confirmed"
                    confirmed_at = to_iso(sched_dt + timedelta(minutes=delay_mins))
                    delivery_res = "Confirmed on elderly screen"

                conn.execute(
                    """
                    INSERT INTO reminder_logs (
                        elderly_user_id, scheduled_date, scheduled_time, label,
                        medicine_names, medicine_ids, dosage_summary, status, snooze_count,
                        snoozed_until, escalation_level, first_triggered_at, confirmed_at,
                        confirmation_source, late_catchup, early_reminder_sent,
                        last_delivery_result, stock_deducted, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 0, 0, ?, 1, ?)
                    """,
                    (
                        lakshmi_id,
                        date_str,
                        tod,
                        label,
                        name,
                        str(med_id),
                        f"{name} ({dosage_info})",
                        status,
                        snooze_count,
                        esc_level,
                        to_iso(sched_dt),
                        confirmed_at,
                        "elder_screen" if status == "confirmed" else None,
                        delivery_res,
                        to_iso(sched_dt),
                    ),
                )
                total_logs += 1

        # Add one today morning confirmed log + one pending family alert for demo visibility
        today_str = now.strftime("%Y-%m-%d")
        conn.execute(
            """
            INSERT OR IGNORE INTO reminder_logs (
                elderly_user_id, scheduled_date, scheduled_time, label,
                medicine_names, medicine_ids, dosage_summary, status, snooze_count,
                escalation_level, first_triggered_at, confirmed_at, confirmation_source,
                stock_deducted, created_at
            ) VALUES (?, ?, '08:00', 'Morning', 'Metformin 500mg', ?, 'Metformin 500mg (1 tablet)',
                      'confirmed', 0, 0, ?, ?, 'elder_screen', 1, ?)
            """,
            (
                lakshmi_id,
                today_str,
                str(med_ids_by_slot["Morning"]),
                now_str,
                now_str,
                now_str,
            ),
        )

        # Sample pending family alert for demonstration
        alert_log_cur = conn.execute(
            """
            INSERT OR IGNORE INTO reminder_logs (
                elderly_user_id, scheduled_date, scheduled_time, label,
                medicine_names, medicine_ids, dosage_summary, status, snooze_count,
                escalation_level, first_triggered_at, stock_deducted, created_at
            ) VALUES (?, ?, '13:30', 'Afternoon', 'Amlodipine 5mg', ?, 'Amlodipine 5mg (1 tablet)',
                      'pending', 0, 1, ?, 0, ?)
            """,
            (
                lakshmi_id,
                today_str,
                str(med_ids_by_slot["Afternoon"]),
                now_str,
                now_str,
            ),
        )
        sample_rem_id = alert_log_cur.lastrowid
        if sample_rem_id:
            conn.execute(
                """
                INSERT INTO family_alert_logs (
                    reminder_log_id, elderly_user_id, caregiver_id, alert_type,
                    alert_status, current_tier, next_escalation_at, message,
                    delivery_channel, delivery_status, delivery_detail, ack_token, created_at
                ) VALUES (?, ?, ?, 'missed_reminder', 'pending', 0, ?, ?, 'dashboard', 'no_subscription',
                          'Shown on caregiver dashboard', ?, ?)
                """,
                (
                    sample_rem_id,
                    lakshmi_id,
                    caregiver_id,
                    to_iso(now + timedelta(minutes=15)),
                    "Lakshmi Devi has not confirmed their Afternoon medicine (Amlodipine 5mg) scheduled at 13:30.",
                    secrets.token_urlsafe(24),
                    now_str,
                ),
            )

        conn.commit()
    finally:
        conn.close()

    invalidate_model_cache()
    return {
        "caregiver_email": demo_email,
        "caregiver_password": "DemoPass123!",
        "lakshmi_id": lakshmi_id,
        "venkatesh_id": venkatesh_id,
        "logs_created": total_logs,
    }


if __name__ == "__main__":
    summary = seed_demo()
    print("MedicineMate 2.0 demo data seeded:")
    print(f"  Login   : {summary['caregiver_email']} / {summary['caregiver_password']}")
    print(f"  Members : Lakshmi Devi (ID {summary['lakshmi_id']}), Venkatesh Rao (ID {summary['venkatesh_id']})")
    print(f"  History : {summary['logs_created']} logs over 60 days")
