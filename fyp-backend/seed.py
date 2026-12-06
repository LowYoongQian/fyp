"""One-off data seeds. Run explicitly: `python seed.py`.

These used to run at main.py import time, which meant every process start silently
wrote to the database — and a failure only printed a warning while the app carried on
pretending it had succeeded. Schema now belongs to Alembic; data seeds belong here,
behind an explicit invocation.

The seed is idempotent: it only inserts when its table is empty, so running this twice
cannot duplicate or overwrite anything. Classes are never seeded: they exist only through the admin's teaching allocation.
"""
from sqlalchemy import text

from db.database import engine

# Defaults for the network-verification switches. Absent rows fall back to the same
# values in routers/sessions.py::_get_settings, so this seed is a convenience, not a
# requirement.
SECURITY_DEFAULTS = {
    "network_check_enabled": "true",   # master switch for network verification
    "fail_closed": "true",             # reject check-in when network not verified
    "trust_proxy_header": "false",     # honour X-Forwarded-For (only behind a trusted proxy)
    "demo_simulate_network": "false",  # demo: override observed IP with a simulated one
    "demo_simulated_ip": "10.52.13.77" # the simulated campus IP used in demo mode
}


def seed_security_settings() -> None:
    with engine.begin() as conn:
        if conn.execute(text("SELECT COUNT(*) FROM security_settings;")).scalar():
            print("security_settings already populated, skipping.")
            return
        for k, v in SECURITY_DEFAULTS.items():
            conn.execute(
                text("INSERT INTO security_settings (key, value) VALUES (:k, :v) ON CONFLICT (key) DO NOTHING;"),
                {"k": k, "v": v},
            )
        print("Seeded default security settings.")


if __name__ == "__main__":
    seed_security_settings()
