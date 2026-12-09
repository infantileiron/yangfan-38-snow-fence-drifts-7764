from fastapi import HTTPException, Response

from src.business.profile import PROFILE
from src.config.settings import Session
from src.schemas.resources import corridor_view, dataset_view, review_view, run_view
from src.services import corridor_reports, datasets, reviews, runs
from src.utils.csv_data import render_csv


def dataset_details(dataset_id):
    with Session() as db:
        return dataset_view(datasets.require(db, dataset_id), include_rows=True)


def dataset_csv(dataset_id):
    with Session() as db:
        dataset = datasets.require(db, dataset_id)
        contents = render_csv(dataset.rows, [field["key"] for field in PROFILE["columns"]])
        return Response(contents, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="{dataset_id}-input.csv"',
        })


def run_details(run_id):
    with Session() as db:
        result = run_view(runs.require(db, run_id), include_result=True)
        review = reviews.lookup(db, run_id)
        result["review"] = review_view(review) if review else None
        return result


def dataset_corridor(dataset_id):
    with Session() as db:
        dataset = datasets.require(db, dataset_id)
        report = corridor_reports.for_dataset(db, dataset.id)
        if report is None:
            raise HTTPException(404, "该数据版本尚未计算走廊平均雪深，请先提交走廊计算。")
        return corridor_view(report)


def run_corridor(run_id):
    with Session() as db:
        run = runs.require(db, run_id)
        if run.result and isinstance(run.result.get("corridor"), dict):
            return run.result["corridor"]
        report = corridor_reports.for_dataset(db, run.dataset_id)
        if report is None:
            raise HTTPException(404, "该计算单尚未产出走廊平均雪深。")
        return corridor_view(report)
