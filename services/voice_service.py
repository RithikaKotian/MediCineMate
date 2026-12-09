"""Multilingual voice reminder generator using gTTS (English & Kannada) with MP3 caching."""

import hashlib
import os
from gtts import gTTS

from config import Config
from database import get_db

KN_SLOT_LABELS = {
    "Morning": "ಬೆಳಗಿನ",
    "Afternoon": "ಮಧ್ಯಾಹ್ನದ",
    "Evening": "ಸಂಜೆಯ",
    "Night": "ರಾತ್ರಿಯ",
}


def ensure_audio_dir() -> None:
    """Ensure the static audio cache directory exists."""
    os.makedirs(Config.AUDIO_DIR, exist_ok=True)


def build_reminder_message(
    lang: str,
    label: str,
    meds_info: list[tuple[str, str | None, str | None]],
    *,
    is_snooze: bool = False,
    is_early: bool = False,
) -> str:
    """
    Build spoken/display reminder text in English ('en') or Kannada ('kn').

    meds_info: list of (medicine_name, dosage_info, instruction)
    """
    is_kn = lang == "kn"
    slot_display = KN_SLOT_LABELS.get(label, label) if is_kn else label

    if is_early:
        if is_kn:
            return f"ಇನ್ನು 10 ನಿಮಿಷಗಳಲ್ಲಿ ನಿಮ್ಮ {slot_display} ಔಷಧಿ ತೆಗೆದುಕೊಳ್ಳುವ ಸಮಯವಾಗಲಿದೆ."
        return f"Upcoming reminder: your {label} medicine is due in 10 minutes."

    parts: list[str] = []
    for name, dosage, inst in meds_info:
        item = name
        if dosage:
            item += f", {dosage}"
        if inst:
            item += f", {inst}"
        parts.append(item)
    meds_phrase = "; ".join(parts) if parts else ("ನಿಮ್ಮ ಔಷಧಿ" if is_kn else "your medicine")

    if is_kn:
        prefix = "ಮತ್ತೊಮ್ಮೆ ನೆನಪು: " if is_snooze else ""
        return f"{prefix}ನಿಮ್ಮ {slot_display} ಔಷಧಿ ತೆಗೆದುಕೊಳ್ಳುವ ಸಮಯವಾಗಿದೆ: {meds_phrase}."

    prefix = "Reminder again. " if is_snooze else ""
    return f"{prefix}It is time to take your {label} medicine: {meds_phrase}."


def get_or_generate_audio_url(text: str, lang: str = "en") -> str | None:
    """
    Return the /static/audio/... URL for a cached gTTS MP3, generating it if needed.

    Returns None gracefully if gTTS cannot reach the TTS backend (offline fallback uses
    Browser SpeechSynthesis).
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    tts_lang = "kn" if lang == "kn" else "en"
    ensure_audio_dir()

    digest = hashlib.sha256(f"{tts_lang}:{cleaned}".encode("utf-8")).hexdigest()[:24]
    filename = f"{tts_lang}_{digest}.mp3"
    filepath = os.path.join(Config.AUDIO_DIR, filename)

    if os.path.exists(filepath) and os.path.getsize(filepath) > 0:
        return f"/static/audio/{filename}"

    tmp_path = f"{filepath}.tmp"
    try:
        tts = gTTS(text=cleaned, lang=tts_lang, slow=False)
        tts.save(tmp_path)
        if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0:
            os.replace(tmp_path, filepath)
            return f"/static/audio/{filename}"
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return None


def pregenerate_for_elderly(elderly_user_id: int, db_path: str | None = None) -> None:
    """Pre-generate cached gTTS MP3s for all active time slots of an elderly user."""
    conn = get_db(db_path)
    try:
        elder = conn.execute(
            "SELECT language FROM elderly_users WHERE id = ?", (elderly_user_id,)
        ).fetchone()
        if not elder:
            return
        lang = elder["language"] or "en"
        meds = conn.execute(
            """
            SELECT label, scheduled_time, name, dosage_info, instruction
            FROM medicines
            WHERE elderly_user_id = ? AND active = 1
            ORDER BY scheduled_time ASC, id ASC
            """,
            (elderly_user_id,),
        ).fetchall()
    finally:
        conn.close()

    by_time: dict[tuple[str, str], list[tuple[str, str | None, str | None]]] = {}
    for m in meds:
        key = (m["scheduled_time"], m["label"])
        by_time.setdefault(key, []).append((m["name"], m["dosage_info"], m["instruction"]))

    for (_time_str, label), items in by_time.items():
        msg = build_reminder_message(lang, label, items)
        get_or_generate_audio_url(msg, lang)
