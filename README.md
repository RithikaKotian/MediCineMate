# MedicineMate 2.0 — Smart Medicine Reminder & Elderly Care Management System

MedicineMate 2.0 is a clean, reliable Flask + SQLite web application designed to help elderly family members remember their medicines and allow caregivers to monitor adherence and respond to unconfirmed reminders.

## Key Features
- **Caregiver Accounts & Access Control:** Secure password hashing, session authentication, CSRF protection, and strict per-caregiver data isolation.
- **Elderly User Management:** Multilingual profiles (**English** and **Kannada**) with configurable reminder limits, snoozes, and escalation delays.
- **Medicine & Stock Tracking:** Morning/Afternoon/Evening/Night scheduling, day-of-week filters, activate/deactivate toggle, automatic estimated stock deduction on confirmation (no duplicates), manual refills, low-stock alerts, and stock transaction history.
- **Smart Scheduling (APScheduler):** Idempotent reminder creation, startup catch-up, and duplicate prevention.
- **Elderly-Friendly Interface:** Large clock, date, name, upcoming medicine card, active high-contrast reminder screen, **gTTS** voice reminders (with Browser Speech Synthesis fallback), **"I Have Taken My Medicine"** and **"Remind Me Later"** buttons.
- **QR Smartphone Setup & Web Push:** Unique QR code per elderly member to register Web Push notifications (PWA + Service Worker).
- **Smart Family Alert & Acknowledgement System:** Free Web Push + dashboard alerts (with optional Android SMS Gateway support). Caregivers can click **"I Will Check"** to acknowledge and stop escalation, or unacknowledged alerts escalate in priority order to registered backup contacts.
- **History & Insights:** Filterable reminder history and `pandas`-powered adherence charts (Confirmed vs Missed, Missed by Slot, 14-day Trend, Day-of-Week breakdown, and pattern risk forecast).

> **Important Notes:**
> - Confirmation and acknowledgement buttons record user/family responses only; they do not verify physical medicine intake.
> - Stock counts and remaining days are estimates based on confirmations.
> - MedicineMate does not provide medical advice or alter prescriptions.

---

## Project Setup

### 1. Create and Activate Virtual Environment
```powershell
cd C:\Users\Admin\.gemini\antigravity\scratch\medicinemate_v2
python -m venv venv
.\venv\Scripts\Activate.ps1
```

### 2. Install Dependencies
```powershell
pip install -r requirements.txt
```

### 3. Configure Environment Variables
Copy `.env.example` to `.env` (or use the generated `.env`), set a secure `SECRET_KEY`, and generate VAPID keys for Web Push:
```powershell
python -c "from py_vapid import Vapid; v = Vapid(); v.generate_keys(); import base64; from cryptography.hazmat.primitives import serialization; print('VAPID_PUBLIC_KEY=' + base64.urlsafe_b64encode(v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).rstrip(b'=').decode()); print('VAPID_PRIVATE_KEY=' + base64.urlsafe_b64encode(v.private_key.private_numbers().private_value.to_bytes(32,'big')).rstrip(b'=').decode())"
```
*Note: Mobile Web Push requires serving over `https://` (e.g., ngrok or Cloudflare Tunnel) and setting `BASE_URL` in `.env`.*

*(Optional)* To enable free SMS via your own Android phone, install **SMS Gateway for Android** (`capcom6/android-sms-gateway`) and set `SMSGATE_URL`, `SMSGATE_USERNAME`, and `SMSGATE_PASSWORD` in `.env`. The core application works without it.

### 4. Seed Demo Data & Run
```powershell
python seed_demo_data.py
python app.py
```
Open `http://127.0.0.1:5000` and sign in with:
- **Email:** `demo@medicinemate.local`
- **Password:** `DemoPass123!`

### 5. Run Automated Tests
```powershell
pytest -v
```


## User roles and phone support

- **Family Member:** the primary account holder who manages elderly profiles, medicines, reminders, and family alerts.
- **Elderly Person:** the beneficiary who receives reminders; they do not need an account.
- **Smartphone:** uses the existing PWA, voice reminders, push notifications, and confirmation screen.
- **Basic / keypad phone:** select this device type when adding the elderly person and provide their phone number. MedicineMate sends one SMS for each scheduled reminder through the optional Android SMS Gateway. No app, QR setup, or internet is required on the basic phone.

Automated calls and Telegram are not used. A basic-phone SMS does not provide interactive confirmation; the family member follows up if the reminder remains unconfirmed.


### Basic-phone SMS configuration

Basic-phone reminders are sent through the optional Android SMS Gateway configured with `SMSGATE_URL`, `SMSGATE_USERNAME`, and `SMSGATE_PASSWORD` in your local `.env` file. The Android gateway phone must have the gateway app running, a working SIM/SMS plan, and internet access to receive requests from the Flask server. The elderly person's basic phone itself does not need internet. A successful gateway API response means the request was accepted by the gateway; it is not proof of delivery to the handset.
