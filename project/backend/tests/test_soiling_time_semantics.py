"""P0：污损估算的数据时间语义测试。

确保：PM10 短期预报/近实时不被冒充为历史周期实测；不能证明的污损损失标为模型估算；
缺失数据不进入正常清洗决策；长周期/高不确定时给出人工复核建议。
"""

import json
from pathlib import Path

from pv_model import compute_metrics, estimate_soiling
from weather import demo_context

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def test_demo_exposure_is_simulated_not_historical():
    s = estimate_soiling(json.loads(json.dumps(CONFIG)), demo_context())
    assert s["exposure"]["basis"] == "simulated"
    assert s["exposure"]["historical_exposure_available"] is False
    assert s["loss_evidence_grade"] == "model_estimate"
    assert s["method"] == "model_estimate"
    assert "不能代表" in s["exposure"]["note"]
    assert any("非历史周期实测" in x for x in s["limitations"])


def test_live_air_is_short_term_proxy():
    ctx = demo_context()
    ctx["air"] = {**ctx["air"], "quality": "live"}
    ctx["quality"] = "live-degraded"
    s = estimate_soiling(json.loads(json.dumps(CONFIG)), ctx)
    assert s["exposure"]["basis"] == "forecast_proxy"
    assert s["exposure"]["pm10_representativeness"] == "short_term_proxy"
    assert s["exposure"]["historical_exposure_available"] is False
    assert s["loss_evidence_grade"] == "model_estimate"


def test_no_fake_historical_or_measured():
    s = estimate_soiling(json.loads(json.dumps(CONFIG)), demo_context())
    assert s["method"] not in ("measured", "observed")
    assert s["exposure"]["historical_exposure_available"] is False
    assert "实测污损率" not in s.get("method", "")


def test_missing_air_is_insufficient_not_clean():
    ctx = demo_context()
    ctx["air"] = {"pm10": None, "pm2_5": None, "dust": None, "quality": "fallback", "source": "fallback"}
    ctx["quality"] = "fallback"
    m = compute_metrics(json.loads(json.dumps(CONFIG)), ctx)
    assert m["decision"]["action"] == "insufficient_data"
    assert m["decision"]["action"] != "clean"


def test_long_period_flags_manual_review():
    cfg = json.loads(json.dumps(CONFIG))
    cfg["site"]["days_since_clean"] = 45
    m = compute_metrics(cfg, demo_context())
    assert m["decision"]["manual_review_recommended"] is True
    assert m["decision"]["soiling_evidence_grade"] == "model_estimate"
    assert m["decision"]["soiling_exposure_basis"] in ("simulated", "forecast_proxy")


def test_short_period_no_manual_review_required():
    m = compute_metrics(json.loads(json.dumps(CONFIG)), demo_context())
    assert m["decision"]["manual_review_recommended"] is False


def test_provenance_soiling_time_semantics():
    m = compute_metrics(json.loads(json.dumps(CONFIG)), demo_context(), trace_id="TRC-TS")
    soiling_entry = next(d for d in m["provenance"]["derived"] if d["field"] == "soiling.loss_ratio")
    assert soiling_entry["exposure_basis"] in ("simulated", "forecast_proxy")
    assert "不能代表" in soiling_entry["time_semantics"]


def test_override_is_user_assumption():
    s = estimate_soiling(json.loads(json.dumps(CONFIG)), demo_context(), soiling_override_ratio=0.10)
    assert s["method"] == "user_assumption"
    assert s["loss_evidence_grade"] == "user_assumption"
    assert s["exposure"]["historical_exposure_available"] is False