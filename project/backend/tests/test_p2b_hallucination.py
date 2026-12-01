"""P2B：Agent 幻觉防护与事实可信度 —— 专项验收测试。

覆盖 H2（Critic 分类/模型推测不触发高危否决）、M1（证据逐值核验）、
M2（第二轮证据可追溯）、M3（经济估算假设标注且公式不变）、M4（前端标注）、
以及"正常安全/规则阻断仍有效"。
"""

import asyncio
import json
from pathlib import Path

import agents as legacy_agents
import agent_team
import orchestrator
from agent_team import finalize_decision, run_team, verify_evidence_values, _rule_critic_checks
from pv_model import compute_metrics
from weather import demo_context

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
IDX_PATH = Path(__file__).parent.parent.parent / "frontend" / "index.html"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def demo_metrics():
    return compute_metrics(json.loads(json.dumps(CONFIG)), demo_context(), trace_id="TRC-P2B")


def run(coro):
    return asyncio.run(coro)


def collect_events(monkeypatch):
    monkeypatch.setattr(orchestrator, "MCP_ENABLED", False)
    events = []

    async def go():
        async for e in orchestrator.stream_decision({"scenario": "demo"}):
            events.append(e)

    asyncio.run(go())
    return events


# ---------------- H2：模型推测不触发高危否决；规则高危仍阻断 ----------------

def test_llm_speculation_does_not_trigger_reject(monkeypatch):
    async def fake_llm(metrics, results):
        return [{"agent": "economics", "issue": "怀疑收益偏高（模型猜测）", "severity": "high",
                 "kind": "llm_review", "category": "model_speculation", "verified": False, "evidence_refs": []}]

    monkeypatch.setattr(agent_team, "_llm_critic_enhance", fake_llm)
    monkeypatch.setattr(agent_team.llm, "enabled", lambda: True)
    m = demo_metrics()
    team = run(run_team(m, json.loads(json.dumps(CONFIG))))
    critic = next(r for r in team["agent_results"] if r["agent_name"] == "critic")
    assert critic["recommendation"] != "reject", "无依据模型推测不得触发 reject"
    assert team["final_action"] == "clean", "模型推测不得把 clean 降级"


def test_model_speculation_not_block_final_gate():
    m = demo_metrics()
    m["agent_execution"] = {
        "critic_issues": [{"agent": "economics", "issue": "猜测", "severity": "high",
                           "kind": "llm_review", "category": "model_speculation"}],
        "first_round_action": "clean",
    }
    gate = finalize_decision(m, json.loads(json.dumps(CONFIG)), first_round_action="clean")
    assert gate["final_action"] == "clean", "final_gate 不得因模型推测阻断 clean"


def test_rule_verified_high_still_blocks():
    m = demo_metrics()
    m["agent_execution"] = {
        "critic_issues": [{"agent": "economics", "issue": "计算复核不一致", "severity": "high",
                           "kind": "calculation_error", "category": "rule_verified"}],
        "first_round_action": "clean",
    }
    gate = finalize_decision(m, json.loads(json.dumps(CONFIG)), first_round_action="clean")
    assert gate["final_action"] == "hold", "规则核验类高危仍必须阻断 clean"


# 正常安全/规则阻断：篡改净收益 → Critic reject → hold
def test_normal_rule_block_still_works():
    m = demo_metrics()
    m["economics"]["net_gain"] = m["economics"]["net_gain"] + 100
    team = run(run_team(m, json.loads(json.dumps(CONFIG))))
    critic = next(r for r in team["agent_results"] if r["agent_name"] == "critic")
    assert critic["recommendation"] == "reject"
    assert team["final_action"] == "hold"
    assert m["decision"]["action"] == "hold"


def test_llm_speculation_does_not_block_clean_via_run_team_flag(monkeypatch):
    async def fake_llm(metrics, results):
        return [{"agent": "weather", "issue": "推测天气可能突变", "severity": "high",
                 "kind": "llm_review", "category": "model_speculation", "verified": False, "evidence_refs": []}]

    monkeypatch.setattr(agent_team, "_llm_critic_enhance", fake_llm)
    monkeypatch.setattr(agent_team.llm, "enabled", lambda: True)
    m = demo_metrics()
    team = run(run_team(m, json.loads(json.dumps(CONFIG))))
    assert m["decision"]["action"] == "clean"


# ---------------- M1：证据逐值核验 ----------------

def test_evidence_value_mismatch_detected():
    m = demo_metrics()
    results = [{"agent_name": "economics",
                "evidence": [{"metric": "net_gain", "value": 9999, "unit": "元", "threshold": 0, "verdict": "above"}]}]
    rep = verify_evidence_values(results, m)
    assert rep["valid"] is False and rep["mismatches"]
    assert results[0]["evidence_value_ok"] is False
    ev = results[0]["evidence"][0]
    assert ev["value_verified"] is False
    assert ev["canonical_value"] == m["economics"]["net_gain"]
    assert ev["provenance_ref"] == "provenance.derived:economics.net_gain"


def test_evidence_normal_all_match():
    m = demo_metrics()
    team = run(run_team(m, json.loads(json.dumps(CONFIG))))
    rep = team["metrics"]["agent_execution"]["evidence_value_validation"]
    assert rep["valid"] is True
    assert rep["checked"] > 0


def test_evidence_unmapped_not_error():
    m = demo_metrics()
    results = [{"agent_name": "critic",
                "evidence": [{"metric": "issues_found", "value": 0, "unit": "项", "threshold": 0, "verdict": "within"}]}]
    rep = verify_evidence_values(results, m)
    assert rep["valid"] is True
    assert rep["unmapped"]


def test_rule_critic_flags_evidence_mismatch():
    m = demo_metrics()
    results = [{"agent_name": "economics", "evidence_value_ok": False, "evidence": [
        {"metric": "net_gain", "value": 1, "canonical_value": 2, "value_verified": False,
         "provenance_ref": "provenance.derived:economics.net_gain"}]}]
    issues = _rule_critic_checks(m, results)
    mismatch = [i for i in issues if i.get("kind") == "evidence_value_mismatch"]
    assert mismatch and mismatch[0]["severity"] == "high"
    assert mismatch[0]["category"] == "rule_verified"
    assert mismatch[0]["evidence_refs"]


# ---------------- M2：第二轮意见 evidence_refs ----------------

def test_second_round_speak_evidence_refs(monkeypatch):
    events = collect_events(monkeypatch)
    speaks = [e for e in events if e["type"] == "agent_speak"]
    assert speaks, "应有第二轮 agent_speak 事件"
    with_refs = [e for e in speaks if e.get("evidence_refs")]
    assert with_refs, "第二轮意见应携带 evidence_refs"
    valid_prefix = ("SRC-", "provenance.derived:", "PARAM-")
    for e in with_refs:
        for r in e["evidence_refs"]:
            assert str(r).startswith(valid_prefix), f"证据引用应指向 provenance: {r}"


def test_speak_accepts_evidence_refs():
    ev = legacy_agents.speak("weather", "support", "测试", evidence_refs=["SRC-x", "PARAM-price_per_kwh"])
    assert ev["evidence_refs"] == ["SRC-x", "PARAM-price_per_kwh"]
    ev2 = legacy_agents.speak("weather", "support", "测试")
    assert ev2["evidence_refs"] == []


# ---------------- M3：经济估算假设标注 + 公式不变 ----------------

def test_partial_assumption_and_formula_unchanged():
    cfg = json.loads(json.dumps(CONFIG))
    cfg["economics"]["cleaning_cost"] = 45000
    m = compute_metrics(cfg, demo_context(), trace_id="TRC-PART")
    out = legacy_agents.apply_partial(m, cfg)
    e = out["economics"]
    assert e["scope"] == "partial"
    assert e["estimate_type"] == "model_estimate"
    assert "recover_ratio" in e
    assert e["assumption_basis"]["recover_ratio"]["verified"] is False
    # 业务公式未被篡改：net == 评估期收益 − 成本 − 停机损失
    assert abs(e["net_gain"] - (e["horizon_revenue"] - e["cleaning_cost"] - e["downtime_loss"])) <= 2


# ---------------- M4：前端标注（静态标记） ----------------

def test_frontend_labels_present():
    html = IDX_PATH.read_text(encoding="utf-8")
    assert "AI 生成" in html, "前端需标注 AI 生成内容"
    assert "模型推测" in html, "Critic 内容需标注质疑/推测性质"
    assert "分区估算假设" in html, "经济性估算需展示假设"
    assert "预报（非实况实测）" in html, "天气需区分预报/实况"
