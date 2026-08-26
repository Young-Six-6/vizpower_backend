"""便捷启动入口： python run_server.py
等价于 PYTHONPATH=. python -m backend.server，避免脚本模式下相对导入问题。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backend.server import main  # noqa: E402

if __name__ == "__main__":
    main()
