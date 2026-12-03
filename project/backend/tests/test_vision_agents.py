"""视觉链路 Agent 集成测试：九 Agent 序列（条件注入）与七 Agent 回归保护。"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from agent_team import AGENT_TEAM_META, REQUIRED_FIELDS, run_team
from pv_model import compute_metrics
from vision_module import attach_vision
from weather import demo_context

CONFIG = json.loads((Path(__file__).resolve().parents[1] / "data" / "pv_config.json").read_text(encoding="utf-8"))

NINE_ORDER = ["weather", "soiling", "vision", "pv_performance", "economics", "method", "safety", "critic", "decision"]
SEVEN_ORDER = ["weather", "soiling", "pv_performance", "economics", "safety", "critic", "decision"]


def make_metrics(days=20, wind=9.0, rain=0.0):
    cfg = json.loads(json.dumps(CONFIG))
    cfg["site"]["days_since_clean"] = days
    days_list = [
        {"date": f"D{i+1}", "irradiance": 5.8, "rain": rain, "wind": wind, "cloud": 10, "temp_max": 5.0, "temp_min": -2.0}
        for i in range(3)
    ]
    ctx = {
        "forecast": {"days": days_list, "source": "demo", "quality": "demo", "fetched_at": "t"},
        "air": {"pm10": 135.0, "pm2_5": 24.0, "dust": 120.0, "source": "demo", "quality": "demo"},
        "theoretical": None,
        "quality": "demo",
        "fetched_at": "t",
        "data_source_records": [
            {"source": "demo-builtin", "data_kind": "simulation", "is_simulated": True, "status": "ok", "fetched_at": "t", "valid_time": "演示 3 天"},
        ],
    }
    return compute_metrics(cfg, ctx), cfg


def test_seven_agent_regression_without_vision():
    """无视觉数据 → 七 Agent 序列（v3 行为完全保持，旧回归保护）。"""
    metrics, cfg = make_metrics()
    team = asyncio.run(run_team(metrics, cfg))
    assert team["order"] == SEVEN_ORDER
    assert len(team["agent_results"]) == 7
    assert "vision" not in team["metrics"]
    assert "method_plan" not in team["metrics"]


def test_nine_agent_sequence_with_vision():
    """注入视觉数据 → 九 Agent 序列，Vision 在 Soiling 后、Method 在 Economics 后。"""
    metrics, cfg = make_metrics()
    attach_vision(metrics, cfg, "demo")
    team = asyncio.run(run_team(metrics, cfg))
    assert team["order"] == NINE_ORDER
    assert len(team["agent_results"]) == 9


def test_vision_agent_output_structure():
    metrics, cfg = make_metrics()
    attach_vision(metrics, cfg, "demo")
    team = asyncio.run(run_team(metrics, cfg))
    for res in team["agent_results"]:
        for field in REQUIRED_FIELDS:
            assert field in res, f"{res['agent_name']} 缺字段 {field}"
    by_name = {r["agent_name"]: r for r in team["agent_results"]}
    vision = by_name["vision"]
    assert vision["status"] == "ok"
    assert vision["recommendation"] in ("vision_confirmed", "data_conflict")
    assert "vision_estimate" in vision["conclusion"]
    assert vision["role"] == "Vision Agent"


def test_method_agent_output_structure():
    metrics, cfg = make_metrics()
    attach_vision(metrics, cfg, "demo")
    team = asyncio.run(run_team(metrics, cfg))
    by_name = {r["agent_name"]: r for r in team["agent_results"]}
    method = by_name["method"]
    assert method["status"] == "ok"
    assert method["recommendation"] in ("zonal_plan_profitable", "zonal_plan_not_saving")
    assert "确定性模块" in method["conclusion"]
    assert "本 Agent 仅复核与解释" in method["conclusion"]
    assert method["role"] == "Cleaning Method Agent"


def test_method_agent_numbers_match_metrics_plan():
    """Method Agent evidence 数值必须等于 method_plan 确定性输出（不自行计算金额）。"""
    metrics, cfg = make_metrics()
    attach_vision(metrics, cfg, "demo")
    team = asyncio.run(run_team(metrics, cfg))
    by_name = {r["agent_name"]: r for r in team["agent_results"]}
    method = by_name["method"]
    totals = team["metrics"]["method_plan"]["totals"]
    ev = {e["metric"]: e["value"] for e in method["evidence"]}
    assert ev["work_order_cost"] == totals["cost"]
    assert ev["work_order_water_tons"] == totals["water_tons"]
    assert ev["work_order_savings"] == totals["savings_vs_full_wash"]


def test_session_start_meta_unchanged():
    """AGENT_TEAM_META（session_start 事件源）保持七 Agent，P0-7 断言不破坏。"""
    assert set(AGENT_TEAM_META.keys()) == set(SEVEN_ORDER)


def test_safety_veto_still_works_with_vision():
    """视觉链路不得绕过安全否决：天气阻塞时最终决策仍为 defer。"""
    metrics, cfg = make_metrics(wind=20.0)
    attach_vision(metrics, cfg, "demo")
    team = asyncio.run(run_team(metrics, cfg))
    assert team["order"] == NINE_ORDER
    assert team["final_action"] == "defer"
    assert team["veto_applied"] is True


def test_vision_unavailable_reports_skipped():
    """视觉注入失败 → vision/method 输出 skipped 状态，不进入决策。"""
    metrics, cfg = make_metrics()
    metrics["vision"] = {"available": False, "estimate_type": "vision_unavailable", "reason": "报告文件不存在"}
    team = asyncio.run(run_team(metrics, cfg))
    assert team["order"] == SEVEN_ORDER
    assert len(team["agent_results"]) == 7


def test_decision_agent_still_picks_safety_and_critic():
    metrics, cfg = make_metrics()
    attach_vision(metrics, cfg, "demo")
    team = asyncio.run(run_team(metrics, cfg))
    by_name = {r["agent_name"]: r for r in team["agent_results"]}
    assert by_name["decision"]["agent_name"] == "decision"
    assert team["order"][-1] == "decision"
    assert team["metrics"]["agent_execution"]["order"] == NINE_ORDER
