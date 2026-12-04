import os
import sys
from pathlib import Path

os.environ.setdefault("AUTH_ENABLED", "0")
os.environ.setdefault("AUTH_SECRET", "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
os.environ.setdefault("AUTH_DB_URL", "sqlite+aiosqlite:///./.pytest_auth.db")
os.environ.setdefault("ALLOW_REGISTRATION", "1")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))