"""决赛级 P0 回归：唯一最终决策出口（finalize_decision 终审关卡）。

覆盖场景 A–J：
A 正常情况允许 clean
B Safety 天气否决后不得 clean
C Safety 数据质量否决后不得 clean
D 清洗间隔不足不得 clean
E Critic 高危 reject 后不得 clean（Agent 裁决与 metrics 一致）
F Critic 普通 warning 不应无理由阻止正常决策
G 第二轮分区清洗不得绕过 Safety
H 第二轮修订后所有最终数据保持一致
I 数据不足时不进入正常清洗决策
J 流式 API 最终事件与中间事件保持一致
"""

import asyncio
import json
from pathlib import Path

import agent_team
import agents as legacy_agents
import llm as llm_mod
import orchestrator
from agent_team import finalize_decision, run_team
from pv_model import compute_metrics

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

RANK = {"clean": 0, "hold": 1, "defer": 2, "insufficient_data": 3}


def make_metrics(days=20, rain=0.0, wind=9.0, cleaning_cost=4000, pm10=135.0):
    cfg = json.loads(json.dumps(CONFIG))
    cfg["site"]["days_since_clean"] = days
    cfg["economics"]["cleaning_cost"] = cleaning_cost
    days_list = [
        {"date": f"D{i+1}", "irradiance": 5.8, "rain": rain, "wind": wind, "cloud": 10,
         "temp_max": 5.0, "temp_min": -2.0}
        for i in range(3)
    ]
    ctx = {
        "forecast": {"days": days_list, "source": "test", "quality": "demo", "fetched_at": "t"},
        "air": {"pm10": pm10, "pm2_5": 24.0, "dust": 120.0, "source": "test", "quality": "demo"},
        "theoretical": None,
        "quality": "demo",
        "fetched_at": "t",
        "data_source_records": [],
    }
    return compute_metrics(cfg, ctx), cfg


def run(coro):
    return asyncio.run(coro)


def _collect_events(monkeypatch, overrides, fetch=None):
    monkeypatch.setattr(orchestrator, "MCP_ENABLED", False)
    if fetch is not None:
        monkeypatch.setattr(orchestrator, "fetch_context", fetch)
    events = []

    async def collect():
        async for e in orchestrator.stream_decision(overrides):
            events.append(e)

    asyncio.run(collect())
    return events


def _live_context(wind=9.0, rain=0.0, simulated=False):
    """构造 live 模式 context：quality 全 live；simulated=True 时混入模拟记录（P0-4 兜底场景）。"""
    records = [
        {"source": "open-meteo", "data_kind": "forecast", "is_simulated": False, "status": "ok",
         "fetched_at": "t", "valid_time": "测试 3 天"},
        {"source": "open-meteo-air", "data_kind": "air", "is_simulated": False, "status": "ok",
         "fetched_at": "t", "valid_time": "测试 48 小时"},
    ]
    if simulated:
        records.append({
            "source": "fallback-builtin", "data_kind": "simulation", "is_simulated": True,
            "status": "ok", "fetched_at": "t", "valid_time": "降级样例",
        })
    days = [
        {"date": f"L{i+1}", "irradiance": 5.8, "rain": rain, "wind": wind, "cloud": 10}
        for i in range(3)
    ]
    return {
        "forecast": {"days": days, "source": "open-meteo", "quality": "live", "fetched_at": "t"},
        "air": {"pm10": 135.0, "pm2_5": 24.0, "dust": 120.0, "source": "open-meteo-air",
                "quality": "live", "fetched_at": "t"},
        "theoretical": None,
        "quality": "live-degraded",
        "fetched_at": "t",
        "data_source_records": records,
    }


def assert_event_consistency(events):
    """场景 J 核心断言：final 事件、最后 agent_decision、最后 decision_snapshot、
    agent_execution.final_action 四处必须同值（前端不出现模块间矛盾）。"""
    finals = [e for e in events if e["type"] == "final"]
    assert finals, "事件流必须有 final 事件"
    final = finals[-1]
    final_action = final["metrics"]["decision"]["action"]

    ae = final["metrics"].get("agent_execution") or {}
    if "final_action" in ae:
        assert ae["final_action"] == final_action, (
            f"agent_execution.final_action={ae['final_action']} 与 final.metrics.decision.action={final_action} 不一致"
        )

    decisions = [e for e in events if e["type"] == "agent_decision"]
    if decisions:
        assert decisions[-1]["final_action"] == final_action, (
            f"最后 agent_decision={decisions[-1]['final_action']} 与 final={final_action} 不一致"
        )

    snapshots = [e for e in events if e["type"] == "decision_snapshot"]
    if snapshots:
        snap_action = snapshots[-1]["metrics"]["decision"]["action"]
        assert snap_action == final_action, (
            f"最后 decision_snapshot={snap_action} 与 final={final_action} 不一致"
        )
    return final_action


BASE_OVERRIDES = {
    "capacity_mw": 20,
    "days_since_clean": 20,
    "price_per_kwh": 0.25,
    "cleaning_cost": 4000,
}


# ---------------------------------------------------------------------------
# A：正常情况允许 clean
# ---------------------------------------------------------------------------

def test_a_normal_decision_allows_clean(monkeypatch):
    events = _collect_events(monkeypatch, {**BASE_OVERRIDES, "scenario": "demo"})
    action = assert_event_consistency(events)
    assert action == "clean", f"正常场景应允许 clean，实际 {action}"
    ae = [e for e in events if e["type"] == "final"][-1]["metrics"]["agent_execution"]
    assert ae["final_action"] == "clean"
    decisions = [e for e in events if e["type"] == "agent_decision"]
    assert len(decisions) == 1, "无修订时不应重复输出 agent_decision"


# ---------------------------------------------------------------------------
# B：Safety 天气否决后不得 clean
# ---------------------------------------------------------------------------

def test_b_safety_weather_veto_blocks_clean(monkeypatch):
    async def windy(lat, lng, loss_pct=10.0):
        return _live_context(wind=15.0)

    events = _collect_events(
        monkeypatch, {**BASE_OVERRIDES, "scenario": "live"}, fetch=windy
    )
    action = assert_event_consistency(events)
    assert action != "clean", f"天气否决后不得 clean，实际 {action}"
    assert action == "defer"
    ae = [e for e in events if e["type"] == "final"][-1]["metrics"]["agent_execution"]
    assert ae["safety_veto_applied"] is True
    # 天气否决不得进入第二轮经济仲裁
    speaks = [e for e in events if e["type"] == "agent_speak" and e.get("agent") == "arbiter"]
    assert not speaks, "安全否决生效时不应出现仲裁官发言"


# ---------------------------------------------------------------------------
# C：Safety 数据质量否决后不得 clean
# ---------------------------------------------------------------------------

def test_c_safety_data_quality_veto_blocks_clean(monkeypatch):
    async def simulated_ctx(lat, lng, loss_pct=10.0):
        return _live_context(simulated=True)

    events = _collect_events(
        monkeypatch, {**BASE_OVERRIDES, "scenario": "live"}, fetch=simulated_ctx
    )
    action = assert_event_consistency(events)
    assert action != "clean", f"数据质量否决后不得 clean，实际 {action}"
    ae = [e for e in events if e["type"] == "final"][-1]["metrics"]["agent_execution"]
    assert ae["safety_veto_applied"] is True


# ---------------------------------------------------------------------------
# D：清洗间隔不足不得 clean
# ---------------------------------------------------------------------------

def test_d_interval_block_blocks_clean(monkeypatch):
    events = _collect_events(
        monkeypatch, {**BASE_OVERRIDES, "days_since_clean": 2, "scenario": "demo"}
    )
    action = assert_event_consistency(events)
    assert action != "clean", f"间隔不足不得 clean，实际 {action}"
    assert action == "hold"


# ---------------------------------------------------------------------------
# E：Critic 高危 reject 后不得 clean（Bug A/B 直接回归）
# ---------------------------------------------------------------------------

def test_e_critic_high_reject_blocks_clean_and_metrics_consistent():
    """篡改净收益注入计算错误：Agent 裁决 hold 必须写回 metrics.decision.action，
    agent_execution.final_action 与最终业务决策一致（修复前 action 仍为 clean）。"""
    m, cfg = make_metrics()
    assert m["decision"]["action"] == "clean"
    m["economics"]["net_gain"] = m["economics"]["net_gain"] + 100

    team = run(run_team(m, cfg))
    assert team["final_action"] != "clean", "Critic 高危 reject 后 Agent 裁决不得为 clean"

    final_action = m["decision"]["action"]
    assert final_action == team["final_action"], (
        f"Bug A 复现：team.final_action={team['final_action']} 但 metrics.decision.action={final_action}"
    )
    assert final_action == "hold"
    ae = m["agent_execution"]
    assert ae["final_action"] == final_action == "hold"

    gate = finalize_decision(m, cfg, agent_results=team["agent_results"])
    assert gate["final_action"] == "hold", "终审不得放行被高危 reject 的 clean"


def test_e_second_round_cannot_bypass_first_round_high_reject():
    """需求 4：第一轮 Critic 高危结论必须被终审继承，第二轮修订产出的 clean 被拦截。"""
    m, cfg = make_metrics()
    m["agent_execution"] = {
        "critic_issues": [
            {"agent": "economics", "issue": "计算复核不一致：净收益应为 X 元，报告值为 Y 元",
             "severity": "high", "kind": "calculation_error"}
        ],
        "final_action": "hold",
    }
    # 模拟第二轮分区修订产出的 clean 决策
    m["decision"] = {**m["decision"], "action": "clean"}

    gate = finalize_decision(m, cfg, agent_results=None)
    assert gate["final_action"] == "hold", (
        f"第二轮修订不得绕过第一轮 Critic 高危审查，实际 {gate['final_action']}"
    )
    assert m["decision"]["action"] == "hold"
    assert m["agent_execution"]["final_action"] == "hold"


# ---------------------------------------------------------------------------
# F：Critic 普通 warning 不应无理由阻止正常决策
# ---------------------------------------------------------------------------

def test_f_critic_medium_warning_does_not_block_clean(monkeypatch):
    async def medium_issues(metrics, results):
        return [
            {"agent": "economics", "issue": "净收益表述建议补充口径说明",
             "severity": "medium", "kind": "llm_review"}
        ]

    monkeypatch.setattr(llm_mod, "enabled", lambda: True)
    monkeypatch.setattr(agent_team, "_llm_critic_enhance", medium_issues)

    m, cfg = make_metrics()
    team = run(run_team(m, cfg))
    critic = next(r for r in team["agent_results"] if r["agent_name"] == "critic")
    assert critic["recommendation"] == "flag", "medium issue 应为 flag 而非 reject"
    assert team["final_action"] == "clean", "普通 warning 不应阻止正常 clean 决策"
    assert m["decision"]["action"] == "clean"

    gate = finalize_decision(m, cfg, agent_results=team["agent_results"])
    assert gate["final_action"] == "clean", "终审不得因 medium warning 降级 clean"


# ---------------------------------------------------------------------------
# G：第二轮分区清洗不得绕过 Safety
# ---------------------------------------------------------------------------

def test_g_apply_partial_interval_block_cannot_clean():
    """缺陷 D 回归：分区修订不得绕过最小清洗间隔（Safety interval 否决依据）。

    构造：距上次清洗 2 天（interval_block）、低清洗成本（分区净收益为正）。
    修复前 apply_partial 会输出 clean；修复后必须维持非 clean。
    """
    m, cfg = make_metrics(days=2, cleaning_cost=1000)
    assert m["decision"]["interval_block"] is True

    updated = legacy_agents.apply_partial(m, cfg)
    assert updated["decision"]["action"] != "clean", (
        f"分区清洗不得绕过最小清洗间隔约束，实际 action={updated['decision']['action']}"
    )
    assert "最小间隔" in updated["decision"]["reason"]


def test_g_finalize_gate_blocks_weather_bypass():
    """需求 2/5：终审关卡重新执行安全校验，修订产出的 weather-unsafe clean 被降级。"""
    m, cfg = make_metrics(rain=5.0)
    # 模拟异常修订：天气阻塞却产出 clean
    m["decision"] = {**m["decision"], "action": "clean", "weather_block": False}

    gate = finalize_decision(m, cfg, agent_results=None)
    assert gate["final_action"] != "clean", "终审必须拦截绕过天气安全约束的 clean"
    assert gate["final_action"] == "defer"
    assert m["decision"]["action"] == "defer"
    assert m["decision"]["weather_block"] is True


def test_g_finalize_gate_blocks_interval_bypass():
    m, cfg = make_metrics(days=2, cleaning_cost=1000)
    m["decision"] = {**m["decision"], "action": "clean"}

    gate = finalize_decision(m, cfg, agent_results=None)
    assert gate["final_action"] == "hold", "终审必须拦截绕过最小间隔的 clean"
    assert m["decision"]["action"] == "hold"


def test_g_interval_veto_skips_second_round_arbitration(monkeypatch):
    """端到端：间隔不足 + 高成本时 Safety 否决短路第二轮，最终不得 clean。"""
    events = _collect_events(
        monkeypatch,
        {**BASE_OVERRIDES, "days_since_clean": 2, "cleaning_cost": 45000, "scenario": "demo"},
    )
    action = assert_event_consistency(events)
    assert action != "clean", f"间隔否决短路后不得 clean，实际 {action}"
    speaks = [e for e in events if e["type"] == "agent_speak" and e.get("agent") == "arbiter"]
    assert not speaks, "安全否决生效时不应出现仲裁官发言"


# ---------------------------------------------------------------------------
# H：第二轮修订后所有最终数据保持一致
# ---------------------------------------------------------------------------

def test_h_second_round_revision_keeps_all_outputs_consistent(monkeypatch):
    events = _collect_events(
        monkeypatch, {**BASE_OVERRIDES, "cleaning_cost": 45000, "scenario": "demo"}
    )
    final = [e for e in events if e["type"] == "final"][-1]
    action = assert_event_consistency(events)
    assert action == "clean", "高成本触发分区修订后应产出 clean"

    ae = final["metrics"]["agent_execution"]
    assert ae["first_round_action"] == "hold", "第一轮规则决策应记录为 hold"
    assert ae["final_action"] == "clean"
    assert final["metrics"]["decision"]["action"] == "clean"
    assert final["metrics"]["economics"]["scope"] == "partial"

    decisions = [e for e in events if e["type"] == "agent_decision"]
    assert decisions[-1]["final_action"] == "clean"
    assert decisions[-1].get("second_round_revision") is True
    snapshots = [e for e in events if e["type"] == "decision_snapshot"]
    assert snapshots[-1]["metrics"]["decision"]["action"] == "clean"

    # 终审关卡已执行且放行（无阻断记录）
    assert ae.get("final_gate") is not None


# ---------------------------------------------------------------------------
# I：数据不足时不进入正常清洗决策
# ---------------------------------------------------------------------------

def test_i_insufficient_data_short_circuits(monkeypatch):
    async def empty_ctx(lat, lng, loss_pct=10.0):
        return {
            "forecast": {"days": [], "source": "fallback", "quality": "fallback", "fetched_at": "t"},
            "air": {"pm10": None, "dust": None, "quality": "fallback", "fetched_at": "t"},
            "theoretical": None,
            "quality": "fallback",
            "fetched_at": "t",
            "data_source_records": [],
        }

    events = _collect_events(
        monkeypatch, {**BASE_OVERRIDES, "scenario": "live"}, fetch=empty_ctx
    )
    final = [e for e in events if e["type"] == "final"][-1]
    action = final["metrics"]["decision"]["action"]
    assert action == "insufficient_data", f"数据不足应短路，实际 {action}"
    types = [e["type"] for e in events]
    assert "agent_result" not in types, "数据不足时不应执行七 Agent"
    assert "agent_decision" not in types, "数据不足时不应输出 Agent 仲裁"
    assert final["forced"] is False


# ---------------------------------------------------------------------------
# J：流式 API 最终事件与中间事件保持一致（跨场景横切验证）
# ---------------------------------------------------------------------------

def test_j_stream_events_consistent_clean(monkeypatch):
    events = _collect_events(monkeypatch, {**BASE_OVERRIDES, "scenario": "demo"})
    assert assert_event_consistency(events) == "clean"


def test_j_stream_events_consistent_revision(monkeypatch):
    events = _collect_events(
        monkeypatch, {**BASE_OVERRIDES, "cleaning_cost": 45000, "scenario": "demo"}
    )
    assert assert_event_consistency(events) == "clean"


def test_j_stream_events_consistent_veto(monkeypatch):
    async def rainy(lat, lng, loss_pct=10.0):
        return _live_context(rain=5.0)

    events = _collect_events(
        monkeypatch, {**BASE_OVERRIDES, "scenario": "live"}, fetch=rainy
    )
    assert assert_event_consistency(events) == "defer"


def test_j_critic_reject_stream_consistent(monkeypatch):
    """端到端注入经济计算错误（篡改 compute_metrics 输出）：
    最终事件、agent_decision 事件、agent_execution 三处均为 hold，绝不出现 clean。"""
    real_compute = orchestrator.compute_metrics

    def tampered(config, context):
        m = real_compute(config, context)
        if m.get("economics") and m["economics"].get("net_gain") is not None:
            m["economics"]["net_gain"] = m["economics"]["net_gain"] + 100
        return m

    monkeypatch.setattr(orchestrator, "compute_metrics", tampered)
    events = _collect_events(monkeypatch, {**BASE_OVERRIDES, "scenario": "demo"})

    action = assert_event_consistency(events)
    assert action != "clean", f"Critic 高危 reject 后最终决策不得为 clean，实际 {action}"
    assert action == "hold"
    decisions = [e for e in events if e["type"] == "agent_decision"]
    assert decisions, "应存在 agent_decision 事件"
    assert all(d["final_action"] == "hold" for d in decisions), (
        f"所有 agent_decision 事件应一致为 hold，实际 {[d['final_action'] for d in decisions]}"
    )
    final = [e for e in events if e["type"] == "final"][-1]
    ae = final["metrics"]["agent_execution"]
    assert ae["final_action"] == "hold" == final["metrics"]["decision"]["action"]
    critic_issues_evt = [e for e in events if e["type"] == "critic_issues"]
    assert critic_issues_evt, "应输出 critic_issues 事件"
    kinds = [i.get("kind") for i in critic_issues_evt[-1]["issues"]]
    assert "calculation_error" in kinds
