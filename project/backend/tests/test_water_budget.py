"""水资源成本优化测试：总水量预算下的“单位水挽回收益”贪心裁单。"""

import pytest

from method_model import build_work_order
from orchestrator import load_config
from pv_model import compute_metrics
from vision_infer import _infer_demo
from vision_module import build_vision_from_image
from weather import demo_context


def _plan(overrides: dict) -> dict:
    config = load_config(overrides)
    metrics = compute_metrics(config, demo_context())
    inferred = _infer_demo()
    metrics["vision"] = build_vision_from_image(
        inferred["detections"],
        inferred["image_width"],
        inferred["image_height"],
        config,
        metrics.get("soiling") or {},
        is_simulated=True,
        grid_rows=3,
        grid_cols=3,
    )
    return build_work_order(metrics, config)


def test_load_config_applies_water_budget_after_profile():
    config = load_config({"region_profile": "desert_scarcity", "water_budget_tons": 5})
    assert config["water"]["constraint_level"] == "extreme"
    assert config["water"]["budget_tons"] == 5


def test_default_has_no_water_budget():
    plan = _plan({"region_profile": "xinjiang_dust"})
    opt = plan["water_optimization"]
    assert opt["enabled"] is False
    assert plan["zones_deferred"] == []
    assert plan["totals"]["water_tons"] == plan["water_account"]["total_tons"]


def test_tight_budget_defers_overflow_and_caps_water():
    plan = _plan({"region_profile": "xinjiang_dust", "water_budget_tons": 0.1})
    opt = plan["water_optimization"]
    assert opt["enabled"] is True
    assert plan["totals"]["water_tons"] <= 0.1 + 1e-6
    assert opt["deferred_zone_count"] == len(plan["zones_deferred"])
    if plan["zones_deferred"]:
        assert all(z["defer_reason"] == "water_budget_exceeded" for z in plan["zones_deferred"])


def test_zero_budget_keeps_only_waterless_zones():
    plan = _plan({"region_profile": "desert_scarcity", "water_budget_tons": 0})
    for zone in plan["zones_planned"]:
        assert zone["method_water_tons"] == 0
    assert plan["water_account"]["total_tons"] == 0
    # 沙漠区鸟粪需水洗，预算为 0 时应被顺延
    assert len(plan["zones_deferred"]) >= 1


def test_zero_water_zones_have_priority_rank():
    plan = _plan({"region_profile": "xinjiang_dust", "water_budget_tons": 1})
    zero_ranks = [z["water_priority_rank"] for z in plan["zones_planned"] if z["method_water_tons"] == 0]
    wet_ranks = [z["water_priority_rank"] for z in plan["zones_planned"] if z["method_water_tons"] > 0]
    if zero_ranks and wet_ranks:
        assert max(zero_ranks) < min(wet_ranks)