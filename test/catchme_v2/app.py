"""WSGI-Einstiegspunkt für Gunicorn und den lokalen Flask-Entwicklungsserver."""
from catchme import create_app
from catchme.config import ADMIN_SLUG

app = create_app(start_workers=True)

if __name__ == "__main__":
    print(f"Admin-Konsole: http://127.0.0.1:5000/adminconsole-{ADMIN_SLUG}")
    print(f"Diagnose & Debug: http://127.0.0.1:5000/traccar_debug-{ADMIN_SLUG}")
    app.run(debug=True, use_reloader=False, host="0.0.0.0", port=5000)
