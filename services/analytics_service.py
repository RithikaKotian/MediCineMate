"""Pandas analytics, adherence trends, and lightweight Decision Tree miss-risk prediction."""

from datetime import datetime, timedelta
import pandas as pd
from sklearn.tree import DecisionTreeClassifier

from config import now_local
from database import get_db

SLOTS = ["Morning", "Afternoon", "Evening", "Night"]
SLOT_TO_CODE = {"Morning": 0, "Afternoon": 1, "Evening": 2, "Night": 3}
DEFAULT_SLOT_HOURS = {"Morning": 8, "Afternoon": 13, "Evening": 18, "Night": 21}
DAY_NAMES = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]


_MODEL_CACHE: dict[int, dict] = {}


def invalidate_model_cache(elderly_user_id: int | None = None) -> None:
    """Clear cached Decision Tree prediction results."""
    if elderly_user_id is None:
        _MODEL_CACHE.clear()
    else:
        _MODEL_CACHE.pop(elderly_user_id, None)


def _load_completed_df(elderly_user_id: int, db_path: str | None = None) -> pd.DataFrame:
    """Load completed reminder_logs (confirmed or missed) for an elderly user."""
    conn = get_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT scheduled_date, scheduled_time, label, medicine_names,
                   status, snooze_count, escalation_level
            FROM reminder_logs
            WHERE elderly_user_id = ? AND status IN ('confirmed', 'missed')
            ORDER BY scheduled_date ASC, scheduled_time ASC
            """,
            (elderly_user_id,),
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame([dict(r) for r in rows])
    df["is_missed"] = (df["status"] == "missed").astype(int)
    df["hour_of_day"] = df["scheduled_time"].apply(
        lambda t: int(str(t).split(":")[0]) if ":" in str(t) else 8
    )
    df["day_of_week"] = df["scheduled_date"].apply(
        lambda d: datetime.strptime(d, "%Y-%m-%d").weekday()
    )
    df["day_name"] = df["day_of_week"].apply(lambda idx: DAY_NAMES[idx])
    df["slot_code"] = df["label"].map(SLOT_TO_CODE).fillna(0).astype(int)
    return df


def _get_slot_representative_hours(
    elderly_user_id: int, df: pd.DataFrame, db_path: str | None = None
) -> dict[str, int]:
    """Determine representative hour per time slot from active schedules or history."""
    hours = dict(DEFAULT_SLOT_HOURS)
    if not df.empty:
        for slot in SLOTS:
            sub = df[df["label"] == slot]
            if not sub.empty:
                hours[slot] = int(round(sub["hour_of_day"].mean()))

    conn = get_db(db_path)
    try:
        meds = conn.execute(
            "SELECT label, scheduled_time FROM medicines WHERE elderly_user_id = ? AND active = 1",
            (elderly_user_id,),
        ).fetchall()
        for m in meds:
            if m["label"] in hours and ":" in (m["scheduled_time"] or ""):
                hours[m["label"]] = int(m["scheduled_time"].split(":")[0])
    finally:
        conn.close()
    return hours


def get_ml_predictions(
    elderly_user_id: int,
    df: pd.DataFrame | None = None,
    weekday_override: int | None = None,
    db_path: str | None = None,
) -> dict:
    """Train or return today's cached DecisionTreeClassifier miss-risk prediction (>=30 records)."""
    today_str = now_local().strftime("%Y-%m-%d")
    target_weekday = (
        weekday_override if weekday_override is not None else now_local().weekday()
    )

    cached = _MODEL_CACHE.get(elderly_user_id)
    if cached and cached["date"] == today_str and weekday_override is None:
        return cached["result"]

    if df is None:
        df = _load_completed_df(elderly_user_id, db_path=db_path)

    total_records = len(df)
    if total_records < 30:
        return {
            "available": False,
            "completed_count": total_records,
            "required_count": 30,
            "message": "At least 30 completed reminders are needed for pattern prediction.",
            "slot_probabilities": {},
            "highest_risk_slot": None,
            "highest_risk_probability": 0.0,
        }

    features = df[["hour_of_day", "day_of_week", "slot_code"]]
    target = df["is_missed"]

    clf = DecisionTreeClassifier(max_depth=3, random_state=42)
    clf.fit(features, target)

    rep_hours = _get_slot_representative_hours(elderly_user_id, df, db_path=db_path)
    classes = list(clf.classes_)

    slot_probs: dict[str, float] = {}
    for slot in SLOTS:
        row_df = pd.DataFrame(
            [
                {
                    "hour_of_day": rep_hours[slot],
                    "day_of_week": target_weekday,
                    "slot_code": SLOT_TO_CODE[slot],
                }
            ]
        )
        probs = clf.predict_proba(row_df)[0]
        miss_prob = float(probs[classes.index(1)]) if 1 in classes else 0.0
        slot_probs[slot] = round(miss_prob * 100, 1)

    highest_slot = max(slot_probs, key=lambda s: slot_probs[s])
    result = {
        "available": True,
        "completed_count": total_records,
        "required_count": 30,
        "message": "Based on historical reminder patterns.",
        "slot_probabilities": slot_probs,
        "highest_risk_slot": highest_slot,
        "highest_risk_probability": slot_probs[highest_slot],
        "trained_date": today_str,
    }

    if weekday_override is None:
        _MODEL_CACHE[elderly_user_id] = {"date": today_str, "result": result}

    return result


def get_slot_miss_probability(
    elderly_user_id: int, label: str, db_path: str | None = None
) -> float | None:
    """Return predicted miss probability (0.0 to 1.0) for a slot, or None if unavailable."""
    ml_res = get_ml_predictions(elderly_user_id, db_path=db_path)
    if not ml_res.get("available"):
        return None
    pct = ml_res["slot_probabilities"].get(label)
    return (pct / 100.0) if pct is not None else None


def analyze_elderly_history(elderly_user_id: int, db_path: str | None = None) -> dict:
    """Compute real database statistics, weekly trends, slot/day breakdowns, and patterns."""
    conn = get_db(db_path)
    try:
        elder = conn.execute(
            "SELECT id, name, smart_early_reminder FROM elderly_users WHERE id = ?",
            (elderly_user_id,),
        ).fetchone()
    finally:
        conn.close()

    smart_enabled = bool(elder["smart_early_reminder"]) if elder else False
    df = _load_completed_df(elderly_user_id, db_path=db_path)

    if df.empty:
        return {
            "has_data": False,
            "summary": {
                "total": 0,
                "confirmed": 0,
                "missed": 0,
                "missed_rate": 0.0,
                "confirmation_rate": 0.0,
                "avg_snooze": 0.0,
                "escalated_count": 0,
            },
            "by_slot": [],
            "by_day": [],
            "weekly_trend": [],
            "recurring_patterns": [],
            "ml": get_ml_predictions(elderly_user_id, df=df, db_path=db_path),
            "suggestions": [
                "No completed reminders yet. Insights will appear once reminders are confirmed or missed."
            ],
        }

    total = int(len(df))
    confirmed = int((df["status"] == "confirmed").sum())
    missed = int((df["status"] == "missed").sum())
    missed_rate = round((missed / total) * 100, 1) if total else 0.0
    conf_rate = round((confirmed / total) * 100, 1) if total else 0.0
    avg_snooze = round(float(df["snooze_count"].mean()), 2)
    escalated_count = int((df["escalation_level"] >= 1).sum())

    by_slot = []
    recurring_patterns = []
    flagged_slots = []

    for slot in SLOTS:
        sub = df[df["label"] == slot]
        cnt = int(len(sub))
        if cnt == 0:
            by_slot.append(
                {"slot": slot, "total": 0, "confirmed": 0, "missed": 0, "missed_rate": 0.0}
            )
            continue
        m_cnt = int(sub["is_missed"].sum())
        c_cnt = cnt - m_cnt
        rate = round((m_cnt / cnt) * 100, 1)
        by_slot.append(
            {
                "slot": slot,
                "total": cnt,
                "confirmed": c_cnt,
                "missed": m_cnt,
                "missed_rate": rate,
            }
        )
        if cnt >= 5 and rate >= 40.0:
            recent = sub.tail(10)
            recent_n = int(len(recent))
            recent_missed = int(recent["is_missed"].sum())
            msg = (
                f"{slot} reminders were missed {recent_missed} of the last {recent_n} times "
                f"({rate}% missed overall)."
            )
            recurring_patterns.append({"slot": slot, "missed_rate": rate, "message": msg})
            flagged_slots.append(slot)

    by_day = []
    for day in DAY_NAMES:
        sub = df[df["day_name"] == day]
        cnt = int(len(sub))
        m_cnt = int(sub["is_missed"].sum()) if cnt else 0
        rate = round((m_cnt / cnt) * 100, 1) if cnt else 0.0
        by_day.append(
            {
                "day": day,
                "total": cnt,
                "confirmed": cnt - m_cnt,
                "missed": m_cnt,
                "missed_rate": rate,
            }
        )

    # Weekly / 14-day trend from actual records
    today_dt = now_local().date()
    weekly_trend = []
    for offset in range(13, -1, -1):
        d_str = (today_dt - timedelta(days=offset)).strftime("%Y-%m-%d")
        sub = df[df["scheduled_date"] == d_str]
        c_cnt = int((sub["status"] == "confirmed").sum()) if not sub.empty else 0
        m_cnt = int((sub["status"] == "missed").sum()) if not sub.empty else 0
        weekly_trend.append(
            {
                "date": d_str,
                "label": datetime.strptime(d_str, "%Y-%m-%d").strftime("%d %b"),
                "confirmed": c_cnt,
                "missed": m_cnt,
            }
        )

    ml = get_ml_predictions(elderly_user_id, df=df, db_path=db_path)

    suggestions = []
    target_slots = set(flagged_slots)
    if ml.get("available") and ml.get("highest_risk_probability", 0) >= 50.0:
        target_slots.add(ml["highest_risk_slot"])

    for slot in SLOTS:
        if slot in target_slots:
            slot_lower = slot.lower()
            suggestions.append(
                f"{slot} reminders have a higher miss rate — consider a routine check-in around {slot_lower} time."
            )
            if smart_enabled:
                suggestions.append(f"Smart Early Reminder is active for {slot_lower} reminders.")
            else:
                suggestions.append(
                    f"Consider enabling Smart Early Reminder in {elder['name']}'s profile."
                )

    if not suggestions:
        suggestions.append("Consistent adherence observed. Continue regular monitoring.")

    return {
        "has_data": True,
        "summary": {
            "total": total,
            "confirmed": confirmed,
            "missed": missed,
            "missed_rate": missed_rate,
            "confirmation_rate": conf_rate,
            "avg_snooze": avg_snooze,
            "escalated_count": escalated_count,
        },
        "by_slot": by_slot,
        "by_day": by_day,
        "weekly_trend": weekly_trend,
        "recurring_patterns": recurring_patterns,
        "ml": ml,
        "suggestions": suggestions,
    }
