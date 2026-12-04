"""清洗方式决策模型（Method Model）：分区污染分布 → 清洗工单（确定性计算）。

数值唯一来源模块：Agent 层（MethodAgent）仅复核与解释本模块输出，不自行计算金额，
与 pv_model（经济模型）/ agent 层的既有分工一致。

输出 metrics["method_plan"]（cleaning_work_order）：
- 分区清单 × 清洗方式 × 单价 × 预计水量 × 预计挽回收益
- 水账（用水量 × 水价与运费）
- 与全站人工水洗基线的成本对比（分区清洗节省额）
"""

from region_profile import get_profile

DEFAULT_CLEANING_METHODS = {
    "dry_robot": {"label": "固定式干扫机器人", "cost_per_mw": 1200, "water_per_mw": 0, "recovery": 0.8, "suitable_for": ["dust"]},
    "manual_wash": {"label": "人工水洗", "cost_per_mw": 6000, "water_per_mw": 7.5, "recovery": 0.95, "suitable_for": ["dust", "bird_droppings", "grime"]},
    "vehicle_wash": {"label": "车载半自动水洗", "cost_per_mw": 8000, "water_per_mw": 5, "recovery": 0.95, "suitable_for": ["dust", "grime"]},
    "manual_dry": {"label": "人工干式拖擦", "cost_per_mw": 4500, "water_per_mw": 0.3, "recovery": 0.7, "suitable_for": ["dust"]},
}

_DEFAULT_WATER = {"price_per_ton": 30, "transport_cost_per_ton": 40, "constraint_level": "high"}

# 触发清洗的分区严重度下限（低于该值的分区不进入工单，避免过度清洗）
MIN_ZONE_SEVERITY = 0.33


def _methods_of(config: dict) -> dict:
    methods = (config or {}).get("cleaning_methods")
    if isinstance(methods, dict) and methods:
        return methods
    region = (config or {}).get("region") or {}
    profile_id = region.get("profile_id")
    if profile_id:
        try:
            profile = get_profile(profile_id)
            if profile.get("cleaning_methods"):
                return profile["cleaning_methods"]
        except Exception:
            pass
    return DEFAULT_CLEANING_METHODS


def _water_of(config: dict) -> dict:
    water = (config or {}).get("water")
    if isinstance(water, dict) and water.get("constraint_level"):
        return water
    return _DEFAULT_WATER


def select_method(zone: dict, methods: dict, water: dict) -> str | None:
    """分区清洗方式选择（确定性规则，无随机）。

    规则（与 MASTER_PLAN §2 Method Agent 决策表一致）：
    - 鸟粪/硬遮挡 → 人工水洗（局部精准，热斑风险优先）
    - 盐雾/油性结垢 → 车载水洗（极度缺水时人工水洗兜底）
    - 均匀浮尘 → 干扫机器人（缺 profile 时按默认矩阵取最经济的适用方式）
    """
    dominant = zone.get("dominant_class")
    if not dominant:
        return None
    constraint = water.get("constraint_level", "high")
    if dominant == "bird_droppings":
        return "manual_wash" if "manual_wash" in methods else None
    if dominant in ("salt", "grime", "oil"):
        if "vehicle_wash" in methods and constraint != "extreme":
            return "vehicle_wash"
        return "manual_wash" if "manual_wash" in methods else None
    if dominant == "dust":
        for candidate in ("dry_robot", "manual_dry"):
            if candidate in methods:
                return candidate
        return "manual_wash" if "manual_wash" in methods else None
    for key, meta in methods.items():
        if dominant in (meta.get("suitable_for") or []):
            return key
    return None


def _water_priority_key(zone: dict):
    """排序键：零耗水分区优先，其余按“挽回收益 / 耗水”降序。"""
    water_tons = zone.get("method_water_tons") or 0
    revenue = zone.get("est_zone_revenue")
    if revenue is None:
        revenue = zone.get("est_recover_share") or 0
    if water_tons <= 0:
        return (0, 0.0, -revenue)
    return (1, -(revenue / water_tons), 0.0)


def _water_optimization_meta(budget, selected: list, deferred: list) -> dict:
    used = round(sum((z.get("method_water_tons") or 0) for z in selected), 1)
    deferred_revenue = round(sum((z.get("est_zone_revenue") or 0) for z in deferred), 0)
    if budget is None:
        return {
            "enabled": False,
            "strategy": "unconstrained",
            "budget_tons": None,
            "used_tons": used,
            "remaining_tons": None,
            "utilization_pct": None,
            "selected_zone_count": len(selected),
            "deferred_zone_count": 0,
            "deferred_zone_ids": [],
            "deferred_est_revenue": 0,
            "note": "未设水量上限：按全部可清洗分区出单；设置 budget_tons 后按单位水挽回收益降序在预算内裁剪",
        }
    budget_value = float(budget)
    return {
        "enabled": True,
        "strategy": "max_revenue_per_water_greedy",
        "budget_tons": round(budget_value, 1),
        "used_tons": used,
        "remaining_tons": round(budget_value - used, 1),
        "utilization_pct": round(used / budget_value * 100, 1) if budget_value > 0 else None,
        "selected_zone_count": len(selected),
        "deferred_zone_count": len(deferred),
        "deferred_zone_ids": [z.get("zone_id") for z in deferred],
        "deferred_est_revenue": deferred_revenue,
        "note": "水量预算约束：零耗水分区优先，其余按挽回收益/耗水降序贪心纳入，超预算分区顺延（水不足）",
    }


def _apply_water_budget(plan_zones: list, budget: float) -> tuple[list, list, dict]:
    """在总水量预算内做贪心选择，返回 (选中, 顺延, 优化元数据)。"""
    order = {z.get("zone_id"): idx for idx, z in enumerate(plan_zones)}
    selected, deferred = [], []
    used = 0.0
    rank = 1
    for zone in sorted(plan_zones, key=_water_priority_key):
        water_tons = zone.get("method_water_tons") or 0
        revenue = zone.get("est_zone_revenue")
        zone["water_priority_rank"] = rank
        zone["water_zero_use"] = water_tons <= 0
        zone["water_efficiency_yuan_per_ton"] = (
            None if water_tons <= 0 else round((revenue or 0) / water_tons, 1)
        )
        rank += 1
        if used + water_tons <= float(budget) + 1e-9:
            used += water_tons
            selected.append(zone)
        else:
            zone["defer_reason"] = "water_budget_exceeded"
            deferred.append(zone)
    selected.sort(key=lambda z: order.get(z.get("zone_id"), 0))
    deferred.sort(key=lambda z: order.get(z.get("zone_id"), 0))
    return selected, deferred, _water_optimization_meta(budget, selected, deferred)


def build_work_order(metrics: dict, config: dict) -> dict:
    """分区清洗工单：视觉分区 + 区域成本矩阵 → 可执行清洗方案（确定性计算）。

    数值口径：
    - 分区容量 = 电站装机 × 分区面积占比（均匀网格假设，如实标注）
    - 分区成本 = 方式单价（元/MW）× 分区容量
    - 分区水量 = 方式用水（吨/MW）× 分区容量
    - 挽回收益占比 = 分区严重度 × 方式恢复率（经验假设，模型估算）
    - 基线 = 全站人工水洗（行业默认最重方案），节省额 = 基线成本 - 工单成本
    """
    vision = metrics.get("vision") or {}
    if not vision.get("available"):
        return {"available": False, "estimate_type": "vision_unavailable", "reason": "视觉数据不可用，无法生成分区工单"}

    methods = _methods_of(config)
    water = _water_of(config)
    capacity = (config.get("site") or {}).get("capacity_mw") or 0
    econ = metrics.get("economics") or {}
    price = (config.get("economics") or {}).get("price_per_kwh") or 0
    horizon = (config.get("economics") or {}).get("horizon_days") or 14
    recoverable_mwh_day = econ.get("recoverable_mwh_day") or 0

    zones = vision.get("zones") or []
    plan_zones = []
    for zone in zones:
        severity = zone.get("severity") or 0
        if severity < MIN_ZONE_SEVERITY:
            continue
        method_key = select_method(zone, methods, water)
        if not method_key:
            continue
        meta = methods[method_key]
        zone_mw = round(capacity * (zone.get("area_ratio") or 0), 3)
        cost = round(meta.get("cost_per_mw", 0) * zone_mw, 0)
        water_tons = round(meta.get("water_per_mw", 0) * zone_mw, 1)
        est_recover_share = round(severity * (meta.get("recovery", 0.9)), 3)
        zone_rev = (
            round(recoverable_mwh_day * 1000 * price * horizon * est_recover_share, 0)
            if recoverable_mwh_day else None
        )
        plan_zones.append({
            "zone_id": zone.get("zone_id"),
            "severity": severity,
            "severity_level": zone.get("severity_level"),
            "dominant_class": zone.get("dominant_class"),
            "dominant_class_label": zone.get("dominant_class_label"),
            "class_counts": zone.get("class_counts") or {},
            "method": method_key,
            "method_label": meta.get("label", method_key),
            "zone_capacity_mw": zone_mw,
            "method_cost": cost,
            "method_water_tons": water_tons,
            "est_recover_share": est_recover_share,
            "est_zone_revenue": zone_rev,
            "recovery": meta.get("recovery"),
        })

    budget = water.get("budget_tons")
    deferred_zones = []
    if budget is not None:
        plan_zones, deferred_zones, water_opt = _apply_water_budget(plan_zones, float(budget))
    else:
        water_opt = _water_optimization_meta(None, plan_zones, [])

    total_cost = round(sum(z["method_cost"] for z in plan_zones), 0)
    total_water = round(sum(z["method_water_tons"] for z in plan_zones), 1)
    total_recover_share = round(sum(z["est_recover_share"] for z in plan_zones), 3)

    water_price = water.get("price_per_ton", 0)
    water_transport = water.get("transport_cost_per_ton", 0)
    water_cost = round(total_water * (water_price + water_transport), 0)

    baseline_key = "manual_wash" if "manual_wash" in methods else next(iter(methods))
    baseline_meta = methods[baseline_key]
    baseline_cost = round(baseline_meta.get("cost_per_mw", 0) * capacity, 0)
    baseline_water = round(baseline_meta.get("water_per_mw", 0) * capacity, 1)
    savings = round(baseline_cost - total_cost, 0)

    est_zone_revenue = round(
        recoverable_mwh_day * 1000 * price * horizon * min(1.0, total_recover_share), 0
    ) if recoverable_mwh_day else None

    method_distribution = {}
    for z in plan_zones:
        method_distribution[z["method_label"]] = method_distribution.get(z["method_label"], 0) + 1

    return {
        "available": True,
        "estimate_type": "model_estimate",
        "plan_type": "zonal_cleaning_work_order",
        "capacity_mw": capacity,
        "grid": vision.get("grid"),
        "zones_planned": plan_zones,
        "zones_skipped": [z.get("zone_id") for z in zones if (z.get("severity") or 0) < MIN_ZONE_SEVERITY],
        "zones_deferred": deferred_zones,
        "water_optimization": water_opt,
        "totals": {
            "planned_zone_count": len(plan_zones),
            "cost": total_cost,
            "water_tons": total_water,
            "water_cost": water_cost,
            "est_recover_share": total_recover_share,
            "est_recoverable_revenue": est_zone_revenue,
            "baseline_method": baseline_meta.get("label", baseline_key),
            "baseline_cost": baseline_cost,
            "baseline_water_tons": baseline_water,
            "savings_vs_full_wash": savings,
            "savings_pct": round(savings / baseline_cost * 100, 1) if baseline_cost > 0 else None,
            "deferred_zone_count": len(deferred_zones),
            "deferred_est_revenue": water_opt.get("deferred_est_revenue"),
        },
        "water_account": {
            "price_per_ton": water_price,
            "transport_cost_per_ton": water_transport,
            "constraint_level": water.get("constraint_level"),
            "constraint_note": water.get("constraint_note", ""),
            "total_tons": total_water,
            "total_cost": water_cost,
            "baseline_tons": baseline_water,
            "water_saved_tons": round(baseline_water - total_water, 1),
            "budget_tons": budget,
            "budget_used_tons": total_water,
            "budget_remaining_tons": round(float(budget) - total_water, 1) if budget is not None else None,
            "budget_utilization_pct": water_opt.get("utilization_pct"),
            "deferred_zone_count": len(deferred_zones),
            "deferred_water_tons": round(sum(z["method_water_tons"] for z in deferred_zones), 1),
        },
        "method_distribution": method_distribution,
        "assumptions": [
            f"分区容量按均匀网格假设（装机 × 1/分区数），未计入实际子阵容量差异",
            f"挽回收益占比 = 分区严重度 × 方式恢复率（经验假设），非实测可恢复电量",
            f"基线为全站 {baseline_meta.get('label', baseline_key)}（行业最重口径），节省额为模型估算",
            f"清洗方式单价与用水量来自区域 profile / 默认矩阵（行业估算，待目标电站合同价校准）",
        ],
        "limitations": [
            "工单成本为方式单价 × 分区容量的模型估算，未含地形/支架类型修正",
            "实际清洗报价随季节、水距、人工波动，需以清洗服务商合同价替换",
        ],
    }
