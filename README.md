# 💊 MedicineMate 2.0

**Smart Medicine Reminder & Elderly Care Management System**

MedicineMate is a Flask + SQLite web application that helps elderly family members remember their medicines, and lets caregivers monitor adherence and respond when a reminder goes unconfirmed.

## Table of Contents
1. [Project Details]
2. [Team Details]
3. [Architecture Diagram]
4. [Screenshots]
5. [How to Run the Application]
6. [Running Tests]
7. [Project Structure]


---

## 1. Project Details

### Problem Statement
Elderly people often forget to take their medicines on time, and family members who live elsewhere have no easy way to know whether a dose was missed. MedicineMate closes this gap with a simple, large-button screen for the elderly person and a monitoring dashboard for the caregiver.

### Key Features
| Area | What it does |
|------|--------------|
| **Caregiver accounts** | Password hashing, session login, CSRF protection and strict per-caregiver data isolation. |
| **Elderly profiles** | Multilingual profiles (**English** and **Kannada**) with configurable reminder limits, snooze count and escalation delay. |
| **Medicine & stock tracking** | Morning / Afternoon / Evening / Night slots, day-of-week filters, activate/deactivate, automatic estimated stock deduction on confirmation, manual refills, low-stock warnings and stock history. |
| **Smart scheduling** | APScheduler job runs every 30 seconds; reminders are created idempotently (no duplicates) with startup catch-up. |
| **Elderly-friendly screen** | Large clock and medicine card, high-contrast reminder screen, **gTTS** voice reminders (browser speech fallback), **"I Have Taken My Medicine"** and **"Remind Me Later"** buttons. |
| **QR phone setup & Web Push** | A unique QR code per elderly member registers their phone for Web Push (PWA + Service Worker). |
| **Family alerts & escalation** | If a reminder is not confirmed, the caregiver gets a push/dashboard alert. They can tap **"I Will Check"**; otherwise the alert escalates to backup contacts in priority order. Optional free SMS through an Android SMS gateway. |
| **History & Insights** | Filterable reminder history and `pandas`-powered charts: Confirmed vs Missed, missed rate by time slot, 14-day trend and day-of-week breakdown. |
| **Miss-risk prediction** | A scikit-learn `DecisionTreeClassifier` predicts which time slot is most likely to be missed (needs at least 30 completed reminders) and enables "Smart Early Reminders". |

### Tech Stack
| Layer | Technology |
|-------|-----------|
| Backend | Python, Flask 3 |
| Database | SQLite (WAL mode) |
| Scheduler | APScheduler |
| Voice | gTTS (+ browser Speech Synthesis fallback) |
| Notifications | Web Push (`pywebpush`, VAPID), optional Android SMS Gateway |
| Analytics / ML | pandas, scikit-learn |
| QR codes | `qrcode`, Pillow |
| Frontend | Jinja2 templates, HTML, CSS, JavaScript, PWA (Service Worker + manifest) |
| Testing | pytest |

---

## 2. Team Details

| Sl. No. | USN | Name |
|:------:|-----|------|
| 1 | 4SO24CB040 | Pratheek |
| 2 | 4SO24CB041 | Raghavendra Devadiga |
| 3 | 4SO24CB042 | Rahul K C |
| 4 | 4SO24CB043 | Rithika Kotian |
| 5 | 4SO24CB044 | Sakshi B |

**Faculty Guide:** Vijetha U

---

## 3. Architecture Diagram

```mermaid
flowchart TB
    subgraph Clients["Client Layer (Browser / PWA)"]
        CG["Caregiver Web App<br/>Dashboard, Family, Medicines,<br/>History, Insights, Settings"]
        EL["Elder Screen<br/>Large buttons + voice reminder"]
        PH["Elder / Caregiver Phone<br/>Service Worker (Web Push)"]
    end

    subgraph Flask["Flask Application (app.py)"]
        AU["routes/auth.py<br/>Login, Register, Settings,<br/>QR mobile link"]
        CR["routes/caregiver.py<br/>Dashboard, Medicines,<br/>Contacts, History, Insights"]
        ER["routes/elder.py<br/>Status, Confirm, Snooze,<br/>Setup, Family-alert ack"]
        SEC["CSRF + Session Security<br/>(routes/helpers.py)"]
    end

    subgraph Services["Service Layer"]
        AL["alert_service<br/>Push, SMS, escalation"]
        VO["voice_service<br/>gTTS audio"]
        ST["stock_service<br/>Deduct / refill"]
        AN["analytics_service<br/>pandas + Decision Tree"]
        QR["qr_service<br/>QR code generation"]
    end

    subgraph Background["Background Jobs"]
        SCH["APScheduler<br/>tick every 30 s<br/>create reminders, early reminders,<br/>mark missed, escalate alerts"]
    end

    DB[("SQLite Database<br/>medicinemate.db")]

    subgraph External["External Channels"]
        WP["Web Push Service<br/>(VAPID)"]
        SMS["Android SMS Gateway<br/>(optional)"]
        TTS["Google TTS (gTTS)"]
    end

    CG --> AU & CR
    EL --> ER
    PH <--> WP
    AU & CR & ER --> SEC
    CR --> AN & ST & QR
    ER --> ST & AL
    AU --> QR
    SCH --> AL & VO & AN
    AL --> WP & SMS
    VO --> TTS
    AU & CR & ER & Services & SCH --> DB
```

### How the pieces work together
1. A caregiver registers elderly members and adds their medicines with a time slot and days of the week.
2. The **APScheduler** job (every 30 seconds) finds medicines that are due and creates **one grouped reminder** per member and time, avoiding duplicates.
3. The elder gets a **Web Push** notification and the **Elder Screen** shows the medicine with a voice message (English or Kannada).
4. The elder taps **"I Have Taken My Medicine"** (stock is reduced automatically) or **"Remind Me Later"** (snooze).
5. If the reminder stays unconfirmed, a **family alert** is sent to the caregiver. If it is not acknowledged, it **escalates** to backup contacts.
6. All outcomes are stored in SQLite and feed the **History** and **Insights** pages, where a decision-tree model forecasts the riskiest time slot.

### Database Tables
`caregivers`, `elderly_users`, `backup_contacts`, `push_subscriptions`, `medicines`, `reminder_logs`, `family_alert_logs`, `notification_deliveries`, `stock_transactions`, `caregiver_access_tokens`

---

## 4. Screenshots

### Caregiver Dashboard
Today's overview: reminders, confirmations, family alerts with **"I Will Check"**, family members, stock warnings and recent activity.

![Caregiver Dashboard](docs/screenshots/dashboard.jpg)

### Elder Reminder Screen
A simple, high-contrast screen with large buttons for the elderly user.

![Elder Reminder Screen](docs/screenshots/elder-screen.jpg)

### Caregiver Alert Notification
When a reminder is not acknowledged, the caregiver receives an alert with the elderly person's name, medicine, reminder time and a link to the dashboard.

<p align="center">
  <img src="docs/screenshots/email-alert.jpg" alt="Caregiver alert notification" width="300">
</p>

### Insights & Adherence Analytics
Confirmation rate, missed rate by time slot, 14-day trend, day-of-week breakdown and risk forecast.

![Insights Page](docs/screenshots/insights.jpg)

---

## 5. How to Run the Application

### Prerequisites
- **Python 3.10 or newer** (check with `python --version`)
- **pip** (comes with Python)
- A modern browser (Chrome or Edge recommended)
- Internet connection (needed for gTTS voice generation and for installing packages)

### Step 1: Get the project
Extract the project folder (or clone the repository) and open a terminal inside it:

```bash
cd MedicineMate
```

> If the folder already contains a `venv/` directory from another computer, delete it and create a fresh one in Step 2.

### Step 2: Create and activate a virtual environment

**Windows (PowerShell)**
```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
```
If PowerShell blocks the script, run `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` once and activate again. In Command Prompt use `venv\Scripts\activate.bat`.

**macOS / Linux**
```bash
python3 -m venv venv
source venv/bin/activate
```

### Step 3: Install dependencies
```bash
pip install -r requirements.txt
```

### Step 4: Configure environment variables
Copy the example file to `.env`:

```bash
# Windows
copy .env.example .env
# macOS / Linux
cp .env.example .env
```

Open `.env` and set at least `SECRET_KEY`. Generate one with:
```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

| Variable | Required | Purpose |
|----------|:--------:|---------|
| `SECRET_KEY` | Yes | Flask session security |
| `BASE_URL` | Yes | App URL (default `http://127.0.0.1:5000`). Use your public HTTPS URL for phone setup |
| `TIMEZONE` | No | Default `Asia/Kolkata` |
| `DEFAULT_COUNTRY_CODE` | No | Default `+91` |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` | For Web Push | Keys for push notifications |
| `VAPID_CLAIMS_EMAIL` | For Web Push | Contact email in the form `mailto:you@example.com` |
| `SMSGATE_URL`, `SMSGATE_USERNAME`, `SMSGATE_PASSWORD` | Optional | Free SMS via [Android SMS Gateway](https://github.com/capcom6/android-sms-gateway) |

**Generate VAPID keys (needed for Web Push):**
```bash
python -c "from py_vapid import Vapid; v = Vapid(); v.generate_keys(); import base64; from cryptography.hazmat.primitives import serialization; print('VAPID_PUBLIC_KEY=' + base64.urlsafe_b64encode(v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).rstrip(b'=').decode()); print('VAPID_PRIVATE_KEY=' + base64.urlsafe_b64encode(v.private_key.private_numbers().private_value.to_bytes(32,'big')).rstrip(b'=').decode())"
```
Paste the two printed lines into `.env`. The core app (dashboard, reminders, elder screen, insights) works even without VAPID or SMS settings.

### Step 5: Load demo data (optional but recommended)
```bash
python seed_demo_data.py
```
This creates a demo caregiver, elderly members, medicines and about two months of reminder history, so the Insights charts have data.

### Step 6: Start the server
```bash
python app.py
```
The database tables are created automatically on first start. Open **http://127.0.0.1:5000** in your browser.

### Step 7: Sign in
| Field | Value |
|-------|-------|
| Email | `demo@medicinemate.local` |
| Password | `DemoPass123!` |

You can also create your own account from the **Register** page.

### Quick walkthrough
1. **Dashboard** shows today's reminders, alerts and stock warnings.
2. **Family Members** > add an elderly person and choose English or Kannada.
3. **Medicines** > add a medicine with a time slot, days and stock.
4. Click **Elder Screen** on a member card to see the large-button reminder screen.
5. Open **Insights** to view adherence charts and the risk forecast.

### Using it on a phone (Web Push & QR setup)
Phones need a secure `https://` address for Web Push.
1. Start a tunnel, for example `ngrok http 5000` or Cloudflare Tunnel.
2. Put the HTTPS URL in `.env` as `BASE_URL=https://your-url` and restart `python app.py`.
3. In the app, open **Device Setup** for an elderly member and scan the QR code on their phone.
4. Allow notifications when the browser asks.

### Troubleshooting
| Problem | Fix |
|---------|-----|
| `ModuleNotFoundError` | Activate the virtual environment and re-run `pip install -r requirements.txt` |
| Port 5000 already in use | Set another port: `set PORT=5001` (Windows) or `export PORT=5001` (macOS/Linux), then run `python app.py` |
| No voice audio | gTTS needs internet; the browser speech fallback is used otherwise |
| Push notifications not arriving | Check VAPID keys in `.env`, use an `https://` `BASE_URL`, and allow notifications |
| Insights shows "At least 30 completed reminders are needed" | Run `python seed_demo_data.py` or use the app for a while |
| Want a clean database | Stop the app, delete `medicinemate.db`, then run `python seed_demo_data.py` again |

---

## 6. Running Tests
```bash
pytest -v
```

---

## 7. Project Structure
```
MedicineMate/
├── app.py                  # Flask app factory and entry point
├── config.py               # Settings and timezone helpers
├── database.py             # SQLite connection, schema, migrations
├── seed_demo_data.py       # Demo data generator
├── requirements.txt
├── .env.example            # Environment variable template
├── routes/                 # auth.py, caregiver.py, elder.py, helpers.py
├── services/               # alert, voice, stock, analytics, qr services
├── scheduler/              # APScheduler reminder jobs
├── models/                 # Database queries
├── templates/              # Jinja2 pages (dashboard, elderly, medicines, history, insights, auth)
├── static/                 # CSS, JS, service worker, manifest, icons, audio
├── docs/screenshots/       # README screenshots
└── tests/                  # pytest test suite
```

---


