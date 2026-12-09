"""走廊平均报告的持久化幂等、并发隔离与复核交接链路测试。

依赖 backend/conftest.py 注入的 SQLite 临时库与临时产物目录，
不需要 MySQL/Redis/Docker；测试自带 analyst/reviewer 账号。
"""

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from migrations.bootstrap import migrate
from src.business.profile import PROFILE
from src.config.settings import Session, engine
from src.main import app
from src.models.account import Account
from src.models.corridor import CorridorReport
from src.services import corridor_reports
from src.services.executor import claim, execute
from src.utils.csv_data import render_csv
from src.utils.passwords import hash_password
from scripts.generate_corridor_batch import generate_rows, reference_area_mean

COLUMNS = [column["key"] for column in PROFILE["columns"]]
ANALYST_EMAIL = "pytest-analyst@example.local"
REVIEWER_EMAIL = "pytest-reviewer@example.local"
PASSWORD = "pytest-pass-2026"

migrate(engine)


@pytest.fixture(scope="module")
def csv_text():
    rows = generate_rows(4800, seed=20261209)
    return render_csv(rows, COLUMNS), reference_area_mean()


@pytest.fixture(scope="module")
def client():
    migrate(engine)
    with Session.begin() as db:
        for email, role in ((ANALYST_EMAIL, "analyst"), (REVIEWER_EMAIL, "reviewer")):
            if db.get(Account, email) is None:
                db.add(Account(email=email, role=role, password_hash=hash_password(PASSWORD)))
    with TestClient(app) as test_client:
        yield test_client


def _token(client, email=ANALYST_EMAIL):
    response = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()["token"]


def test_evaluate_accuracy_idempotency_and_auth(client, csv_text):
    text, reference = csv_text
    analyst = {"Authorization": f"Bearer {_token(client)}"}

    assert client.get("/api/corridor/reports").status_code == 401

    response = client.post("/api/corridor/evaluate", headers=analyst,
                           json={"name": "pytest批A", "csv": text, "reinforcement_line_cm": 35})
    assert response.status_code == 200, response.text
    report = response.json()
    assert abs(report["average_cm"] - reference) <= 1.5
    assert report["reinforcement_required"] is True
    key, report_id = report["batch_key"], report["id"]

    # 同批重跑：同一个 canonical 记录，created=False
    again = client.post("/api/corridor/evaluate", headers=analyst, json={"csv": text})
    assert again.status_code == 200
    assert again.json()["id"] == report_id
    assert again.json()["created"] is False

    listing = client.get("/api/corridor/reports", headers=analyst).json()
    assert len([item for item in listing if item["batch_key"] == key]) == 1

    fetched = client.get(f"/api/corridor/reports/{key}", headers=analyst)
    assert fetched.status_code == 200 and fetched.json()["id"] == report_id

    bad = client.post("/api/corridor/evaluate", headers=analyst, json={"csv": "no,header\n1,2\n"})
    assert bad.status_code == 422


def test_concurrent_same_and_distinct_batches_share_or_split_records(csv_text):
    text_a, _ = csv_text
    text_b = render_csv(generate_rows(4700, seed=999), COLUMNS)

    ids_same = []
    thread_errors = []
    barrier = threading.Barrier(8)

    def same():
        try:
            barrier.wait()
            ids_same.append(corridor_reports.evaluate_payload(csv_text=text_a, actor="pytest-conc")["id"])
        except BaseException as exc:  # noqa: BLE001
            thread_errors.append(exc)

    threads = [threading.Thread(target=same) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not thread_errors, thread_errors
    assert len(ids_same) == 8 and len(set(ids_same)) == 1

    outcomes = []
    barrier2 = threading.Barrier(4)

    def distinct(tag, text):
        try:
            barrier2.wait()
            view = corridor_reports.evaluate_payload(csv_text=text, actor=f"pytest-{tag}")
            outcomes.append((tag, view["id"], view["batch_key"]))
        except BaseException as exc:  # noqa: BLE001
            thread_errors.append(exc)

    threads = [
        threading.Thread(target=distinct, args=("A", text_a)),
        threading.Thread(target=distinct, args=("B", text_b)),
        threading.Thread(target=distinct, args=("A2", text_a)),
        threading.Thread(target=distinct, args=("B2", text_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not thread_errors, thread_errors
    assert len(outcomes) == 4
    assert len({item[1] for item in outcomes}) == 2
    assert len({item[2] for item in outcomes}) == 2

    with Session() as db:
        rows = db.scalars(select(CorridorReport)).all()
        keys = [row.batch_key for row in rows]
        assert len(keys) == len(set(keys))  # 唯一约束下无重复批次记录


def test_run_review_handoff_packets_reuse_corridor_result(client, csv_text):
    text, reference = csv_text
    analyst = {"Authorization": f"Bearer {_token(client)}"}
    reviewer = {"Authorization": f"Bearer {_token(client, REVIEWER_EMAIL)}"}

    # 先用同步接口取得本批 canonical 报告
    evaluated = client.post("/api/corridor/evaluate", headers=analyst, json={"csv": text}).json()
    canonical_id = evaluated["id"]

    imported = client.post("/api/datasets", headers=analyst,
                           json={"name": "pytest走廊4800", "csv": text})
    assert imported.status_code == 200, imported.text
    dataset_id = imported.json()["id"]

    queued = client.post("/api/runs", headers=analyst,
                         json={"dataset_id": dataset_id, "label": "pytest走廊平均", "parameter": 35})
    assert queued.status_code == 202, queued.text
    run_id = queued.json()["id"]

    job = claim()
    assert job is not None and job[0] == run_id
    execute(job)

    detail = client.get(f"/api/runs/{run_id}", headers=analyst).json()
    assert detail["status"] == "succeeded", detail.get("error")
    result = detail["result"]
    assert result["mode"] == "corridor-area"
    assert abs(result["corridor_average_cm"] - reference) <= 1.5
    # 运行结果锚定到同一份 canonical 走廊平均（不新增第二份）
    assert result["corridor"]["id"] == canonical_id

    corridor_endpoint = client.get(f"/api/runs/{run_id}/corridor", headers=analyst)
    assert corridor_endpoint.status_code == 200
    assert corridor_endpoint.json()["id"] == canonical_id
    dataset_corridor = client.get(f"/api/datasets/{dataset_id}/corridor", headers=analyst)
    assert dataset_corridor.status_code == 200
    assert dataset_corridor.json()["id"] == canonical_id

    run_csv = client.get(f"/api/runs/{run_id}/csv", headers=analyst)
    assert run_csv.status_code == 200
    header = run_csv.text.splitlines()[0].lstrip("﻿")
    assert "corridor_average_cm" in header and "reinforcement_line_cm" in header

    sample_id = result["rows"][0]["sample_id"]
    reviewed = client.post(f"/api/runs/{run_id}/review", headers=reviewer, json={
        "decision": "approve", "samples": [sample_id],
        "note": "pytest 复核签发：交接单沿用本次走廊平均结果。",
    })
    assert reviewed.status_code == 201, reviewed.text

    handoff = client.get(f"/api/runs/{run_id}/handoff.csv", headers=reviewer)
    assert handoff.status_code == 200
    hheader = handoff.text.splitlines()[0].lstrip("﻿")
    assert "corridor_average_cm" in hheader and "reviewer" in hheader
    assert sample_id in handoff.text
    assert str(result["corridor_average_cm"]) in handoff.text or "35.77" in handoff.text

    packets = client.get(f"/api/domain/snow-transect-packets/{run_id}", headers=analyst)
    assert packets.status_code == 200
    payload = packets.json()
    assert payload["corridor"]["batch_key"] == evaluated["batch_key"]
    assert payload["corridor_average_cm"] == result["corridor_average_cm"]
    assert payload["transect_packets"]


def test_rerun_same_dataset_run_reuses_single_report(client, csv_text):
    text, _ = csv_text
    analyst = {"Authorization": f"Bearer {_token(client)}"}
    dataset_id = client.post("/api/datasets", headers=analyst,
                             json={"name": "pytest重跑批", "csv": text}).json()["id"]

    run_ids = []
    for _ in range(2):
        queued = client.post("/api/runs", headers=analyst,
                             json={"dataset_id": dataset_id, "label": "重跑", "parameter": 35})
        run_ids.append(queued.json()["id"])
        job = claim()
        execute(job)

    report_ids = set()
    for run_id in run_ids:
        detail = client.get(f"/api/runs/{run_id}", headers=analyst).json()
        assert detail["status"] == "succeeded", detail.get("error")
        report_ids.add(detail["result"]["corridor"]["id"])
    assert len(report_ids) == 1
