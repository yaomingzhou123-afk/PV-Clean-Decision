"""V3.0 第五阶段：多 Agent 团队（真实接入主决策链路）。

设计原则：
1. 七个 Agent 全部由确定性 Python 规则实现，读取统一 metrics/config 输入，输出统一结构。
2. LLM 仅作为 Critic 的可选增强（发现质疑点），输出必须通过结构校验；LLM 不可用时规则
   Critic 独立完成审查，决策链路不受影响。
3. 关键数学计算全部来自 pv_model（确定性模块），Agent 只做分析、解释、审查与裁决，
   不得自行产生天气/辐照/成本/污损数值。
4. 置信度为启发式评分（confidence_type="heuristic"），未经统计校准，绝不冒充真实概率。
"""

import json
import time

import llm
from data_sources import provenance as provenance_mod
from safety_checks import evaluate_safety

AGENT_TEAM_META = {
    "weather": {"name": "Weather Agent", "goal": "获取并分析天气、降雨、风速与辐照，说明数据时间与来源"},
    "soiling": {"name": "Soiling Agent", "goal": "分析 PM10、PM2.5、沙尘与无雨天数，给出污损风险估算，区分实测与估算"},
    "pv_performance": {"name": "PV Performance Agent", "goal": "根据辐照、装机参数与污损估算，分析潜在发电损失"},
    "economics": {"name": "Economic Agent", "goal": "基于确定性经济计算，分析清洗成本、增量收益、净收益与回收期"},
    "safety": {"name": "Operation & Safety Agent", "goal": "检查用户配置的安全阈值、风速、降雨与数据质量，必要时否决"},
    "critic": {"name": "Critic Agent", "goal": "审查证据、数据来源、单位、结论矛盾、模拟数据误标与计算错误"},
    "decision": {"name": "Decision Agent", "goal": "汇总全部结果，遵守安全否决，输出最终清洗决策与可追溯理由"},
}

REQUIRED_FIELDS = (
    "agent_name",
    "status",
    "conclusion",
    "evidence",
    "data_sources",
    "assumptions",
    "uncertainties",
    "recommendation",
    "confidence_type",
)

LLM_CRITIC_MAX_CALLS = 1

_CONSERVATIVE_RANK = {"clean": 0, "hold": 1, "defer": 2, "insufficient_data": 3}

# Safety 否决类型 → 最终决策动作（run_decision_agent 与 finalize_decision 共用）
_VETO_ACTION_MAP = {"weather": "defer", "interval": "hold", "data_quality": "insufficient_data"}

_ANALYSIS_AGENTS = ("weather", "soiling", "pv_performance", "economics", "safety")

# V4.0：视觉链路新增 Agent（条件注入——仅当 metrics["vision"].available 为真时执行；
# 无视觉数据时保持原七 Agent 序列不变，旧回归用例零影响）。
# 注意：不写入 AGENT_TEAM_META，避免改变 session_start 事件的七 Agent 名单（P0-7 断言）。
VISION_AGENT_META = {
    "vision": {"name": "Vision Agent", "goal": "解析无人机巡检视频的分区污染分布，与污损估算交叉校验，标注 vision_estimate 口径"},
    "method": {"name": "Cleaning Method Agent", "goal": "依据污染类型分布、水资源约束与区域成本矩阵，复核分区清洗工单（数值来自 method_model 确定性计算）"},
}

_ALL_AGENT_META = {**AGENT_TEAM_META, **VISION_AGENT_META}


def _now() -> float:
    return round(time.time(), 3)


def _validate_result(result: dict) -> dict | None:
    """Agent 输出合规校验：缺字段或类型错误返回 None（调用方标记 error，不进入决策）。"""
    if not isinstance(result, dict):
        return None
    for field in REQUIRED_FIELDS:
        if field not in result:
            return None
    if result["status"] not in ("ok", "error", "skipped"):
        return None
    if not isinstance(result["conclusion"], str) or not result["conclusion"].strip():
        return None
    for list_field in ("evidence", "data_sources", "assumptions", "uncertainties"):
        if not isinstance(result[list_field], list):
            return None
    if result["confidence_type"] not in ("heuristic", "none"):
        return None
    return result


def _result(
    agent: str,
    conclusion: str,
    evidence: list,
    data_sources: list,
    assumptions: list,
    uncertainties: list,
    recommendation: str,
    confidence: float | None,
    inputs_read: dict,
    status: str = "ok",
    veto_type: str | None = None,
    evidence_refs: list | None = None,
) -> dict:
    return {
        "agent_name": agent,
        "role": _ALL_AGENT_META[agent]["name"],
        "goal": _ALL_AGENT_META[agent]["goal"],
        "status": status,
        "conclusion": conclusion,
        "evidence": evidence,
        "data_sources": data_sources,
        "assumptions": assumptions,
        "uncertainties": uncertainties,
        "recommendation": recommendation,
        "confidence_type": "heuristic" if confidence is not None else "none",
        "confidence": confidence,
        "inputs_read": inputs_read,
        "veto_type": veto_type,
        "evidence_refs": evidence_refs or [],
        "ts": _now(),
    }


def _ev(metric: str, value, threshold, unit: str, verdict: str) -> dict:
    return {"metric": metric, "value": value, "threshold": threshold, "unit": unit, "verdict": verdict}


def _sources_of(metrics: dict) -> list:
    records = (metrics.get("data_quality") or {}).get("data_sources") or []
    return [
        {
            "source": r.get("source"),
            "data_kind": r.get("data_kind"),
            "is_simulated": bool(r.get("is_simulated")),
            "status": r.get("status"),
            "fetched_at": r.get("fetched_at"),
            "valid_time": r.get("valid_time"),
        }
        for r in records
    ]


def _simulated_present(sources: list) -> bool:
    return any(s.get("is_simulated") for s in sources)


# ---------------------------------------------------------------------------
# M1：evidence 逐值核验（数值 ↔ metrics + provenance 关联）
# ---------------------------------------------------------------------------

_EVIDENCE_METRIC_GETTERS = {
    "rain_next48": lambda m: (m.get("weather") or {}).get("rain_next48"),
    "wind_max": lambda m: (m.get("weather") or {}).get("wind_max"),
    "avg_irradiance": lambda m: (m.get("weather") or {}).get("avg_irradiance"),
    "best_irradiance": lambda m: (m.get("weather") or {}).get("best_irradiance"),
    "soiling_loss_pct": lambda m: (m.get("soiling") or {}).get("loss_pct"),
    "soiling_loss": lambda m: (m.get("soiling") or {}).get("loss_pct"),
    "pm10": lambda m: (m.get("soiling") or {}).get("pm10"),
    "pm2_5": lambda m: (m.get("soiling") or {}).get("pm2_5"),
    "days_since_clean": lambda m: (m.get("soiling") or {}).get("days"),
    "theory_mwh_day": lambda m: (m.get("economics") or {}).get("theory_mwh_day"),
    "recoverable_mwh_day": lambda m: (m.get("economics") or {}).get("recoverable_mwh_day"),
    "net_gain": lambda m: (m.get("economics") or {}).get("net_gain"),
    "payback_days": lambda m: (m.get("economics") or {}).get("payback_days"),
    "horizon_revenue": lambda m: (m.get("economics") or {}).get("horizon_revenue"),
    "cleaning_cost": lambda m: (m.get("economics") or {}).get("cleaning_cost"),
    "downtime_loss": lambda m: (m.get("economics") or {}).get("downtime_loss"),
    "theoretical_source": lambda m: (m.get("economics") or {}).get("theoretical_source"),
    "final_action": lambda m: (m.get("decision") or {}).get("action"),
}

_EVIDENCE_PROVENANCE_REF = {
    "rain_next48": ("source", "weather_forecast"),
    "wind_max": ("source", "weather_forecast"),
    "avg_irradiance": ("source", "weather_forecast"),
    "best_irradiance": ("source", "weather_forecast"),
    "pm10": ("source", "air_quality_forecast"),
    "pm2_5": ("source", "air_quality_forecast"),
    "soiling_loss_pct": ("derived", "soiling.loss_ratio"),
    "soiling_loss": ("derived", "soiling.loss_ratio"),
    "days_since_clean": ("param", "PARAM-days_since_clean"),
    "theory_mwh_day": ("derived", "economics.theory_mwh_day"),
    "recoverable_mwh_day": ("derived", "economics.recoverable_mwh_day"),
    "net_gain": ("derived", "economics.net_gain"),
    "payback_days": ("derived", "economics.net_gain"),
    "horizon_revenue": ("derived", "economics.horizon_revenue"),
    "downtime_loss": ("derived", "economics.downtime_loss"),
    "cleaning_cost": ("param", "PARAM-cleaning_cost"),
    "theoretical_source": ("derived", "economics.theory_mwh_day"),
}


# 各 evidence 指标的合理绝对容差（依据 Agent 报告值的实际精度：金额整数元、电量两位小数、百分比百分点等）。
# 不使用全局 1% 相对容差，避免放过被篡改的金额/电量。
_EVIDENCE_ABS_TOL = {
    "net_gain": 0.5, "horizon_revenue": 0.5, "cleaning_cost": 0.5, "downtime_loss": 0.5,
    "theory_mwh_day": 0.05, "recoverable_mwh_day": 0.05,
    "loss_pct": 0.05, "soiling_loss_pct": 0.05, "soiling_loss": 0.05,
    "pm10": 0.5, "pm2_5": 0.5, "days_since_clean": 0.5,
    "rain_next48": 0.1, "wind_max": 0.1, "avg_irradiance": 0.05, "best_irradiance": 0.05,
    "payback_days": 0.05, "scope_ratio": 0.5,
}
_EVIDENCE_REL_TOL = 1e-9


def _compare_evidence_value(metric: str | None, reported, canonical) -> str:
    """返回 'verified' | 'mismatch' | 'unverifiable'。

    缺失（None）/非数值/NaN 一律 unverifiable（不得视为通过）；字符串类指标（如
    theoretical_source、final_action）要求完全相等。容差按指标精度严格设定。
    """
    if reported is None or canonical is None:
        return "unverifiable"
    if isinstance(canonical, str) or isinstance(reported, str):
        return "verified" if str(reported) == str(canonical) else "mismatch"
    if isinstance(reported, bool) or isinstance(canonical, bool):
        return "verified" if bool(reported) == bool(canonical) else "mismatch"
    try:
        a, b = float(reported), float(canonical)
    except (TypeError, ValueError):
        return "unverifiable"
    if a != a or b != b:  # NaN
        return "unverifiable"
    tol = _EVIDENCE_ABS_TOL.get(metric, 0.0)
    if abs(a - b) <= max(tol, abs(b) * _EVIDENCE_REL_TOL) + 1e-9:
        return "verified"
    return "mismatch"


def _evidence_prov_ref(metric: str | None, provenance: dict) -> str | None:
    """把 evidence 指标映射到 provenance 中的 source_id / 派生字段 / 参数，作为可核验引用。"""
    spec = _EVIDENCE_PROVENANCE_REF.get(metric)
    if not spec:
        return None
    kind, key = spec
    prov = provenance or {}
    if kind == "source":
        return next((s.get("source_id") for s in (prov.get("sources") or []) if s.get("data_type") == key and s.get("source_id")), None)
    if kind == "derived":
        fields = {d.get("field") for d in (prov.get("derived") or [])}
        return f"provenance.derived:{key}" if key in fields else None
    if kind == "param":
        return key if key in (prov.get("params") or {}) else None
    return None


def verify_evidence_values(results: list, metrics: dict) -> dict:
    """M1：逐值核验每条 evidence 的数值是否等于 canonical metrics，并关联 provenance 引用。

    明确三态：verified（匹配）/ mismatch（不匹配）/ unverifiable（缺失报告值、缺失 canonical 值或类型不可比）。
    - 缺失值不再被误判为通过：映射指标出现 unverifiable 时该 Agent 记 evidence_value_ok=False，整体 invalid。
    - unmapped（无对应 metrics 的派生聚合项，如 issues_found）不计为失败。
    """
    prov = metrics.get("provenance") or {}
    mismatches: list = []
    unverifiable: list = []
    unmapped: list = []
    checked = 0
    for r in results or []:
        ok = True
        for ev in r.get("evidence") or []:
            metric = ev.get("metric")
            ev["provenance_ref"] = _evidence_prov_ref(metric, prov)
            getter = _EVIDENCE_METRIC_GETTERS.get(metric)
            if getter is None:
                ev["value_status"] = "unmapped"
                ev["value_verified"] = None
                unmapped.append({"agent": r.get("agent_name"), "metric": metric})
                continue
            canonical = getter(metrics)
            ev["canonical_value"] = canonical
            status = _compare_evidence_value(metric, ev.get("value"), canonical)
            ev["value_status"] = status
            ev["value_verified"] = (status == "verified")
            checked += 1
            if status == "mismatch":
                ok = False
                mismatches.append({"agent": r.get("agent_name"), "metric": metric,
                                   "reported": ev.get("value"), "canonical": canonical})
            elif status == "unverifiable":
                ok = False
                unverifiable.append({"agent": r.get("agent_name"), "metric": metric,
                                     "reported": ev.get("value"), "canonical": canonical,
                                     "reason": "missing_or_noncomparable_value"})
        r["evidence_value_ok"] = ok
    return {
        "valid": (not mismatches and not unverifiable),
        "mismatches": mismatches,
        "unverifiable": unverifiable,
        "unmapped": unmapped,
        "checked": checked,
    }


def _agent_evidence_refs(metrics: dict, agent_name: str | None) -> list:
    """把 Agent 结论关联到实际使用的证据：来源 source_id / 参数 param_id / 派生字段。

    证据引用全部指向 metrics.provenance 中真实存在的对象；provenance 缺失时返回空（不虚构来源）。
    """
    prov = metrics.get("provenance") or {}
    sources = prov.get("sources") or []
    derived_fields = {d.get("field") for d in (prov.get("derived") or [])}

    def src(data_type):
        return next(
            (s.get("source_id") for s in sources if s.get("data_type") == data_type and s.get("source_id")),
            None,
        )

    def dref(field):
        return f"provenance.derived:{field}" if field in derived_fields else None

    mapping = {
        "weather": [src("weather_forecast")],
        "soiling": [src("air_quality_forecast"), dref("soiling.loss_ratio")],
        "pv_performance": [src("weather_forecast"), src("solar_resource_historical"), dref("economics.theory_mwh_day")],
        "economics": [src("solar_resource_historical"), dref("economics.theory_mwh_day"), dref("economics.net_gain"), "PARAM-price_per_kwh", "PARAM-cleaning_cost"],
        "safety": [src("weather_forecast"), "PARAM-wind_limit_ms", "PARAM-rain_limit_mm", "PARAM-min_clean_interval_days"],
        "critic": [src("weather_forecast"), src("air_quality_forecast"), dref("economics.net_gain")],
        "decision": [dref("economics.net_gain"), "PARAM-min_clean_interval_days"],
    }
    return [r for r in mapping.get(agent_name, []) if r]


# ---------------------------------------------------------------------------
# 1. Weather Agent
# ---------------------------------------------------------------------------

def run_weather_agent(metrics: dict, config: dict) -> dict:
    w = metrics["weather"]
    safety = config["safety"]
    sources = _sources_of(metrics)
    rain_blocked = (w.get("rain_next48") or 0) >= safety["rain_limit_mm"]
    wind_blocked = (w.get("wind_max") or 0) >= safety["wind_limit_ms"]
    blocked = rain_blocked or wind_blocked
    if blocked:
        reason = "降水超阈值" if rain_blocked else ""
        if wind_blocked:
            reason = (reason + "、" if reason else "") + "风速超安全阈值"
        conclusion = (
            f"未来 48 小时降水 {w['rain_next48']} mm、最大风速 {w['wind_max']} m/s（{reason}），"
            f"不具备清洗作业窗口。数据来源 {w.get('source')}，拉取时间 {w.get('fetched_at')}，"
            f"覆盖 {w['days'][0]['date'] if w.get('days') else '--'} 起三天预报。"
        )
        recommendation = "wait_weather_window"
        margin = min(
            abs((w["rain_next48"] or 0) - safety["rain_limit_mm"]) / max(safety["rain_limit_mm"], 0.1),
            abs((w["wind_max"] or 0) - safety["wind_limit_ms"]) / max(safety["wind_limit_ms"], 0.1),
        )
    else:
        conclusion = (
            f"未来 48 小时降水 {w['rain_next48']} mm（阈值 {safety['rain_limit_mm']}）、"
            f"最大风速 {w['wind_max']} m/s（阈值 {safety['wind_limit_ms']}）、辐照均值 {w.get('avg_irradiance')} kWh/m²，"
            f"具备作业窗口。数据来源 {w.get('source')}，拉取时间 {w.get('fetched_at')}，为 3 天预报（forecast，非实测）。"
        )
        recommendation = "window_suitable"
        margin = min(
            abs((w["rain_next48"] or 0) - safety["rain_limit_mm"]) / max(safety["rain_limit_mm"], 0.1),
            abs((w["wind_max"] or 0) - safety["wind_limit_ms"]) / max(safety["wind_limit_ms"], 0.1),
        )
    confidence = round(min(0.99, 0.6 + 0.4 * min(1.0, margin)), 2)
    evidence = [
        _ev("rain_next48", w.get("rain_next48"), safety["rain_limit_mm"], "mm", "exceed" if rain_blocked else "within"),
        _ev("wind_max", w.get("wind_max"), safety["wind_limit_ms"], "m/s", "exceed" if wind_blocked else "within"),
    ]
    return _result(
        "weather",
        conclusion,
        evidence,
        sources,
        assumptions=["预报数据按面插值代表站点，未做现场微气候修正"],
        uncertainties=["3 天预报存在固有误差，临近窗口需复核"],
        recommendation=recommendation,
        confidence=confidence,
        inputs_read={"weather": {"rain_next48": w.get("rain_next48"), "wind_max": w.get("wind_max"), "avg_irradiance": w.get("avg_irradiance"), "source": w.get("source")}},
    )


# ---------------------------------------------------------------------------
# 2. Soiling Agent
# ---------------------------------------------------------------------------

def run_soiling_agent(metrics: dict, config: dict) -> dict:
    s = metrics["soiling"]
    soiling_cfg = config["soiling"]
    threshold = soiling_cfg["low_soiling_threshold_pct"]
    min_interval = soiling_cfg.get("min_clean_interval_days", 14)
    sources = _sources_of(metrics)
    method = s.get("method", "model_estimate")
    interval_short = (s.get("days") or 0) < min_interval
    significant = (s.get("loss_pct") or 0) >= threshold

    if interval_short:
        conclusion = (
            f"距上次清洗 {s['days']} 天，低于最小清洗间隔 {min_interval} 天；估算污损损失 {s['loss_pct']}%。"
            f"本值为模型估算（method={method}），非传感器实测。"
        )
        recommendation = "hold_interval"
    elif not significant:
        conclusion = (
            f"估算污损损失 {s['loss_pct']}%，低于显著阈值 {threshold}%；PM10 {s.get('pm10')} μg/m³。"
            f"本值为模型估算（method={method}），非传感器实测， Drivers：{'；'.join(s.get('drivers', [])[:2])}。"
        )
        recommendation = "not_significant"
    else:
        conclusion = (
            f"估算污损损失 {s['loss_pct']}%（阈值 {threshold}%），PM10 {s.get('pm10')} μg/m³，已形成明显发电损失。"
            f"本值为模型估算（method={method}），非传感器实测。"
        )
        recommendation = "significant"
    margin = abs((s.get("loss_pct") or 0) - threshold) / max(threshold, 0.1)
    confidence = round(min(0.99, 0.6 + 0.4 * min(1.0, margin)), 2)
    evidence = [
        _ev("soiling_loss_pct", s.get("loss_pct"), threshold, "%", "above" if significant else "below"),
        _ev("days_since_clean", s.get("days"), min_interval, "天", "below" if interval_short else "within"),
        _ev("pm10", s.get("pm10"), soiling_cfg["pm10_ref"], "μg/m³", "above" if (s.get("pm10") or 0) > soiling_cfg["pm10_ref"] else "within"),
    ]
    return _result(
        "soiling",
        conclusion,
        evidence,
        sources,
        assumptions=[(s.get("param_basis") or {}).get("base_rate_per_day", "基础速率参数为公开研究区间保守值")],
        uncertainties=(s.get("limitations") or ["线性累积假设，未建模沙尘事件突发性"])[:3],
        recommendation=recommendation,
        confidence=confidence,
        inputs_read={"soiling": {"loss_pct": s.get("loss_pct"), "pm10": s.get("pm10"), "days": s.get("days"), "method": method, "natural_clean_expected": s.get("natural_clean_expected")}},
    )


# ---------------------------------------------------------------------------
# 3. PV Performance Agent
# ---------------------------------------------------------------------------

def run_pv_performance_agent(metrics: dict, config: dict) -> dict:
    e = metrics["economics"]
    s = metrics["soiling"]
    sources = _sources_of(metrics)
    theory = e.get("theory_mwh_day")
    source_kind = e.get("theoretical_source")
    if source_kind == "pvgis":
        basis = "PVGIS 历史气候均值（ERA5 2005–2023，historical，非实时）"
    else:
        basis = "预报辐照降级公式（估算，含系统效率假设）"
    recoverable = e.get("recoverable_mwh_day")
    conclusion = (
        f"理论日发电量 {theory} MWh（依据：{basis}）；当前估算污损损失 {s.get('loss_pct')}%，"
        f"对应潜在发电损失约 {recoverable} MWh/日（按恢复效率 {e.get('recovery_efficiency')} 与"
        f"自然清洁折减 {e.get('natural_clean_discount')} 修正后的可恢复口径）。"
    )
    evidence = [
        _ev("theory_mwh_day", theory, None, "MWh/日", "reference"),
        _ev("recoverable_mwh_day", recoverable, None, "MWh/日", "reference"),
        _ev("theoretical_source", source_kind, "pvgis", "-", "degraded" if source_kind != "pvgis" else "nominal"),
    ]
    margin = 0.5 if source_kind == "pvgis" else 0.2
    return _result(
        "pv_performance",
        conclusion,
        evidence,
        sources,
        assumptions=["发电量基准为均值口径，未计入当日实时出力曲线"],
        uncertainties=["实际损失取决于组件类型与局部遮挡分布，均值口径存在偏差"],
        recommendation="loss_estimated",
        confidence=round(min(0.99, 0.6 + 0.4 * margin), 2),
        inputs_read={"economics": {"theory_mwh_day": theory, "theoretical_source": source_kind, "recoverable_mwh_day": recoverable}, "soiling": {"loss_pct": s.get("loss_pct")}},
    )


# ---------------------------------------------------------------------------
# 4. Economic Agent
# ---------------------------------------------------------------------------

def run_economics_agent(metrics: dict, config: dict) -> dict:
    e = metrics["economics"]
    sources = _sources_of(metrics)
    net = e.get("net_gain")
    profitable = net is not None and net > 0
    breakdown = e.get("cost_breakdown") or {}
    if breakdown.get("mode") == "itemized":
        cost_desc = "分项成本：" + " + ".join(f"{k}={v}元" for k, v in (breakdown.get("items") or {}).items())
    else:
        cost_desc = f"包干成本 {e.get('cleaning_cost')} 元"
    conclusion = (
        f"评估期 {e.get('horizon_days')} 天增量收益 {e.get('horizon_revenue')} 元；{cost_desc}；"
        f"停机损失 {e.get('downtime_loss')} 元；净收益 {net} 元；回收期 {e.get('payback_days')} 天。"
        f"以上由确定性经济模块（pv_model）计算，本 Agent 仅复核与解释，不自行计算金额。"
    )
    margin = abs(net) / max(e.get("horizon_revenue") or 1, 1) if net is not None else 0.5
    confidence = round(min(0.99, 0.6 + 0.4 * min(1.0, margin)), 2)
    evidence = [
        _ev("net_gain", net, 0, "元", "above" if profitable else "below"),
        _ev("payback_days", e.get("payback_days"), e.get("horizon_days"), "天", "within" if (e.get("payback_days") or 0) <= (e.get("horizon_days") or 0) else "exceed"),
    ]
    return _result(
        "economics",
        conclusion,
        evidence,
        sources,
        assumptions=["电价与清洗成本为用户输入/配置值，按固定值评估，未计电价波动"],
        uncertainties=["增量收益依赖污损估算精度，污损偏差会线性传导至净收益"],
        recommendation="profitable" if profitable else "unprofitable",
        confidence=confidence,
        inputs_read={"economics": {"net_gain": net, "horizon_revenue": e.get("horizon_revenue"), "cleaning_cost": e.get("cleaning_cost"), "downtime_loss": e.get("downtime_loss"), "payback_days": e.get("payback_days")}},
    )


# ---------------------------------------------------------------------------
# 4.5 Vision Agent（V4.0 视觉链路，条件注入）+ Cleaning Method Agent
# ---------------------------------------------------------------------------

def _vision_data_sources(metrics: dict) -> list:
    v = metrics.get("vision") or {}
    return [{
        "source": v.get("source") or "uav_video_vision",
        "data_kind": "vision_estimate",
        "is_simulated": bool(v.get("is_simulated")),
        "status": "ok" if v.get("available") else "unavailable",
        "fetched_at": v.get("analyzed_at"),
        "valid_time": v.get("report_video"),
    }]


def run_vision_agent(metrics: dict, config: dict) -> dict:
    """视觉核查官：无人机视频实证 ↔ 污损估算交叉校验（仅解释 vision_module 输出，不自行计算）。"""
    v = metrics.get("vision") or {}
    sources = _vision_data_sources(metrics)
    if not v.get("available"):
        return _result(
            "vision",
            f"视觉链路不可用：{v.get('reason') or '未提供无人机巡检视频报告'}。本次决策仅依据气象与污损估算，无视觉实证。",
            [_ev("vision_available", False, True, "-", "unavailable")],
            sources,
            ["无人机巡检视频为可选输入，缺失时决策链路自动降级为七 Agent 序列"],
            ["无视觉证据时无法区分均匀积灰与局部硬遮挡"],
            "vision_unavailable",
            None,
            {"vision": {"available": False, "reason": v.get("reason")}},
            status="skipped",
        )

    zones = v.get("zones") or []
    heavy_ids = v.get("heavy_zone_ids") or []
    cross = v.get("cross_check") or {}
    per_class = v.get("per_class") or {}
    class_desc = "、".join(f"{k}×{n}" for k, n in per_class.items()) or "无"
    if cross.get("conflict"):
        conclusion = (
            f"无人机视频共解析 {v.get('total_detections')} 处污染（{class_desc}），"
            f"{len(zones)} 个分区中 {len(heavy_ids)} 个重度（{('、'.join(heavy_ids)) or '无'}）。"
            f"与污损估算交叉校验发现不一致：{cross.get('reason')} 本 Agent 无否决权，已标记 data_conflict 供仲裁保守参考。"
            f"视觉结果为 vision_estimate（模型推理），非人工核验实测。"
        )
        recommendation = "data_conflict"
        confidence = 0.7
    else:
        conclusion = (
            f"无人机视频共解析 {v.get('total_detections')} 处污染（{class_desc}），"
            f"{len(zones)} 个分区中 {len(heavy_ids)} 个重度（{('、'.join(heavy_ids)) or '无'}），"
            f"污染覆盖面积占比 {round((v.get('affected_area_ratio') or 0) * 100, 1)}%。"
            f"视觉证据与污损估算结论一致（估算损失 {cross.get('soiling_loss_pct')}%）。"
            f"视觉结果为 vision_estimate（模型推理），非人工核验实测。"
        )
        recommendation = "vision_confirmed"
        confidence = 0.85
    evidence = [
        _ev("vision_total_detections", v.get("total_detections"), None, "处", "reference"),
        _ev("vision_heavy_zones", len(heavy_ids), 0, "个", "above" if heavy_ids else "within"),
        _ev("vision_affected_area_pct", round((v.get("affected_area_ratio") or 0) * 100, 1), 0, "%", "above" if (v.get("affected_area_ratio") or 0) > 0 else "within"),
        _ev("vision_soiling_conflict", bool(cross.get("conflict")), False, "-", "mismatch" if cross.get("conflict") else "within"),
    ]
    return _result(
        "vision",
        conclusion,
        evidence,
        sources,
        (v.get("assumptions") or [])[:3],
        (v.get("limitations") or [])[:3],
        recommendation,
        confidence,
        {"vision": {"total_detections": v.get("total_detections"), "per_class": per_class, "heavy_zone_ids": heavy_ids, "cross_check_conflict": bool(cross.get("conflict")), "is_simulated": bool(v.get("is_simulated"))}},
    )


def run_method_agent(metrics: dict, config: dict) -> dict:
    """清洗方案官：复核 method_model 生成的分区清洗工单（本 Agent 仅复核与解释，不自行计算金额）。"""
    plan = metrics.get("method_plan") or {}
    v = metrics.get("vision") or {}
    sources = _vision_data_sources(metrics)
    region = (config.get("region") or {})
    if not plan.get("available"):
        return _result(
            "method",
            f"分区清洗工单不可用：{plan.get('reason') or '视觉数据缺失'}。清洗方式建议退化为全站口径（economics Agent 的全站经济性结论仍有效）。",
            [_ev("work_order_available", False, True, "-", "unavailable")],
            sources,
            ["工单生成依赖视觉分区数据，缺失时本 Agent 跳过"],
            ["无分区信息时无法输出方式级建议"],
            "plan_unavailable",
            None,
            {"method_plan": {"available": False, "reason": plan.get("reason")}},
            status="skipped",
        )

    totals = plan.get("totals") or {}
    water = plan.get("water_account") or {}
    distribution = plan.get("method_distribution") or {}
    dist_desc = "、".join(f"{k}×{v}区" for k, v in distribution.items()) or "无"
    savings = totals.get("savings_vs_full_wash") or 0
    savings_pct = totals.get("savings_pct")
    conclusion = (
        f"按区域成本矩阵（{region.get('region_name') or '默认矩阵'}，水资源约束 {water.get('constraint_level')}）"
        f"生成分区清洗工单：{totals.get('planned_zone_count')} 个分区（{dist_desc}），"
        f"工单成本 {totals.get('cost')} 元、用水 {totals.get('water_tons')} 吨（水费 {totals.get('water_cost')} 元），"
        f"较全站{totals.get('baseline_method')}基线（{totals.get('baseline_cost')} 元）节省 {savings} 元"
        f"（{savings_pct}%）、节水 {water.get('water_saved_tons')} 吨。"
        f"以上由确定性模块（method_model）计算，本 Agent 仅复核与解释，不自行计算金额。"
    )
    margin = abs(savings) / max(totals.get("baseline_cost") or 1, 1)
    confidence = round(min(0.99, 0.6 + 0.4 * min(1.0, margin)), 2)
    evidence = [
        _ev("work_order_cost", totals.get("cost"), totals.get("baseline_cost"), "元", "below" if (totals.get("cost") or 0) < (totals.get("baseline_cost") or 0) else "above"),
        _ev("work_order_water_tons", totals.get("water_tons"), totals.get("baseline_water_tons"), "吨", "below" if (totals.get("water_tons") or 0) < (totals.get("baseline_water_tons") or 0) else "above"),
        _ev("work_order_savings", savings, 0, "元", "above" if savings > 0 else "within"),
    ]
    return _result(
        "method",
        conclusion,
        evidence,
        sources,
        (plan.get("assumptions") or [])[:3],
        (plan.get("limitations") or [])[:2],
        "zonal_plan_profitable" if savings > 0 else "zonal_plan_not_saving",
        confidence,
        {
            "method_plan": {
                "planned_zone_count": totals.get("planned_zone_count"),
                "cost": totals.get("cost"),
                "water_tons": totals.get("water_tons"),
                "savings_vs_full_wash": savings,
                "savings_pct": savings_pct,
                "method_distribution": distribution,
            },
            "vision_available": bool(v.get("available")),
            "region_profile": region.get("profile_id"),
        },
    )


# ---------------------------------------------------------------------------
# 5. Operation & Safety Agent（否决权）
# ---------------------------------------------------------------------------

def run_safety_agent(metrics: dict, config: dict) -> dict:
    w = metrics["weather"]
    d = metrics["decision"]
    safety = config["safety"]
    sources = _sources_of(metrics)
    quality = (metrics.get("data_quality") or {}).get("overall_quality")

    # P0.1：安全判定改为基于原始数值/配置的确定性独立校验（evaluate_safety），
    # 不再信任上游派生的 interval_block / weather_block 布尔标志，避免单点标志失效绕过。
    verdict = evaluate_safety(metrics, config)
    veto_type = verdict["veto_type"]
    weather_check = verdict["weather"]
    interval_check = verdict["interval"]
    rain_blocked = bool(weather_check.get("exceed_rain"))
    wind_blocked = bool(weather_check.get("exceed_wind"))
    interval_blocked = bool(interval_check.get("violate"))

    if veto_type:
        conclusion = f"否决清洗执行：{verdict['reason']}。安全约束优先级高于经济收益。"
        recommendation = "veto"
        margin = 0.8
    else:
        conclusion = (
            f"安全检查通过：风速 {w['wind_max']} m/s < {safety['wind_limit_ms']}（用户配置阈值）、"
            f"降水 {w['rain_next48']} mm < {safety['rain_limit_mm']}、间隔满足、数据质量 {quality}。"
        )
        recommendation = "clear"
        margin = min(
            abs(safety["wind_limit_ms"] - (w.get("wind_max") or 0)) / max(safety["wind_limit_ms"], 0.1),
            abs(safety["rain_limit_mm"] - (w.get("rain_next48") or 0)) / max(safety["rain_limit_mm"], 0.1),
        )
    evidence = [
        _ev("wind_max", w.get("wind_max"), safety["wind_limit_ms"], "m/s", "exceed" if wind_blocked else "within"),
        _ev("rain_next48", w.get("rain_next48"), safety["rain_limit_mm"], "mm", "exceed" if rain_blocked else "within"),
        _ev("days_since_clean", metrics["soiling"].get("days"), (config.get("soiling") or {}).get("min_clean_interval_days"), "天", "below" if interval_blocked else "within"),
    ]
    return _result(
        "safety",
        conclusion,
        evidence,
        sources,
        assumptions=["安全阈值完全由用户配置决定，不代表行业统一标准"],
        uncertainties=["预报风速为日最大值口径，阵风瞬时超限风险未单独建模"],
        recommendation=recommendation,
        confidence=round(min(0.99, 0.6 + 0.4 * min(1.0, margin)), 2),
        inputs_read={
            "weather": {"wind_max": w.get("wind_max"), "rain_next48": w.get("rain_next48")},
            "decision": {"interval_block": interval_blocked},
            "interval_check": interval_check,
            "weather_check": {"violate": weather_check.get("violate"), "data_ok": weather_check.get("data_ok")},
            "safety_config": dict(safety),
        },
        veto_type=veto_type,
    )


# ---------------------------------------------------------------------------
# 6. Critic Agent（规则审查 + 可选 LLM 增强）
# ---------------------------------------------------------------------------

def _rule_critic_checks(metrics: dict, agent_results: list) -> list:
    """确定性审查：计算复核、结论矛盾、模拟数据误标、单位抽查。发现真实存在的问题。"""
    issues = []
    e = metrics.get("economics") or {}
    net = e.get("net_gain")
    horizon_rev = e.get("horizon_revenue")
    cost = e.get("cleaning_cost")
    downtime = e.get("downtime_loss")
    if None not in (net, horizon_rev, cost, downtime):
        recomputed = round(horizon_rev - cost - downtime, 0)
        if abs(recomputed - net) > 2.0:
            issues.append({
                "agent": "economics",
                "issue": f"计算复核不一致：净收益应为 {recomputed} 元，报告值为 {net} 元",
                "severity": "high",
                "kind": "calculation_error",
                "category": "rule_verified",
                "evidence_refs": [r for r in [_evidence_prov_ref("net_gain", metrics.get("provenance"))] if r],
            })
    safety = next((r for r in agent_results if r["agent_name"] == "safety"), None)
    # P0-3 修复：只在天气否决时检查 Weather 结论矛盾；
    # interval/data_quality 否决与天气窗口无关，不应误报
    if safety and safety.get("recommendation") == "veto" and safety.get("veto_type") == "weather":
        conflicting = [r["agent_name"] for r in agent_results if r.get("recommendation") in ("window_suitable", "profitable") and r["agent_name"] in ("weather",)]
        if conflicting:
            issues.append({
                "agent": "/".join(conflicting),
                "issue": "结论矛盾：安全已否决，但 Weather Agent 仍判定窗口适合",
                "severity": "high",
                "kind": "contradiction",
                "category": "rule_verified",
                "evidence_refs": [r for r in [_evidence_prov_ref("wind_max", metrics.get("provenance"))] if r],
            })
    sources = _sources_of(metrics)
    simulated = [s["source"] for s in sources if s.get("is_simulated")]
    if simulated:
        # P0-3 修复：排除"非实时"/"不是实时"等否定表述，只检测声称基于实时数据的结论
        mentions_live = [
            r["agent_name"] for r in agent_results
            if "实时" in r.get("conclusion", "")
            and "非实时" not in r.get("conclusion", "")
            and "不是实时" not in r.get("conclusion", "")
        ]
        if mentions_live:
            sim_ids = [s.get("source_id") for s in ((metrics.get("provenance") or {}).get("sources") or []) if s.get("is_simulated") and s.get("source_id")]
            issues.append({
                "agent": "/".join(mentions_live),
                "issue": f"模拟数据误标：数据源 {', '.join(simulated)} 为 simulation，但结论声称基于实时数据",
                "severity": "high",
                "kind": "simulation_mislabeled",
                "category": "rule_verified",
                "evidence_refs": sim_ids,
            })
    unit_map = {"rain_next48": "mm", "wind_max": "m/s", "soiling_loss_pct": "%", "net_gain": "元", "pm10": "μg/m³"}
    for r in agent_results:
        for ev in r.get("evidence") or []:
            expected = unit_map.get(ev.get("metric"))
            if expected and ev.get("unit") != expected:
                issues.append({
                    "agent": r["agent_name"],
                    "issue": f"单位异常：{ev.get('metric')} 应为 {expected}，报告为 {ev.get('unit')}",
                    "severity": "medium",
                    "kind": "unit_error",
                    "category": "rule_verified",
                    "evidence_refs": [ev.get("provenance_ref")] if ev.get("provenance_ref") else [],
                })
    # M1：Agent evidence 报告值与 canonical metrics 不一致 → 规则事实类高危（可核对、非推测）
    for r in agent_results:
        if r.get("evidence_value_ok") is False:
            wrong = [ev for ev in (r.get("evidence") or [])
                     if ev.get("value_status") in ("mismatch", "unverifiable") or ev.get("value_verified") is False]
            detail = "、".join(f"{ev.get('metric')}={ev.get('value')}≠{ev.get('canonical_value')}" for ev in wrong[:3])
            issues.append({
                "agent": r["agent_name"],
                "issue": f"证据数值与 metrics 不一致：{detail}",
                "severity": "high",
                "kind": "evidence_value_mismatch",
                "category": "rule_verified",
                "evidence_refs": [ev.get("provenance_ref") for ev in wrong if ev.get("provenance_ref")],
            })
    return issues


def _parse_llm_issues(text: str) -> list | None:
    """LLM 输出结构校验：仅接受 {"issues": [{agent, issue, severity}]}，不合规返回 None。"""
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "issues" not in data or not isinstance(data["issues"], list):
        return None
    issues = []
    for item in data["issues"]:
        if not isinstance(item, dict):
            return None
        agent = item.get("agent")
        issue = item.get("issue")
        severity = item.get("severity", "medium")
        if not isinstance(agent, str) or not isinstance(issue, str) or not issue.strip():
            return None
        if severity not in ("high", "medium", "low"):
            severity = "medium"
        issues.append({"agent": agent, "issue": issue, "severity": severity, "kind": "llm_review",
                       "category": "model_speculation", "verified": False, "evidence_refs": []})
    return issues


async def _llm_critic_enhance(metrics: dict, agent_results: list) -> list | None:
    """LLC 质疑增强：把全部 Agent 结论交给 LLM 审查，输出必须过结构校验；失败返回 None（跳过）。"""
    if not llm.enabled():
        return None
    payload = [
        {
            "agent_name": r["agent_name"],
            "conclusion": r["conclusion"],
            "recommendation": r["recommendation"],
            "evidence": r["evidence"],
            "data_sources": r["data_sources"],
        }
        for r in agent_results
        if r["agent_name"] != "critic"
    ]
    system = (
        "你是评审专家。以下是光伏清洗决策中各 Agent 的结构化结果。你的职责是发现其中真实的矛盾、"
        "数据误标或逻辑问题。只依据给出的数据判断，不得编造。"
        '输出严格 JSON：{"issues": [{"agent": "Agent 名", "issue": "问题描述", "severity": "high|medium|low"}]}；'
        '无问题则输出 {"issues": []}。'
    )
    text = await llm.chat(system, json.dumps(payload, ensure_ascii=False), temperature=0.1)
    return _parse_llm_issues(text)


def run_critic_agent(metrics: dict, config: dict, prior_results: list, llm_issues: list | None = None) -> dict:
    sources = _sources_of(metrics)
    rule_issues = _rule_critic_checks(metrics, prior_results)
    issues = rule_issues + (llm_issues or [])
    # H2：仅"规则可核验"类高危（calculation_error/contradiction/mislabel/单位/证据不一致）可触发 reject；
    # LLM 模型推测（model_speculation）不得直接触发高风险否决，避免无依据幻觉造成误阻断。
    high = [i for i in issues if i.get("severity") == "high" and i.get("category") != "model_speculation"]
    if issues:
        conclusion = (
            f"审查发现 {len(issues)} 项问题（高危 {len(high)} 项）："
            + "；".join(i["issue"] for i in issues[:3])
            + ("；其余略" if len(issues) > 3 else "")
        )
        recommendation = "reject" if high else "flag"
    else:
        conclusion = (
            "审查通过：净收益计算复核一致（容差 2 元）、无结论矛盾、"
            "模拟数据未被误标为实时、抽查单位（mm/m/s/%/元/μg/m³）全部正确。"
        )
        recommendation = "approve"
    confidence = 0.95 if not high else 0.7
    evidence = [_ev("issues_found", len(issues), 0, "项", "above" if issues else "within")]
    return _result(
        "critic",
        conclusion,
        evidence,
        sources,
        assumptions=["规则审查覆盖计算复核、矛盾、误标与单位四类；LLM 增强为可选补充"],
        uncertainties=["LLM 审查不可用时仅规则审查生效，覆盖面有限"],
        recommendation=recommendation,
        confidence=confidence,
        inputs_read={"reviewed_agents": [r["agent_name"] for r in prior_results], "economics_snapshot": {k: (metrics.get("economics") or {}).get(k) for k in ("net_gain", "horizon_revenue", "cleaning_cost", "downtime_loss")}},
        status="ok",
    )


# ---------------------------------------------------------------------------
# 7. Decision Agent（遵守安全否决）
# ---------------------------------------------------------------------------

def run_decision_agent(metrics: dict, config: dict, agent_results: list) -> dict:
    d = metrics["decision"]
    safety = next((r for r in agent_results if r["agent_name"] == "safety"), None)
    critic = next((r for r in agent_results if r["agent_name"] == "critic"), None)
    rule_action = d.get("action", "hold")
    agent_action = rule_action
    veto_applied = False
    if safety and safety.get("recommendation") == "veto":
        veto_applied = True
        veto_type = safety.get("veto_type")
        agent_action = _VETO_ACTION_MAP.get(veto_type, "hold")
    elif critic and critic.get("recommendation") == "reject":
        # P0-2 修复：Critic 高危 reject 阻止 clean 决策，降级为 hold
        if rule_action == "clean":
            agent_action = "hold"
    if agent_action != rule_action:
        agent_action = agent_action if _CONSERVATIVE_RANK.get(agent_action, 3) >= _CONSERVATIVE_RANK.get(rule_action, 3) else rule_action

    trace = [
        {"factor": "安全否决", "source": "Operation & Safety Agent", "value": safety.get("veto_type") or "无（检查通过）"},
        {"factor": "污损水平", "source": "Soiling Agent", "value": f"估算损失 {metrics['soiling'].get('loss_pct')}%（model_estimate）"},
        {"factor": "经济性", "source": "Economic Agent", "value": f"净收益 {metrics['economics'].get('net_gain')} 元"},
        {"factor": "基础规则决策", "source": "pv_model 确定性计算", "value": rule_action},
        {"factor": "Critic 审查", "source": "Critic Agent", "value": (critic or {}).get("recommendation", "--")},
    ]
    if veto_applied:
        conclusion = (
            f"最终决策：{agent_action}。安全 Agent 否决（{safety.get('veto_type')}）优先于经济收益，"
            f"规则引擎决策为 {rule_action}，按保守原则取 {agent_action}。理由链可追溯（见 decision_trace）。"
        )
    elif agent_action != rule_action:
        conclusion = (
            f"最终决策：{agent_action}。Critic 审查发现高危问题（reject），阻止清洗决策；"
            f"规则引擎决策为 {rule_action}，按保守原则降级为 {agent_action}。理由链可追溯（见 decision_trace）。"
        )
    else:
        conclusion = (
            f"最终决策：{agent_action}。汇总：安全检查通过、污损 {metrics['soiling'].get('loss_pct')}%（估算）、"
            f"净收益 {metrics['economics'].get('net_gain')} 元，与规则引擎决策一致。理由链可追溯（见 decision_trace）。"
        )
    return _result(
        "decision",
        conclusion,
        [_ev("final_action", agent_action, rule_action, "-", "consistent" if agent_action == rule_action else "conservative_override")],
        _sources_of(metrics),
        assumptions=["决策由确定性规则与安全否决合成，本 Agent 不产生新的数值计算"],
        uncertainties=["决策质量受数据质量约束，数据不足时输出 insufficient_data"],
        recommendation=f"final_{agent_action}",
        confidence=0.95 if not veto_applied else 0.9,
        inputs_read={"decision": dict(d), "safety_recommendation": (safety or {}).get("recommendation"), "critic_recommendation": (critic or {}).get("recommendation")},
    ), agent_action, trace, veto_applied


# ---------------------------------------------------------------------------
# 团队编排
# ---------------------------------------------------------------------------

async def run_team(metrics: dict, config: dict) -> dict:
    """按顺序执行 Agent 团队。返回全部结构化结果与最终裁决。
    LLM 不可用时规则链路独立完成（llm_enhanced=False）。

    V4.0 条件注入：当 metrics["vision"].available 为真时执行九 Agent 序列
    （Vision 在 Soiling 之后、Method 在 Economics 之后）；否则保持原七 Agent
    序列，与 v3 行为完全一致（旧回归用例零影响）。
    """
    results: list[dict] = []
    order = []
    vision_enabled = bool((metrics.get("vision") or {}).get("available"))
    sequence = [
        ("weather", run_weather_agent),
        ("soiling", run_soiling_agent),
    ]
    if vision_enabled:
        sequence.append(("vision", run_vision_agent))
    sequence += [
        ("pv_performance", run_pv_performance_agent),
        ("economics", run_economics_agent),
    ]
    if vision_enabled:
        sequence.append(("method", run_method_agent))
    sequence.append(("safety", run_safety_agent))
    for agent_id, fn in sequence:
        raw = fn(metrics, config)
        validated = _validate_result(raw)
        if validated is None:
            validated = _result(
                agent_id,
                "Agent 输出未通过结构校验，已标记 error 并跳过。",
                [], [], ["输出结构不合规"], ["无法评估"],
                "skipped",
                None,
                {},
                status="error",
            )
            validated["agent_name"] = agent_id
        results.append(validated)
        order.append(agent_id)

    # M1：先对五个分析 Agent 的 evidence 做逐值核验，供 Critic 检测证据数值不一致
    verify_evidence_values(results, metrics)

    llm_issues = None
    llm_enhanced = False
    if llm.enabled():
        try:
            llm_issues = await _llm_critic_enhance(metrics, results)
            llm_enhanced = llm_issues is not None
        except Exception:
            llm_issues = None
            llm_enhanced = False

    critic_result = run_critic_agent(metrics, config, results, llm_issues)
    results.append(critic_result)
    order.append("critic")

    decision_result, final_action, trace, veto_applied = run_decision_agent(metrics, config, results)
    results.append(decision_result)
    order.append("decision")

    # 唯一决策出口（第一轮环节）：Decision Agent 裁决立即写回 metrics，
    # 保证 agent_decision 事件、decision_snapshot 与 final 事件的决策一致，
    # 不再出现 final_action=hold 而 metrics.decision.action=clean 的分叉
    d = metrics["decision"]
    if d.get("action") != final_action:
        metrics["decision"] = {
            **d,
            "action": final_action,
            "window": d.get("window") if final_action == "clean" else None,
            "agent_adjusted": True,
            "reason": (
                f"Decision Agent 依据安全否决/Critic 审查将规则决策 {d.get('action')} "
                f"调整为 {final_action}；原依据：{d.get('reason') or '--'}"
            ),
        }

    rule_issues = [i for i in critic_result.get("inputs_read", {}).keys()]
    high_issues = _rule_critic_checks(metrics, results[:-2]) + [i for i in (llm_issues or []) if i.get("severity") == "high"]

    # Prompt 2A：为七 Agent 的关键结论关联真实证据引用，并做证据校验（禁止虚构来源）
    for res in results:
        res["evidence_refs"] = _agent_evidence_refs(metrics, res.get("agent_name"))
    evidence_validation = provenance_mod.validate_agent_evidence(results, metrics.get("provenance") or {})
    evidence_value_report = verify_evidence_values(results, metrics)

    metrics["agent_execution"] = {
        "agents": results,
        "order": order,
        "trace_id": metrics.get("trace_id"),
        "critic_issues": _rule_critic_checks(metrics, results[:-2]) + (llm_issues or []),
        "decision_trace": trace,
        "llm_enhanced": llm_enhanced,
        "final_action": final_action,
        "safety_veto_applied": veto_applied,
        "evidence_validation": evidence_validation,
        "evidence_value_validation": evidence_value_report,
    }
    return {
        "agent_results": results,
        "order": order,
        "critic_issues": metrics["agent_execution"]["critic_issues"],
        "final_action": final_action,
        "decision_trace": trace,
        "veto_applied": veto_applied,
        "llm_enhanced": llm_enhanced,
        "metrics": metrics,
        "calculation_error": any(i.get("kind") == "calculation_error" for i in high_issues),
        "needs_second_round": any(i.get("kind") == "contradiction" for i in high_issues) is False
        and not veto_applied
        and metrics["decision"].get("action") in ("hold",)
        and (metrics.get("economics") or {}).get("net_gain") is not None,
    }


# ---------------------------------------------------------------------------
# 8. 唯一最终决策合并器（决赛终审关卡）
# ---------------------------------------------------------------------------

def finalize_decision(
    metrics: dict,
    config: dict,
    agent_results: list | None = None,
    veto_applied: bool = False,
    llm_enhanced: bool = False,
    decision_trace: list | None = None,
    first_round_action: str | None = None,
    revision_attempted: bool = False,
) -> dict:
    """唯一最终决策出口（决赛终审关卡，P0.1 审计状态修正版）。

    优先级（从高到低）：Safety 否决 > Critic 高危 reject > 第二轮修订 > 规则决策。

    P0.1 审计要求：
    - 无论当前 action 是 clean / hold / defer，都重新识别第一轮 Safety 否决与 Critic 高危状态；
      绝不能因为「action 已经是 hold」就认定「Critic 审查通过」。
    - 多次调用幂等：结构化保留历史阻断原因，不把历史阻断重记为通过，也不重复追加。
    - 明确区分「历史阻断」「当前检查」「最终决策状态」。
    """
    d = metrics.get("decision") or {}
    ae = metrics.get("agent_execution") or {}
    current_action = d.get("action", "hold")
    first_round_action = first_round_action or ae.get("first_round_action") or current_action

    def _rank(a: str) -> int:
        return _CONSERVATIVE_RANK.get(a, 3)

    def _dedup(seq):
        out = []
        for item in seq:
            if item and item not in out:
                out.append(item)
        return out

    # 继承上一次终审的结构化记录（幂等：保留历史阻断、不重复追加）
    prev = ae.get("final_gate") if isinstance(ae.get("final_gate"), dict) else None
    prev_blocked = list(prev.get("blocked_by") or []) if prev else []
    prev_reasons = list(prev.get("reasons") or []) if prev else []
    revision_attempted = bool(revision_attempted or (prev.get("revision_attempted") if prev else False))
    revision_allowed_prev = bool(prev.get("revision_allowed")) if prev else False

    # (1) 第一轮 Critic 状态：无论 action 为何都必须识别（action=hold 不代表审查通过）
    first_round_issues = ae.get("critic_issues") or []
    first_high = [i for i in first_round_issues if i.get("severity") == "high" and i.get("category") != "model_speculation"]

    # (2) 独立安全复查（不信任派生布尔标志）+ 继承第一轮 Safety 否决
    inherited_veto = next(
        (r for r in (agent_results or []) if r.get("agent_name") == "safety" and r.get("recommendation") == "veto"),
        None,
    )
    independent = evaluate_safety(metrics, config)
    veto_type = independent["veto_type"]
    if veto_type is None and inherited_veto is not None:
        veto_type = inherited_veto.get("veto_type")
    if independent["veto_type"]:
        veto_reason = independent["reason"]
    elif veto_type and inherited_veto is not None:
        veto_reason = inherited_veto.get("conclusion") or f"第一轮安全否决（{veto_type}）"
    else:
        veto_reason = ""

    new_blocked: list[str] = []
    new_reasons: list[str] = []
    action = current_action

    # 优先级 1：Safety 否决（最高优先级，任何轮次不得翻案）
    if veto_type:
        veto_applied = True
        mapped = _VETO_ACTION_MAP.get(veto_type, "hold")
        if _rank(mapped) > _rank(action):
            action = mapped
        new_blocked.append(f"safety_veto:{veto_type}")
        new_reasons.append(f"终审安全否决（{veto_type}）：{veto_reason}；最终决策 {action}")

    # 优先级 2：Critic 高危（历史继承 + 修订后对 clean 重查）
    recheck_high: list = []
    if not veto_type:
        if current_action == "clean":
            review_targets = [r for r in (agent_results or []) if r.get("agent_name") in _ANALYSIS_AGENTS]
            if not review_targets:
                review_targets = [run_safety_agent(metrics, config)]
            recheck_high = [i for i in _rule_critic_checks(metrics, review_targets) if i.get("severity") == "high"]
        if first_high:
            new_blocked.append("critic_high")
            new_reasons.append(
                f"第一轮 Critic 高危 reject（{first_high[0].get('issue')}）；该结论对后续轮次持续生效"
            )
        if recheck_high:
            new_blocked.append("critic_high_recheck")
            new_reasons.append(f"终审复查发现 Critic 高危（{recheck_high[0].get('issue')}）")
        if (first_high or recheck_high) and action == "clean":
            action = "hold"

    # 证据链校验（Prompt 2A）：provenance 未通过（疑似数据造假/来源缺失/单位或引用非法）不得 clean
    if action == "clean" and (metrics.get("data_quality") or {}).get("provenance_valid", True) is False:
        action = "hold"
        new_blocked.append("provenance_invalid")
        new_reasons.append("证据链校验未通过（数据来源/单位/公式/参数引用异常），阻止 clean")

    # 幂等合并：历史阻断 + 本次发现，去重保序
    blocked_by = _dedup(prev_blocked + new_blocked)
    reasons = _dedup(prev_reasons + new_reasons)
    status = "blocked" if blocked_by else "pass"

    checks = {
        "safety_veto": veto_type,
        "weather_data_ok": independent["weather"].get("data_ok"),
        "interval_data_ok": independent["interval"].get("data_ok"),
        "interval_days": independent["interval"].get("days"),
        "min_clean_interval_days": independent["interval"].get("min_days"),
        "critic_first_round_high": len(first_high),
        "critic_recheck_high": len(recheck_high),
        "history_blocked": list(prev_blocked),
    }

    # 写回 metrics.decision（唯一真相源）
    if d.get("action") != action:
        updated = {
            **d,
            "action": action,
            "window": d.get("window") if action == "clean" else None,
            "reason": "；".join(_dedup([d.get("reason") or ""] + reasons)).strip("；") or d.get("reason") or "",
        }
        if veto_applied and veto_type in ("weather", "interval"):
            updated[f"{veto_type}_block"] = True
        metrics["decision"] = updated

    revision_allowed = bool(revision_attempted and status == "pass" and action == "clean") or revision_allowed_prev

    gate = {
        "status": status,
        "final_action": action,
        "blocked_by": blocked_by,
        "reasons": reasons,
        "checks": checks,
        "first_round_action": first_round_action,
        "revision_attempted": revision_attempted,
        "revision_allowed": revision_allowed,
    }

    extended_trace = [
        *(decision_trace or []),
        {
            "factor": "终审安全/高危复查",
            "source": "唯一决策合并器 finalize_decision",
            "value": (("阻断：" + reasons[0]) if reasons else ("通过" if status == "pass" else status)),
        },
    ]

    if ae is not None:
        ae["final_action"] = action
        ae["safety_veto_applied"] = veto_applied
        ae["final_gate"] = gate
        ae["decision_trace"] = extended_trace

    return {
        "final_action": action,
        "veto_applied": veto_applied,
        "gate_reasons": reasons,  # 兼容旧字段（list[str]，供 orchestrator 事件使用）
        "gate": gate,
        "decision_trace": extended_trace,
        "llm_enhanced": llm_enhanced,
    }


def to_speak_event(result: dict, stance: str | None = None) -> dict:
    """把 AgentResult 转换为前端已渲染的 agent_speak 兼容事件。"""
    stance_map = {
        "window_suitable": "support",
        "wait_weather_window": "object",
        "significant": "support",
        "not_significant": "object",
        "hold_interval": "object",
        "loss_estimated": "propose",
        "profitable": "support",
        "unprofitable": "object",
        "clear": "support",
        "veto": "object",
        "approve": "support",
        "reject": "object",
        "flag": "propose",
        # V4.0 视觉链路 Agent 的 stance 映射
        "vision_confirmed": "support",
        "data_conflict": "object",
        "vision_unavailable": "propose",
        "zonal_plan_profitable": "support",
        "zonal_plan_not_saving": "object",
        "plan_unavailable": "propose",
    }
    recommendation = result.get("recommendation", "")
    stance = stance or stance_map.get(recommendation, "propose")
    if recommendation.startswith("final_"):
        stance = "propose"
    meta = _ALL_AGENT_META.get(result["agent_name"], {"name": result.get("role", result["agent_name"]), "goal": ""})
    return {
        "type": "agent_speak",
        "agent": result["agent_name"],
        "agent_name": meta["name"],
        "goal": meta["goal"],
        "stance": stance,
        "message": result.get("conclusion", ""),
        "refs": [f"{e.get('metric')}={e.get('value')}{e.get('unit')}" for e in (result.get("evidence") or [])[:3]],
        "ts": result.get("ts") or _now(),
        "confidence": result.get("confidence"),
        "confidence_type": result.get("confidence_type"),
        "evidence": [
            {"metric": e.get("metric"), "value": e.get("value"), "threshold": e.get("threshold"), "unit": e.get("unit"), "verdict": e.get("verdict"), "margin_ratio": 0.5}
            for e in (result.get("evidence") or [])
        ],
        "execution": {"status": result.get("status"), "recommendation": recommendation, "agent_name": result["agent_name"]},
    }