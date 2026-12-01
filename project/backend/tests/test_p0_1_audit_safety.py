"""P0.1 专项回归：finalize_decision 审计状态正确性 + 安全约束独立性。

覆盖 A–K：
A 第一轮 Critic high reject、action 已为 hold 时，final_gate 不得为"通过"
B 第一轮 Critic reject，第二轮尝试 clean，最终仍为 hold
C finalize_decision 连续调用两次，阻断原因保留且不重复
D Safety 天气否决连续调用两次，审计不得变成通过
E interval_block=False 但真实 days < 最小间隔：apply_partial 不得 clean
F interval_block=False 但真实 days < 最小间隔：finalize_decision 不得 clean
G 天气派生标志错误、实际超阈值：必须拦截
H 正常间隔/天气/无高危：仍允许 clean
I 缺失关键间隔数据：不得放行 clean
J 原有第二轮分区清洗功能正常（对照）
K defer_plan / critic_defer_review 直接单元测试 + 终审兼容
"""

import asyncio
import json
from pathlib import Path

import agent_team
import agents as legacy_agents
import safety_checks
from agent_team import finalize_decision, run_safety_agent, run_team
from pv_model import compute_metrics

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def make_metrics(days=20, rain=0.0, wind=9.0, cleaning_cost=4000, pm10=135.0):
    cfg = json.loads(json.dumps(CONFIG))
    cfg["site"]["days_since_clean"] = days
    cfg["economics"]["cleaning_cost"] = cleaning_cost
    days_list = [
        {"date": f"D{i+1}", "irradiance": 5.8, "rain": rain, "wind": wind, "cloud": 10,
         "temp_max": 5.0, "temp_min": -2.0}
        for i in range(3)
    ]
    ts = "2026-01-01T10:00:00+08:00"
    ctx = {
        "forecast": {"days": days_list, "source": "demo", "quality": "demo", "fetched_at": ts},
        "air": {"pm10": pm10, "pm2_5": 24.0, "dust": 120.0, "source": "demo", "quality": "demo", "fetched_at": ts},
        "theoretical": None,
        "quality": "demo",
        "fetched_at": ts,
        "data_source_records": [
            {"source": "demo-builtin", "data_type": "weather_forecast", "data_kind": "simulation",
             "is_simulated": True, "status": "ok", "fetched_at": ts, "valid_time": "演示 3 天",
             "value": {"days": 3}, "unit": {"irradiance": "kWh/m²", "rain": "mm", "wind": "m/s", "cloud": "%"}},
            {"source": "demo-builtin", "data_type": "air_quality_forecast", "data_kind": "simulation",
             "is_simulated": True, "status": "ok", "fetched_at": ts, "valid_time": "演示 48 小时",
             "value": {"pm10": pm10}, "unit": {"pm10": "μg/m³", "pm2_5": "μg/m³", "dust": "μg/m³"}},
        ],
    }
    return compute_metrics(cfg, ctx), cfg


def run(coro):
    return asyncio.run(coro)


HIGH_ISSUE = {
    "agent": "economics",
    "issue": "计算复核不一致：净收益应为 X 元，报告值为 Y 元",
    "severity": "high",
    "kind": "calculation_error",
}


# ---------------------------------------------------------------------------
# A：第一轮 Critic high reject、action 已为 hold → final_gate 不得为通过
# ---------------------------------------------------------------------------

def test_a_hold_after_critic_reject_is_not_audit_pass():
    m, cfg = make_metrics()
    m["economics"]["net_gain"] = m["economics"]["net_gain"] + 100  # 注入计算错误
    team = run(run_team(m, cfg))
    assert team["final_action"] == "hold"
    assert m["decision"]["action"] == "hold"

    gate = finalize_decision(m, cfg, agent_results=team["agent_results"],
                             first_round_action=team["final_action"])
    final_gate = m["agent_execution"]["final_gate"]
    assert final_gate["status"] == "blocked", "action=hold 且 Critic 高危时终审不得记为通过"
    assert "critic_high" in final_gate["blocked_by"]
    assert final_gate["reasons"], "必须保留阻断原因"
    assert all("终审通过" not in r for r in final_gate["reasons"])
    assert gate["final_action"] == "hold"
    assert gate["gate"]["status"] == "blocked"


# ---------------------------------------------------------------------------
# B：第一轮 Critic reject，第二轮尝试 clean → 最终仍 hold
# ---------------------------------------------------------------------------

def test_b_second_round_clean_blocked_by_first_round_critic():
    m, cfg = make_metrics()
    m["decision"] = {**m["decision"], "action": "clean"}  # 模拟第二轮修订产出 clean
    m["agent_execution"] = {
        "critic_issues": [dict(HIGH_ISSUE)],
        "first_round_action": "hold",
        "final_action": "hold",
    }

    gate = finalize_decision(m, cfg, first_round_action="hold", revision_attempted=True)
    assert gate["final_action"] == "hold"
    assert m["decision"]["action"] == "hold"
    assert "critic_high" in gate["gate"]["blocked_by"]
    assert gate["gate"]["status"] == "blocked"
    assert gate["gate"]["revision_attempted"] is True
    assert gate["gate"]["revision_allowed"] is False


# ---------------------------------------------------------------------------
# C：连续两次 finalize，阻断原因保留且不重复追加
# ---------------------------------------------------------------------------

def test_c_two_finalize_calls_preserve_and_dedup_reasons():
    m, cfg = make_metrics()
    m["decision"] = {**m["decision"], "action": "clean"}
    m["agent_execution"] = {"critic_issues": [dict(HIGH_ISSUE)], "first_round_action": "hold"}

    g1 = finalize_decision(m, cfg, first_round_action="hold")
    g2 = finalize_decision(m, cfg, first_round_action="hold")

    assert g1["gate"]["status"] == "blocked" == g2["gate"]["status"]
    assert g2["gate"]["blocked_by"].count("critic_high") == 1, "阻断类型不得重复追加"
    assert list(g2["gate"]["reasons"]) == list(g1["gate"]["reasons"]), "阻断原因应保留且不重复"
    assert g2["final_action"] == g1["final_action"] == "hold"


# ---------------------------------------------------------------------------
# D：Safety 天气否决连续两次，审计不得变成通过
# ---------------------------------------------------------------------------

def test_d_weather_veto_twice_never_pass():
    m, cfg = make_metrics(wind=15.0)
    assert m["decision"]["weather_block"] is True

    g1 = finalize_decision(m, cfg)
    g2 = finalize_decision(m, cfg)

    for g in (g1, g2):
        assert g["gate"]["status"] == "blocked", "天气否决终审不得为通过"
        assert any(b == "safety_veto:weather" for b in g["gate"]["blocked_by"])
        assert g["final_action"] == "defer"
    assert g2["gate"]["blocked_by"].count("safety_veto:weather") == 1


# ---------------------------------------------------------------------------
# E：interval_block=False 但真实 days < 最小间隔 → apply_partial 不得 clean
# ---------------------------------------------------------------------------

def test_e_apply_partial_independent_interval_blocks_clean():
    m, cfg = make_metrics(days=2)
    m["decision"]["interval_block"] = False  # 模拟上游派生标志失效

    # 独立校验应识别真实间隔不足
    assert safety_checks.check_interval(m, cfg)["violate"] is True
    out = legacy_agents.apply_partial(m, cfg)
    assert out["decision"]["action"] != "clean", "间隔不足时分区清洗不得 clean"
    assert "最小间隔" in out["decision"]["reason"]

    # 对照：间隔满足时同一函数可正常 clean（证明拦截源于间隔约束而非净收益）
    m_ok, cfg_ok = make_metrics(days=20)
    out_ok = legacy_agents.apply_partial(m_ok, cfg_ok)
    assert out_ok["decision"]["action"] == "clean"


# ---------------------------------------------------------------------------
# F：interval_block=False 但真实 days < 最小间隔 → finalize 不得 clean
# ---------------------------------------------------------------------------

def test_f_finalize_independent_interval_blocks_clean():
    m, cfg = make_metrics(days=2)
    m["decision"]["interval_block"] = False  # 派生标志错误
    m["decision"] = {**m["decision"], "action": "clean"}

    gate = finalize_decision(m, cfg)
    assert gate["final_action"] == "hold", "终审独立复核必须拦截间隔不足的 clean"
    assert gate["gate"]["checks"]["interval_data_ok"] is True
    assert any(b == "safety_veto:interval" for b in gate["gate"]["blocked_by"])


# ---------------------------------------------------------------------------
# G：天气派生标志错误、实际超阈值 → 必须拦截
# ---------------------------------------------------------------------------

def test_g_weather_flag_wrong_but_real_exceeds_blocks():
    m, cfg = make_metrics(wind=15.0)
    m["decision"]["weather_block"] = False  # 派生标志错误
    m["decision"] = {**m["decision"], "action": "clean"}

    # Safety Agent 独立识别
    safety = run_safety_agent(m, cfg)
    assert safety["recommendation"] == "veto"
    assert safety["veto_type"] == "weather"

    # 终审独立识别
    gate = finalize_decision(m, cfg)
    assert gate["final_action"] == "defer"
    assert any(b == "safety_veto:weather" for b in gate["gate"]["blocked_by"])


# ---------------------------------------------------------------------------
# H：正常间隔/正常天气/无高危 → 仍允许 clean
# ---------------------------------------------------------------------------

def test_h_normal_allows_clean():
    m, cfg = make_metrics()  # days=20, wind=9, rain=0
    m["agent_execution"] = {"critic_issues": [], "first_round_action": "clean"}

    gate = finalize_decision(m, cfg, agent_results=[])
    assert gate["final_action"] == "clean"
    assert gate["gate"]["status"] == "pass"
    assert gate["gate"]["blocked_by"] == []
    assert m["decision"]["action"] == "clean"


# ---------------------------------------------------------------------------
# I：缺失关键间隔数据 → 不得放行 clean
# ---------------------------------------------------------------------------

def test_i_missing_interval_data_blocks_clean():
    m, cfg = make_metrics()
    m["soiling"]["days"] = None  # 关键数据缺失
    m["decision"]["interval_block"] = False
    m["decision"] = {**m["decision"], "action": "clean"}

    gate = finalize_decision(m, cfg)
    assert gate["final_action"] == "hold", "关键数据缺失不得默认放行 clean"
    assert gate["gate"]["checks"]["interval_data_ok"] is False
    assert any(b == "safety_veto:interval" for b in gate["gate"]["blocked_by"])


# ---------------------------------------------------------------------------
# J：原有第二轮分区清洗功能正常（对照）
# ---------------------------------------------------------------------------

def test_j_partial_cleaning_still_works():
    m, cfg = make_metrics(cleaning_cost=45000)
    assert m["decision"]["action"] == "hold"  # 全站不经济

    out = legacy_agents.apply_partial(m, cfg)
    assert out["decision"]["action"] == "clean"
    assert out["economics"]["scope"] == "partial"

    gate = finalize_decision(out, cfg, first_round_action="hold", revision_attempted=True)
    assert gate["final_action"] == "clean"
    assert gate["gate"]["status"] == "pass"
    assert gate["gate"]["revision_attempted"] is True
    assert gate["gate"]["revision_allowed"] is True


# ---------------------------------------------------------------------------
# K：defer_plan / critic_defer_review 直接单元测试 + 终审兼容
# ---------------------------------------------------------------------------

def test_k1_defer_plan_sets_defer():
    m, cfg = make_metrics(wind=15.0)
    out = legacy_agents.defer_plan(m, cfg)
    assert out["decision"]["action"] == "defer"
    # window 同步为最佳复评窗口（无安全窗口时为 None，但字段存在）


def test_k2_critic_defer_review_consistency():
    # 天气阻塞且 decision.weather_block 一致 → 通过
    m_blocked, cfg = make_metrics(wind=15.0)
    passed, _ = legacy_agents.critic_defer_review(m_blocked, cfg)
    assert passed is True

    # 天气无阻塞且 decision.weather_block=False 一致 → 通过
    m_clear, cfg2 = make_metrics()
    passed, _ = legacy_agents.critic_defer_review(m_clear, cfg2)
    assert passed is True

    # 人为制造不一致（无阻塞却声称 weather_block=True）→ 不通过
    m_bad, cfg3 = make_metrics()
    m_bad["decision"]["weather_block"] = True
    passed, evt = legacy_agents.critic_defer_review(m_bad, cfg3)
    assert passed is False
    assert evt["stance"] == "object"


def test_k3_defer_plan_output_gate_compatible():
    """defer_plan 的输出经终审仍安全：天气阻塞 → 终审保持 defer 并记录安全阻断。"""
    m, cfg = make_metrics(wind=15.0)
    out = legacy_agents.defer_plan(m, cfg)
    gate = finalize_decision(out, cfg, first_round_action="defer")
    assert gate["final_action"] == "defer"
    assert gate["gate"]["status"] == "blocked"
    assert any(b == "safety_veto:weather" for b in gate["gate"]["blocked_by"])
