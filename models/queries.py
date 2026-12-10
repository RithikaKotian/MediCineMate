"""Structured SQLite queries and domain helpers for MedicineMate 2.0."""

from datetime import timedelta
from config import format_dt_display, from_iso, minutes_ago_text, now_local
from database import get_db

DAY_LABELS = [
    ("0", "Mon"),
    ("1", "Tue"),
    ("2", "Wed"),
    ("3", "Thu"),
    ("4", "Fri"),
    ("5", "Sat"),
    ("6", "Sun"),
]
VALID_LABELS = ("Morning", "Afternoon", "Evening", "Night")




def compute_device_status(last_seen_iso: str | None, push_count: int = 0) -> dict:
    """Compute elderly device connection status cleanly for the UI."""
    dt = from_iso(last_seen_iso)
    is_online = dt is not None and (now_local() - dt) <= timedelta(minutes=2)
    is_connected = push_count > 0 or is_online
    return {
        "is_online": is_online,
        "is_connected": is_connected,
        "push_count": push_count,
        "status_label": "Device Connected" if is_connected else "Setup Required",
        "last_seen_display": (
            f"{format_dt_display(last_seen_iso)} ({minutes_ago_text(last_seen_iso)})"
            if dt is not None
            else "Not connected yet"
        ),
    }


def calculate_med_days_left(med_row) -> float | None:
    """Estimate days of stock remaining based on configured dosage and weekly frequency."""
    if med_row["stock_count"] is None:
        return None
    per_dose = max(1, int(med_row["tablets_per_dose"] or 1))
    days = [d.strip() for d in (med_row["days_of_week"] or "").split(",") if d.strip() != ""]
    doses_per_day = max(len(days) / 7.0, 1.0 / 7.0)
    daily_usage = per_dose * doses_per_day
    return round(int(med_row["stock_count"]) / daily_usage, 1)


def is_low_stock(med_row) -> bool:
    """Return True if stock is tracked and at or below the low-stock threshold."""
    if med_row["stock_count"] is None:
        return False
    threshold = int(med_row["low_stock_threshold"] or 5)
    return int(med_row["stock_count"]) <= threshold


def enrich_medicine_row(row) -> dict:
    """Attach computed display fields (days_text, days_left, is_low_stock) to a medicine row."""
    d = dict(row)
    days_list = [x.strip() for x in (d.get("days_of_week") or "").split(",") if x.strip() != ""]
    day_map = dict(DAY_LABELS)
    d["days_list"] = days_list
    d["days_text"] = "Every day" if len(days_list) == 7 else ", ".join(day_map.get(x, x) for x in days_list)
    d["days_left"] = calculate_med_days_left(d)
    d["is_low_stock"] = is_low_stock(d)
    return d


def get_owned_elder(elderly_user_id: int, caregiver_id: int, db_path: str | None = None) -> dict | None:
    """Return elderly user dict if owned by caregiver_id, else None."""
    conn = get_db(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM elderly_users WHERE id = ? AND caregiver_id = ?",
            (elderly_user_id, caregiver_id),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_elder_by_token(token: str | None, elderly_user_id: int | None = None, db_path: str | None = None) -> dict | None:
    """Verify an elderly user's secret device token."""
    if not token:
        return None
    conn = get_db(db_path)
    try:
        if elderly_user_id is not None:
            row = conn.execute(
                "SELECT * FROM elderly_users WHERE id = ? AND token = ?",
                (elderly_user_id, token.strip()),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM elderly_users WHERE token = ?",
                (token.strip(),),
            ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_owned_medicine(med_id: int, caregiver_id: int, db_path: str | None = None) -> dict | None:
    """Return medicine dict joined with elderly owner check."""
    conn = get_db(db_path)
    try:
        row = conn.execute(
            """
            SELECT m.*, e.name AS elderly_name, e.caregiver_id
            FROM medicines m
            JOIN elderly_users e ON e.id = m.elderly_user_id
            WHERE m.id = ? AND e.caregiver_id = ?
            """,
            (med_id, caregiver_id),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_next_upcoming_medicine(conn, elderly_user_id: int, now_dt) -> dict | None:
    """Find the next scheduled active medicine today (or next active day) for the elderly idle screen."""
    rows = conn.execute(
        """
        SELECT id, name, label, scheduled_time, dosage_info, instruction, days_of_week
        FROM medicines
        WHERE elderly_user_id = ? AND active = 1
        ORDER BY scheduled_time ASC, id ASC
        """,
        (elderly_user_id,),
    ).fetchall()
    if not rows:
        return None

    now_hhmm = now_dt.strftime("%H:%M")
    today_wd = str(now_dt.weekday())

    # Check today remaining slots first
    for r in rows:
        days = [d.strip() for d in (r["days_of_week"] or "").split(",") if d.strip() != ""]
        if today_wd in days and r["scheduled_time"] >= now_hhmm:
            return dict(r)

    # Check upcoming days (1..7 days ahead)
    for offset in range(1, 8):
        wd = str((now_dt.weekday() + offset) % 7)
        for r in rows:
            days = [d.strip() for d in (r["days_of_week"] or "").split(",") if d.strip() != ""]
            if wd in days:
                item = dict(r)
                item["is_tomorrow_or_later"] = True
                return item
    return None
