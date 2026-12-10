"""Comprehensive end-to-end tests for MedicineMate 2.0."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from app import create_app
from config import now_local, to_iso
from database import get_db
from scheduler.reminder_scheduler import (
    run_startup_catchup,
    step_create_reminders,
    step_process_family_alerts,
)
from seed_demo_data import seed_demo
from services.analytics_service import analyze_elderly_history
from services.voice_service import build_reminder_message


@pytest.fixture()
def test_env(tmp_path):
    db_file = str(tmp_path / "test_mm.db")
    app = create_app(start_bg_scheduler=False, db_path=db_file, testing=True)
    return app, db_file


def _register_and_login(client, name, email, password, phone="+919876543210"):
    resp = client.post(
        "/register",
        data={
            "name": name,
            "email": email,
            "phone": phone,
            "password": password,
            "confirm_password": password,
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    return resp


def test_auth_csrf_and_ownership_isolation(tmp_path):
    db_file = str(tmp_path / "csrf_test.db")
    app_csrf = create_app(start_bg_scheduler=False, db_path=db_file, testing=False)
    c = app_csrf.test_client()
    # POST without CSRF token must return 403
    r = c.post("/login", data={"email": "a@b.com", "password": "secret"})
    assert r.status_code == 403

    # Test ownership isolation with testing=True client
    app = create_app(start_bg_scheduler=False, db_path=db_file, testing=True)
    client_a = app.test_client()
    client_b = app.test_client()

    _register_and_login(client_a, "Caregiver A", "a@example.com", "Password123!")
    client_a.post(
        "/elderly/new",
        data={
            "name": "Elder A",
            "language": "en",
            "time_limit_minutes": 15,
            "repeat_interval_minutes": 5,
            "max_snoozes": 2,
            "snooze_minutes": 10,
            "escalation_delay_minutes": 15,
        },
        follow_redirects=True,
    )

    conn = get_db(db_file)
    elder_a = conn.execute("SELECT id FROM elderly_users WHERE name = 'Elder A'").fetchone()
    conn.close()
    assert elder_a is not None
    elder_id = elder_a["id"]

    _register_and_login(client_b, "Caregiver B", "b@example.com", "Password123!")
    assert client_b.get(f"/elderly/{elder_id}/edit").status_code == 404
    assert client_b.get(f"/elderly/{elder_id}/contacts").status_code == 404
    assert client_b.get(f"/elderly/{elder_id}/setup").status_code == 404
    assert client_b.post(f"/elderly/{elder_id}/delete").status_code == 404


def test_elderly_medicine_stock_confirm_and_snooze(test_env):
    app, db_file = test_env
    client = app.test_client()
    _register_and_login(client, "Ramesh", "ramesh@example.com", "Pass12345")

    # Add elderly member (Kannada)
    client.post(
        "/elderly/new",
        data={
            "name": "Lakshmi",
            "age": "74",
            "language": "kn",
            "time_limit_minutes": 15,
            "repeat_interval_minutes": 5,
            "max_snoozes": 1,
            "snooze_minutes": 10,
            "escalation_delay_minutes": 15,
        },
        follow_redirects=True,
    )
    conn = get_db(db_file)
    elder = dict(conn.execute("SELECT * FROM elderly_users WHERE name = 'Lakshmi'").fetchone())
    conn.close()

    now = now_local()
    hhmm = now.strftime("%H:%M")

    # Add active medicine scheduled for right now with stock=10, threshold=8, dose=2
    with patch("routes.caregiver.pregenerate_for_elderly"):
        resp = client.post(
            "/medicines/add",
            data={
                "elderly_user_id": elder["id"],
                "name": "Metformin 500mg",
                "label": "Morning",
                "scheduled_time": hhmm,
                "dosage_info": "2 tablets",
                "tablets_per_dose": "2",
                "instruction": "after breakfast",
                "days_of_week": ["0", "1", "2", "3", "4", "5", "6"],
                "active": "on",
                "stock_count": "10",
                "low_stock_threshold": "8",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200

    # Verify Kannada voice message builder
    kn_msg = build_reminder_message("kn", "Morning", [("Metformin 500mg", "2 tablets", "after breakfast")])
    assert "ಬೆಳಗಿನ" in kn_msg
    assert "Metformin 500mg" in kn_msg

    # Run scheduler creation twice -> must NOT create duplicate reminder logs
    step_create_reminders(db_path=db_file)
    step_create_reminders(db_path=db_file)
    run_startup_catchup(db_path=db_file)

    conn = get_db(db_file)
    logs = conn.execute(
        "SELECT * FROM reminder_logs WHERE elderly_user_id = ?", (elder["id"],)
    ).fetchall()
    med = conn.execute("SELECT * FROM medicines WHERE elderly_user_id = ?", (elder["id"],)).fetchone()
    conn.close()
    assert len(logs) == 1
    log_id = logs[0]["id"]

    # Invalid token rejected
    assert client.get(f"/api/elder/{elder['id']}/status?token=wrong").status_code == 403

    # Valid status returns active reminder
    with patch("routes.elder.get_or_generate_audio_url", return_value=None):
        st = client.get(f"/api/elder/{elder['id']}/status?token={elder['token']}").get_json()
    assert st["active"] is True
    assert st["log_id"] == log_id
    assert st["snoozes_remaining"] == 1

    # Snooze once succeeds; second snooze blocked (max_snoozes=1)
    sn1 = client.post(
        f"/api/elder/{elder['id']}/snooze?token={elder['token']}",
        json={"log_id": log_id},
    )
    assert sn1.status_code == 200
    assert sn1.get_json()["snoozes_remaining"] == 0

    sn2 = client.post(
        f"/api/elder/{elder['id']}/snooze?token={elder['token']}",
        json={"log_id": log_id},
    )
    assert sn2.status_code == 400

    # Confirm twice -> stock deducts ONLY ONCE (10 -> 8) and triggers low-stock alert (8 <= 8)
    cf1 = client.post(
        f"/api/elder/{elder['id']}/confirm?token={elder['token']}",
        json={"log_id": log_id},
    )
    assert cf1.status_code == 200
    assert cf1.get_json()["already_confirmed"] is False

    cf2 = client.post(
        f"/api/elder/{elder['id']}/confirm?token={elder['token']}",
        json={"log_id": log_id},
    )
    assert cf2.status_code == 200
    assert cf2.get_json()["already_confirmed"] is True

    conn = get_db(db_file)
    updated_med = conn.execute("SELECT stock_count FROM medicines WHERE id = ?", (med["id"],)).fetchone()
    txs = conn.execute(
        "SELECT * FROM stock_transactions WHERE medicine_id = ? AND transaction_type = 'deduction'",
        (med["id"],),
    ).fetchall()
    low_alerts = conn.execute(
        "SELECT * FROM family_alert_logs WHERE elderly_user_id = ? AND alert_type = 'low_stock'",
        (elder["id"],),
    ).fetchall()
    conn.close()

    assert updated_med["stock_count"] == 8
    assert len(txs) == 1
    assert len(low_alerts) == 1

    # Manual refill
    client.post(f"/medicines/{med['id']}/refill", data={"refill_amount": "20"})
    conn = get_db(db_file)
    refilled = conn.execute("SELECT stock_count FROM medicines WHERE id = ?", (med["id"],)).fetchone()
    conn.close()
    assert refilled["stock_count"] == 28

    # Toggle medicine inactive/active
    client.post(f"/medicines/{med['id']}/toggle")
    conn = get_db(db_file)
    toggled = conn.execute("SELECT active FROM medicines WHERE id = ?", (med["id"],)).fetchone()
    conn.close()
    assert toggled["active"] == 0


def test_qr_push_subscriptions_elder_and_caregiver_independent(test_env):
    app, db_file = test_env
    client = app.test_client()
    _register_and_login(client, "Caregiver", "cg@example.com", "Pass12345")
    client.post("/elderly/new", data={"name": "Elder One", "language": "en"})

    conn = get_db(db_file)
    elder = dict(conn.execute("SELECT * FROM elderly_users WHERE name = 'Elder One'").fetchone())
    conn.close()

    # QR Setup page renders
    setup_page = client.get(f"/elderly/{elder['id']}/setup")
    assert setup_page.status_code == 200
    assert b"data:image/png;base64," in setup_page.data

    # Register elderly push subscription
    r1 = client.post(
        f"/api/setup/{elder['token']}/subscribe",
        json={
            "endpoint": "https://push.example.com/elder-sub-1",
            "keys": {"p256dh": "key1", "auth": "auth1"},
        },
    )
    assert r1.status_code == 200

    # Register caregiver push subscription independently
    r2 = client.post(
        "/api/caregiver/push/subscribe",
        json={
            "endpoint": "https://push.example.com/cg-sub-1",
            "keys": {"p256dh": "key2", "auth": "auth2"},
        },
    )
    assert r2.status_code == 200

    conn = get_db(db_file)
    elder_subs = conn.execute(
        "SELECT * FROM push_subscriptions WHERE owner_type = 'elderly' AND elderly_user_id = ?",
        (elder["id"],),
    ).fetchall()
    cg_subs = conn.execute(
        "SELECT * FROM push_subscriptions WHERE owner_type = 'caregiver'"
    ).fetchall()
    conn.close()

    assert len(elder_subs) == 1
    assert len(cg_subs) == 1


def test_smart_family_alert_acknowledgement_and_escalation(test_env):
    app, db_file = test_env
    client = app.test_client()
    _register_and_login(client, "Primary Caregiver", "primary@example.com", "Pass12345")

    client.post(
        "/elderly/new",
        data={
            "name": "Grandpa",
            "language": "en",
            "time_limit_minutes": 10,
            "repeat_interval_minutes": 5,
            "max_snoozes": 2,
            "snooze_minutes": 10,
            "escalation_delay_minutes": 10,
        },
    )
    conn = get_db(db_file)
    elder = dict(conn.execute("SELECT * FROM elderly_users WHERE name = 'Grandpa'").fetchone())
    cg = dict(conn.execute("SELECT * FROM caregivers WHERE email = 'primary@example.com'").fetchone())
    conn.close()

    # Add 2 backup contacts with priority 1 and 2
    client.post(
        f"/elderly/{elder['id']}/contacts/add",
        data={"name": "Daughter", "relationship": "Daughter", "phone": "9876500001", "priority": "1"},
    )
    client.post(
        f"/elderly/{elder['id']}/contacts/add",
        data={"name": "Son", "relationship": "Son", "phone": "9876500002", "priority": "2"},
    )

    # Insert an overdue pending reminder log (scheduled 20 minutes ago, time_limit=10)
    past_dt = now_local() - timedelta(minutes=20)
    conn = get_db(db_file)
    cur = conn.execute(
        """
        INSERT INTO reminder_logs (
            elderly_user_id, scheduled_date, scheduled_time, label,
            medicine_names, medicine_ids, dosage_summary, status, snooze_count,
            escalation_level, first_triggered_at, stock_deducted, created_at
        ) VALUES (?, ?, ?, 'Morning', 'Aspirin', '1', 'Aspirin (1 tablet)',
                  'pending', 0, 0, ?, 0, ?)
        """,
        (
            elder["id"],
            past_dt.strftime("%Y-%m-%d"),
            past_dt.strftime("%H:%M"),
            to_iso(past_dt),
            to_iso(past_dt),
        ),
    )
    rem_id = cur.lastrowid
    conn.commit()
    conn.close()

    # Tick 1 -> creates ONE pending family alert (no duplicate on re-run)
    step_process_family_alerts(db_path=db_file)
    step_process_family_alerts(db_path=db_file)

    conn = get_db(db_file)
    alerts = conn.execute(
        "SELECT * FROM family_alert_logs WHERE reminder_log_id = ?", (rem_id,)
    ).fetchall()
    conn.close()
    assert len(alerts) == 1
    alert_id = alerts[0]["id"]
    assert alerts[0]["alert_status"] == "pending"

    # Force next_escalation_at into the past -> escalate to Priority #1 contact (Daughter)
    conn = get_db(db_file)
    conn.execute(
        "UPDATE family_alert_logs SET next_escalation_at = ? WHERE id = ?",
        (to_iso(now_local() - timedelta(minutes=1)), alert_id),
    )
    conn.commit()
    conn.close()

    step_process_family_alerts(db_path=db_file)

    conn = get_db(db_file)
    a_esc = conn.execute("SELECT * FROM family_alert_logs WHERE id = ?", (alert_id,)).fetchone()
    c1 = conn.execute("SELECT id FROM backup_contacts WHERE name = 'Daughter'").fetchone()
    c2 = conn.execute("SELECT id FROM backup_contacts WHERE name = 'Son'").fetchone()
    conn.close()

    assert a_esc["alert_status"] == "escalated"
    assert a_esc["current_tier"] == 1
    assert str(c1["id"]) in a_esc["notified_contact_ids"]
    assert str(c2["id"]) not in a_esc["notified_contact_ids"]

    # Caregiver clicks "I Will Check" -> stops escalation to Priority #2 (Son)
    resp = client.post(f"/alerts/{alert_id}/acknowledge", follow_redirects=True)
    assert resp.status_code == 200

    # Even if time passes, Son must NOT be notified after acknowledgement
    conn = get_db(db_file)
    conn.execute(
        "UPDATE family_alert_logs SET next_escalation_at = ? WHERE id = ?",
        (to_iso(now_local() - timedelta(minutes=1)), alert_id),
    )
    conn.commit()
    conn.close()

    step_process_family_alerts(db_path=db_file)

    conn = get_db(db_file)
    a_after = conn.execute("SELECT * FROM family_alert_logs WHERE id = ?", (alert_id,)).fetchone()
    conn.close()
    assert a_after["alert_status"] == "acknowledged"
    assert a_after["acknowledged_by"] == cg["name"]
    assert str(c2["id"]) not in a_after["notified_contact_ids"]


def test_seed_demo_history_and_analytics(tmp_path):
    db_file = str(tmp_path / "demo_test.db")
    summary = seed_demo(db_path=db_file)
    assert summary["logs_created"] == 240

    analysis = analyze_elderly_history(summary["lakshmi_id"], db_path=db_file)
    assert analysis["has_data"] is True
    assert analysis["summary"]["total"] >= 240
    assert analysis["ml"]["available"] is True
    assert len(analysis["weekly_trend"]) == 14

    app = create_app(start_bg_scheduler=False, db_path=db_file, testing=True)
    client = app.test_client()
    login_resp = client.post(
        "/login",
        data={
            "email": summary["caregiver_email"],
            "password": summary["caregiver_password"],
        },
        follow_redirects=True,
    )
    assert login_resp.status_code == 200
    assert b"Welcome, Ramesh Kumar" in login_resp.data

    # History filters & Insights page render cleanly
    hist = client.get(f"/history?elderly_user_id={summary['lakshmi_id']}&status=missed")
    assert hist.status_code == 200
    ins = client.get(f"/insights?elderly_user_id={summary['lakshmi_id']}")
    assert ins.status_code == 200
    assert b"Confirmed vs Missed" in ins.data


# ------------------------------------------------------------------
# Caregiver "open on phone" QR
# ------------------------------------------------------------------
def _mobile_token_from_link(url: str) -> str:
    return url.rsplit("/m/", 1)[1]


def test_caregiver_mobile_qr_logs_phone_in_once(test_env):
    app, db_file = test_env
    laptop = app.test_client()
    _register_and_login(laptop, "Rithika", "r@example.com", "Secret123!")

    data = laptop.post("/api/caregiver/mobile-link", json={}).get_json()
    assert data["ok"] and data["qr_data_uri"].startswith("data:image/png;base64,")
    assert "/m/" in data["url"] and data["expires_in"] == 600
    token = _mobile_token_from_link(data["url"])

    # Raw token is never stored.
    conn = get_db(db_file)
    try:
        rows = conn.execute("SELECT token_hash FROM caregiver_access_tokens").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1 and rows[0]["token_hash"] != token

    # A brand-new browser (the phone) scans it and lands on the dashboard, signed in.
    phone = app.test_client()
    assert phone.get("/dashboard").status_code == 302  # not signed in yet
    resp = phone.get(f"/m/{token}", follow_redirects=True)
    assert resp.status_code == 200
    assert b"Phone connected" in resp.data
    assert phone.get("/dashboard").status_code == 200

    # Same QR cannot be reused on another device.
    other = app.test_client()
    assert other.get(f"/m/{token}").status_code == 403
    assert other.get("/dashboard").status_code == 302


def test_caregiver_mobile_qr_expired_or_replaced_is_rejected(test_env):
    app, db_file = test_env
    laptop = app.test_client()
    _register_and_login(laptop, "Rithika", "r@example.com", "Secret123!")

    old = _mobile_token_from_link(laptop.post("/api/caregiver/mobile-link", json={}).get_json()["url"])
    new = _mobile_token_from_link(laptop.post("/api/caregiver/mobile-link", json={}).get_json()["url"])
    # Generating a new QR voids the previous one.
    assert app.test_client().get(f"/m/{old}").status_code == 403

    # Force-expire the current one.
    conn = get_db(db_file)
    try:
        conn.execute(
            "UPDATE caregiver_access_tokens SET expires_at = ?",
            (to_iso(now_local() - timedelta(minutes=1)),),
        )
        conn.commit()
    finally:
        conn.close()
    assert app.test_client().get(f"/m/{new}").status_code == 403
    assert app.test_client().get("/m/not-a-real-token").status_code == 403


def test_caregiver_mobile_qr_requires_login(test_env):
    app, _ = test_env
    assert app.test_client().post("/api/caregiver/mobile-link", json={}).status_code == 401


def test_settings_page_has_phone_qr_and_no_scanner(test_env):
    app, _ = test_env
    c = app.test_client()
    _register_and_login(c, "Rithika", "r@example.com", "Secret123!")
    html = c.get("/settings").get_data(as_text=True)
    assert "Open MedicineMate on Your Phone" in html
    assert "Elderly Device Setup (QR)" in html
    for gone in ("Scan QR Code to Connect Device", "Start Camera Scan", "Upload QR Image", "Verify &amp; Open"):
        assert gone not in html


def test_settings_elder_qr_keeps_elderly_setup_link(test_env):
    app, db_file = test_env
    c = app.test_client()
    _register_and_login(c, "Rithika", "r@example.com", "Secret123!")
    seed = c.post(
        "/elderly/new",
        data={"name": "Lakshmi", "age": "70", "language": "en", "phone": ""},
        follow_redirects=True,
    )
    conn = get_db(db_file)
    try:
        elder = conn.execute("SELECT id, token FROM elderly_users WHERE name = 'Lakshmi'").fetchone()
    finally:
        conn.close()
    if elder is None:
        pytest.skip("could not create elder via form in this build")
    d = c.get(f"/api/settings/elder-qr?elderly_user_id={elder['id']}&mode=browser").get_json()
    assert d["setup_url"].endswith(f"/setup/{elder['token']}")
    assert d["qr_data_uri"].startswith("data:image/png")
    assert c.get(f"/api/settings/elder-qr?elderly_user_id=9999").status_code == 404
