import os
import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

# Deterministic test encryption key (64 hex chars = 32 bytes)
os.environ.setdefault("ENCRYPTION_KEY", "a" * 64)
