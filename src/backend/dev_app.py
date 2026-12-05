"""TEMPORARY app factory so this slice can run/test on its own.
The team leader's create_app() replaces it: see docs/INTEGRATION.md."""
from pathlib import Path

from flask import Flask, send_from_directory

from src.backend.controllers.auth_controller import auth_bp
from src.backend.controllers.doctor_search_controller import doctor_search_bp
from src.backend.extensions import db
from src.backend.middleware import init_auth_middleware, register_error_handlers

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


def create_dev_app(config: dict | None = None) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config.update(SECRET_KEY="dev-only-change-me",
                      SQLALCHEMY_DATABASE_URI="sqlite:///dev.db",
                      SQLALCHEMY_TRACK_MODIFICATIONS=False)
    app.config.update(config or {})
    db.init_app(app)
    init_auth_middleware(app)
    register_error_handlers(app)
    app.register_blueprint(auth_bp)
    app.register_blueprint(doctor_search_bp)

    @app.get("/")
    def index():
        return send_from_directory(FRONTEND, "auth.html")

    @app.get("/<path:name>")
    def frontend(name):
        return send_from_directory(FRONTEND, name)

    with app.app_context():
        db.create_all()
    return app


if __name__ == "__main__":
    create_dev_app().run(debug=True)
