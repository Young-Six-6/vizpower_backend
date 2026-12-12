"""便捷启动入口： python run_server.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backend.server import main  # noqa: E402

if __name__ == "__main__":
    main()
