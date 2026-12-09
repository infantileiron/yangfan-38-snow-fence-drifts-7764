from .corridor import compute_corridor_report
from .priorities import CONFIRMED_DRIFT, INTERVAL_CROSSES, ROUTINE, prioritize
from .surface import audit_surface, fit_surface, predict_intervals
from .survey import MAX_FIT_POINTS, STAGES, map_points

# 任务口径的加固线（cm）：整段面积复核约 35 cm，加固线 35 cm。
CORRIDOR_REINFORCEMENT_LINE_CM = 35.0
# 点级分流时，距加固线多近算作“阈值过渡”。
CORRIDOR_BAND_CM = 10.0


def is_corridor_batch(rows) -> bool:
    """识别“补测候选点预测深度走廊平均”批次。

    满足任一即走面积加权走廊平均路径：
    * 点数超过 GP 样线流程的拟合上限（约 4,800 点的大批）；
    * 待补测候选行带预测深度（标准 GP 口径里待补测深度必须为空）；
    * 行的用途标记不属于三段样线口径（简化表头/新批次）。
    """
    if len(rows) > MAX_FIT_POINTS:
        return True
    if any(row.get("split") == "待补测" and row.get("depth_cm") is not None for row in rows):
        return True
    splits = {row.get("split") for row in rows}
    return bool(splits) and not splits.issubset(set(STAGES))


def _corridor_point_rows(rows, line_cm):
    """把走廊批次的全部测点整理成导出/复核/补测包共用的结果行。"""
    output = []
    for index, row in enumerate(rows, start=1):
        x = float(row["along_fence_m"])
        y = float(row["downwind_m"])
        z = float(row["depth_cm"])
        if z >= line_cm:
            decision = CONFIRMED_DRIFT
        elif z >= line_cm - CORRIDOR_BAND_CM:
            decision = INTERVAL_CROSSES
        else:
            decision = ROUTINE
        sample_id = str(row.get("sample_id") or f"YL-C{index:05d}")
        transect = str(row.get("transect") or f"YL-T{int(round(x)):03d}")
        output.append({
            "sample_id": sample_id,
            "transect": transect,
            "along_fence_m": x,
            "downwind_m": y,
            "depth_estimate_cm": round(z, 3),
            # 走廊批只有预测深度本身，没有 GP 区间；宽度置 0 以兼容
            # 补测包排序与导出列结构，不确定性由走廊报告的交叉复核指标承载。
            "p95_low_cm": round(z, 3),
            "p95_high_cm": round(z, 3),
            "interval_width_cm": 0.0,
            "decision": decision,
        })
    return output


def analyze_corridor_batch(rows, parameter=None):
    report = compute_corridor_report(rows=rows, line_cm=CORRIDOR_REINFORCEMENT_LINE_CM)
    line = report["reinforcement_line_cm"]
    output = _corridor_point_rows(rows, line)
    confirmed = sum(point["decision"] == CONFIRMED_DRIFT for point in output)
    crossing = sum(point["decision"] == INTERVAL_CROSSES for point in output)
    average = report["average_cm"]
    if report["reinforcement_required"]:
        verdict = f"走廊平均 {average:.2f} cm 已达加固线 {line:.0f} cm，判定需要加固。"
    else:
        verdict = f"走廊平均 {average:.2f} cm 低于加固线 {line:.0f} cm。"
    return {
        "mode": "corridor-area",
        "corridor": report,
        "corridor_average_cm": average,
        "summary": (
            f"{report['point_count']} 个补测候选点按 Voronoi 代表面积加权，"
            f"走廊平均雪深 {average:.2f} cm（面积复核口径，交叉复核 {report['grid_mean_cm']:.2f} cm）；"
            f"{verdict} 其中深度达到加固线的测点 {confirmed} 个、过渡带 {crossing} 个。"
        ),
        "rows": output,
        "metrics": [
            {"label": "走廊平均雪深（cm）", "value": average},
            {"label": "加固线（cm）", "value": line},
            {"label": "面积加权测点数", "value": report["point_count"]},
            {"label": "未校正算术平均（cm）", "value": report["naive_mean_cm"]},
            {"label": "网格积分交叉复核（cm）", "value": report["grid_mean_cm"]},
            {"label": "两种面积算法偏差（cm）", "value": report["cross_check_delta_cm"]},
            {"label": "走廊面积（m²）", "value": report["area_m2"]},
            {"label": "点级达到加固线的测点", "value": confirmed},
            {"label": "点级阈值过渡测点", "value": crossing},
            {"label": "走廊计算耗时（ms）", "value": report["elapsed_ms"]},
        ],
        "notes": [
            "补测点围着导雪栅密、远场稀，算术平均会偏向栅后深雪带；本结果按各测点在走廊内的 Voronoi 代表面积加权，密点权重小、稀点权重大，等价于走廊面积积分。",
            f"主方法 {report['method']}，面积覆盖率 {report['area_coverage']:.4f}；细网格线性积分交叉偏差 {report['cross_check_delta_cm']} cm。",
            "同一批测点以内容哈希 batch_key 登记唯一一份走廊平均，重跑复用；不同批次各自独立登记，并发提交互不覆盖。",
            "复核签发的交接单与样线补测包均引用本计算单锚定的同一份走廊平均结果。",
        ],
    }


def analyze(rows, parameter):
    if is_corridor_batch(rows):
        return analyze_corridor_batch(rows, parameter)

    training, holdout, candidates = map_points(rows)
    model = fit_surface(training)
    mae, median_mae, coverage = audit_surface(model, holdout, training)
    # The untouched transects above measure generalization before reusing all observations.
    surface = fit_surface(training + holdout)
    output = [
        prioritize(row, interval, parameter)
        for row, interval in zip(candidates, predict_intervals(surface, candidates))
    ]
    prioritized = sum(point["decision"] != ROUTINE for point in output)
    return {
        "summary": f"{len(output)} 个网格候选中 {prioritized} 个需要走廊核验或补测。",
        "rows": output,
        "metrics": [
            {"label": "独立样线盲测 MAE（cm）", "value": round(mae, 4)},
            {"label": "中位数基线 MAE（cm）", "value": round(median_mae, 4)},
            {"label": "独立样线 95% 区间覆盖率", "value": round(coverage, 4)},
            {"label": "拟合与盲测通过后汇入的实测点", "value": len(training) + len(holdout)},
            {"label": "深雪下界达到阈值的候选点", "value": sum(point["decision"] == CONFIRMED_DRIFT for point in output)},
        ],
        "notes": [
            "先在独立样线评价固定各向异性核的雪深预测误差和区间覆盖，过门槛后以全体实测点重建此轮雪深图。",
            "输出 95% 模型区间包括拟设测量噪声，雪深显示截断至零。阈值跨越与宽区间优先做实测补充。",
            "同轮模拟导雪栅数据用于演示。现场走线只消费已签的排程样点。",
        ],
    }
