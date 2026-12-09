from datetime import datetime

from sqlalchemy import Boolean, Float, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, new_id, utcnow


class CorridorReport(Base):
    """同一批测点的“走廊平均雪深” canonical 记录。

    ``batch_key`` 是方法版本 + 走廊边界 + 全部测点数值的内容哈希，
    带唯一约束：同一批测点重跑只复用同一份走廊平均，两批不同测点
    各自一行，并发插入由唯一约束 + 保存点兜底，不会互相覆盖。
    """

    __tablename__ = "corridor_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    batch_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    dataset_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    run_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    source: Mapped[str] = mapped_column(String(20), default="api")  # api / run / cli
    actor: Mapped[str | None] = mapped_column(String(160), nullable=True)
    method: Mapped[str] = mapped_column(String(60))
    method_version: Mapped[str] = mapped_column(String(40))
    average_cm: Mapped[float] = mapped_column(Float)
    reinforcement_line_cm: Mapped[float] = mapped_column(Float, default=35.0)
    reinforcement_required: Mapped[bool] = mapped_column(Boolean, default=False)
    naive_mean_cm: Mapped[float | None] = mapped_column(Float, nullable=True)
    grid_mean_cm: Mapped[float | None] = mapped_column(Float, nullable=True)
    cross_check_delta_cm: Mapped[float | None] = mapped_column(Float, nullable=True)
    point_count: Mapped[int] = mapped_column(Integer, default=0)
    area_m2: Mapped[float | None] = mapped_column(Float, nullable=True)
    bounds_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    stats_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    artifact: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
