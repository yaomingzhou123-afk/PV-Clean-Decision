"""公开实测数据标定（Andasol-3 积灰数据集，DOI 10.5281/zenodo.7061913）。

用途（回应"关键参数实证来源"）：
- 用真实电站运行数据（镜面清洁度 gloss %、距上次清洗天数）标定**污损时间衰减速率**与**清洗恢复效率**；
- 结果作为参数台账的"实证对照值"（calibration 字段），**不替换默认参数**（默认值仍为文献保守值，避免影响既有决策预期）；
- 数据为西班牙 Andasol-3 槽式光热电站（CSP 镜面），机理与光伏积灰同源（灰尘沉积→光学损失），但**非本站/非新疆实测**——如实标注。

方法（确定性，可复现）：
1) 日污损速率：对 (days, loss=100-gloss) 做普通最小二乘线性拟合（含截距），斜率即 %/天；
   同时给出按天分桶均值的加权拟合作为稳健对照。
2) 清洗恢复效率：检测时间序列上 days 骤降（>10 → <2）为清洗事件；恢复效率 = 事件后 gloss 均值 / 全局 P95 gloss。
"""

import csv
import json
import statistics
from pathlib import Path

EMP_DIR = Path(__file__).resolve().parent.parent / "data" / "empirical"
CSV_PATH = EMP_DIR / "andasol3_soiling.csv"
REPORT_PATH = EMP_DIR / "calibration_report.json"

SOURCE_DOI = "10.5281/zenodo.7061913"
SOURCE_NAME = "Andasol-3 槽式光热电站 积灰运行数据（西班牙，公开数据集）"
SOURCE_URL = "https://zenodo.org/records/7061913"
NOTE = "公开实测数据标定（非本站/非新疆实测；CSP 镜面与光伏组件积灰机理同源）"


def _load_pairs(path: Path = CSV_PATH):
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    out = []
    for r in rows:
        try:
            d = float(r["days_since_last_cleaning"])
            g = float(r["gloss"])
        except (TypeError, ValueError, KeyError):
            continue
        out.append((d, g))
    return out


def _ols(pairs):
    """普通最小二乘 y = a + b*x。返回 (a, b, r2)。"""
    n = len(pairs)
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in pairs)
    b = sxy / sxx if sxx else 0.0
    a = my - b * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (a + b * x)) ** 2 for x, y in pairs)
    r2 = 1 - ss_res / ss_tot if ss_tot else 0.0
    return a, b, r2


def _bucketed(pairs):
    """按整数天分桶取均值，返回 [(day, mean_gloss, n)]（n>=3 的桶）。"""
    bucket = {}
    for d, g in pairs:
        bucket.setdefault(round(d), []).append(g)
    return [(d, statistics.mean(v), len(v)) for d, v in sorted(bucket.items()) if len(v) >= 3]


def _cleaning_events(pairs):
    """按时间顺序检测清洗事件：days 骤降（prev>10 且 curr<2）。返回事件索引列表。"""
    events = []
    for i in range(1, len(pairs)):
        prev_d, _ = pairs[i - 1]
        cur_d, _ = pairs[i]
        if prev_d > 10 and cur_d < 2:
            events.append(i)
    return events


def calibrate(path: Path = CSV_PATH) -> dict:
    """执行标定并返回结构化结果（不写文件）。"""
    pairs = _load_pairs(path)
    if not pairs:
        return {"ok": False, "error": "无有效数据"}

    losses = [(d, 100.0 - g) for d, g in pairs]
    a, b, r2 = _ols(losses)

    buckets = _bucketed(pairs)
    b_loss = [(d, 100.0 - mg) for d, mg, _ in buckets]
    weights = [n for _, _, n in buckets]
    n = len(b_loss)
    xs = [p[0] for p in b_loss]
    ys = [p[1] for p in b_loss]
    mx = sum(w * x for (x, _), w in zip(b_loss, weights)) / sum(weights)
    my = sum(w * y for (_, y), w in zip(b_loss, weights)) / sum(weights)
    sxx = sum(w * (x - mx) ** 2 for (x, _), w in zip(b_loss, weights))
    sxy = sum(w * (x - mx) * (y - my) for (x, y), w in zip(b_loss, weights))
    b_w = sxy / sxx if sxx else 0.0

    gloss_sorted = sorted(g for _, g in pairs)
    p95 = gloss_sorted[int(0.95 * (len(gloss_sorted) - 1))]
    events = _cleaning_events(pairs)
    post_gloss = [pairs[i][1] for i in events[:200]] or []
    post_mean = statistics.mean(post_gloss) if post_gloss else None
    recovery = round(post_mean / p95, 3) if post_mean and p95 else None

    return {
        "ok": True,
        "source": {
            "name": SOURCE_NAME,
            "doi": SOURCE_DOI,
            "url": SOURCE_URL,
            "note": NOTE,
        },
        "samples": {
            "total": len(pairs),
            "days_min": round(min(d for d, _ in pairs), 2),
            "days_max": round(max(d for d, _ in pairs), 2),
            "gloss_min": min(g for _, g in pairs),
            "gloss_max": max(g for _, g in pairs),
            "bucket_days": len(buckets),
        },
        "soiling_rate_pct_per_day": {
            "ols_slope": round(b, 4),
            "ols_intercept": round(a, 4),
            "ols_r2": round(r2, 4),
            "bucketed_weighted_slope": round(b_w, 4),
            "adopted": round(b_w, 4),
        },
        "cleaning": {
            "events_detected": len(events),
            "post_clean_gloss_mean": round(post_mean, 2) if post_mean else None,
            "global_gloss_p95": round(p95, 2),
            "recovery_efficiency": recovery,
        },
        "comparison": {
            "default_base_rate_per_day": 0.4,
            "default_basis": "IEA PVPS Task 13 / NREL 干旱区文献保守值（0.1-0.5%/天）",
            "calibrated_rate": round(b_w, 4),
            "statement": "默认参数仍取文献保守值 0.4%/天（不替换）；本标定值作为实证对照，供现场校准与答辩引用",
        },
    }


def write_report(path: Path = REPORT_PATH) -> dict:
    report = calibrate()
    if report.get("ok"):
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    print(json.dumps(write_report(), ensure_ascii=False, indent=2))
