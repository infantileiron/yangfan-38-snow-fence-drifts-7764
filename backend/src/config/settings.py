import os
from pathlib import Path

from redis import Redis
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.environ["DATABASE_URL"]
_engine_kwargs = {"pool_pre_ping": True, "pool_recycle": 240}
if DATABASE_URL.startswith("sqlite"):
    # 本地/验收可能直接用 SQLite；并发登记走廊报告时给写锁留出等待时间。
    _engine_kwargs["connect_args"] = {"timeout": 30}
engine = create_engine(DATABASE_URL, **_engine_kwargs)
Session = sessionmaker(engine, expire_on_commit=False)
redis = Redis.from_url(os.environ["REDIS_URL"], socket_timeout=3, socket_connect_timeout=3)
JWT_SECRET = os.environ["JWT_SECRET"]
JWT_ISSUER = os.environ["JWT_ISSUER"]
ARTIFACTS = Path(os.getenv("ARTIFACTS_DIR", "/artifacts"))
SEED_DEMO = os.getenv("SEED_DEMO", "false").lower() == "true"
