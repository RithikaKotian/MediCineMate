"""SQLite database connection, WAL mode, schema initialization, and migrations."""

import sqlite3
from contextlib import contextmanager
from config import Config


def get_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open a SQLite connection with WAL mode, foreign keys, and Row factory."""
    path = db_path or Config.DATABASE_PATH
    conn = sqlite3.connect(path, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


@contextmanager
def db_transaction(db_path: str | None = None):
    """Context manager yielding a SQLite connection wrapped in a transaction."""
    conn = get_db(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS caregivers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    phone TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS elderly_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    caregiver_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    age INTEGER,
    phone TEXT,
    device_type TEXT NOT NULL DEFAULT 'smartphone' CHECK (device_type IN ('smartphone', 'basic_phone')),
    language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'kn')),
    notes TEXT,
    time_limit_minutes INTEGER NOT NULL DEFAULT 15,
    repeat_interval_minutes INTEGER NOT NULL DEFAULT 5,
    max_snoozes INTEGER NOT NULL DEFAULT 2,
    snooze_minutes INTEGER NOT NULL DEFAULT 10,
    escalation_delay_minutes INTEGER NOT NULL DEFAULT 15,
    smart_early_reminder INTEGER NOT NULL DEFAULT 0,
    token TEXT NOT NULL UNIQUE,
    last_seen TEXT,
    offline_alert_sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (caregiver_id) REFERENCES caregivers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS backup_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    elderly_user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    relationship TEXT,
    phone TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    FOREIGN KEY (elderly_user_id) REFERENCES elderly_users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_type TEXT NOT NULL CHECK (owner_type IN ('elderly', 'caregiver')),
    elderly_user_id INTEGER,
    caregiver_id INTEGER,
    device_label TEXT,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    CHECK (
        (owner_type = 'elderly' AND elderly_user_id IS NOT NULL AND caregiver_id IS NULL)
        OR
        (owner_type = 'caregiver' AND caregiver_id IS NOT NULL AND elderly_user_id IS NULL)
    ),
    FOREIGN KEY (elderly_user_id) REFERENCES elderly_users(id) ON DELETE CASCADE,
    FOREIGN KEY (caregiver_id) REFERENCES caregivers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS medicines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    elderly_user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    label TEXT NOT NULL CHECK (label IN ('Morning', 'Afternoon', 'Evening', 'Night')),
    scheduled_time TEXT NOT NULL,
    dosage_info TEXT NOT NULL DEFAULT '1 tablet',
    tablets_per_dose INTEGER NOT NULL DEFAULT 1,
    instruction TEXT,
    days_of_week TEXT NOT NULL DEFAULT '0,1,2,3,4,5,6',
    active INTEGER NOT NULL DEFAULT 1,
    stock_count INTEGER,
    low_stock_threshold INTEGER NOT NULL DEFAULT 5,
    low_stock_alert_sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (elderly_user_id) REFERENCES elderly_users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS reminder_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    elderly_user_id INTEGER NOT NULL,
    scheduled_date TEXT NOT NULL,
    scheduled_time TEXT NOT NULL,
    label TEXT NOT NULL,
    medicine_names TEXT NOT NULL,
    medicine_ids TEXT NOT NULL,
    dosage_summary TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'confirmed', 'missed')),
    snooze_count INTEGER NOT NULL DEFAULT 0,
    snoozed_until TEXT,
    escalation_level INTEGER NOT NULL DEFAULT 0,
    first_triggered_at TEXT NOT NULL,
    confirmed_at TEXT,
    confirmation_source TEXT,
    late_catchup INTEGER NOT NULL DEFAULT 0,
    early_reminder_sent INTEGER NOT NULL DEFAULT 0,
    last_push_sent_at TEXT,
    basic_sms_sent_at TEXT,
    last_delivery_result TEXT,
    stock_deducted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (elderly_user_id, scheduled_date, scheduled_time),
    FOREIGN KEY (elderly_user_id) REFERENCES elderly_users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS family_alert_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reminder_log_id INTEGER,
    elderly_user_id INTEGER NOT NULL,
    caregiver_id INTEGER NOT NULL,
    alert_type TEXT NOT NULL CHECK (alert_type IN ('missed_reminder', 'low_stock', 'device_offline')),
    alert_status TEXT NOT NULL DEFAULT 'pending' CHECK (alert_status IN ('pending', 'acknowledged', 'escalated', 'handled')),
    current_tier INTEGER NOT NULL DEFAULT 0,
    next_escalation_at TEXT,
    message TEXT NOT NULL,
    delivery_channel TEXT NOT NULL DEFAULT 'dashboard',
    delivery_status TEXT NOT NULL DEFAULT 'pending' CHECK (delivery_status IN ('pending', 'delivered', 'no_subscription', 'failed')),
    delivery_detail TEXT,
    delivered_at TEXT,
    acknowledged_by TEXT,
    acknowledged_role TEXT,
    acknowledged_at TEXT,
    handled_by TEXT,
    handled_at TEXT,
    notified_contact_ids TEXT NOT NULL DEFAULT '',
    ack_token TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    FOREIGN KEY (reminder_log_id) REFERENCES reminder_logs(id) ON DELETE CASCADE,
    FOREIGN KEY (elderly_user_id) REFERENCES elderly_users(id) ON DELETE CASCADE,
    FOREIGN KEY (caregiver_id) REFERENCES caregivers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS notification_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    family_alert_id INTEGER,
    reminder_log_id INTEGER,
    elderly_user_id INTEGER,
    caregiver_id INTEGER,
    recipient_type TEXT NOT NULL CHECK (recipient_type IN ('elderly', 'caregiver', 'backup_contact')),
    recipient_name TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('push', 'sms')),
    success INTEGER NOT NULL,
    status_label TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (family_alert_id) REFERENCES family_alert_logs(id) ON DELETE CASCADE,
    FOREIGN KEY (reminder_log_id) REFERENCES reminder_logs(id) ON DELETE CASCADE,
    FOREIGN KEY (elderly_user_id) REFERENCES elderly_users(id) ON DELETE CASCADE,
    FOREIGN KEY (caregiver_id) REFERENCES caregivers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS stock_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    medicine_id INTEGER NOT NULL,
    elderly_user_id INTEGER NOT NULL,
    reminder_log_id INTEGER,
    transaction_type TEXT NOT NULL CHECK (transaction_type IN ('initial', 'deduction', 'refill', 'adjustment')),
    quantity_change INTEGER NOT NULL,
    stock_before INTEGER NOT NULL,
    stock_after INTEGER NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (medicine_id) REFERENCES medicines(id) ON DELETE CASCADE,
    FOREIGN KEY (elderly_user_id) REFERENCES elderly_users(id) ON DELETE CASCADE,
    FOREIGN KEY (reminder_log_id) REFERENCES reminder_logs(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_elderly_caregiver
    ON elderly_users (caregiver_id);
CREATE INDEX IF NOT EXISTS idx_medicines_elder_active
    ON medicines (elderly_user_id, active);
CREATE INDEX IF NOT EXISTS idx_backup_contacts_elder
    ON backup_contacts (elderly_user_id, priority);
CREATE INDEX IF NOT EXISTS idx_push_subs_elder
    ON push_subscriptions (owner_type, elderly_user_id);
CREATE INDEX IF NOT EXISTS idx_push_subs_caregiver
    ON push_subscriptions (owner_type, caregiver_id);
CREATE INDEX IF NOT EXISTS idx_reminder_logs_elder_date
    ON reminder_logs (elderly_user_id, scheduled_date, scheduled_time);
CREATE INDEX IF NOT EXISTS idx_reminder_logs_status
    ON reminder_logs (status);
CREATE INDEX IF NOT EXISTS idx_family_alerts_caregiver_status
    ON family_alert_logs (caregiver_id, alert_status);
CREATE INDEX IF NOT EXISTS idx_family_alerts_reminder
    ON family_alert_logs (reminder_log_id, alert_type);
CREATE UNIQUE INDEX IF NOT EXISTS idx_stock_tx_unique_deduction
    ON stock_transactions (medicine_id, reminder_log_id)
    WHERE reminder_log_id IS NOT NULL AND transaction_type = 'deduction';
CREATE INDEX IF NOT EXISTS idx_stock_tx_medicine
    ON stock_transactions (medicine_id, created_at);
"""


def init_db(db_path: str | None = None) -> None:
    """Initialize all SQLite tables and indexes safely."""
    conn = get_db(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        # Safe additive migrations for databases created by earlier MedicineMate versions.
        elderly_columns = {row[1] for row in conn.execute("PRAGMA table_info(elderly_users)")}
        if "device_type" not in elderly_columns:
            conn.execute("ALTER TABLE elderly_users ADD COLUMN device_type TEXT NOT NULL DEFAULT 'smartphone'")
        reminder_columns = {row[1] for row in conn.execute("PRAGMA table_info(reminder_logs)")}
        if "basic_sms_sent_at" not in reminder_columns:
            conn.execute("ALTER TABLE reminder_logs ADD COLUMN basic_sms_sent_at TEXT")
        conn.commit()
    finally:
        conn.close()
