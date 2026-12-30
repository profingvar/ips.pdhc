"""WSGI entry point for the IPS Server.

Production runs `gunicorn wsgi:app` (see Dockerfile); the `__main__` block is
the Flask development server only, so it binds to loopback unless APP_HOST
says otherwise (ruff S104; T-0005).
"""

import os

from app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(
        host=os.environ.get("APP_HOST", "127.0.0.1"),
        port=app.config.get("APP_PORT", 9040),
        debug=app.config.get("DEBUG", False),
    )
