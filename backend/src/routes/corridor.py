"""走廊平均雪深接口：同步计算/幂等复用、canonical 报告查询。"""

from fastapi import APIRouter, Depends, HTTPException

from src.business.corridor import CorridorInputError
from src.config.settings import Session
from src.routes.dependencies import analyst, current_account
from src.schemas.requests import CorridorEvaluateRequest
from src.schemas.resources import corridor_view
from src.services import corridor_reports, datasets

router = APIRouter(prefix="/corridor", dependencies=[Depends(current_account)])


@router.post("/evaluate", status_code=200, summary="计算（或复用）一批测点的走廊平均雪深")
def evaluate(body: CorridorEvaluateRequest, account=Depends(analyst)):
    if body.csv is None and body.dataset_id is None:
        raise HTTPException(422, "需要提供 csv 内容或已登记的 dataset_id。")
    bounds = tuple(body.bounds) if body.bounds else None
    rows = None
    dataset_id = None
    name = body.name or None
    if body.dataset_id is not None:
        with Session() as db:
            dataset = datasets.require(db, body.dataset_id)
            rows = dataset.rows
            dataset_id = dataset.id
            name = name or dataset.name
    try:
        view = corridor_reports.evaluate_payload(
            csv_text=body.csv,
            rows=rows,
            line_cm=float(body.reinforcement_line_cm),
            bounds=bounds,
            name=name,
            actor=account.email,
            dataset_id=dataset_id,
        )
    except CorridorInputError as exc:
        raise HTTPException(422, str(exc)) from exc
    return view


@router.get("/reports", summary="列出全部 canonical 走廊平均报告（每批一份）")
def list_corridor_reports():
    return corridor_reports.list_reports()


@router.get("/reports/{batch_key}", summary="按批次内容哈希读取走廊平均报告")
def get_corridor_report(batch_key: str):
    with Session() as db:
        report = corridor_reports.get_by_key(db, batch_key)
        if report is None:
            raise HTTPException(404, "该批次尚无走廊平均报告。")
        return corridor_view(report)
