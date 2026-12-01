"""Prompt 2A 数据证据链专项回归。

覆盖：真实/模拟区分、历史/预报区分、字段溯源、公式追溯、参数来源、错误单位、
缺失时间、过期缓存、无效来源ID、Agent 证据引用、第二轮证据保留、敏感信息过滤、
trace_id 贯穿、provenance 校验阻断 clean。
"""

import asyncio
import json
from pathlib import Path

import agents as legacy_agents
import orchestrator
from agent_team import finalize_decision, run_team
from data_sources import provenance
from data_sources.models import make_record
from pv_model import compute_metrics
from weather import demo_context

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def demo_metrics(trace_id="TRC-TEST-0001"):
    return compute_metrics(json.loads(json.dumps(CONFIG)), demo_context(), trace_id=trace_id)


def live_metrics():
    cfg = json.loads(json.dumps(CONFIG))
    cfg["scenario"] = "live"
    ctx = {
        "forecast": {"days": [{"date": f"D{i}", "irradiance": 5.8, "rain": 0, "wind": 9, "cloud": 0} for i in range(3)],
                     "source": "open-meteo", "quality": "live", "fetched_at": "2026-01-01T00:00:00+08:00"},
        "air": {"pm10": 135.0, "pm2_5": 24.0, "dust": 120.0, "source": "open-meteo-air", "quality": "live",
                "fetched_at": "2026-01-01T00:00:00+08:00"},
        "theoretical": {"E_d": 3.79, "month": 11, "radiation_db": "PVGIS-ERA5", "year_min": 2005, "year_max": 2023},
        "quality": "live-good",
        "fetched_at": "2026-01-01T00:00:00+08:00",
        "data_source_records": [
            make_record("open-meteo-forecast", "weather_forecast", "forecast", 44.01, 87.31,
                        {"days": 3}, {"irradiance": "kWh/m²", "rain": "mm", "wind": "m/s", "cloud": "%"},
                        "2026-01-01~03"),
            make_record("open-meteo-air", "air_quality_forecast", "forecast", 44.01, 87.31,
                        {"pm10": 135.0}, {"pm10": "μg/m³", "pm2_5": "μg/m³", "dust": "μg/m³"}, "48h"),
            make_record("pvgis", "solar_resource_historical", "historical", 44.01, 87.31,
                        {"E_d": 3.79}, {"E_d": "kWh/kWp"}, "month=11（2005-2023 历史均值）"),
        ],
    }
    return compute_metrics(cfg, ctx, trace_id="TRC-LIVE-0001")


def run(coro):
    return asyncio.run(coro)


# 1. 真实与模拟区分
def test_real_vs_simulated_distinction():
    m = demo_metrics()
    for s in m["provenance"]["sources"]:
        assert s["is_simulated"] is True and s["data_kind"] == "simulation"
    assert m["provenance"]["validation"]["valid"] is True

    live = live_metrics()
    assert all(s["is_simulated"] is False for s in live["provenance"]["sources"])

    # 模拟冒充真实 → 校验报错
    bad = make_record("x", "weather_forecast", "forecast", 44.0, 87.0, {"days": 3}, {"irradiance": "kWh/m²"}, "t", is_simulated=True)
    prov = {"sources": provenance.assign_source_ids([bad], "T"), "params": {}, "derived": []}
    res = provenance.validate({}, prov)
    assert res["valid"] is False
    assert any("模拟数据未如实标注" in e for e in res["errors"])


# 2. 历史 vs 预报区分
def test_historical_vs_forecast_distinction():
    live = live_metrics()
    kinds = {s["data_type"]: s["data_kind"] for s in live["provenance"]["sources"]}
    assert kinds["solar_resource_historical"] == "historical"
    assert kinds["weather_forecast"] == "forecast"

    # 历史数据冒充预报 → 报错
    bad = make_record("pvgis", "solar_resource_historical", "forecast", 44.0, 87.0, {"E_d": 3.79}, {"E_d": "kWh/kWp"}, "m=11")
    prov = {"sources": provenance.assign_source_ids([bad], "T"), "params": {}, "derived": []}
    res = provenance.validate({}, prov)
    assert any("历史数据被标记为非历史" in e for e in res["errors"])


# 3. 字段溯源
def test_field_provenance():
    m = demo_metrics()
    derived = {d["field"]: d for d in m["provenance"]["derived"]}
    assert "economics.net_gain" in derived
    net = derived["economics.net_gain"]
    refs = {i["ref"] for i in net["inputs"]}
    assert "economics.horizon_revenue" in refs and "economics.downtime_loss" in refs
    assert any(p["ref"] == "PARAM-cleaning_cost" for p in net["params"])
    # 所有输入引用都应可解析
    assert m["provenance"]["validation"]["valid"] is True


# 4. 公式追溯
def test_formula_traceability():
    m = demo_metrics()
    for d in m["provenance"]["derived"]:
        assert d["formula_id"] in provenance.KNOWN_FORMULAS
        assert d["formula"] and isinstance(d["formula"], str)


# 5. 参数来源
def test_param_source():
    m = demo_metrics()
    ledger = m["provenance"]["params"]
    p = ledger["PARAM-price_per_kwh"]
    assert p["unit"] == "元/kWh"
    assert p["source"] and "电价" in p["source"]
    assert p["verified"] is False and p["verification_status"] == "unverified_reference"
    assert p["version"]


# 6. 错误单位
def test_error_unit_detected():
    bad = make_record("open-meteo-forecast", "weather_forecast", "forecast", 44.0, 87.0,
                      {"days": 3}, {"irradiance": "MJ/m²"}, "t")  # 单位错误
    prov = {"sources": provenance.assign_source_ids([bad], "T"), "params": {}, "derived": []}
    res = provenance.validate({}, prov)
    assert res["valid"] is False
    assert any("单位错误" in e for e in res["errors"])


# 7. 缺失时间
def test_missing_time_detected():
    raw = {"source": "x", "data_type": "weather_forecast", "data_kind": "forecast",
           "value": {"days": 3}, "unit": {"irradiance": "kWh/m²"}, "valid_time": "t", "status": "ok"}
    prov = {"sources": provenance.assign_source_ids([raw], "T"), "params": {}, "derived": []}
    res = provenance.validate({}, prov)
    assert any("缺少采集时间" in e for e in res["errors"])


# 8. 过期缓存
def test_expired_cache_detected():
    rec = make_record("pvgis", "solar_resource_historical", "historical", 44.0, 87.0,
                      {"E_d": 3.79}, {"E_d": "kWh/kWp"}, "m=11",
                      fetched_at="2020-01-01T00:00:00+00:00", is_cached=True, status="cached")
    src = provenance.assign_source_ids([rec], "T")[0]
    assert src["is_expired"] is True and src["freshness"] == "stale"
    prov = {"sources": [src], "params": {}, "derived": []}
    res = provenance.validate({}, prov)
    assert any("过期" in w for w in res["warnings"])


# 9. 无效来源ID
def test_invalid_source_id_detected():
    # 派生字段输入引用不存在的来源
    prov = {
        "sources": provenance.assign_source_ids([make_record("x", "air_quality_forecast", "forecast", 44, 87,
                                                              {"pm10": 100}, {"pm10": "μg/m³"}, "t")], "T"),
        "params": {},
        "derived": [{"field": "soiling.loss_ratio", "formula_id": "F-SOILING-LINEAR",
                     "inputs": [{"name": "pm10", "value": 100, "unit": "μg/m³", "ref": "SRC-does-not-exist"}]}],
    }
    res = provenance.validate({}, prov)
    assert any("引用无效来源" in e for e in res["errors"])

    # Agent 证据引用无效来源
    agent_val = provenance.validate_agent_evidence(
        [{"agent_name": "weather", "evidence_refs": ["SRC-fake-xxxx"]}],
        {"sources": [], "params": {}, "derived": []},
    )
    assert agent_val["valid"] is False and agent_val["invalid_refs"]


# 10. Agent 证据引用
def test_agent_evidence_references():
    m = demo_metrics()
    team = run(run_team(m, json.loads(json.dumps(CONFIG))))
    m = team["metrics"]
    val = m["agent_execution"]["evidence_validation"]
    assert val["valid"] is True and val["referenced"] > 0
    weather = next(r for r in team["agent_results"] if r["agent_name"] == "weather")
    weather_src = next(s["source_id"] for s in m["provenance"]["sources"] if s["data_type"] == "weather_forecast")
    assert weather_src in weather["evidence_refs"]


# 11. 第二轮证据保留
def test_second_round_evidence_preserved():
    cfg = json.loads(json.dumps(CONFIG))
    cfg["economics"]["cleaning_cost"] = 45000
    m = compute_metrics(cfg, demo_context(), trace_id="TRC-2R")
    original_fields = {d["field"] for d in m["provenance"]["derived"]}
    out = legacy_agents.apply_partial(m, cfg)
    assert out["provenance"]["revision"]["stage"] == "second_round_partial"
    assert "F-PARTIAL-NET" in {d.get("formula_id") for d in out["provenance"]["derived"]}
    # 第一轮派生溯源仍保留
    assert original_fields <= {d["field"] for d in out["provenance"]["derived"]}
    # defer 也保留 provenance
    out2 = legacy_agents.defer_plan(m, cfg)
    assert out2["provenance"]["revision"]["stage"] == "second_round_defer"


# 12. 敏感信息过滤
def test_secret_filtering():
    bad = make_record("x", "weather_forecast", "forecast", 44.0, 87.0,
                      {"api_key": "sk-abcdef1234567890"}, {"irradiance": "kWh/m²"}, "t")
    prov = {"sources": provenance.assign_source_ids([bad], "T"), "params": {}, "derived": []}
    res = provenance.validate({}, prov)
    assert any("敏感信息" in e for e in res["errors"])
    cleaned = provenance.sanitize_secrets({"nested": {"token": "abc", "value": "Bearer deadbeef12345678"}})
    assert cleaned["nested"]["token"] == "***REDACTED***"
    assert "deadbeef" not in cleaned["nested"]["value"]


# 13. trace_id 贯穿（端到端）
def _collect(monkeypatch):
    monkeypatch.setattr(orchestrator, "MCP_ENABLED", False)
    events = []

    async def go():
        async for e in orchestrator.stream_decision({"scenario": "demo"}):
            events.append(e)

    asyncio.run(go())
    return events


def test_trace_id_end_to_end(monkeypatch):
    events = _collect(monkeypatch)
    session = next(e for e in events if e["type"] == "session_start")
    final = next(e for e in events if e["type"] == "final")
    tid = session["trace_id"]
    assert tid and final["trace_id"] == tid
    assert final["metrics"]["trace_id"] == tid
    decisions = [e for e in events if e["type"] == "agent_decision"]
    assert decisions and decisions[-1]["trace_id"] == tid
    results = [e for e in events if e["type"] == "agent_result"]
    assert results and all(e["trace_id"] == tid and "evidence_refs" in e["result"] for e in results)


# 14. provenance 校验阻断 clean
def test_provenance_invalid_blocks_clean():
    m = demo_metrics()
    assert m["decision"]["action"] == "clean"
    m["data_quality"]["provenance_valid"] = False  # 模拟证据链校验失败
    gate = finalize_decision(m, json.loads(json.dumps(CONFIG)), first_round_action="clean")
    assert gate["final_action"] == "hold"
    assert "provenance_invalid" in gate["gate"]["blocked_by"]
