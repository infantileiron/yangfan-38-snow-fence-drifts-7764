"""走廊平均雪深：按测点代表面积加权的密度偏差校正估计。

业务背景
--------
补测候选点围着导雪栅密、远场稀，直接对测点深度做算术平均会把密点区
（栅后堆雪带，雪深更大）的权重放大，得到偏高的“平均雪深”，无法与
复核签发的整段面积复核（约 35 cm，加固线 35 cm）对齐。

本模块把每个测点的深度按其在走廊内的 Voronoi（泰森多边形）代表面积
加权：密点单元小、稀点单元大，加权和等价于对最近邻重建雪深场在走廊
域上的面积积分。另用细网格线性插值积分做独立交叉复核。

设计约束
--------
* 约 4,800 点：Voronoi + 裁剪约 0.1 s，网格复核约 0.1 s；
* 只依赖 numpy / scipy / 标准库，可被 API、worker 与命令行共用；
* ``batch_key`` 由方法版本、走廊边界与全部 (沿栅, 下风, 深度) 数值
  内容哈希得到——同一批测点重跑得到同一把键，不同批次互不相同；
* 产物按 ``batch_key`` 内容寻址、原子替换，并维护带文件锁的索引，
  因此重跑不产生第二份走廊平均，并发批次互不覆盖。

该模块不导入项目内其他模块，既能 ``python -m src.business.corridor``
运行，也能直接 ``python corridor.py <csv>`` 运行。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import resource
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from scipy.spatial import Voronoi

METHOD_VERSION = "corridor-voronoi-area-v1"
SCHEMA_VERSION = "yangfan.corridor-report/v1"
DEFAULT_REINFORCEMENT_LINE_CM = 35.0
MIN_POINTS = 3
MAX_GRID_CELLS = 300_000
METHOD_DISAGREE_WARN_CM = 1.0


class CorridorInputError(ValueError):
    """输入口径不成立（缺列、坐标/深度非法、点数不足等）。"""


# ---------------------------------------------------------------------------
# 表头与行归一化
# ---------------------------------------------------------------------------

def _norm_header(value) -> str:
    """把表头归一化为可比较的小写串：去空白、单位、括号与下划线。"""
    if value is None:
        return ""
    text = str(value).strip().lower()
    text = text.replace("（", "(").replace("）", ")")
    text = re.sub(r"[\s_\-:：/\\]+", "", text)
    text = re.sub(r"\(.*?\)", "", text)  # 去掉 (m) / （cm） 单位注记
    return text


_ALIASES = {
    "sample_id": {"sampleid", "id", "pointid", "测点编号", "测点号", "编号"},
    "transect": {"transect", "transectid", "样线编号", "样线", "测线"},
    "along": {
        "alongfencem", "alongfence", "alongm", "along", "x", "alongfencem2",
        "沿栅桩距", "沿栅桩距m", "沿栅距离", "沿栅距离m", "沿栅位置", "桩距",
    },
    "downwind": {
        "downwindm", "downwind", "downwinddistancem", "downwinddistance",
        "downwindm2", "y", "下风向距离", "下风向距离m", "下风距离",
        "下风距离m", "下风向位置", "下风位置",
    },
    "depth": {
        "depthcm", "depth", "snowdepthcm", "snowdepth", "depthestimatecm",
        "depthestimate", "predicteddepthcm", "predicteddepth", "preddepthcm",
        "preddepth", "measuredepthcm", "实测雪深", "实测雪深cm", "雪深",
        "雪深cm", "预测深度", "预测深度cm", "预测雪深", "预测雪深cm",
    },
}


def _pick(row: dict, kind: str):
    """从一行字典中按别名集合取值；返回 (原始键, 值) 或 (None, None)。"""
    normalized = {_norm_header(key): key for key in row.keys()}
    for alias in _ALIASES[kind]:
        key = normalized.get(alias)
        if key is not None:
            return key, row[key]
    # 退回：原始键（未归一化）精确匹配常见英文名
    for key, value in row.items():
        if str(key).strip().lower() in _ALIASES[kind]:
            return key, value
    return None, None


def _to_float(value, label: str, sample: str | None = None) -> float:
    if value is None:
        raise CorridorInputError(f"{sample or '测点'} 的{label}为空。")
    if isinstance(value, bool):
        raise CorridorInputError(f"{sample or '测点'} 的{label}不是数字。")
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip().replace("，", ",")
        if text == "":
            raise CorridorInputError(f"{sample or '测点'} 的{label}为空。")
        try:
            number = float(text)
        except ValueError as exc:
            raise CorridorInputError(
                f"{sample or '测点'} 的{label}「{value}」不是数字。"
            ) from exc
    if not math.isfinite(number):
        raise CorridorInputError(f"{sample or '测点'} 的{label}必须是有限数值。")
    return 0.0 if number == 0 else number  # 统一 -0.0


def parse_csv_text(text: str) -> list[dict]:
    """宽容解析测点 CSV（兼容项目标准 8 列与简化的坐标+深度表头）。"""
    if text is None or not str(text).strip():
        raise CorridorInputError("CSV 内容为空。")
    try:
        reader = csv.DictReader(io.StringIO(str(text).lstrip("﻿"), newline=""))
        if not reader.fieldnames:
            raise CorridorInputError("CSV 缺少表头。")
        raw_rows = list(reader)
    except csv.Error as exc:
        raise CorridorInputError(f"CSV 格式错误：{exc}") from exc
    if not raw_rows:
        raise CorridorInputError("CSV 至少需要一条测点记录。")
    return raw_rows


def normalize_points(rows) -> list[dict]:
    """把多种行表示（项目 ORM 行、CSV 字符串行、(x,y,z) 序列）归一化。

    返回 ``[{"sample_id", "transect", "x", "y", "z"}]``，坐标单位米、
    深度单位厘米。
    """
    if isinstance(rows, (str, bytes)):
        rows = parse_csv_text(rows.decode("utf-8") if isinstance(rows, bytes) else rows)
    points: list[dict] = []
    for index, row in enumerate(rows, start=1):
        if isinstance(row, (list, tuple)):
            if len(row) < 3:
                raise CorridorInputError(f"第 {index} 行至少需要 (沿栅, 下风, 深度) 三个值。")
            x = _to_float(row[0], "沿栅坐标", f"第{index}行")
            y = _to_float(row[1], "下风坐标", f"第{index}行")
            z = _to_float(row[2], "雪深", f"第{index}行")
            points.append({"sample_id": f"C{index:05d}", "transect": "", "x": x, "y": y, "z": z})
            continue
        if not isinstance(row, dict):
            raise CorridorInputError(f"第 {index} 行不是有效的测点记录。")
        id_key, sample_id = _pick(row, "sample_id")
        _, transect = _pick(row, "transect")
        _, x_value = _pick(row, "along")
        _, y_value = _pick(row, "downwind")
        _, z_value = _pick(row, "depth")
        sample_label = str(sample_id) if sample_id not in (None, "") else f"第{index}行"
        if x_value is None or y_value is None or z_value is None:
            missing = [
                name for name, value in (("沿栅坐标", x_value), ("下风坐标", y_value), ("深度", z_value))
                if value is None
            ]
            raise CorridorInputError(
                f"测点 {sample_label} 缺少{'/'.join(missing)}列；需要沿栅位置、下风向位置与深度。"
            )
        x = _to_float(x_value, "沿栅坐标", sample_label)
        y = _to_float(y_value, "下风坐标", sample_label)
        z = _to_float(z_value, "深度", sample_label)
        points.append({
            "sample_id": str(sample_id).strip() if sample_id not in (None, "") else f"C{index:05d}",
            "transect": str(transect).strip() if transect not in (None, "") else "",
            "x": x, "y": y, "z": z,
        })
    if len(points) < MIN_POINTS:
        raise CorridorInputError(f"走廊平均至少需要 {MIN_POINTS} 个测点，当前 {len(points)} 个。")
    return points


def resolve_bounds(points: list[dict], bounds=None) -> tuple[float, float, float, float]:
    """走廊边界：显式参数优先，否则取测点坐标的完整包络（边界齐全时即走廊）。"""
    if bounds is not None:
        try:
            xmin, xmax, ymin, ymax = (float(v) for v in bounds)
        except (TypeError, ValueError) as exc:
            raise CorridorInputError("走廊边界格式应为 xmin,xmax,ymin,ymax。") from exc
        if not all(math.isfinite(v) for v in (xmin, xmax, ymin, ymax)):
            raise CorridorInputError("走廊边界必须是有限数值。")
    else:
        xs = [p["x"] for p in points]
        ys = [p["y"] for p in points]
        xmin, xmax = min(xs), max(xs)
        ymin, ymax = min(ys), max(ys)
    if xmax <= xmin or ymax <= ymin:
        raise CorridorInputError("走廊边界退化：沿栅或下风方向的跨度必须为正。")
    if xmax - xmin > 100_000 or ymax - ymin > 100_000:
        raise CorridorInputError("走廊坐标跨度超出合理范围（≤100,000 m），请核对单位。")
    return xmin, xmax, ymin, ymax


def deduplicate(points: list[dict]):
    """合并完全同坐标的测点（深度取均值），返回 (xs, ys, zs, merged_count)。"""
    buckets: dict[tuple[float, float], list[float]] = {}
    for p in points:
        buckets.setdefault((p["x"], p["y"]), []).append(p["z"])
    coords = sorted(buckets.items(), key=lambda kv: (kv[0][0], kv[0][1]))
    xs = np.asarray([c[0] for c, _ in coords], dtype=float)
    ys = np.asarray([c[1] for c, _ in coords], dtype=float)
    zs = np.asarray([float(np.mean(values)) for _, values in coords], dtype=float)
    merged = len(points) - len(coords)
    return xs, ys, zs, merged


# ---------------------------------------------------------------------------
# 面积加权估计
# ---------------------------------------------------------------------------

def _clip_polygon(poly: list[tuple[float, float]], rect) -> list[tuple[float, float]]:
    """Sutherland–Hodgman 把多边形裁剪到矩形 (xmin,xmax,ymin,ymax)。"""
    xmin, xmax, ymin, ymax = rect

    def cross(a, b, axis, bound):
        denom = b[axis] - a[axis]
        if abs(denom) < 1e-15:
            return a
        t = (bound - a[axis]) / denom
        return (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))

    clipped = [(float(x), float(y)) for x, y in poly]
    for axis, bound, keep_greater in ((0, xmin, True), (0, xmax, False),
                                      (1, ymin, True), (1, ymax, False)):
        out: list[tuple[float, float]] = []
        if not clipped:
            break
        prev = clipped[-1]
        prev_inside = prev[axis] >= bound - 1e-12 if keep_greater else prev[axis] <= bound + 1e-12
        for cur in clipped:
            cur_inside = cur[axis] >= bound - 1e-12 if keep_greater else cur[axis] <= bound + 1e-12
            if cur_inside != prev_inside:
                out.append(cross(prev, cur, axis, bound))
            if cur_inside:
                out.append(cur)
            prev, prev_inside = cur, cur_inside
        # 去除连续重复点，避免面积计算出现退化边
        deduped = []
        for point in out:
            if not deduped or abs(point[0] - deduped[-1][0]) > 1e-10 or abs(point[1] - deduped[-1][1]) > 1e-10:
                deduped.append(point)
        clipped = deduped
    return clipped


def _polygon_area(poly: list[tuple[float, float]]) -> float:
    if len(poly) < 3:
        return 0.0
    total = 0.0
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
        total += x1 * y2 - x2 * y1
    return abs(total) * 0.5


def voronoi_area_weights(xs, ys, rect):
    """计算每个测点的 Voronoi 单元与走廊矩形相交面积作为权重。

    在走廊外围加一圈足够远的哨兵点，使所有真实测点的单元有界；哨兵的
    中分线落在走廊之外，不改变走廊内的单元划分。
    """
    xmin, xmax, ymin, ymax = rect
    n = len(xs)
    span = max(xmax - xmin, ymax - ymin)
    margin = max(span * 4.0, 1000.0)
    sentinels = np.array([
        [xmin - margin, ymin - margin], [xmax + margin, ymin - margin],
        [xmax + margin, ymax + margin], [xmin - margin, ymax + margin],
        [(xmin + xmax) / 2.0, ymin - margin], [(xmin + xmax) / 2.0, ymax + margin],
        [xmin - margin, (ymin + ymax) / 2.0], [xmax + margin, (ymin + ymax) / 2.0],
    ], dtype=float)
    sites = np.vstack([np.column_stack([xs, ys]), sentinels])
    vor = Voronoi(sites)
    weights = np.zeros(n, dtype=float)
    unbounded = 0
    for i in range(n):
        region = vor.regions[vor.point_region[i]]
        if not region or -1 in region:
            unbounded += 1
            continue
        polygon = [tuple(vor.vertices[vertex]) for vertex in region]
        weights[i] = _polygon_area(_clip_polygon(polygon, rect))
    del vor
    return weights, {"unbounded_cells": unbounded}


def grid_integral_mean(xs, ys, zs, rect, resolution_m: float | None = None):
    """细网格线性插值（凸包外退化为最近邻）后对走廊网格取面积平均。"""
    from scipy.interpolate import griddata

    xmin, xmax, ymin, ymax = rect
    area = (xmax - xmin) * (ymax - ymin)
    if resolution_m is None:
        resolution_m = max(0.5, math.sqrt(area / MAX_GRID_CELLS))
    nx = max(2, int(round((xmax - xmin) / resolution_m)) + 1)
    ny = max(2, int(round((ymax - ymin) / resolution_m)) + 1)
    # 双保险：限制网格总量
    while nx * ny > MAX_GRID_CELLS * 2:
        resolution_m *= 1.25
        nx = max(2, int(round((xmax - xmin) / resolution_m)) + 1)
        ny = max(2, int(round((ymax - ymin) / resolution_m)) + 1)
    gx = np.linspace(xmin, xmax, nx)
    gy = np.linspace(ymin, ymax, ny)
    grid_x, grid_y = np.meshgrid(gx, gy)
    grid_points = np.column_stack([grid_x.ravel(), grid_y.ravel()])
    sites = np.column_stack([xs, ys])
    linear = griddata(sites, zs, grid_points, method="linear")
    nearest = griddata(sites, zs, grid_points, method="nearest")
    filled = np.where(np.isnan(linear), nearest, linear)
    return float(filled.mean()), float(resolution_m), int(nx * ny)


def area_weighted_mean(xs, ys, zs, rect):
    """主估计：Voronoi 代表面积加权平均； tessellation 异常时退回网格法。"""
    domain_area = (rect[1] - rect[0]) * (rect[3] - rect[2])
    try:
        weights, info = voronoi_area_weights(xs, ys, rect)
        weight_area = float(weights.sum())
        coverage = weight_area / domain_area if domain_area > 0 else 0.0
        if np.isfinite(weights).all() and coverage >= 0.995 and weights.sum() > 0:
            value = float(np.sum(weights * zs) / weight_area)
            return value, {
                "primary_method": "voronoi-clipped-area-v1",
                "weights": weights,
                "weighted_area_m2": weight_area,
                "area_coverage": coverage,
                **info,
            }
    except Exception:  # Qhull 在极端点形下可能失败，交给网格兜底
        pass
    value, _, _ = grid_integral_mean(xs, ys, zs, rect)
    return value, {
        "primary_method": "grid-linear-integration-v1",
        "weights": None,
        "weighted_area_m2": domain_area,
        "area_coverage": 1.0,
        "unbounded_cells": 0,
        "fallback_reason": "voronoi-unavailable",
    }


# ---------------------------------------------------------------------------
# 批次指纹与报告
# ---------------------------------------------------------------------------

def batch_fingerprint(points: list[dict], rect, method_version: str = METHOD_VERSION) -> str:
    """同批测点（与行序、编号无关）的内容指纹。"""
    numeric = sorted((round(p["x"], 6), round(p["y"], 6), round(p["z"], 6)) for p in points)
    payload = json.dumps(
        {"v": method_version, "bounds": [round(v, 6) for v in rect], "points": numeric},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _peak_rss_mb() -> float | None:
    try:
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
    except Exception:
        return None


def compute_corridor_report(rows=None, *, csv_text: str | None = None,
                            csv_path: str | os.PathLike | None = None,
                            bounds=None, line_cm: float = DEFAULT_REINFORCEMENT_LINE_CM) -> dict:
    """计算一份走廊平均雪深报告（纯函数，不访问数据库或网络）。

    参数
    ----
    rows: 测点行（dict 列表或 (x,y,z) 序列列表），与 csv_text/csv_path 二选一。
    bounds: 可选 ``(xmin, xmax, ymin, ymax)``；缺省取测点坐标包络。
    line_cm: 加固线（cm），默认业务口径 35 cm。
    """
    started = time.perf_counter()
    if csv_path is not None:
        csv_text = Path(csv_path).read_text(encoding="utf-8-sig")
    if csv_text is not None:
        rows = parse_csv_text(csv_text)
    if rows is None:
        raise CorridorInputError("需要提供测点数据（rows / csv_text / csv_path 之一）。")
    if not isinstance(line_cm, (int, float)) or not math.isfinite(float(line_cm)) or line_cm < 0:
        raise CorridorInputError("加固线必须是非负数字（cm）。")
    line_cm = float(line_cm)

    points = normalize_points(rows)
    rect = resolve_bounds(points, bounds)
    xs, ys, zs, merged = deduplicate(points)

    average, primary_info = area_weighted_mean(xs, ys, zs, rect)
    grid_mean, grid_res, grid_cells = grid_integral_mean(xs, ys, zs, rect)
    # 未校正基线：全部提交测点的算术平均（密度偏差的来源），在去重之前计算。
    naive_mean = float(np.mean([point["z"] for point in points]))
    cross_delta = abs(average - grid_mean)

    key = batch_fingerprint(points, rect)
    reinforce = average + 1e-9 >= line_cm
    xmin, xmax, ymin, ymax = rect
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)

    if reinforce:
        decision_text = (
            f"走廊面积加权平均雪深 {average:.2f} cm，达到加固线 {line_cm:.0f} cm，"
            "建议按加固线组织加固（面积复核口径）。"
        )
    else:
        gap = line_cm - average
        decision_text = (
            f"走廊面积加权平均雪深 {average:.2f} cm，低于加固线 {line_cm:.0f} cm 约 {gap:.2f} cm；"
            "仍需结合深雪高点与补测清单复核。"
        )

    import scipy

    report = {
        "schema": SCHEMA_VERSION,
        "batch_key": key,
        "method": primary_info["primary_method"],
        "method_version": METHOD_VERSION,
        "average_cm": round(float(average), 3),
        "corridor_average_cm": round(float(average), 3),
        "reinforcement_line_cm": round(line_cm, 2),
        "reinforcement_required": bool(reinforce),
        "decision_text": decision_text,
        "naive_mean_cm": round(naive_mean, 3),
        "grid_mean_cm": round(grid_mean, 3),
        "cross_check_delta_cm": round(cross_delta, 3),
        "cross_check_within_warn": bool(cross_delta <= METHOD_DISAGREE_WARN_CM),
        "point_count": len(points),
        "distinct_point_count": int(len(xs)),
        "duplicate_merged": int(merged),
        "area_m2": round((xmax - xmin) * (ymax - ymin), 3),
        "weighted_area_m2": round(float(primary_info["weighted_area_m2"]), 3),
        "area_coverage": round(float(primary_info["area_coverage"]), 6),
        "unbounded_cells": int(primary_info.get("unbounded_cells", 0)),
        "bounds": {
            "along_min_m": round(xmin, 6), "along_max_m": round(xmax, 6),
            "downwind_min_m": round(ymin, 6), "downwind_max_m": round(ymax, 6),
        },
        "grid_resolution_m": round(grid_res, 3),
        "grid_cells": int(grid_cells),
        "elapsed_ms": elapsed_ms,
        "peak_rss_mb": _peak_rss_mb(),
        "engine": f"numpy {np.__version__} / scipy {scipy.__version__}",
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }
    return report


def corridor_average(rows, bounds=None, line_cm: float = DEFAULT_REINFORCEMENT_LINE_CM) -> float:
    """便捷入口：直接返回走廊平均雪深（cm，float）。"""
    return compute_corridor_report(rows, bounds=bounds, line_cm=line_cm)["average_cm"]


# ---------------------------------------------------------------------------
# 内容寻址产物库（文件侧幂等 + 并发安全）
# ---------------------------------------------------------------------------

def default_artifact_dir() -> Path:
    raw = os.getenv("CORRIDOR_ARTIFACTS_DIR") or os.getenv("ARTIFACTS_DIR")
    if raw:
        path = Path(raw) / "corridor" if os.getenv("CORRIDOR_ARTIFACTS_DIR") is None else Path(raw)
    else:
        path = Path("/artifacts") / "corridor"
    try:
        path.mkdir(parents=True, exist_ok=True)
        test_file = path / ".write-test"
        test_file.write_text("ok", encoding="utf-8")
        test_file.unlink(missing_ok=True)
        return path
    except OSError:
        fallback = Path(tempfile.gettempdir()) / "yangfan-corridor" / "corridor"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def save_report_artifact(report: dict, directory: str | Path | None = None) -> Path:
    """按 batch_key 原子写入唯一报告文件，并在索引中登记/更新同一键。

    同一批次重跑覆盖同一文件与同一索引条目；不同批次使用不同键与文件，
    并发提交由 ``flock`` 与原子替换保证互不覆盖。
    """
    directory = Path(directory) if directory is not None else default_artifact_dir()
    directory.mkdir(parents=True, exist_ok=True)
    key = report["batch_key"]
    target = directory / f"{key}.json"
    lock_path = directory / f".{key}.lock"
    with lock_path.open("a+") as lock:
        try:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        except ImportError:  # 非 POSIX 环境退化为无线程锁（原子替换仍安全）
            pass
        _atomic_write_json(target, report)
    _update_index(directory, report)
    return target


def _update_index(directory: Path, report: dict) -> None:
    index_path = directory / "index.json"
    lock_path = directory / ".index.lock"
    with lock_path.open("a+") as lock:
        try:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        except ImportError:
            pass
        index = {}
        if index_path.is_file():
            try:
                index = json.loads(index_path.read_text(encoding="utf-8"))
                if not isinstance(index, dict):
                    index = {}
            except (json.JSONDecodeError, OSError):
                index = {}
        key = report["batch_key"]
        index[key] = {
            "batch_key": key,
            "average_cm": report["average_cm"],
            "reinforcement_line_cm": report["reinforcement_line_cm"],
            "reinforcement_required": report["reinforcement_required"],
            "point_count": report["point_count"],
            "method": report["method"],
            "artifact": f"{key}.json",
            "updated_at": report["computed_at"],
        }
        _atomic_write_json(index_path, index)


def load_index(directory: str | Path | None = None) -> dict:
    directory = Path(directory) if directory is not None else default_artifact_dir()
    index_path = directory / "index.json"
    if not index_path.is_file():
        return {}
    return json.loads(index_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------

def _parse_bounds(text: str | None):
    if not text:
        return None
    parts = [part.strip() for part in text.split(",")]
    if len(parts) != 4:
        raise CorridorInputError("--bounds 需要四个数：xmin,xmax,ymin,ymax")
    return tuple(float(part) for part in parts)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="corridor.py",
        description="按面积加权计算导雪栅走廊平均雪深（校正测点围绕导雪栅密、远场稀的密度偏差）。",
    )
    parser.add_argument("csv", nargs="?", help="测点 CSV 路径（含沿栅/下风坐标与深度列）")
    parser.add_argument("--out", help="把完整报告额外原子写入该 JSON 路径")
    parser.add_argument("--line", type=float, default=DEFAULT_REINFORCEMENT_LINE_CM,
                        help=f"加固线 cm，默认 {DEFAULT_REINFORCEMENT_LINE_CM:g}")
    parser.add_argument("--bounds", help="走廊边界 xmin,xmax,ymin,ymax（米）；缺省取测点包络")
    parser.add_argument("--artifacts-dir", default=None, help="内容寻址报告库目录")
    parser.add_argument("--no-store", action="store_true", help="只计算与输出，不写内容寻址产物库")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        bounds = _parse_bounds(args.bounds)
        if args.csv and args.csv != "-":
            report = compute_corridor_report(
                csv_path=args.csv, bounds=bounds, line_cm=args.line,
            )
        else:
            # 无路径或显式 “-”：从标准输入读取 CSV（便于 `cat batch.csv | ...`）。
            csv_text = sys.stdin.read()
            report = compute_corridor_report(
                csv_text=csv_text, bounds=bounds, line_cm=args.line,
            )
        artifact = None
        if not args.no_store:
            artifact = save_report_artifact(report, args.artifacts_dir)
        if args.out:
            _atomic_write_json(Path(args.out), report)
        output = {"ok": True, **report}
        if artifact is not None:
            output["artifact"] = str(artifact)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except CorridorInputError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(json.dumps({"ok": False, "error": f"找不到 CSV：{exc.filename}"}, ensure_ascii=False),
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
