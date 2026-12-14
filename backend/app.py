"""WSGI entry point for Gunicorn (Render) and local Flask CLI."""

import os

from app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=int(os.environ.get("PORT", "5000")),
        debug=bool(app.config.get("DEBUG", False)),
    )
