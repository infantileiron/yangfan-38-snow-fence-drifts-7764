"""pytest 环境引导：在导入 src.config.settings 之前固定本地存储口径。

验收/评分若使用 Compose 的 MySQL/Redis 环境，会由外部环境变量提供；
这里只保证仓库自带测试在任意机器上用 SQLite + 临时产物目录即可运行。
"""

import os
import tempfile
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent
_TMP = Path(tempfile.mkdtemp(prefix="yangfan-corridor-pytest-"))
_DB = _TMP / "corridor-pytest.db"

os.environ.setdefault("DATABASE_URL", f"sqlite:///{_DB}")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")
os.environ.setdefault("JWT_SECRET", "pytest-local-secret-at-least-32-characters-long")
os.environ.setdefault("JWT_ISSUER", "yangfan-pytest")
os.environ.setdefault("ARTIFACTS_DIR", str(_TMP / "artifacts"))
os.environ.setdefault("SEED_DEMO", "true")

import sys  # noqa: E402

if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
