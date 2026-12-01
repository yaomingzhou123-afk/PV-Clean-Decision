"""Prompt 2A 证据链加固专项测试。

覆盖：缺失必要输入/参数/来源、错误时间格式（缺失/非法/无时区）、多个同类型来源精确匹配、
完整证据链（天气/空气/PVGIS/净收益）、错误来源关联、第二轮证据完整性。
"""

import copy
import json
from pathlib import Path

import agents as legacy_agents
from data_sources import provenance
from data_sources.models import make_record
from pv_model import compute_metrics
from weather import demo_context

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
TS = "2026-01-01T10:00:00+08:00"


def demo_metrics():
    return compute_metrics(json.loads(json.dumps(CONFIG)), demo_context(), trace_id="TRC-DEMO")


def live_metrics(theoretical=True):
    cfg = json.loads(json.dumps(CONFIG))
    cfg["scenario"] = "live"
    records = [
        make_record("open-meteo-forecast", "weather_forecast", "forecast", 44.01, 87.31, {"days": 3},
                    {"irradiance": "kWh/m²", "rain": "mm", "wind": "m/s", "cloud": "%"}, "2026-01-01~03", fetched_at=TS),
        make_record("open-meteo-air", "air_quality_forecast", "forecast", 44.01, 87.31, {"pm10": 135.0},
                    {"pm10": "μg/m³", "pm2_5": "μg/m³", "dust": "μg/m³"}, "2026-01-01~02", fetched_at=TS),
    ]
    if theoretical:
        records.append(make_record("pvgis", "solar_resource_historical", "historical", 44.01, 87.31,
                                   {"E_d": 3.79}, {"E_d": "kWh/kWp"}, "m=11", fetched_at=TS))
    ctx = {
        "forecast": {"days": [{"date": f"D{i}", "irradiance": 5.8, "rain": 0, "wind": 9, "cloud": 0} for i in range(3)],
                     "source": "open-meteo", "quality": "live", "fetched_at": TS},
        "air": {"pm10": 135.0, "pm2_5": 24.0, "dust": 120.0, "source": "open-meteo-air", "quality": "live", "fetched_at": TS},
        "theoretical": {"E_d": 3.79, "month": 11, "radiation_db": "PVGIS-ERA5", "year_min": 2005, "year_max": 2023} if theoretical else None,
        "quality": "live-good",
        "fetched_at": TS,
        "data_source_records": records,
    }
    return compute_metrics(cfg, ctx, trace_id="TRC-LIVE")


def field_entry(prov, name):
    return next(d for d in prov["derived"] if d["field"] == name)


# 1. 缺失必要输入
def test_missing_required_input():
    m = demo_metrics()
    prov = copy.deepcopy(m["provenance"])
    net = field_entry(prov, "economics.net_gain")
    net["inputs"] = [i for i in net["inputs"] if i["name"] != "downtime_loss"]
    res = provenance.validate(m, prov)
    assert res["valid"] is False
    assert any("economics.net_gain 缺少必要输入 downtime_loss" in e for e in res["errors"])


# 2. 缺失必要参数
def test_missing_required_param():
    m = demo_metrics()
    prov = copy.deepcopy(m["provenance"])
    th = field_entry(prov, "economics.theory_mwh_day")
    th["params"] = [p for p in th["params"] if p["name"] != "capacity_mw"]
    res = provenance.validate(m, prov)
    assert res["valid"] is False
    assert any("economics.theory_mwh_day 缺少必要参数 capacity_mw" in e for e in res["errors"])


# 3. 缺失必要来源：live 场景关键来源缺失 → invalid（demo/simulation 允许无来源，按新规范区分）
def test_missing_required_source():
    m = live_metrics(theoretical=True)  # live 场景
    prov = copy.deepcopy(m["provenance"])
    soiling = field_entry(prov, "soiling.loss_ratio")
    soiling["sources"] = []
    res = provenance.validate(m, prov)
    assert res["valid"] is False
    assert any("live 场景关键来源缺失" in e for e in res["errors"])


# 4/5/6. 时间：缺失 / 格式非法 / 无时区 → invalid（不得 fresh），并视为错误
def _time_case(fetched):
    rec = make_record("x", "weather_forecast", "forecast", 44.0, 87.0, {"days": 3},
                      {"irradiance": "kWh/m²"}, "t", fetched_at=fetched)
    src = provenance.assign_source_ids([rec], "T")
    return src, provenance.validate({}, {"sources": src, "params": {}, "derived": []})


def test_missing_fetched_at_invalid():
    rec = {"source": "x", "data_type": "weather_forecast", "data_kind": "forecast",
           "value": {"days": 3}, "unit": {"irradiance": "kWh/m²"}, "valid_time": "t", "status": "ok"}
    src = provenance.assign_source_ids([rec], "T")
    assert src[0]["time_valid"] is False and src[0]["freshness"] == "invalid"
    res = provenance.validate({}, {"sources": src, "params": {}, "derived": []})
    assert any("采集时间无效" in e for e in res["errors"])


def test_bad_time_format_invalid():
    src, res = _time_case("not-a-date")
    assert src[0]["time_valid"] is False and src[0]["freshness"] == "invalid"
    assert any("采集时间无效" in e for e in res["errors"])


def test_naive_timezone_invalid():
    src, res = _time_case("2026-01-01T10:00:00")  # 无时区
    assert src[0]["time_valid"] is False and src[0]["freshness"] == "invalid"
    assert any("采集时间无效" in e for e in res["errors"])


# 7. 多个同类型来源：精确匹配实际使用记录
def test_multiple_same_type_sources_precise():
    cfg = json.loads(json.dumps(CONFIG))
    cfg["scenario"] = "live"
    used = make_record("open-meteo-forecast", "weather_forecast", "forecast", 44.01, 87.31, {"days": 3},
                       {"irradiance": "kWh/m²", "rain": "mm", "wind": "m/s", "cloud": "%"}, "used", fetched_at=TS)
    stale = make_record("old-cache", "weather_forecast", "forecast", 44.01, 87.31, {"days": 3},
                        {"irradiance": "kWh/m²", "rain": "mm", "wind": "m/s", "cloud": "%"}, "old",
                        fetched_at="2020-01-01T00:00:00+00:00")
    air = make_record("open-meteo-air", "air_quality_forecast", "forecast", 44.01, 87.31, {"pm10": 135.0},
                      {"pm10": "μg/m³", "pm2_5": "μg/m³", "dust": "μg/m³"}, "air", fetched_at=TS)
    ctx = {
        "forecast": {"days": [{"date": f"D{i}", "irradiance": 5.8, "rain": 0, "wind": 9, "cloud": 0} for i in range(3)],
                     "source": "open-meteo-forecast", "quality": "live", "fetched_at": TS},
        "air": {"pm10": 135.0, "pm2_5": 24.0, "dust": 120.0, "source": "open-meteo-air", "quality": "live", "fetched_at": TS},
        "theoretical": None,
        "quality": "live-good",
        "fetched_at": TS,
        # 故意把 stale 记录放在前面，验证不再"取第一条"
        "data_source_records": [stale, used, air],
    }
    m = compute_metrics(cfg, ctx, trace_id="TRC-MULTI")
    used_id = used["source_id"]
    stale_id = stale["source_id"]
    th = field_entry(m["provenance"], "economics.theory_mwh_day")
    avg = next(i for i in th["inputs"] if i["name"] == "avg_irradiance")
    assert avg["ref"] == used_id, f"应精确引用实际使用记录 {used_id}，实际 {avg['ref']}"
    assert avg["ref"] != stale_id


# 8. 完整证据链：天气/空气/PVGIS/净收益均引用实际参与计算的数据
def test_full_chain_weather_air_pvgis_net():
    m = live_metrics(theoretical=True)
    prov = m["provenance"]
    by_type = {s["data_type"]: s["source_id"] for s in prov["sources"]}
    # 污损 ← 空气质量
    soiling = field_entry(prov, "soiling.loss_ratio")
    pm10_ref = next(i["ref"] for i in soiling["inputs"] if i["name"] == "pm10")
    assert pm10_ref == by_type["air_quality_forecast"]
    # 发电量 ← PVGIS 历史
    th = field_entry(prov, "economics.theory_mwh_day")
    ed_ref = next(i["ref"] for i in th["inputs"] if i["name"] == "E_d")
    assert ed_ref == by_type["solar_resource_historical"]
    # 净收益 ← 链式引用收益/停机派生字段
    net = field_entry(prov, "economics.net_gain")
    net_refs = {i["ref"] for i in net["inputs"]}
    assert {"economics.horizon_revenue", "economics.downtime_loss"} <= net_refs
    assert prov["validation"]["valid"] is True


# 9. 错误来源关联：数字挂到错误类型来源 → 报错
def test_wrong_source_association():
    m = demo_metrics()
    prov = copy.deepcopy(m["provenance"])
    by_type = {s["data_type"]: s["source_id"] for s in prov["sources"]}
    soiling = field_entry(prov, "soiling.loss_ratio")
    for inp in soiling["inputs"]:
        if inp["name"] == "pm10":
            inp["ref"] = by_type["weather_forecast"]  # 错误：pm10 应来自空气源
    res = provenance.validate(m, prov)
    assert res["valid"] is False
    assert any("关联到错误来源类型" in e for e in res["errors"])


# 10. 第二轮证据完整性：保留第一轮 + 新增分区计算证据，且可校验
def test_second_round_evidence_complete():
    cfg = json.loads(json.dumps(CONFIG))
    cfg["economics"]["cleaning_cost"] = 45000
    m = compute_metrics(cfg, demo_context(), trace_id="TRC-2R")
    first_fields = {d["field"] for d in m["provenance"]["derived"]}
    out = legacy_agents.apply_partial(m, cfg)

    prov = out["provenance"]
    # 第一轮证据保留
    assert first_fields <= {d["field"] for d in prov["derived"]}
    # 第二轮新增分区净收益溯源
    assert prov["revision"]["stage"] == "second_round_partial"
    partial = [d for d in prov["derived"] if d.get("formula_id") == "F-PARTIAL-NET"]
    assert partial, "第二轮分区修订必须新增 F-PARTIAL-NET 溯源"
    rev = partial[-1]
    derived_names = {d["field"] for d in prov["derived"]}
    param_ids = set((out["provenance"]["params"]).keys())
    for inp in rev["inputs"]:
        assert inp["ref"] in derived_names, f"分区输入引用不可解析：{inp['ref']}"
    for p in rev["params"]:
        assert p["ref"] in param_ids, f"分区参数引用不可解析：{p['ref']}"
    # 修订后整体证据链仍可校验通过
    assert provenance.validate(out, prov)["valid"] is True
    # defer 也保留第一轮证据
    out2 = legacy_agents.defer_plan(m, cfg)
    assert out2["provenance"]["revision"]["stage"] == "second_round_defer"
    assert first_fields <= {d["field"] for d in out2["provenance"]["derived"]}


# ===================== P2A 最后加固（严格来源匹配 / 时间 / 唯一性） =====================

def _live_cfg_ctx(ghost=False, records=True, theoretical=True):
    cfg = json.loads(json.dumps(CONFIG))
    cfg["scenario"] = "live"
    recs = []
    if records:
        recs = [
            make_record("open-meteo-forecast", "weather_forecast", "forecast", 44, 87, {"days": 3},
                        {"irradiance": "kWh/m²", "rain": "mm", "wind": "m/s", "cloud": "%"}, "t", fetched_at=TS),
            make_record("open-meteo-air", "air_quality_forecast", "forecast", 44, 87, {"pm10": 135.0},
                        {"pm10": "μg/m³", "pm2_5": "μg/m³", "dust": "μg/m³"}, "t", fetched_at=TS),
        ]
        if theoretical:
            recs.append(make_record("pvgis", "solar_resource_historical", "historical", 44, 87,
                                    {"E_d": 3.79}, {"E_d": "kWh/kWp"}, "m=11", fetched_at=TS))
    fh = "2026-09-09T00:00:00+08:00" if ghost else TS
    src = "ghost" if ghost else "open-meteo"
    ctx = {
        "forecast": {"days": [{"date": str(i), "irradiance": 5.8, "rain": 0, "wind": 9, "cloud": 0} for i in range(3)],
                     "source": src, "quality": "live", "fetched_at": fh},
        "air": {"pm10": 135.0, "source": "open-meteo-air", "quality": "live", "fetched_at": TS},
        "theoretical": {"E_d": 3.79, "month": 11} if theoretical else None,
        "quality": "live-good", "fetched_at": TS, "data_source_records": recs,
    }
    return cfg, ctx


# 精确匹配失败：不盲取同类型第一条，返回 None 并记录来源不匹配
def test_precise_match_failure_no_fallback():
    srcs = [
        {"source_id": "A", "data_type": "weather_forecast", "source": "real", "fetched_at": "T1", "data_kind": "forecast"},
        {"source_id": "B", "data_type": "weather_forecast", "source": "other", "fetched_at": "T2", "data_kind": "forecast"},
    ]
    assert provenance._pick_source(srcs, "weather_forecast", source_hint="ghost", fetched_hint="T9") is None

    cfg, ctx = _live_cfg_ctx(ghost=True)
    m = compute_metrics(cfg, ctx)
    assert m["provenance"]["source_match_errors"], "hint 不匹配时必须记录来源不匹配错误"
    assert m["data_quality"]["provenance_valid"] is False
    assert any("精确匹配失败" in e for e in m["provenance"]["validation"]["errors"])


# 错误 PVGIS 来源：theoretical_source=pvgis 却挂到非 PVGIS 来源，或用了错误的输入
def test_wrong_pvgis_source():
    cfg, ctx = _live_cfg_ctx(theoretical=True)
    m = compute_metrics(cfg, ctx)
    assert m["economics"]["theoretical_source"] == "pvgis"
    by_type = {s["data_type"]: s["source_id"] for s in m["provenance"]["sources"]}
    prov = copy.deepcopy(m["provenance"])
    theo = field_entry(prov, "economics.theory_mwh_day")
    for inp in theo["inputs"]:
        if inp["name"] == "E_d":
            inp["ref"] = by_type["weather_forecast"]  # 错误：PVGIS 发电量挂到天气来源
    res = provenance.validate(m, prov)
    assert res["valid"] is False
    assert any(("PVGIS" in e) or ("错误来源类型" in e) for e in res["errors"])

    # theoretical_source=pvgis 但缺少 E_d 输入（用了 avg_irradiance 冒充）
    prov2 = copy.deepcopy(m["provenance"])
    theo2 = field_entry(prov2, "economics.theory_mwh_day")
    theo2["inputs"] = [{"name": "avg_irradiance", "value": 5.8, "unit": "kWh/m²", "ref": by_type["weather_forecast"]}]
    res2 = provenance.validate(m, prov2)
    assert res2["valid"] is False
    assert any("缺少必要输入 E_d" in e for e in res2["errors"])


# live 无来源：关键来源缺失判 invalid（不能因 has_sources=False 跳过）
def test_live_missing_source_invalid():
    cfg, ctx = _live_cfg_ctx(records=False)
    m = compute_metrics(cfg, ctx)
    assert m["data_quality"]["provenance_valid"] is False
    assert any("live 场景关键来源缺失" in e for e in m["provenance"]["validation"]["errors"])


# 重复 source_id：判 invalid
def test_duplicate_source_id_invalid():
    prov = {
        "sources": [
            {"source_id": "S1", "data_type": "weather_forecast", "data_kind": "forecast", "status": "ok",
             "fetched_at": TS, "time_valid": True, "valid_time": "t", "is_simulated": False},
            {"source_id": "S1", "data_type": "air_quality_forecast", "data_kind": "forecast", "status": "ok",
             "fetched_at": TS, "time_valid": True, "valid_time": "t", "is_simulated": False},
        ],
        "params": {}, "derived": [],
    }
    res = provenance.validate({}, prov)
    assert res["valid"] is False
    assert any("source_id 重复" in e for e in res["errors"])


# 模拟场景来源缺失：demo/simulation 允许无来源（与 live 区分）
def test_simulation_missing_source_allowed():
    m = demo_metrics()
    assert str((m["data_quality"] or {}).get("overall_quality")).startswith("demo")
    prov = copy.deepcopy(m["provenance"])
    field_entry(prov, "soiling.loss_ratio")["sources"] = []
    res = provenance.validate(m, prov)
    assert res["valid"] is True, f"demo/simulation 允许无来源，实际错误：{res['errors']}"
