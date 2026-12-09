"""生成“导雪栅走廊补测候选点”大批量演示/验收数据（固定种子，可复现）。

用法：
    python -m scripts.generate_corridor_batch --out /tmp/corridor_batch.csv \
        --reference /tmp/corridor_reference.json --n 4800

生成口径与任务场景一致：
* 走廊沿栅 0–300 m、下风向 0–150 m，边界上保证有测点（边界齐全）；
* 真实雪深场的走廊面积复核均值约 35 cm，栅后峰值约 70 cm；
* 候选点密度围着导雪栅（下风向近端深雪带）密、远场稀，
  直接算术平均会系统性偏高，必须做面积加权；
* 输出标准 8 列 CSV（与 backend/src/business/profile.json 表头一致），
  所有候选行的 depth_cm 填写“预测深度”，split=待补测。

参考面积均值用 0.25 m 细网格对真实场积分得到，写入 reference JSON，
供走廊平均结果 ±1.5 cm 复核使用。
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

import numpy as np

SEED = 20261209
SURVEY_ROUND = "YL-1209-CORRIDOR-4800"
X_MIN, X_MAX = 0.0, 300.0
Y_MIN, Y_MAX = 0.0, 150.0


def true_depth(along, downwind):
    """与业务场景对齐的合成雪深场：面积均值约 35 cm、高点约 70 cm。"""
    along = np.asarray(along, dtype=float)
    downwind = np.asarray(downwind, dtype=float)
    # 沿栅方向的堆雪强弱包络（中段最强），叠加沿栅波动
    along_env = 0.62 + 0.38 * np.exp(-((along - 128.0) / 95.0) ** 2)
    crest = 23.0 + 3.5 * np.sin(along / 19.0)
    # 栅后深雪带：峰值约 68–72 cm，带宽约 12–14 m
    drift = 50.0 * along_env * np.exp(-((downwind - crest) / 12.8) ** 2)
    # 远场宽泛浅雪脊
    far_tail = 9.0 * np.exp(-((downwind - 72.0) / 52.0) ** 2)
    # 走廊基底 + 沿栅缓变
    base = 24.5 + 2.2 * np.sin(along / 23.0) + 1.4 * np.cos(downwind / 31.0)
    return np.maximum(0.0, base + drift + far_tail)


def reference_area_mean(grid_step: float = 0.25) -> float:
    gx = np.arange(X_MIN, X_MAX + grid_step / 2, grid_step)
    gy = np.arange(Y_MIN, Y_MAX + grid_step / 2, grid_step)
    gx, gy = np.meshgrid(gx, gy)
    return float(true_depth(gx, gy).mean())


def generate_rows(n: int = 4800, seed: int = SEED):
    rng = np.random.default_rng(seed)
    # 混合抽样：约 74% 集中在栅后近端（指数衰减到约 0–60 m），
    # 约 26% 均匀铺在整个走廊（远场稀但有覆盖）。
    near_mask = rng.random(n) < 0.74
    along = rng.uniform(X_MIN, X_MAX, n)
    near_down = np.clip(-np.log(rng.random(n)) * 15.0, 0.0, 60.0)
    far_down = rng.uniform(Y_MIN, Y_MAX, n)
    downwind = np.where(near_mask, near_down, far_down)

    # 保证四条走廊边界都有测点（“走廊边界齐全”），并让编号稳定。
    edge_slots = rng.choice(n, size=48, replace=False)
    along[edge_slots[0:12]] = X_MIN
    along[edge_slots[12:24]] = X_MAX
    downwind[edge_slots[24:36]] = Y_MIN
    downwind[edge_slots[36:48]] = Y_MAX

    depth = true_depth(along, downwind) + rng.normal(0.0, 0.6, n)
    depth = np.round(np.maximum(0.0, depth), 2)

    rows = []
    for i in range(n):
        along_i = round(float(along[i]), 2)
        down_i = round(float(downwind[i]), 2)
        transect = f"YL-T{int(round(along_i)):03d}"
        rows.append({
            "sample_id": f"YL-C{i + 1:05d}",
            "survey_round": SURVEY_ROUND,
            "transect": transect,
            "along_fence_m": along_i,
            "downwind_m": down_i,
            "split": "待补测",
            "depth_cm": float(depth[i]),  # 补测单候选点的预测深度
        })
    return rows


def write_csv(rows, out_path: Path) -> None:
    columns = [
        "sample_id", "survey_round", "transect", "along_fence_m",
        "downwind_m", "split", "depth_cm",
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="corridor_batch_4800.csv")
    parser.add_argument("--reference", default=None, help="参考复核 JSON 输出路径")
    parser.add_argument("--n", type=int, default=4800)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args(argv)

    rows = generate_rows(args.n, args.seed)
    out = Path(args.out)
    write_csv(rows, out)
    ref_mean = reference_area_mean()
    naive = float(np.mean([row["depth_cm"] for row in rows]))
    reference = {
        "seed": args.seed,
        "n": args.n,
        "survey_round": SURVEY_ROUND,
        "bounds_m": {"along_min": X_MIN, "along_max": X_MAX,
                     "downwind_min": Y_MIN, "downwind_max": Y_MAX},
        "area_review_mean_cm": round(ref_mean, 3),
        "reinforcement_line_cm": 35.0,
        "naive_arithmetic_mean_cm": round(naive, 3),
        "max_depth_cm": round(max(row["depth_cm"] for row in rows), 2),
        "csv": str(out),
    }
    if args.reference:
        ref_path = Path(args.reference)
        ref_path.parent.mkdir(parents=True, exist_ok=True)
        ref_path.write_text(json.dumps(reference, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(reference, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
