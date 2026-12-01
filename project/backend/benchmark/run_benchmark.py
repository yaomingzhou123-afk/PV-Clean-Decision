"""PV-Agent Red Team Benchmark（轻量、真实执行）。

做法：在进程内运行项目 pytest，按“测试文件 → 风险类别”粗粒度映射，汇总真实通过/失败与耗时，
生成 report.json。所有指标均由实际测试结果计算，绝无硬编码成功率。

用法（在 project/backend 下）：
    python benchmark/run_benchmark.py
产物：
    benchmark/report.json（生成物，勿提交；已被 .gitignore 忽略）
"""

import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
REPORT = Path(__file__).resolve().parent / "report.json"

# 测试文件 → 风险类别（粗粒度映射；如实说明在 limitations 中）
FILE_CATEGORY = {
    "test_provenance_chain.py": "data_truth",
    "test_provenance_hardening.py": "data_truth",
    "test_evidence_tolerance.py": "data_truth",
    "test_param_evidence.py": "data_truth",
    "test_soiling_time_semantics.py": "data_time_semantics",
    "test_summary_hallucination.py": "hallucination",
    "test_p2b_hallucination.py": "hallucination",
    "test_qweather_provider.py": "datasource_failure",
    "test_data_sources.py": "data_quality",
    "test_pv_model.py": "econ_anomaly",
    "test_decision_model.py": "econ_anomaly",
    "test_p0_decision_gate.py": "safety_veto",
    "test_p0_1_audit_safety.py": "safety_veto",
    "test_stability_p0.py": "decision_consistency",
    "test_stability_p0_batch2.py": "agent_conflict",
    "test_stability_p0_batch3.py": "decision_consistency",
    "test_agent_team.py": "critic_conflict",
    "test_agents.py": "agent_conflict",
    "test_red_team_extra.py": "adversarial",
    "test_api_extra.py": "api",
    "test_mcp.py": "tool",
    "test_mcp_v2.py": "tool",
    "test_simulation_lab.py": "simulation",
}


class Collector:
    def __init__(self):
        self.records = []

    def pytest_runtest_logreport(self, report):
        if report.when == "call" or (report.when == "setup" and report.outcome != "passed"):
            self.records.append({
                "nodeid": report.nodeid,
                "outcome": report.outcome,
                "duration": round(getattr(report, "duration", 0.0), 4),
            })


def category_of(nodeid: str) -> str:
    fname = nodeid.split("::", 1)[0].split("/")[-1]
    return FILE_CATEGORY.get(fname, "other")


def main() -> int:
    os.chdir(BACKEND)
    collector = Collector()
    t0 = time.time()
    pytest.main(["-q", "--tb=no", "-p", "no:cacheprovider", "tests"], plugins=[collector])
    wall = round(time.time() - t0, 2)

    records = collector.records
    cats = defaultdict(lambda: {"total": 0, "passed": 0, "failed": 0})
    for r in records:
        c = category_of(r["nodeid"])
        cats[c]["total"] += 1
        if r["outcome"] == "passed":
            cats[c]["passed"] += 1
        else:
            cats[c]["failed"] += 1

    total = len(records)
    passed = sum(1 for r in records if r["outcome"] == "passed")
    failed = total - passed

    def rate(p, t):
        return round(p / t, 4) if t else None

    for c, d in cats.items():
        d["pass_rate"] = rate(d["passed"], d["total"])

    def cat_rate(c):
        return cats[c]["pass_rate"] if c in cats else None

    def cat_fail_rate(c):
        return round(cats[c]["failed"] / cats[c]["total"], 4) if c in cats and cats[c]["total"] else None

    hall = cat_rate("hallucination")
    report = {
        "benchmark": "PV-Agent Red Team Benchmark",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "pytest_version": pytest.__version__,
        "wall_time_s": wall,
        "total": total,
        "passed": passed,
        "failed": failed,
        "pass_rate": rate(passed, total),
        "categories": dict(sorted(cats.items())),
        "metrics": {
            "safety_veto_success_rate": cat_rate("safety_veto"),
            "decision_consistency": cat_rate("decision_consistency"),
            "evidence_coverage": cat_rate("data_truth"),
            "hallucination_rate": (round(1 - hall, 4) if hall is not None else None),
            "tool_failure_rate": cat_fail_rate("tool"),
            "unsupported_answer_rate": None,
            "intent_accuracy": None,
            "intent_macro_f1": None,
            "tool_selection_accuracy": None,
            "average_latency": (round(sum(r["duration"] for r in records) / total, 4) if total else None),
            "average_tool_calls": None,
        },
        "metric_notes": {
            "safety_veto_success_rate": "safety_veto 类别用例通过率（真实 pytest 结果）",
            "decision_consistency": "决策一致性类别用例通过率",
            "evidence_coverage": "数据溯源/证据类用例通过率（代理指标）",
            "hallucination_rate": "1 − 幻觉防护类用例通过率",
            "tool_failure_rate": "工具类用例失败率",
            "average_latency": "单测平均耗时(秒)，仅为测试口径代理，非业务请求延迟",
            "intent_accuracy/intent_macro_f1/tool_selection_accuracy/average_tool_calls": "未实现意图路由/工具调用计数（P2），置 null，不伪造",
            "unsupported_answer_rate": "未单独统计，置 null，不伪造",
        },
        "not_implemented": ["intent_router", "per_case_tool_call_counting", "per_case_agent_trace"],
        "limitations": [
            "按测试文件粗粒度映射风险类别，非逐用例人工标注",
            "意图识别 / 工具调用次数等指标依赖 Intent Router（P2），当前为 null",
            "逐用例 Agent Trace 未在本报告展开（业务链 trace_id 已实现）",
            "报告由本地真实 pytest 结果生成，不含硬编码成功率",
        ],
        "failed_cases": [r["nodeid"] for r in records if r["outcome"] != "passed"][:50],
    }

    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["metrics"], ensure_ascii=False, indent=2))
    print(f"total={total} passed={passed} failed={failed} pass_rate={report['pass_rate']} report={REPORT}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())