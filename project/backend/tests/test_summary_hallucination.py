"""P2B-H1：LLM 摘要事实幻觉防护专项测试。

覆盖：编造发电量、编造收益、编造天气、与 metrics 不一致、正常摘要（含端到端流式）。
"""

import asyncio
import json
from pathlib import Path

import orchestrator
from pv_model import compute_metrics
from weather import demo_context

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def demo_metrics():
    return compute_metrics(json.loads(json.dumps(CONFIG)), demo_context(), trace_id="TRC-SUM")


def collect_final(monkeypatch, fake_chat=None):
    monkeypatch.setattr(orchestrator, "MCP_ENABLED", False)
    if fake_chat is not None:
        async def _fake(system, user, temperature=0.4):
            return fake_chat
        monkeypatch.setattr(orchestrator.llm, "chat", _fake)

    events = []

    async def go():
        async for e in orchestrator.stream_decision({"scenario": "demo"}):
            events.append(e)

    asyncio.run(go())
    return next(e for e in events if e["type"] == "final")


# 1. 编造发电量
def test_fabricated_generation_discarded():
    m = demo_metrics()
    res = orchestrator.sanitize_ai_explanation("理论发电量 9999 MWh，建议尽快清洗。", m)
    assert res["discarded"] is True and res["text"] is None
    assert "9999" in res["reason"]


# 2. 编造收益
def test_fabricated_revenue_discarded():
    m = demo_metrics()
    res = orchestrator.sanitize_ai_explanation("本次清洗净收益高达 123456 元。", m)
    assert res["discarded"] is True and res["text"] is None
    assert "123456" in res["reason"]


# 3. 编造天气
def test_fabricated_weather_discarded():
    m = demo_metrics()
    res = orchestrator.sanitize_ai_explanation("最大风速 99 m/s，不适合作业。", m)
    assert res["discarded"] is True and res["text"] is None
    assert "99" in res["reason"]


# 4. 与 metrics 不一致
def test_inconsistent_value_discarded():
    m = demo_metrics()
    net = m["economics"]["net_gain"]
    wrong = int(net * 0.5) if net else -100
    res = orchestrator.sanitize_ai_explanation(f"净收益约为 {wrong} 元，建议执行。", m)
    assert res["discarded"] is True and res["text"] is None


# 5. 正常摘要（纯解释 / 数值与 metrics 一致）
def test_normal_explanation_kept():
    m = demo_metrics()
    # 纯解释、无数字
    res = orchestrator.sanitize_ai_explanation("综合安全与经济性判断，建议择机执行清洗。", m)
    assert res["discarded"] is False and res["verified"] is True and res["text"]
    # 含 canonical 数值（四舍五入范围内）
    net = round(m["economics"]["net_gain"])
    res2 = orchestrator.sanitize_ai_explanation(f"净收益约 {net} 元，整体可控，建议择机执行。", m)
    assert res2["discarded"] is False and res2["text"]


# 确定性事实摘要：数值来自 canonical metrics，缺失时降级 --
def test_fact_summary_uses_canonical_values():
    m = demo_metrics()
    s = orchestrator.build_fact_summary(m)
    assert "MWh" in s and "净收益" in s
    assert f"{m['economics']['net_gain']:g}" in s
    # 缺失字段降级为不展示（不臆造数值）
    m2 = json.loads(json.dumps(m))
    m2["economics"]["net_gain"] = None
    m2["economics"]["theory_mwh_day"] = None
    s2 = orchestrator.build_fact_summary(m2)
    assert "理论日发电量" not in s2
    assert "评估期净收益" not in s2


# 端到端：LLM 编造数值 → 摘要仍为事实模板，AI 解释被丢弃
def test_e2e_fabricated_llm_summary_filtered(monkeypatch):
    final = collect_final(monkeypatch, fake_chat="理论发电量 8888 MWh，净收益 999999 元，建议立即清洗。")
    assert final["ai_explanation"] is None
    assert final["summary_meta"]["ai_discarded"] is True
    assert "8888" not in final["summary"] and "999999" not in final["summary"]
    # 事实摘要与 canonical metrics 一致
    assert final["summary"] == orchestrator.build_fact_summary(final["metrics"])


# 端到端：正常解释（无数字）→ 保留并标注 AI 生成
def test_e2e_normal_llm_explanation_kept(monkeypatch):
    text = "综合安全性与经济性，建议择机执行，并做好现场交底。"
    final = collect_final(monkeypatch, fake_chat=text)
    assert final["ai_explanation"] == text
    assert final["summary_meta"]["ai_generated"] is True
    assert final["summary_meta"]["ai_numbers_verified"] is True
    assert final["summary"] == orchestrator.build_fact_summary(final["metrics"])


# 无 LLM：摘要为确定性事实模板，无 AI 解释
# 显式模拟"未配置 LLM"环境（不依赖运行机器的 .env 是否配置了真实 Key）
def test_e2e_no_llm_uses_fact_summary(monkeypatch):
    monkeypatch.setattr(orchestrator.llm, "enabled", lambda: False)
    final = collect_final(monkeypatch, fake_chat=None)
    assert final["summary"] and final["ai_explanation"] is None
    assert final["summary_meta"]["ai_generated"] is False
