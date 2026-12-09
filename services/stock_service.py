"""Medicine stock tracking, idempotent deduction, refill, and low-stock alert helpers."""

from config import now_local, to_iso
from database import get_db
from models.queries import calculate_med_days_left, is_low_stock
from services.alert_service import create_and_dispatch_family_alert


def record_stock_transaction(
    conn,
    medicine_id: int,
    elderly_user_id: int,
    transaction_type: str,
    quantity_change: int,
    stock_before: int,
    stock_after: int,
    note: str | None = None,
    reminder_log_id: int | None = None,
) -> None:
    """Insert an audit row into stock_transactions."""
    conn.execute(
        """
        INSERT INTO stock_transactions (
            medicine_id, elderly_user_id, reminder_log_id,
            transaction_type, quantity_change, stock_before, stock_after, note, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            medicine_id,
            elderly_user_id,
            reminder_log_id,
            transaction_type,
            quantity_change,
            stock_before,
            stock_after,
            note,
            to_iso(now_local()),
        ),
    )


def deduct_stock_on_confirm(
    elderly_user_id: int,
    reminder_log_id: int,
    medicine_ids_str: str,
    db_path: str | None = None,
) -> list[int]:
    """
    Atomically deduct configured dosage from stock upon confirmation.

    Prevents duplicate deductions using both reminder_logs.stock_deducted and
    the unique index on stock_transactions(medicine_id, reminder_log_id).
    Returns list of medicine IDs that triggered a new low-stock alert.
    """
    if not medicine_ids_str:
        return []
    med_ids = [int(x) for x in medicine_ids_str.split(",") if x.strip().isdigit()]
    if not med_ids:
        return []

    low_stock_triggers: list[tuple[int, str, int, float | None]] = []
    elder_name = ""
    caregiver_id = None

    conn = get_db(db_path)
    try:
        cur = conn.execute(
            """
            UPDATE reminder_logs
            SET stock_deducted = 1
            WHERE id = ? AND elderly_user_id = ? AND stock_deducted = 0
            """,
            (reminder_log_id, elderly_user_id),
        )
        if cur.rowcount == 0:
            conn.rollback()
            return []

        elder_row = conn.execute(
            "SELECT name, caregiver_id FROM elderly_users WHERE id = ?",
            (elderly_user_id,),
        ).fetchone()
        if elder_row:
            elder_name = elder_row["name"]
            caregiver_id = elder_row["caregiver_id"]

        for med_id in med_ids:
            med = conn.execute(
                "SELECT * FROM medicines WHERE id = ? AND elderly_user_id = ?",
                (med_id, elderly_user_id),
            ).fetchone()
            if not med or med["stock_count"] is None:
                continue

            existing_tx = conn.execute(
                """
                SELECT id FROM stock_transactions
                WHERE medicine_id = ? AND reminder_log_id = ? AND transaction_type = 'deduction'
                """,
                (med_id, reminder_log_id),
            ).fetchone()
            if existing_tx:
                continue

            before = int(med["stock_count"])
            per_dose = max(1, int(med["tablets_per_dose"] or 1))
            after = max(0, before - per_dose)
            actual_change = after - before

            conn.execute(
                "UPDATE medicines SET stock_count = ? WHERE id = ?",
                (after, med_id),
            )
            record_stock_transaction(
                conn,
                medicine_id=med_id,
                elderly_user_id=elderly_user_id,
                transaction_type="deduction",
                quantity_change=actual_change,
                stock_before=before,
                stock_after=after,
                note=f"Confirmed dose (-{per_dose})",
                reminder_log_id=reminder_log_id,
            )

            updated_med = dict(med)
            updated_med["stock_count"] = after
            if is_low_stock(updated_med) and not med["low_stock_alert_sent"]:
                conn.execute(
                    "UPDATE medicines SET low_stock_alert_sent = 1 WHERE id = ?",
                    (med_id,),
                )
                days_left = calculate_med_days_left(updated_med)
                low_stock_triggers.append((med_id, med["name"], after, days_left))

        conn.commit()
    finally:
        conn.close()

    triggered_ids: list[int] = []
    if caregiver_id is not None:
        for med_id, med_name, remaining, days_left in low_stock_triggers:
            days_txt = f" (~{days_left} days est.)" if days_left is not None else ""
            msg = f"Low stock: {med_name} for {elder_name} has {remaining} left{days_txt}."
            create_and_dispatch_family_alert(
                elderly_user_id=elderly_user_id,
                caregiver_id=caregiver_id,
                alert_type="low_stock",
                message=msg,
                reminder_log_id=None,
                db_path=db_path,
            )
            triggered_ids.append(med_id)

    return triggered_ids


def refill_medicine_stock(
    medicine_id: int,
    elderly_user_id: int,
    amount: int,
    note: str = "Manual refill",
    db_path: str | None = None,
) -> int | None:
    """Add stock to a medicine, reset low-stock warning flag, and record transaction."""
    conn = get_db(db_path)
    try:
        med = conn.execute(
            "SELECT id, stock_count FROM medicines WHERE id = ? AND elderly_user_id = ?",
            (medicine_id, elderly_user_id),
        ).fetchone()
        if not med:
            return None

        before = int(med["stock_count"] or 0)
        after = before + amount
        conn.execute(
            """
            UPDATE medicines
            SET stock_count = ?, low_stock_alert_sent = 0
            WHERE id = ? AND elderly_user_id = ?
            """,
            (after, medicine_id, elderly_user_id),
        )
        record_stock_transaction(
            conn,
            medicine_id=medicine_id,
            elderly_user_id=elderly_user_id,
            transaction_type="refill",
            quantity_change=amount,
            stock_before=before,
            stock_after=after,
            note=note,
        )
        conn.commit()
        return after
    finally:
        conn.close()
