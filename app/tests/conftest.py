import sys
from pathlib import Path

APP_DIR = str(Path(__file__).resolve().parents[1])
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "live_redis: integration checks against a real redis-server (requires REDIS_URL_LIVE)"
    )
