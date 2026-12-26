"""Thin WSGI entrypoint for Gunicorn (gunicorn -w 1 --threads 4 --timeout 120 -b 0.0.0.0:5000 app:app)."""
from catchme import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
