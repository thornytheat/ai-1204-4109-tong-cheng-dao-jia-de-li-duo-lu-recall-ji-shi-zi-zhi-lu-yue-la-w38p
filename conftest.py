"""仓库根 pytest 引导：在未显式设置 PYTHONPATH=src 时也能导入 src 布局包。

纯标准库项目本身不依赖第三方包；此文件仅把 ``src`` 加入 ``sys.path``，
保证 ``pytest`` 从仓库根或任意子目录收集 ``tests/`` 时均可导入
``local_service_dispatch``。
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
