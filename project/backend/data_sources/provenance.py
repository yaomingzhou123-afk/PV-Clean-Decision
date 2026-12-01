"""数据证据链（Prompt 2A）：统一溯源、派生字段追溯、参数台账与真实性校验。

设计目标：让每个关键决策都能追溯到原始数据、参数与计算公式，并防止数据造假。
本模块为纯函数集合，被 data_sources.models / pv_model / agent_team / agents / orchestrator 复用，
不重复建设数据模型，不改变任何业务计算公式。
"""

import os
import re
import uuid
from datetime import datetime

from data_sources.models import DATA_KINDS, STATUSES, now_iso

DS_CACHE_TTL = int(os.getenv("DS_CACHE_TTL", "21600"))

# 关键参数单位表（用于参数台账与错误单位检测）
PARAM_UNITS = {
    "capacity_mw": "MW",
    "days_since_clean": "天",
    "lat": "°",
    "lng": "°",
    "price_per_kwh": "元/kWh",
    "cleaning_cost": "元",
    "efficiency": "1",
    "pvgis_loss_pct": "%",
    "downtime_hours": "小时",
    "horizon_days": "天",
    "recovery_efficiency": "1",
    "labor_cost": "元",
    "water_cost": "元",
    "equipment_cost": "元",
    "base_rate_per_day": "%/天",
    "pm10_factor": "1/(μg/m³)",
    "pm10_ref": "μg/m³",
    "pm25_factor": "1/(μg/m³)",
    "pm25_ref": "μg/m³",
    "max_loss": "1",
    "tilt_factor": "1",
    "rain_clean_threshold_mm": "mm",
    "rain_clean_effect": "1",
    "low_soiling_threshold_pct": "%",
    "min_clean_interval_days": "天",
    "wind_limit_ms": "m/s",
    "rain_limit_mm": "mm",
    "partial_min_ratio": "1",
    "partial_max_ratio": "1",
}

# 已知公式登记表（派生字段必须引用其中之一，防止"无公式"的空中楼阁数字）
KNOWN_FORMULAS = {
    "F-SOILING-LINEAR": "污损损失率 = min(max_loss, (base_rate_per_day + max(0, PM10-基准)×pm10_factor + PM2.5增量) × 运行天数 × 倾角因子)；无传感器，为模型估算",
    "F-THEORY-PVGIS": "理论日发电量(MWh) = 装机容量(MW) × E_d(kWh/kWp)，E_d 来自 PVGIS 历史气候均值",
    "F-THEORY-FORMULA": "理论日发电量(MWh) = 装机容量(MW) × 日辐照均值(kWh/m²) × 系统效率",
    "F-RECOVERABLE": "可恢复日发电量(MWh) = 理论日发电量 × 污损损失率 × 清洗恢复效率 × (1 − 降雨自然清洁折减)",
    "F-DAILY-REVENUE": "日增量收益(元) = 可恢复日发电量(MWh) × 1000 × 电价(元/kWh)",
    "F-HORIZON-REVENUE": "评估期收益(元) = 日增量收益 × 评估天数",
    "F-DOWNTIME": "停机损失(元) = 理论日发电量 ÷ 24 × 停机小时 × 电价 × 1000",
    "F-NET": "净收益(元) = 评估期收益 − 清洗总成本 − 停机损失",
    "F-PARTIAL-NET": "分区净收益(元) = 分区可恢复收益 − 分区清洗成本 − 分区停机损失（第二轮分区修订）",
}

# 数据字段期望单位（错误单位检测）
EXPECTED_UNITS = {
    "irradiance": "kWh/m²",
    "rain": "mm",
    "wind": "m/s",
    "cloud": "%",
    "pm10": "μg/m³",
    "pm2_5": "μg/m³",
    "dust": "μg/m³",
    "E_d": "kWh/kWp",
}

# 派生字段输入期望单位
FIELD_UNITS = {
    "pm10": "μg/m³",
    "pm2_5": "μg/m³",
    "dust": "μg/m³",
    "days_since_clean": "天",
    "E_d": "kWh/kWp",
    "avg_irradiance": "kWh/m²",
    "loss_ratio": "1",
    "theory_mwh_day": "MWh",
    "recoverable_mwh_day": "MWh",
    "daily_revenue": "元",
    "horizon_revenue": "元",
    "downtime_loss": "元",
}

_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{10,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(r"(?i)(api[_-]?key|access[_-]?token|secret|password)\s*[:=]\s*\S+"),
]
_SECRET_KEY_RE = re.compile(r"(?i)(api[_-]?key|token|secret|password|authorization)")


def new_trace_id(prefix: str = "TRC") -> str:
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    return f"{prefix}-{ts}-{uuid.uuid4().hex[:8]}"


def _is_expired(record: dict) -> bool:
    """过期/不可用判定：错误记录或空值视为不可用；缓存数据超过 TTL、任意数据超过 2×TTL 视为过期。"""
    if record.get("status") == "error" or record.get("value") is None:
        return True
    fetched = record.get("fetched_at")
    try:
        t = datetime.fromisoformat(fetched)
        age = (datetime.now(t.tzinfo) - t).total_seconds()
    except (TypeError, ValueError):
        return False
    if record.get("is_cached") and age > DS_CACHE_TTL:
        return True
    if age > 2 * DS_CACHE_TTL:
        return True
    return False


def assign_source_ids(records: list, trace_id: str | None = None) -> list:
    """为每条记录补齐 source_id / trace_id / is_expired，保证证据可引用、可判断时效。"""
    out = []
    for i, rec in enumerate(records or []):
        r = dict(rec)
        if not r.get("source_id"):
            from data_sources.models import gen_source_id

            r["source_id"] = gen_source_id(
                r.get("source", ""), r.get("data_type", "unknown"), r.get("valid_time"), r.get("fetched_at") or ""
            )
        if not r.get("source_id"):
            r["source_id"] = f"SRC-unknown-{i}"
        r["trace_id"] = trace_id
        r["is_expired"] = _is_expired(r)
        if r.get("status") == "error" or r.get("value") is None:
            r["freshness"] = "unusable"
        elif r["is_expired"]:
            r["freshness"] = "stale"
        else:
            r["freshness"] = "fresh"
        out.append(r)
    return out


def _source_text(sources: dict, name: str, scope: str) -> str:
    if name in sources:
        return sources[name]
    if name == "days_since_clean":
        return "用户输入（运行时站点参数：距上次清洗天数）"
    if name in ("lat", "lng"):
        return "用户输入（站点经纬度）"
    if name == "capacity_mw":
        return "用户输入（站点装机容量）"
    return f"配置项 config.{scope}.{name}"


def build_param_ledger(config: dict) -> dict:
    """把关键配置参数整理为结构化台账：值 / 单位 / 来源描述 / 版本 / 验证状态。

    严格：除非被显式核实，一律 verified=False（研究区间、经验假设、待实测）。
    """
    sources = config.get("sources") or {}
    version = config.get("version") or "v3.0.7"
    ledger = {}
    for scope in ("site", "economics", "soiling", "safety", "negotiation"):
        section = config.get(scope) or {}
        for name, value in section.items():
            if isinstance(value, bool):
                continue
            if not isinstance(value, (int, float)):
                continue
            pid = f"PARAM-{name}"
            ledger[pid] = {
                "param_id": pid,
                "name": name,
                "scope": scope,
                "value": value,
                "unit": PARAM_UNITS.get(name, ""),
                "source": _source_text(sources, name, scope),
                "version": version,
                "verified": False,
                "verification_status": "unverified_reference",
            }
    return ledger


def _ref_source(sources: list, data_type: str):
    for s in sources:
        if s.get("data_type") == data_type and not s.get("is_expired"):
            return s.get("source_id")
    for s in sources:
        if s.get("data_type") == data_type:
            return s.get("source_id")
    return None


def build_derived(metrics: dict, config: dict, sources: list) -> list:
    """为污损率、发电量、净收益等派生字段生成结构化溯源：公式ID + 输入字段 + 参数引用 + 来源ID。"""
    soiling = metrics.get("soiling") or {}
    econ = metrics.get("economics") or {}
    site = config.get("site") or {}
    soiling_cfg = config.get("soiling") or {}
    econ_cfg = config.get("economics") or {}
    derived = []

    weather_src = _ref_source(sources, "weather_forecast")
    air_src = _ref_source(sources, "air_quality_forecast")
    pvgis_src = _ref_source(sources, "solar_resource_historical")

    if soiling.get("loss_ratio") is not None:
        derived.append({
            "field": "soiling.loss_ratio",
            "value": soiling.get("loss_ratio"),
            "unit": "1",
            "method": soiling.get("method"),
            "formula_id": "F-SOILING-LINEAR",
            "formula": KNOWN_FORMULAS["F-SOILING-LINEAR"],
            "inputs": [
                {"name": "pm10", "value": soiling.get("pm10"), "unit": "μg/m³", "ref": air_src},
                {"name": "pm2_5", "value": soiling.get("pm2_5"), "unit": "μg/m³", "ref": air_src},
                {"name": "dust", "value": soiling.get("dust"), "unit": "μg/m³", "ref": air_src},
                {"name": "days_since_clean", "value": soiling.get("days"), "unit": "天", "ref": "PARAM-days_since_clean"},
            ],
            "params": [
                {"name": "base_rate_per_day", "value": soiling_cfg.get("base_rate_per_day"), "ref": "PARAM-base_rate_per_day"},
                {"name": "pm10_factor", "value": soiling_cfg.get("pm10_factor"), "ref": "PARAM-pm10_factor"},
                {"name": "pm25_ref", "value": soiling_cfg.get("pm25_ref"), "ref": "PARAM-pm25_ref"},
                {"name": "pm25_factor", "value": soiling_cfg.get("pm25_factor"), "ref": "PARAM-pm25_factor"},
                {"name": "max_loss", "value": soiling_cfg.get("max_loss"), "ref": "PARAM-max_loss"},
                {"name": "tilt_factor", "value": soiling_cfg.get("tilt_factor"), "ref": "PARAM-tilt_factor"},
            ],
            "sources": [r for r in (air_src,) if r],
        })

    if econ.get("theory_mwh_day") is not None:
        is_pvgis = econ.get("theoretical_source") == "pvgis"
        if is_pvgis:
            inputs = [{"name": "E_d", "value": (econ.get("pvgis") or {}).get("E_d"), "unit": "kWh/kWp", "ref": pvgis_src}]
            params = [{"name": "capacity_mw", "value": site.get("capacity_mw"), "ref": "PARAM-capacity_mw"}]
            sources_used = [r for r in (pvgis_src,) if r]
            formula_id = "F-THEORY-PVGIS"
        else:
            inputs = [{"name": "avg_irradiance", "value": (metrics.get("weather") or {}).get("avg_irradiance"), "unit": "kWh/m²", "ref": weather_src}]
            params = [
                {"name": "capacity_mw", "value": site.get("capacity_mw"), "ref": "PARAM-capacity_mw"},
                {"name": "efficiency", "value": econ_cfg.get("efficiency"), "ref": "PARAM-efficiency"},
            ]
            sources_used = [r for r in (weather_src,) if r]
            formula_id = "F-THEORY-FORMULA"
        derived.append({
            "field": "economics.theory_mwh_day",
            "value": econ.get("theory_mwh_day"),
            "unit": "MWh",
            "formula_id": formula_id,
            "formula": KNOWN_FORMULAS[formula_id],
            "inputs": inputs,
            "params": params,
            "sources": sources_used,
        })

    if econ.get("recoverable_mwh_day") is not None:
        derived.append({
            "field": "economics.recoverable_mwh_day",
            "value": econ.get("recoverable_mwh_day"),
            "unit": "MWh",
            "formula_id": "F-RECOVERABLE",
            "formula": KNOWN_FORMULAS["F-RECOVERABLE"],
            "inputs": [
                {"name": "theory_mwh_day", "value": econ.get("theory_mwh_day"), "unit": "MWh", "ref": "economics.theory_mwh_day"},
                {"name": "loss_ratio", "value": soiling.get("loss_ratio"), "unit": "1", "ref": "soiling.loss_ratio"},
            ],
            "params": [
                {"name": "recovery_efficiency", "value": econ_cfg.get("recovery_efficiency"), "ref": "PARAM-recovery_efficiency"},
                {"name": "rain_clean_effect", "value": soiling_cfg.get("rain_clean_effect"), "ref": "PARAM-rain_clean_effect"},
            ],
            "sources": [r for r in (pvgis_src or weather_src, air_src) if r],
        })

    if econ.get("daily_revenue") is not None:
        derived.append({
            "field": "economics.daily_revenue",
            "value": econ.get("daily_revenue"),
            "unit": "元",
            "formula_id": "F-DAILY-REVENUE",
            "formula": KNOWN_FORMULAS["F-DAILY-REVENUE"],
            "inputs": [{"name": "recoverable_mwh_day", "value": econ.get("recoverable_mwh_day"), "unit": "MWh", "ref": "economics.recoverable_mwh_day"}],
            "params": [{"name": "price_per_kwh", "value": econ_cfg.get("price_per_kwh"), "ref": "PARAM-price_per_kwh"}],
            "sources": [],
        })

    if econ.get("horizon_revenue") is not None:
        derived.append({
            "field": "economics.horizon_revenue",
            "value": econ.get("horizon_revenue"),
            "unit": "元",
            "formula_id": "F-HORIZON-REVENUE",
            "formula": KNOWN_FORMULAS["F-HORIZON-REVENUE"],
            "inputs": [{"name": "daily_revenue", "value": econ.get("daily_revenue"), "unit": "元", "ref": "economics.daily_revenue"}],
            "params": [{"name": "horizon_days", "value": econ_cfg.get("horizon_days"), "ref": "PARAM-horizon_days"}],
            "sources": [],
        })

    if econ.get("downtime_loss") is not None:
        derived.append({
            "field": "economics.downtime_loss",
            "value": econ.get("downtime_loss"),
            "unit": "元",
            "formula_id": "F-DOWNTIME",
            "formula": KNOWN_FORMULAS["F-DOWNTIME"],
            "inputs": [{"name": "theory_mwh_day", "value": econ.get("theory_mwh_day"), "unit": "MWh", "ref": "economics.theory_mwh_day"}],
            "params": [
                {"name": "downtime_hours", "value": econ_cfg.get("downtime_hours"), "ref": "PARAM-downtime_hours"},
                {"name": "price_per_kwh", "value": econ_cfg.get("price_per_kwh"), "ref": "PARAM-price_per_kwh"},
            ],
            "sources": [],
        })

    if econ.get("net_gain") is not None:
        derived.append({
            "field": "economics.net_gain",
            "value": econ.get("net_gain"),
            "unit": "元",
            "formula_id": "F-NET",
            "formula": KNOWN_FORMULAS["F-NET"],
            "inputs": [
                {"name": "horizon_revenue", "value": econ.get("horizon_revenue"), "unit": "元", "ref": "economics.horizon_revenue"},
                {"name": "downtime_loss", "value": econ.get("downtime_loss"), "unit": "元", "ref": "economics.downtime_loss"},
            ],
            "params": [{"name": "cleaning_cost", "value": econ_cfg.get("cleaning_cost"), "ref": "PARAM-cleaning_cost"}],
            "sources": [],
        })
    return derived


def _scan_secrets(obj, path="$") -> list:
    hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and _SECRET_KEY_RE.search(k) and isinstance(v, str) and v:
                hits.append(f"{path}.{k}")
            hits.extend(_scan_secrets(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits.extend(_scan_secrets(v, f"{path}[{i}]"))
    elif isinstance(obj, str):
        for pat in _SECRET_PATTERNS:
            if pat.search(obj):
                hits.append(path)
                break
    return hits


def sanitize_secrets(obj):
    """递归移除敏感信息（API Key / Token / 密码），用于证据导出，禁止写入证据记录。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SECRET_KEY_RE.search(k) and isinstance(v, str):
                out[k] = "***REDACTED***"
            else:
                out[k] = sanitize_secrets(v)
        return out
    if isinstance(obj, list):
        return [sanitize_secrets(v) for v in obj]
    if isinstance(obj, str):
        s = obj
        for pat in _SECRET_PATTERNS:
            s = pat.sub("***REDACTED***", s)
        return s
    return obj


def validate(metrics: dict, provenance: dict) -> dict:
    """provenance_validator：校验来源ID、字段关联、单位、时间、公式、参数引用是否合法。"""
    errors = []
    warnings = []
    sources = provenance.get("sources") or []
    ledger = provenance.get("params") or {}
    derived = provenance.get("derived") or []
    source_ids = {s.get("source_id") for s in sources if s.get("source_id")}
    param_ids = set(ledger.keys())
    derived_fields = {d.get("field") for d in derived if d.get("field")}

    for s in sources:
        sid = s.get("source_id")
        if not sid:
            errors.append("来源记录缺少 source_id")
        if s.get("data_kind") not in DATA_KINDS:
            errors.append(f"{sid} data_kind 非法：{s.get('data_kind')}")
        if s.get("status") not in STATUSES:
            errors.append(f"{sid} status 非法：{s.get('status')}")
        if not s.get("fetched_at"):
            errors.append(f"{sid} 缺少采集时间 fetched_at")
        if s.get("status") != "error" and not s.get("valid_time"):
            warnings.append(f"{sid} 缺少有效时间 valid_time")
        if s.get("is_expired"):
            warnings.append(f"{sid} 数据已过期或不可用（freshness={s.get('freshness')}）")
        is_sim = bool(s.get("is_simulated"))
        dk = s.get("data_kind")
        if is_sim and dk != "simulation":
            errors.append(f"{sid} 模拟数据未如实标注（is_simulated=True 但 data_kind={dk}）")
        if dk == "simulation" and not is_sim:
            errors.append(f"{sid} data_kind=simulation 但 is_simulated=False")
        dt = s.get("data_type")
        if dt == "solar_resource_historical" and dk not in ("historical", "simulation"):
            errors.append(f"{sid} 历史数据被标记为非历史（{dk}），疑似预报冒充历史")
        if dt in ("weather_forecast", "air_quality_forecast") and dk not in ("forecast", "simulation"):
            errors.append(f"{sid} 预报数据被标记为非预报（{dk}）")
        unit = s.get("unit")
        if isinstance(unit, dict):
            for field, u in unit.items():
                if field in EXPECTED_UNITS and u != EXPECTED_UNITS[field]:
                    errors.append(f"{sid} 字段 {field} 单位错误：{u!r} 应为 {EXPECTED_UNITS[field]!r}")

    dq = metrics.get("data_quality") or {}
    overall = dq.get("overall_quality") or ""
    if str(overall).startswith("live") and any(s.get("is_simulated") for s in sources):
        warnings.append("live 质量下存在模拟数据源，需在决策中显式标注，不得冒充真实数据")

    for d in derived:
        field = d.get("field")
        if d.get("formula_id") not in KNOWN_FORMULAS:
            errors.append(f"{field} 公式未登记：{d.get('formula_id')}")
        for inp in d.get("inputs") or []:
            ref = inp.get("ref")
            if ref and ref not in source_ids and ref not in param_ids and ref not in derived_fields:
                errors.append(f"{field} 输入 {inp.get('name')} 引用无效来源 {ref}")
            exp = FIELD_UNITS.get(inp.get("name"))
            if exp and inp.get("unit") and inp.get("unit") != exp:
                errors.append(f"{field} 输入 {inp.get('name')} 单位错误：{inp.get('unit')!r} 应为 {exp!r}")
        for p in d.get("params") or []:
            ref = p.get("ref")
            if ref and ref not in param_ids:
                errors.append(f"{field} 参数 {p.get('name')} 引用无效 {ref}")

    leaked = _scan_secrets(provenance)
    if leaked:
        errors.append("证据记录中检测到疑似敏感信息（API Key/Token）：" + ", ".join(sorted(set(leaked))[:3]))

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "checked_sources": len(sources),
        "checked_derived": len(derived),
        "checked_params": len(ledger),
    }


def build_provenance(config: dict, context: dict, metrics: dict, trace_id: str | None = None) -> dict:
    records = context.get("data_source_records") or []
    sources = assign_source_ids(records, trace_id)
    params = build_param_ledger(config)
    derived = build_derived(metrics, config, sources)
    prov = {
        "trace_id": trace_id,
        "generated_at": now_iso(),
        "sources": sources,
        "params": params,
        "derived": derived,
    }
    prov["validation"] = validate(metrics, prov)
    return prov


def validate_agent_evidence(agent_results: list, provenance: dict) -> dict:
    """校验七 Agent 的 evidence_refs 是否真实指向已有来源/参数/派生字段（禁止虚构来源）。"""
    prov = provenance or {}
    valid_refs = set()
    for s in prov.get("sources") or []:
        if s.get("source_id"):
            valid_refs.add(s["source_id"])
    for pid in (prov.get("params") or {}):
        valid_refs.add(pid)
    for d in prov.get("derived") or []:
        df = d.get("field")
        if df:
            valid_refs.add(df)
            valid_refs.add(f"provenance.derived:{df}")
    invalid = []
    referenced = 0
    for r in agent_results or []:
        for ref in (r.get("evidence_refs") or []):
            referenced += 1
            if ref not in valid_refs:
                invalid.append({"agent": r.get("agent_name"), "ref": ref})
    return {"valid": not invalid, "invalid_refs": invalid, "referenced": referenced}
