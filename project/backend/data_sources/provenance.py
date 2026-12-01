"""数据证据链（Prompt 2A）：统一溯源、派生字段追溯、参数台账与真实性校验。

设计目标：让每个关键决策都能追溯到原始数据、参数与计算公式，并防止数据造假。
本模块为纯函数集合，被 data_sources.models / pv_model / agent_team / agents / orchestrator 复用，
不重复建设数据模型，不改变任何业务计算公式。
"""

import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path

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

# 输入字段应关联的来源数据类型（防止把数字挂到错误来源记录上）
INPUT_SOURCE_TYPE = {
    "pm10": "air_quality_forecast",
    "pm2_5": "air_quality_forecast",
    "dust": "air_quality_forecast",
    "avg_irradiance": "weather_forecast",
    "E_d": "solar_resource_historical",
}

# 关键派生字段的必要输入 / 参数 / 来源引用（强制校验，防止"数字无来源、引用缺失"）
REQUIRED_DERIVED = {
    "soiling.loss_ratio": {"inputs": ("pm10", "days_since_clean"), "params": ("base_rate_per_day", "pm10_factor", "max_loss"), "require_source": True, "metric_path": ("soiling", "loss_ratio")},
    "economics.theory_mwh_day": {"inputs": (), "params": ("capacity_mw",), "require_source": True, "metric_path": ("economics", "theory_mwh_day")},
    "economics.recoverable_mwh_day": {"inputs": ("theory_mwh_day", "loss_ratio"), "params": ("recovery_efficiency",), "require_source": False, "metric_path": ("economics", "recoverable_mwh_day")},
    "economics.daily_revenue": {"inputs": ("recoverable_mwh_day",), "params": ("price_per_kwh",), "require_source": False, "metric_path": ("economics", "daily_revenue")},
    "economics.horizon_revenue": {"inputs": ("daily_revenue",), "params": ("horizon_days",), "require_source": False, "metric_path": ("economics", "horizon_revenue")},
    "economics.downtime_loss": {"inputs": ("theory_mwh_day",), "params": ("downtime_hours", "price_per_kwh"), "require_source": False, "metric_path": ("economics", "downtime_loss")},
    "economics.net_gain": {"inputs": ("horizon_revenue", "downtime_loss"), "params": ("cleaning_cost",), "require_source": False, "metric_path": ("economics", "net_gain")},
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


def _time_status(record: dict) -> dict:
    """采集时间有效性判定。
    缺失 / 格式非法 / 无时区（naive）/ 未来时间（时钟异常）→ invalid（绝不判定为 fresh）；
    超过缓存 TTL 或 2×TTL → stale。返回 {state, time_valid, reason}。
    """
    fetched = record.get("fetched_at")
    if not fetched or not isinstance(fetched, str):
        return {"state": "invalid", "time_valid": False, "reason": "缺少 fetched_at"}
    try:
        t = datetime.fromisoformat(fetched)
    except (TypeError, ValueError):
        return {"state": "invalid", "time_valid": False, "reason": "fetched_at 格式非法"}
    if t.tzinfo is None:
        return {"state": "invalid", "time_valid": False, "reason": "fetched_at 缺少时区"}
    age = (datetime.now(t.tzinfo) - t).total_seconds()
    if age < -300:
        return {"state": "invalid", "time_valid": False, "reason": "fetched_at 位于未来（时钟异常）"}
    if record.get("is_cached") and age > DS_CACHE_TTL:
        return {"state": "stale", "time_valid": True, "reason": "缓存超过 TTL"}
    if age > 2 * DS_CACHE_TTL:
        return {"state": "stale", "time_valid": True, "reason": "数据超过 2×TTL"}
    return {"state": "fresh", "time_valid": True, "reason": "新鲜"}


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
        ts = _time_status(r)
        r["time_status"] = ts["state"]
        r["time_reason"] = ts["reason"]
        r["time_valid"] = ts["time_valid"]
        if r.get("status") == "error" or r.get("value") is None:
            r["freshness"] = "unusable"
            r["is_expired"] = True
        elif not ts["time_valid"]:
            r["freshness"] = "invalid"
            r["is_expired"] = True
        elif ts["state"] in ("stale", "expired"):
            r["freshness"] = "stale"
            r["is_expired"] = True
        else:
            r["freshness"] = "fresh"
            r["is_expired"] = False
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


_PARAM_DEFAULT_EVIDENCE = {
    "source_type": "model_assumption",
    "source_ref": None,
    "applicability": "配置默认值（通用演示，非本站实测）",
    "uncertainty": "未评估",
}

# 关键参数实证元数据（诚实标注：公开政策/文献/模型假设；未经本站实测一律 empirical_verified=False）
_PARAM_EVIDENCE = {
    "price_per_kwh": {"source_type": "policy_reference", "source_ref": "项目所在地燃煤发电基准价/上网电价政策（需以电站实际结算电价替换）", "applicability": "省级电价政策", "uncertainty": "未本地核定（演示值）"},
    "cleaning_cost": {"source_type": "model_assumption", "source_ref": "清洗服务报价（人工/水/设备分项，需以合同替换）", "applicability": "按地区与电站规模", "uncertainty": "未本地核定（演示值）"},
    "labor_cost": {"source_type": "model_assumption", "source_ref": "人工清洗成本（需以合同/报价替换）", "applicability": "按地区", "uncertainty": "未本地核定（演示值）"},
    "water_cost": {"source_type": "model_assumption", "source_ref": "清洗用水成本（需以水价/合同替换）", "applicability": "按地区水价", "uncertainty": "未本地核定（演示值）"},
    "equipment_cost": {"source_type": "model_assumption", "source_ref": "清洗设备摊销成本（需以采购/租赁数据替换）", "applicability": "按设备方案", "uncertainty": "未本地核定（演示值）"},
    "downtime_hours": {"source_type": "model_assumption", "source_ref": "运维停机时长经验值（需以运维记录替换）", "applicability": "常规清洗作业", "uncertainty": "未评估"},
    "efficiency": {"source_type": "model_assumption", "source_ref": "系统综合效率经验值（含线损/温度/逆变器），需以实际 PR 标定", "applicability": "通用晶硅系统", "uncertainty": "未本地标定"},
    "pvgis_loss_pct": {"source_type": "public_dataset", "source_ref": "PVGIS 系统损失/公开光伏设计常用损失假设（需按现场 PR 校准）", "applicability": "温带气候", "uncertainty": "待按现场 PR 校准"},
    "base_rate_per_day": {"source_type": "literature_model", "source_ref": "公开积灰/污损经验模型区间（需按文献核对并本地标定）", "applicability": "多尘大陆性气候", "uncertainty": "文献经验区间，未本地标定"},
    "pm10_factor": {"source_type": "literature_model", "source_ref": "公开 PM10-积灰关系经验系数（需本地标定）", "applicability": "多尘环境", "uncertainty": "文献经验区间，未本地标定"},
    "pm10_ref": {"source_type": "literature_model", "source_ref": "积灰模型基准浓度假设（文献/经验）", "applicability": "多尘环境", "uncertainty": "未本地标定"},
    "pm25_factor": {"source_type": "literature_model", "source_ref": "公开 PM2.5-积灰关系经验系数（需本地标定）", "applicability": "多尘环境", "uncertainty": "文献经验区间，未本地标定"},
    "pm25_ref": {"source_type": "literature_model", "source_ref": "细颗粒物基准浓度假设（文献/经验）", "applicability": "多尘环境", "uncertainty": "未本地标定"},
    "max_loss": {"source_type": "literature_model", "source_ref": "公开积灰损失上限经验区间（需本地标定）", "applicability": "多尘环境", "uncertainty": "文献经验区间，未本地标定"},
    "tilt_factor": {"source_type": "literature_model", "source_ref": "倾角对积灰影响经验系数（文献）", "applicability": "固定倾角电站", "uncertainty": "未本地标定"},
    "recovery_efficiency": {"source_type": "literature_model", "source_ref": "公开清洗恢复效率研究（需本地实测标定）", "applicability": "常规清洗工艺", "uncertainty": "文献经验区间，未本地标定"},
    "rain_clean_effect": {"source_type": "literature_model", "source_ref": "公开降雨自然清洁研究（需本地实测标定）", "applicability": "有有效降雨区域", "uncertainty": "未本地标定"},
    "rain_clean_threshold_mm": {"source_type": "literature_model", "source_ref": "有效降雨阈值经验值（文献/现场规程）", "applicability": "按降水特征", "uncertainty": "未本地标定"},
    "wind_limit_ms": {"source_type": "user_policy", "source_ref": "用户配置的安全阈值（非行业统一标准）", "applicability": "按现场作业规程调整", "uncertainty": "策略值"},
    "rain_limit_mm": {"source_type": "user_policy", "source_ref": "用户配置的安全阈值（非行业统一标准）", "applicability": "按现场作业规程调整", "uncertainty": "策略值"},
    "min_clean_interval_days": {"source_type": "user_policy", "source_ref": "清洗最小间隔（用户配置/设备与成本约束）", "applicability": "按运维策略", "uncertainty": "策略值"},
    "low_soiling_threshold_pct": {"source_type": "model_assumption", "source_ref": "低污损判定阈值假设（需现场标定）", "applicability": "通用", "uncertainty": "未本地标定"},
    "horizon_days": {"source_type": "model_assumption", "source_ref": "经济评估期设定", "applicability": "通用", "uncertainty": "设定值"},
    "partial_min_ratio": {"source_type": "model_assumption", "source_ref": "分区清洗比例下限假设（启发式）", "applicability": "分区清洗", "uncertainty": "未本地标定"},
    "partial_max_ratio": {"source_type": "model_assumption", "source_ref": "分区清洗比例上限假设（启发式）", "applicability": "分区清洗", "uncertainty": "未本地标定"},
    "capacity_mw": {"source_type": "user_input", "source_ref": "电站装机容量（用户输入）", "applicability": "站点", "uncertainty": "以铭牌/并网容量为准"},
    "lat": {"source_type": "user_input", "source_ref": "站点纬度（用户输入）", "applicability": "站点", "uncertainty": "以实际坐标为准"},
    "lng": {"source_type": "user_input", "source_ref": "站点经度（用户输入）", "applicability": "站点", "uncertainty": "以实际坐标为准"},
    "days_since_clean": {"source_type": "user_input", "source_ref": "距上次清洗天数（用户输入/运维记录）", "applicability": "站点", "uncertainty": "以运维记录为准"},
}


def _calibration_for(name: str) -> dict | None:
    """公开实测数据标定对照（Andasol-3）。仅在标定报告存在时返回，不改变默认参数。"""
    report_path = Path(__file__).resolve().parent.parent / "data" / "empirical" / "calibration_report.json"
    if not report_path.exists():
        return None
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not report.get("ok"):
        return None
    src = report.get("source") or {}
    common = {
        "dataset": src.get("name"),
        "doi": src.get("doi"),
        "url": src.get("url"),
        "samples": (report.get("samples") or {}).get("total"),
        "note": src.get("note"),
    }
    if name == "base_rate_per_day":
        s = report.get("soiling_rate_pct_per_day") or {}
        return {
            **common,
            "metric": "soiling_rate_pct_per_day",
            "calibrated_value": s.get("adopted"),
            "fit_note": f"OLS 斜率 {s.get('ols_slope')} %/天（R²={s.get('ols_r2')}，受降雨自清洁与测量噪声影响）；分桶加权 {s.get('bucketed_weighted_slope')} %/天",
            "comparison": "低于默认 0.4%/天：Andasol-3 位于西班牙湿润气候（自然清洁强），与新疆干旱区文献值差异符合物理预期；默认值不替换，本值作实证对照",
        }
    if name == "recovery_efficiency":
        c = report.get("cleaning") or {}
        return {
            **common,
            "metric": "recovery_efficiency",
            "calibrated_value": c.get("recovery_efficiency"),
            "fit_note": f"清洗事件 {c.get('events_detected')} 次；清洗后 gloss 均值 {c.get('post_clean_gloss_mean')} / 全局 P95 {c.get('global_gloss_p95')}",
            "comparison": "0.928 与默认 0.95 接近：公开实测数据交叉验证了默认取值的合理性",
        }
    return None


def build_param_ledger(config: dict) -> dict:
    """把关键配置参数整理为结构化台账：值 / 单位 / 来源描述 / 版本 / 验证状态 + 实证元数据。

    实证元数据（source_type/source_ref/applicability/uncertainty/empirical_verified）用于诚实说明
    参数是"用户输入 / 公开政策 / 文献模型 / 模型假设"哪一类，以及是否经本站实测。
    严格：未经本站实测一律 verified=False、empirical_verified=False（不把估算当实测）。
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
            ev = _PARAM_EVIDENCE.get(name, _PARAM_DEFAULT_EVIDENCE)
            entry = {
                "param_id": pid,
                "name": name,
                "scope": scope,
                "value": value,
                "unit": PARAM_UNITS.get(name, ""),
                "source": _source_text(sources, name, scope),
                "version": version,
                "verified": False,
                "verification_status": "unverified_reference",
                "source_type": ev["source_type"],
                "source_ref": ev.get("source_ref"),
                "applicability": ev.get("applicability", "配置默认值"),
                "uncertainty": ev.get("uncertainty", "未评估"),
                "empirical_verified": False,
            }
            calib = _calibration_for(name)
            if calib:
                entry["calibration"] = calib
            ledger[pid] = entry
    return ledger


def _pick_source(sources: list, data_type: str, source_hint=None, fetched_hint=None, quality_hint=None):
    """按**实际参与计算的数据记录**精确匹配 source_id。

    规则：提供 source_hint / fetched_hint 时，只接受精确命中（source+fetched→fetched→source，且必须唯一）；
    精确匹配失败**返回 None（绝不退回同类型第一条）**，由 build_derived 记录"来源不匹配"。
    仅在未提供精确 hint 时，才允许按 quality→data_kind 唯一映射，且映射结果必须唯一。
    """
    candidates = [s for s in sources if s.get("data_type") == data_type]
    if not candidates:
        return None

    def _unique(matched):
        return matched[0].get("source_id") if len(matched) == 1 else None

    if source_hint or fetched_hint:
        if source_hint and fetched_hint:
            r = _unique([s for s in candidates if s.get("source") == source_hint and s.get("fetched_at") == fetched_hint])
            if r:
                return r
        if fetched_hint:
            r = _unique([s for s in candidates if s.get("fetched_at") == fetched_hint])
            if r:
                return r
        if source_hint:
            r = _unique([s for s in candidates if s.get("source") == source_hint])
            if r:
                return r
        return None  # 精确匹配失败：不盲取同类型第一条

    if quality_hint:
        want_kind = "simulation" if quality_hint in ("demo", "fallback") else "forecast"
        return _unique([s for s in candidates if s.get("data_kind") == want_kind])
    return None


def build_derived(metrics: dict, config: dict, sources: list, context: dict | None = None) -> tuple:
    """为污损率、发电量、净收益等派生字段生成结构化溯源：公式ID + 输入字段 + 参数引用 + 来源ID。

    来源引用按 context 中**实际使用的数据记录**精确匹配（同类型多条时不取第一条盲选）。
    返回 (derived, match_errors)：match_errors 记录精确匹配失败（禁止用同类型记录伪装来源）。
    """
    context = context or {}
    soiling = metrics.get("soiling") or {}
    econ = metrics.get("economics") or {}
    site = config.get("site") or {}
    soiling_cfg = config.get("soiling") or {}
    econ_cfg = config.get("economics") or {}
    derived = []
    match_errors: list = []

    weather_hint = context.get("forecast") or {}
    air_hint = context.get("air") or {}
    weather_src = _pick_source(sources, "weather_forecast", weather_hint.get("source"),
                               weather_hint.get("fetched_at"), weather_hint.get("quality"))
    air_src = _pick_source(sources, "air_quality_forecast", air_hint.get("source"),
                           air_hint.get("fetched_at"), air_hint.get("quality"))
    pvgis_src = _pick_source(sources, "solar_resource_historical", source_hint="pvgis")

    # 精确匹配失败（有 hint 但无唯一命中）→ 记录来源不匹配，禁止用同类型兜底记录伪装
    if weather_src is None and (weather_hint.get("source") or weather_hint.get("fetched_at")) and any(s.get("data_type") == "weather_forecast" for s in sources):
        match_errors.append(f"天气来源精确匹配失败（source={weather_hint.get('source')!r}, fetched={weather_hint.get('fetched_at')!r}），拒绝使用同类型兜底记录")
    if air_src is None and (air_hint.get("source") or air_hint.get("fetched_at")) and any(s.get("data_type") == "air_quality_forecast" for s in sources):
        match_errors.append(f"空气质量来源精确匹配失败（source={air_hint.get('source')!r}, fetched={air_hint.get('fetched_at')!r}），拒绝使用同类型兜底记录")
    if pvgis_src is None and econ.get("theoretical_source") == "pvgis" and any(s.get("data_type") == "solar_resource_historical" for s in sources):
        match_errors.append("PVGIS 历史来源精确匹配失败（source=pvgis），拒绝用其它类型记录伪装 PVGIS 来源")

    if soiling.get("loss_ratio") is not None:
        derived.append({
            "field": "soiling.loss_ratio",
            "value": soiling.get("loss_ratio"),
            "unit": "1",
            "method": soiling.get("method"),
            "exposure_basis": (soiling.get("exposure") or {}).get("basis"),
            "time_semantics": (soiling.get("exposure") or {}).get("note"),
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
    return derived, match_errors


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


def _check_required_derived(metrics: dict, derived: list, source_ids: set, src_type: dict, is_live: bool, match_errors: list) -> list:
    """强制检查关键派生字段的必要输入 / 参数 / 来源完整性。

    - 精确匹配失败（match_errors）一律判错，禁止用同类型记录伪装来源；
    - 来源缺失：live 场景关键来源缺失判 invalid（即使 has_sources=False 也不跳过）；demo/simulation 允许无来源；
    - live 场景每个输入必须有来源引用 ref。
    """
    errors = list(match_errors or [])
    econ = metrics.get("economics") or {}
    by_field = {}
    for d in derived:
        f = d.get("field")
        if not f:
            continue
        if f in REQUIRED_DERIVED and d.get("revision"):
            continue  # 修订条目不覆盖首轮主条目
        if f not in by_field:
            by_field[f] = d
    for field, spec in REQUIRED_DERIVED.items():
        sec, key = spec["metric_path"]
        val = (metrics.get(sec) or {}).get(key)
        if val is None:
            continue  # 该字段本次未计算（如数据不足），无需溯源
        d = by_field.get(field)
        if d is None:
            errors.append(f"关键派生字段 {field} 缺失溯源记录")
            continue
        inputs = d.get("inputs") or []
        input_names = {i.get("name") for i in inputs}
        if field == "economics.theory_mwh_day":
            ts_ = econ.get("theoretical_source")
            need = "E_d" if ts_ == "pvgis" else "avg_irradiance"
            if need not in input_names:
                errors.append(f"{field} 缺少必要输入 {need}（theoretical_source={ts_}）")
        for req in spec["inputs"]:
            if req not in input_names:
                errors.append(f"{field} 缺少必要输入 {req}")
        param_names = {p.get("name") for p in (d.get("params") or [])}
        for req in spec["params"]:
            if req not in param_names:
                errors.append(f"{field} 缺少必要参数 {req}")
        # 来源完整性
        if spec["require_source"] and not (d.get("sources")) and is_live:
            errors.append(f"{field} live 场景关键来源缺失，判定 invalid")
        # 输入引用：live 强制非空
        if is_live:
            for inp in inputs:
                if not inp.get("ref"):
                    errors.append(f"{field} 输入 {inp.get('name')} 缺少来源引用 ref")
        # theoretical_source 与来源类型一致（PVGIS 对应）
        if field == "economics.theory_mwh_day" and econ.get("theoretical_source") == "pvgis":
            ed = next((i for i in inputs if i.get("name") == "E_d"), None)
            if ed is not None and ed.get("ref") in src_type and src_type[ed["ref"]] != "solar_resource_historical":
                errors.append(f"{field} PVGIS 来源与实际 theoretical_source=pvgis 不符（ref 类型 {src_type[ed['ref']]}）")
    return errors


def validate(metrics: dict, provenance: dict, context: dict | None = None) -> dict:
    """provenance_validator：校验来源ID唯一性/数据类型/时间/单位/公式/参数引用与关键字段来源完整性。"""
    errors = []
    warnings = []
    sources = provenance.get("sources") or []
    ledger = provenance.get("params") or {}
    derived = provenance.get("derived") or []
    match_errors = provenance.get("source_match_errors") or []
    source_ids = {s.get("source_id") for s in sources if s.get("source_id")}
    src_type = {s.get("source_id"): s.get("data_type") for s in sources if s.get("source_id")}
    param_ids = set(ledger.keys())
    derived_fields = {d.get("field") for d in derived if d.get("field")}

    overall = (metrics.get("data_quality") or {}).get("overall_quality")
    if not overall and context:
        overall = context.get("quality")
    is_live = str(overall or "").startswith("live")

    ids_list = [s.get("source_id") for s in sources if s.get("source_id")]
    dups = sorted({i for i in ids_list if ids_list.count(i) > 1})
    if dups:
        errors.append("source_id 重复：" + ", ".join(dups))

    for s in sources:
        sid = s.get("source_id")
        if not sid:
            errors.append("来源记录缺少 source_id")
        if not s.get("data_type"):
            errors.append(f"{sid} 缺少 data_type")
        if s.get("data_kind") not in DATA_KINDS:
            errors.append(f"{sid} data_kind 非法：{s.get('data_kind')}")
        if s.get("status") not in STATUSES:
            errors.append(f"{sid} status 非法：{s.get('status')}")
        if not s.get("fetched_at"):
            errors.append(f"{sid} 缺少采集时间 fetched_at")
        if s.get("time_valid") is False:
            errors.append(f"{sid} 采集时间无效（{s.get('time_reason') or 'invalid'}），不得视为 fresh，关键数据场景阻止 clean")
        if s.get("status") != "error" and not s.get("valid_time"):
            warnings.append(f"{sid} 缺少有效时间 valid_time")
        if s.get("time_valid") is not False and s.get("freshness") == "stale":
            warnings.append(f"{sid} 数据已过期（freshness=stale）")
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

    if is_live and any(s.get("is_simulated") for s in sources):
        warnings.append("live 质量下存在模拟数据源，需在决策中显式标注，不得冒充真实数据")

    for d in derived:
        field = d.get("field")
        if d.get("formula_id") not in KNOWN_FORMULAS:
            errors.append(f"{field} 公式未登记：{d.get('formula_id')}")
        for inp in d.get("inputs") or []:
            ref = inp.get("ref")
            if ref and ref not in source_ids and ref not in param_ids and ref not in derived_fields:
                errors.append(f"{field} 输入 {inp.get('name')} 引用无效来源 {ref}")
            if ref in src_type:
                exp_type = INPUT_SOURCE_TYPE.get(inp.get("name"))
                if exp_type and src_type[ref] != exp_type:
                    errors.append(f"{field} 输入 {inp.get('name')} 关联到错误来源类型（{src_type[ref]}，应为 {exp_type}）")
            exp = FIELD_UNITS.get(inp.get("name"))
            if exp and inp.get("unit") and inp.get("unit") != exp:
                errors.append(f"{field} 输入 {inp.get('name')} 单位错误：{inp.get('unit')!r} 应为 {exp!r}")
        for p in d.get("params") or []:
            ref = p.get("ref")
            if ref and ref not in param_ids:
                errors.append(f"{field} 参数 {p.get('name')} 引用无效 {ref}")

    errors.extend(_check_required_derived(metrics, derived, source_ids, src_type, is_live, match_errors))

    leaked = _scan_secrets(provenance)
    if leaked:
        errors.append("证据记录中检测到疑似敏感信息（API Key/Token）：" + ", ".join(sorted(set(leaked))[:3]))

    return {
        "valid": not errors,
        "critical": bool(errors),
        "is_live": is_live,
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
    derived, match_errors = build_derived(metrics, config, sources, context)
    prov = {
        "trace_id": trace_id,
        "generated_at": now_iso(),
        "sources": sources,
        "params": params,
        "derived": derived,
        "source_match_errors": match_errors,
    }
    prov["validation"] = validate(metrics, prov, context)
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
