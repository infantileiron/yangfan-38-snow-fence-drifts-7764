from fastapi import HTTPException
from fastapi.responses import FileResponse, Response

from src.business.profile import PROFILE
from src.config.settings import ARTIFACTS, Session
from src.constants.workflow import Decision
from src.services import reviews, runs
from src.utils.csv_data import render_csv


def result_keys():
    return [column["key"] for column in PROFILE["result_columns"]]


CORRIDOR_EXPORT_KEYS = ["corridor_average_cm", "reinforcement_line_cm"]


def export_keys(result):
    """明细/交接 CSV 的列：基础结果列；走廊批追加走廊平均与加固线。"""
    keys = result_keys()
    if result is not None and (result.get("corridor") or result.get("corridor_average_cm") is not None):
        keys = keys + CORRIDOR_EXPORT_KEYS
    return keys


def corridor_export_values(result):
    """取本次运行锚定的同一份走廊平均（重跑/签发都沿用它）。"""
    corridor = result.get("corridor") if isinstance(result, dict) else None
    corridor = corridor if isinstance(corridor, dict) else {}
    average = result.get("corridor_average_cm")
    if average is None:
        average = corridor.get("average_cm") or corridor.get("corridor_average_cm")
    line = corridor.get("reinforcement_line_cm", 35.0)
    return {"corridor_average_cm": average, "reinforcement_line_cm": line}


def enrich_export_rows(rows, result):
    """把走廊平均/加固线追加到每一行，供 CSV 导出。"""
    extra = corridor_export_values(result)
    if extra["corridor_average_cm"] is None:
        return rows
    return [{**row, **extra} for row in rows]


def download(run_id):
    with Session() as db:
        run = runs.require(db, run_id)
        if not run.artifact:
            raise HTTPException(409, "计算完成后才能导出。")
        path = ARTIFACTS / run.artifact
        if not path.is_file():
            raise HTTPException(409, "找不到导出产物，请创建新的计算单。")
        return FileResponse(path, media_type="text/csv; charset=utf-8", filename=f"{run_id}-analysis.csv")


def signed_download(run_id):
    with Session() as db:
        run = runs.require(db, run_id)
        review = reviews.lookup(db, run_id)
        if review is None or review.decision != Decision.APPROVE.value:
            raise HTTPException(409, "复核员签发后才能下载交接单。")
        selected = set(review.samples)
        rows = [
            {**row, "reviewer": review.reviewer, "review_note": review.note}
            for row in run.result["rows"] if row["sample_id"] in selected
        ]
        rows = enrich_export_rows(rows, run.result)
        keys = export_keys(run.result) + ["reviewer", "review_note"]
        contents = render_csv(rows, keys, protect=True)
        return Response(
            "\ufeff" + contents,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{run_id}-handoff.csv"'},
        )
