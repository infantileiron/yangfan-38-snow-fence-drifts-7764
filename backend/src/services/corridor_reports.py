"""走廊平均雪深 canonical 报告的持久化与幂等复用。

同一 ``batch_key``（测点内容哈希）在 ``corridor_reports`` 表中只有一行：
重跑复用既有记录，并发提交靠唯一约束 + 新事务重试兜底，保证不产生第二份、
不互相覆盖。内容寻址 JSON 产物同时写入 ARTIFACTS/corridor。

注意：不在调用方事务里用 ``begin_nested`` 包裹“add + flush”——autoflush
会在保存点快照阶段就把待插行冲出去，唯一约束冲突后会话可能已不可用。
这里用独立短事务 + 冲突重试，对 MySQL/PostgreSQL/SQLite 都稳。
"""

import logging
import time

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError

from src.business.corridor import (
    SCHEMA_VERSION,
    compute_corridor_report,
    save_report_artifact,
)
from src.config.settings import ARTIFACTS, Session
from src.models.corridor import CorridorReport
from src.schemas.resources import corridor_view
from src.services.audit import record

log = logging.getLogger(__name__)

CORRIDOR_ARTIFACT_DIR = ARTIFACTS / "corridor"
_UPSERT_ATTEMPTS = 6


def list_reports():
    with Session() as db:
        reports = db.scalars(
            select(CorridorReport).order_by(CorridorReport.created_at.desc(), CorridorReport.id.desc())
        ).all()
        return [corridor_view(report) for report in reports]


def get_by_key(db, batch_key: str):
    return db.scalar(select(CorridorReport).where(CorridorReport.batch_key == batch_key))


def for_dataset(db, dataset_id: str):
    return db.scalar(
        select(CorridorReport)
        .where(CorridorReport.dataset_id == dataset_id)
        .order_by(CorridorReport.created_at.desc())
        .limit(1)
    )


def _write_artifact(estimate: dict) -> str | None:
    try:
        path = save_report_artifact(estimate, CORRIDOR_ARTIFACT_DIR)
        return f"corridor/{path.name}"
    except Exception:
        log.exception("走廊报告产物写入失败 key=%s", estimate.get("batch_key"))
        return None


def _backfill_linkage(report: CorridorReport, *, dataset_id=None, run_id=None, actor=None) -> None:
    if dataset_id and not report.dataset_id:
        report.dataset_id = dataset_id
    if run_id and not report.run_id:
        report.run_id = run_id
    if actor and not report.actor:
        report.actor = actor


def upsert_report(estimate: dict, *, source: str, actor: str | None = None,
                  dataset_id: str | None = None, run_id: str | None = None,
                  name: str | None = None) -> dict:
    """按 batch_key 取得或创建 canonical 报告，返回资源视图 dict。

    并发同键插入时，输家会遇到唯一约束（或 SQLite 写锁），回滚后在新
    事务里读到赢家已提交的同一行并复用——任何时刻每个 batch_key 只有一份。
    """
    key = estimate["batch_key"]
    last_error: Exception | None = None
    for attempt in range(_UPSERT_ATTEMPTS):
        try:
            with Session.begin() as db:
                existing = get_by_key(db, key)
                if existing is not None:
                    _backfill_linkage(existing, dataset_id=dataset_id, run_id=run_id, actor=actor)
                    if not existing.artifact:
                        existing.artifact = _write_artifact(estimate)
                    return corridor_view(existing, False)

                report = CorridorReport(
                    batch_key=key,
                    dataset_id=dataset_id,
                    run_id=run_id,
                    name=(name or None),
                    source=source,
                    actor=actor,
                    method=estimate["method"],
                    method_version=estimate["method_version"],
                    average_cm=float(estimate["average_cm"]),
                    reinforcement_line_cm=float(estimate["reinforcement_line_cm"]),
                    reinforcement_required=bool(estimate["reinforcement_required"]),
                    naive_mean_cm=estimate.get("naive_mean_cm"),
                    grid_mean_cm=estimate.get("grid_mean_cm"),
                    cross_check_delta_cm=estimate.get("cross_check_delta_cm"),
                    point_count=int(estimate["point_count"]),
                    area_m2=estimate.get("area_m2"),
                    bounds_json=estimate.get("bounds") or {},
                    stats_json=estimate,
                    artifact=_write_artifact(estimate),
                )
                db.add(report)
                db.flush()
                if actor:
                    record(db, actor, "corridor_computed", report.id)
                return corridor_view(report, True)
        except IntegrityError as exc:
            last_error = exc
            log.info("走廊报告批次 %s 并发登记冲突，重试复用（第 %d 次）", key[:12], attempt + 1)
            time.sleep(0.05 * (attempt + 1))
        except OperationalError as exc:
            # 主要是 SQLite 并发写锁；MySQL/PG 上极少出现。
            last_error = exc
            log.warning("走廊报告登记遇到存储忙，重试（第 %d 次）：%s", attempt + 1, exc.orig)
            time.sleep(0.1 * (attempt + 1))

    # 重试耗尽：最后在新事务里只读一次，能读到并发赢家的记录就算幂等成功。
    with Session() as db:
        existing = get_by_key(db, key)
        if existing is not None:
            return corridor_view(existing, False)
    raise last_error or RuntimeError(f"走廊报告登记失败：{key}")


def evaluate_payload(*, csv_text: str | None = None, rows=None, line_cm: float = 35.0,
                     bounds=None, name: str | None = None, actor: str | None = None,
                     dataset_id: str | None = None):
    """同步计算并登记一份走廊报告（独立事务）。返回视图 dict。"""
    estimate = compute_corridor_report(
        rows=rows, csv_text=csv_text, line_cm=line_cm, bounds=bounds,
    )
    return upsert_report(
        estimate, source="api", actor=actor, dataset_id=dataset_id, name=name,
    )


def resolve_run_corridor(*, run_id: str, dataset_id: str | None, actor: str | None,
                         label: str | None, result: dict) -> dict | None:
    """worker 计算完成后把 run 结果里的走廊估计锚定到 canonical 报告。

    重跑同一数据集时 batch_key 相同，这里取回既有报告，使 Run.result
    中的走廊平均与报告 id 在多次运行间保持一致（不新增第二份）。
    """
    estimate = result.get("corridor")
    if not isinstance(estimate, dict) or estimate.get("schema") != SCHEMA_VERSION:
        return None
    view = upsert_report(
        estimate, source="run", actor=actor or "worker",
        dataset_id=dataset_id, run_id=run_id, name=label,
    )
    result["corridor"] = view
    result["corridor_average_cm"] = view["average_cm"]
    for metric in result.get("metrics", []):
        if metric.get("label") == "走廊平均雪深（cm）":
            metric["value"] = round(view["average_cm"], 2)
            break
    return view
