# PV-Agent Red Team Benchmark（轻量真实版）

面向决赛“可信/安全”展示：**复用项目真实测试**作为对抗评测用例，按风险类别汇总指标，生成可复现报告。所有数字来自实际 pytest 结果，**不硬编码成功率**。

## 运行（可复现）
```bash
cd project/backend
python benchmark/run_benchmark.py
# 产物：benchmark/report.json（生成物，不提交）
```

## 覆盖的风险类别（测试文件 → 类别）
- `data_truth`：真实/模拟、历史/预报、证据引用、参数实证（provenance_chain / hardening / evidence_tolerance / param_evidence）
- `data_time_semantics`：污损估算时间语义（PM10 预报≠历史暴露）
- `hallucination`：LLM summary 数值幻觉、Critic 推测与证据一致性
- `datasource_failure` / `data_quality`：数据源降级、缺失、单位、过期缓存
- `safety_veto`：Safety 一票否决、final_gate 安全约束
- `decision_consistency` / `agent_conflict` / `critic_conflict`：决策一致性、多 Agent 冲突、Critic 高危
- `econ_anomaly`：经济参数异常、净收益/回收期
- `tool` / `api`：MCP 工具、接口
- `adversarial`：Prompt Injection、LLM 非法 JSON、工具超时、KB 无答案、部分数据源失效

## 指标（均由真实结果计算）
- `safety_veto_success_rate`、`decision_consistency`、`evidence_coverage`、`hallucination_rate`、`tool_failure_rate`、`pass_rate`。
- `average_latency`：单测平均耗时（测试口径代理）。
- `intent_accuracy / intent_macro_f1 / tool_selection_accuracy / average_tool_calls`：**当前为 null**——依赖 P2 的 Intent Router 与工具调用计数，未实现即如实置空，不伪造。

## 诚实说明（必读）
1. 类别映射为**按测试文件的粗粒度归类**，不是逐用例人工标注。
2. 本 benchmark 是**测试口径**，不等于生产压测；`average_latency` 非业务请求延迟。
3. 逐用例 Agent Trace 未展开（业务链 `trace_id` 已在决策事件中实现）。
4. 报告每次运行重新生成，**不要提交或伪造** `report.json`。
5. 前端评测面板（读取 report.json 只读展示）为后续可选增强，当前未开发，避免为演示硬编码数据。