"""走廊平均雪深核心算法验收测试（不依赖数据库/网络）。

覆盖任务的硬性口径：
* 约 4,800 个密度偏差测点下，面积加权走廊平均与整段面积复核差 ≤ 1.5 cm；
* 朴素算术平均确实被“栅密远稀”带偏（证明校正必要）；
* 同批内容指纹稳定且与行序/编号无关；
* 文件产物库重跑不新增记录、并发批次互不覆盖；
* 命令行入口可直接运行并输出同一结果。
"""

import json
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np
import pytest

from src.business.corridor import (
    DEFAULT_REINFORCEMENT_LINE_CM,
    CorridorInputError,
    compute_corridor_report,
    corridor_average,
    load_index,
    normalize_points,
    save_report_artifact,
)
from scripts.generate_corridor_batch import generate_rows, reference_area_mean

BACKEND_DIR = Path(__file__).resolve().parents[1]
TOLERANCE_CM = 1.5


@pytest.fixture(scope="module")
def batch():
    rows = generate_rows(4800, seed=20261209)
    reference = reference_area_mean()
    return rows, reference


def test_area_weighted_average_matches_area_review(batch):
    rows, reference = batch
    report = compute_corridor_report(rows=rows, line_cm=DEFAULT_REINFORCEMENT_LINE_CM)
    diff = abs(report["average_cm"] - reference)
    assert diff <= TOLERANCE_CM, f"走廊平均 {report['average_cm']} vs 面积复核 {reference:.3f}，差 {diff:.3f} cm"
    # 两种独立面积算法应当互相印证
    assert report["cross_check_delta_cm"] < 0.5
    assert report["area_coverage"] >= 0.999
    assert report["point_count"] == 4800


def test_naive_mean_is_biased_by_fence_dense_sampling(batch):
    rows, reference = batch
    naive = float(np.mean([r["depth_cm"] for r in rows]))
    # 本合成批的抽样设计使算术平均显著偏高；若该断言失效说明测试夹具变了
    assert naive - reference > 2.0
    report = compute_corridor_report(rows=rows)
    assert abs(report["naive_mean_cm"] - round(naive, 3)) <= 0.001
    assert abs(report["average_cm"] - reference) <= TOLERANCE_CM


def test_convenience_entry_returns_float(batch):
    rows, reference = batch
    value = corridor_average(rows)
    assert isinstance(value, float)
    assert abs(value - reference) <= TOLERANCE_CM


def test_batch_key_stable_order_and_ids(batch):
    rows, _ = batch
    r1 = compute_corridor_report(rows=rows)
    shuffled = list(reversed(rows))
    renamed = [{**r, "sample_id": f"X{i:05d}"} for i, r in enumerate(rows)]
    r2 = compute_corridor_report(rows=shuffled)
    r3 = compute_corridor_report(rows=renamed)
    assert r1["batch_key"] == r2["batch_key"] == r3["batch_key"]
    assert r1["average_cm"] == r2["average_cm"] == r3["average_cm"]


def test_explicit_bounds_and_simplified_headers(tmp_path):
    text = (
        "测点,沿栅桩距,下风向距离,预测深度\n"
        "A,0,0,20\nB,100,0,40\nC,0,50,30\nD,100,50,60\n"
        "E,50,25,35\nF,50,5,45\n"
    )
    report = compute_corridor_report(csv_text=text, bounds=(0, 100, 0, 50), line_cm=35)
    assert report["point_count"] == 6
    assert report["bounds"] == {
        "along_min_m": 0.0, "along_max_m": 100.0,
        "downwind_min_m": 0.0, "downwind_max_m": 50.0,
    }
    assert 0 <= report["average_cm"] <= 60
    # 显式边界与数据包络不同也能计算
    assert report["area_m2"] == 5000.0


def test_missing_depth_raises():
    rows = [
        {"sample_id": "A", "along_fence_m": 0, "downwind_m": 0, "depth_cm": None},
        {"sample_id": "B", "along_fence_m": 10, "downwind_m": 10, "depth_cm": 30},
        {"sample_id": "C", "along_fence_m": 20, "downwind_m": 20, "depth_cm": 40},
    ]
    with pytest.raises(CorridorInputError):
        compute_corridor_report(rows=rows)


def test_too_few_points():
    with pytest.raises(CorridorInputError):
        normalize_points([(0, 0, 10), (1, 1, 11)])


def test_file_store_rerun_single_record_and_concurrent_isolation(tmp_path, batch):
    rows, _ = batch
    store = tmp_path / "corridor-store"
    r1 = compute_corridor_report(rows=rows)
    path1 = save_report_artifact(r1, store)
    r2 = compute_corridor_report(rows=list(reversed(rows)))
    path2 = save_report_artifact(r2, store)
    assert path1 == path2 and path1.name == f"{r1['batch_key']}.json"
    index = load_index(store)
    assert len(index) == 1 and r1["batch_key"] in index

    # 4 个线程并发写同一批 + 2 个不同批，最终每个键只有一个文件/索引条目
    other = generate_rows(1200, seed=777)
    r_other = compute_corridor_report(rows=other)
    errors = []

    def write(report):
        try:
            save_report_artifact(report, store)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    reports_same = [compute_corridor_report(rows=rows) for _ in range(4)]
    reports_diff = [r_other, compute_corridor_report(rows=generate_rows(1200, seed=999))]
    threads = [threading.Thread(target=write, args=(r,)) for r in reports_same + reports_diff]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    json_files = [p for p in store.glob("*.json") if p.name != "index.json"]
    assert len(json_files) == 3  # 同批 1 份 + 两个不同批
    assert len(load_index(store)) == 3
    for p in json_files:
        json.loads(p.read_text(encoding="utf-8"))  # 无损坏


def test_cli_end_to_end(tmp_path, batch):
    rows, reference = batch
    csv_path = tmp_path / "batch.csv"
    # 用仓库生成器同款 CSV 写出
    from scripts.generate_corridor_batch import write_csv
    write_csv(rows, csv_path)
    out_json = tmp_path / "out.json"
    store = tmp_path / "cli-store"
    proc = subprocess.run(
        [sys.executable, "-m", "src.business.corridor", str(csv_path),
         "--line", "35", "--artifacts-dir", str(store), "--out", str(out_json)],
        cwd=str(BACKEND_DIR), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert abs(payload["average_cm"] - reference) <= TOLERANCE_CM
    assert payload["reinforcement_required"] is True
    index = load_index(store)
    assert len(index) == 1
    # 重跑同一命令：产物库仍只有一份
    proc2 = subprocess.run(
        [sys.executable, "-m", "src.business.corridor", str(csv_path),
         "--artifacts-dir", str(store)],
        cwd=str(BACKEND_DIR), capture_output=True, text=True, timeout=120,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert len(load_index(store)) == 1
    assert len([p for p in store.glob("*.json") if p.name != "index.json"]) == 1
