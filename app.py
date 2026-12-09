"""Main Flask application factory and entry point for MedicineMate 2.0."""

import logging
import os
from flask import Flask, g, jsonify, render_template, request, session

from config import Config, format_dt_display, format_time_12h
from database import get_db, init_db
from models.queries import DAY_LABELS, VALID_LABELS
from routes.auth import auth_bp
from routes.caregiver import caregiver_bp
from routes.elder import elder_bp
from routes.helpers import get_csrf_token, validate_csrf
from scheduler.reminder_scheduler import start_scheduler
from services.voice_service import ensure_audio_dir

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


def create_app(
    start_bg_scheduler: bool = True,
    db_path: str | None = None,
    testing: bool = False,
) -> Flask:
    """Create and configure the MedicineMate 2.0 Flask application."""
    app = Flask(__name__)
    app.config.from_object(Config)
    if db_path:
        app.config["DATABASE_PATH"] = db_path
        Config.DATABASE_PATH = db_path
    if testing:
        app.config["TESTING"] = True
        app.config["WTF_CSRF_ENABLED"] = False

    ensure_audio_dir()
    init_db(app.config["DATABASE_PATH"])

    if start_bg_scheduler and not testing:
        is_reloader_parent = (
            os.environ.get("FLASK_DEBUG") == "1"
            and os.environ.get("WERKZEUG_RUN_MAIN") != "true"
        )
        if not is_reloader_parent:
            start_scheduler()

    @app.context_processor
    def inject_globals():
        return {
            "current_caregiver": getattr(g, "caregiver", None),
            "timezone_name": Config.TIMEZONE,
            "format_dt": format_dt_display,
            "format_time_12h": format_time_12h,
            "day_labels": DAY_LABELS,
            "valid_labels": VALID_LABELS,
            "csrf_token": get_csrf_token,
        }

    @app.before_request
    def load_caregiver_and_check_csrf():
        g.caregiver = None
        cid = session.get("caregiver_id")
        if cid is not None:
            conn = get_db(app.config["DATABASE_PATH"])
            try:
                user = conn.execute(
                    "SELECT id, name, email, phone, created_at FROM caregivers WHERE id = ?",
                    (cid,),
                ).fetchone()
            finally:
                conn.close()
            if user is None:
                session.clear()
            else:
                g.caregiver = dict(user)

        validate_csrf()

    app.register_blueprint(auth_bp)
    app.register_blueprint(caregiver_bp)
    app.register_blueprint(elder_bp)

    @app.errorhandler(403)
    def handle_403(err):
        if request.path.startswith("/api/"):
            return jsonify({"error": getattr(err, "description", "Forbidden")}), 403
        return render_template("errors/error.html", code=403, title="Access Denied", message=getattr(err, "description", "You do not have permission for this action.")), 403

    @app.errorhandler(404)
    def handle_404(err):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Not found"}), 404
        return render_template("errors/error.html", code=404, title="Page Not Found", message="The requested record or page could not be found."), 404

    return app


app = create_app(start_bg_scheduler=os.environ.get("MM_DISABLE_SCHEDULER") != "1")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
