"""清洗方式决策模型（method_model）测试：成本矩阵、方式选择、工单数值、水账。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json

import pytest

from method_model import DEFAULT_CLEANING_METHODS, build_work_order, select_method
from region_profile import load_config_with_profile
from vision_module import build_vision_metrics, demo_vision_report

BASE_CONFIG = json.loads((Path(__file__).resolve().parents[1] / "data" / "pv_config.json").read_text(encoding="utf-8"))


def _vision_metrics(config, report=None):
    return build_vision_metrics(report or demo_vision_report(), config, {"loss_pct": 8.0})


def _metrics(config):
    vision = _vision_metrics(config)
    return {
        "vision": vision,
        "economics": {"recoverable_mwh_day": 2.5},
    }


# ---------------------------------------------------------------------------
# 方式选择规则
# ---------------------------------------------------------------------------

def test_select_method_bird_droppings_prefers_water_wash():
    zone = {"dominant_class": "bird_droppings"}
    assert select_method(zone, DEFAULT_CLEANING_METHODS, {"constraint_level": "high"}) == "manual_wash"


def test_select_method_dust_prefers_dry_robot():
    zone = {"dominant_class": "dust"}
    assert select_method(zone, DEFAULT_CLEANING_METHODS, {"constraint_level": "high"}) == "dry_robot"


def test_select_method_grime_prefers_vehicle_wash_unless_extreme():
    zone = {"dominant_class": "grime"}
    assert select_method(zone, DEFAULT_CLEANING_METHODS, {"constraint_level": "medium"}) == "vehicle_wash"
    assert select_method(zone, DEFAULT_CLEANING_METHODS, {"constraint_level": "extreme"}) == "manual_wash"


def test_select_method_none_for_empty_zone():
    assert select_method({"dominant_class": None}, DEFAULT_CLEANING_METHODS, {"constraint_level": "high"}) is None


def test_select_method_respects_profile_matrix():
    config = load_config_with_profile("desert_scarcity")
    methods = config["cleaning_methods"]
    zone = {"dominant_class": "dust"}
    assert select_method(zone, methods, config["water"]) == "dry_robot"


# ---------------------------------------------------------------------------
# 工单数值（确定性 + 数值守恒）
# ---------------------------------------------------------------------------

def test_work_order_totals_equal_sum_of_zones():
    config = load_config_with_profile("xinjiang_dust")
    plan = build_work_order(_metrics(config), config)
    assert plan["available"] is True
    zones = plan["zones_planned"]
    assert len(zones) >= 1
    assert plan["totals"]["cost"] == pytest.approx(sum(z["method_cost"] for z in zones), abs=1)
    assert plan["totals"]["water_tons"] == pytest.approx(sum(z["method_water_tons"] for z in zones), abs=0.1)
    assert plan["totals"]["planned_zone_count"] == len(zones)


def test_work_order_cost_formula_per_zone():
    config = load_config_with_profile("xinjiang_dust")
    plan = build_work_order(_metrics(config), config)
    methods = config["cleaning_methods"]
    for zone in plan["zones_planned"]:
        meta = methods[zone["method"]]
        expected_cost = meta["cost_per_mw"] * zone["zone_capacity_mw"]
        assert zone["method_cost"] == pytest.approx(expected_cost, abs=1)
        expected_water = meta["water_per_mw"] * zone["zone_capacity_mw"]
        assert zone["method_water_tons"] == pytest.approx(expected_water, abs=0.1)


def test_work_order_zone_capacity_uniform_grid():
    config = load_config_with_profile("xinjiang_dust")
    capacity = config["site"]["capacity_mw"]
    plan = build_work_order(_metrics(config), config)
    for zone in plan["zones_planned"]:
        assert zone["zone_capacity_mw"] == pytest.approx(capacity / 9, rel=0.01)


def test_work_order_savings_vs_full_wash_positive():
    config = load_config_with_profile("xinjiang_dust")
    plan = build_work_order(_metrics(config), config)
    totals = plan["totals"]
    assert totals["cost"] < totals["baseline_cost"]
    assert totals["savings_vs_full_wash"] == pytest.approx(totals["baseline_cost"] - totals["cost"], abs=1)
    assert totals["savings_pct"] > 0


def test_work_order_water_account_math():
    config = load_config_with_profile("xinjiang_dust")
    plan = build_work_order(_metrics(config), config)
    water = plan["water_account"]
    assert water["total_tons"] == plan["totals"]["water_tons"]
    expected = water["total_tons"] * (water["price_per_ton"] + water["transport_cost_per_ton"])
    assert water["total_cost"] == pytest.approx(expected, abs=1)
    assert water["water_saved_tons"] == pytest.approx(water["baseline_tons"] - water["total_tons"], abs=0.1)


def test_work_order_extreme_water_prefers_dry():
    desert = load_config_with_profile("desert_scarcity")
    plan = build_work_order(_metrics(desert), desert)
    methods_used = {z["method"] for z in plan["zones_planned"]}
    # 沙戈荒 profile：dust 主导分区应全部干式（零水）
    if methods_used:
        assert methods_used <= {"dry_robot", "manual_wash", "manual_dry"}
    dust_zones = [z for z in plan["zones_planned"] if z["dominant_class"] == "dust"]
    assert all(z["method"] == "dry_robot" for z in dust_zones)


def test_work_order_coastal_uses_water_wash_for_bird():
    coastal = load_config_with_profile("coastal_salt")
    plan = build_work_order(_metrics(coastal), coastal)
    bird_zones = [z for z in plan["zones_planned"] if z["dominant_class"] == "bird_droppings"]
    assert all(z["method"] == "manual_wash" for z in bird_zones)
    # 沿海低水约束：水价低
    assert plan["water_account"]["constraint_level"] == "low"


def test_work_order_unavailable_when_no_vision():
    plan = build_work_order({"vision": {"available": False}}, BASE_CONFIG)
    assert plan["available"] is False
    assert plan["estimate_type"] == "vision_unavailable"


def test_work_order_honest_labels():
    config = load_config_with_profile("xinjiang_dust")
    plan = build_work_order(_metrics(config), config)
    assert plan["estimate_type"] == "model_estimate"
    assert len(plan["assumptions"]) >= 3
    assert len(plan["limitations"]) >= 1


def test_work_order_region_price_affects_revenue():
    xj = load_config_with_profile("xinjiang_dust")
    coastal = load_config_with_profile("coastal_salt")
    plan_xj = build_work_order(_metrics(xj), xj)
    plan_coastal = build_work_order(_metrics(coastal), coastal)
    # 同等可恢复电量下，沿海高电价估算收益更高（区域经济学差异）
    assert plan_coastal["totals"]["est_recoverable_revenue"] > plan_xj["totals"]["est_recoverable_revenue"]
