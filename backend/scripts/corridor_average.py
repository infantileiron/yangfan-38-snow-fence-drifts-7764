#!/usr/bin/env python3
"""走廊平均雪深命令行入口（薄封装）。

用法（在 backend/ 目录或容器 /app 内）：

    python scripts/corridor_average.py /path/to/批次.csv \
        --line 35 --out /path/to/corridor-average.json

也可以直接运行模块：

    python -m src.business.corridor /path/to/批次.csv

计算只依赖 numpy/scipy 与标准库；结果按批次内容哈希写入内容寻址
产物库，同一批重跑不新增第二份，不同批次并发互不覆盖。
"""

import sys
from pathlib import Path

# 让脚本在仓库 backend/scripts/ 与容器 /app/scripts/ 下都能导入 src 包。
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from src.business.corridor import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
