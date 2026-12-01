"""P2B 边界验收：verify_evidence_values 的三态判定与容差规则。

覆盖：缺失报告值、缺失 canonical 值、容差边界、明显错误数值、正常精度差异。
"""

import json
from pathlib import Path

from agent_team import verify_evidence_values
from pv_model import compute_metrics
from weather import demo_context

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def demo_metrics():
    return compute_metrics(json.loads(json.dumps(CONFIG)), demo_context(), trace_id="TRC-TOL")


def one_result(metric, value):
    return [{"agent_name": "economics",
             "evidence": [{"metric": metric, "value": value, "unit": "元", "threshold": 0, "verdict": "above"}]}]


# 1. 缺失报告值（evidence.value=None）不得判通过
def test_missing_reported_value_is_unverifiable():
    m = demo_metrics()
    results = one_result("net_gain", None)
    rep = verify_evidence_values(results, m)
    assert rep["valid"] is False
    assert rep["unverifiable"] and not rep["mismatches"]
    ev = results[0]["evidence"][0]
    assert ev["value_status"] == "unverifiable"
    assert results[0]["evidence_value_ok"] is False


# 2. 缺失 canonical 值不得判通过
def test_missing_canonical_value_is_unverifiable():
    m = demo_metrics()
    m["economics"]["net_gain"] = None  # canonical 缺失
    results = one_result("net_gain", 12345)
    rep = verify_evidence_values(results, m)
    assert rep["valid"] is False
    assert rep["unverifiable"]
    assert results[0]["evidence"][0]["value_status"] == "unverifiable"


# 3. 容差边界：恰好等于容差 → verified；略超 → mismatch
def test_tolerance_boundary():
    m = demo_metrics()
    loss = m["soiling"]["loss_pct"]
    # loss_pct 容差 0.05：恰好边界通过
    within = one_result("soiling_loss_pct", round(loss + 0.05, 4))
    rep_ok = verify_evidence_values(within, m)
    assert within[0]["evidence"][0]["value_status"] == "verified"
    assert rep_ok["valid"] is True
    # 略超边界 → mismatch
    over = one_result("soiling_loss_pct", round(loss + 0.06, 4))
    rep_bad = verify_evidence_values(over, m)
    assert over[0]["evidence"][0]["value_status"] == "mismatch"
    assert rep_bad["valid"] is False
    # 金额：容差 0.5 元，不再有 1% 宽放
    net = m["economics"]["net_gain"]
    assert verify_evidence_values(one_result("net_gain", net + 0.5), m)["valid"] is True
    assert verify_evidence_values(one_result("net_gain", net + 5), m)["valid"] is False


# 4. 明显错误数值 → mismatch（且旧 1% 宽松规则会被此用例暴露）
def test_obvious_wrong_value_is_mismatch():
    m = demo_metrics()
    net = m["economics"]["net_gain"]
    wrong = one_result("net_gain", net * 1.1 if abs(net) > 100 else net + 500)
    rep = verify_evidence_values(wrong, m)
    assert rep["valid"] is False and rep["mismatches"]
    assert wrong[0]["evidence"][0]["value_status"] == "mismatch"


# 5. 正常精度差异（在合理容差内）→ verified
def test_normal_precision_difference_verified():
    m = demo_metrics()
    theory = m["economics"]["theory_mwh_day"]
    # MWh 容差 0.05：一位小数舍入差异应通过
    r1 = one_result("theory_mwh_day", round(theory, 1))
    assert verify_evidence_values(r1, m)["valid"] is True
    assert r1[0]["evidence"][0]["value_status"] == "verified"
    # 完全相等自然通过
    r2 = one_result("theory_mwh_day", theory)
    assert verify_evidence_values(r2, m)["valid"] is True
