# PV-Clean-Decision · 疆光 光伏电站沙尘清洗决策 Agent

华为智能体开发大赛参赛项目。面向光伏电站运维，基于**数据溯源 + 七 Agent 协作 + 唯一安全终审**，输出可解释、可追溯、安全的沙尘清洗决策（清洗 / 暂缓 / 延后 / 数据不足）。

> 完整说明见 [`readme/README.md`](readme/README.md)；交付清单见 [`DELIVERY_CHECKLIST.md`](DELIVERY_CHECKLIST.md)。

## 核心特性
- **七 Agent 协作**：天气 / 污损 / 发电性能 / 经济 / 安全 / 审查(Critic) / 决策。
- **安全优先、不可绕过**：Safety 否决 > Critic 高危 > 第二轮修订 > 规则决策，统一由 `finalize_decision` 收口；任何 Agent 或 LLM 都不能绕过安全否决产出不安全清洗。
- **数据证据链（P2A）**：数据来源/类型/时间/单位/状态、派生字段公式与参数台账、trace_id 贯穿、provenance 校验。
- **幻觉防护（P2B）**：关键数值来自 canonical metrics 的确定性摘要；LLM 仅补充解释且数值核对，不一致即丢弃；证据逐值核验（verified/mismatch/unverifiable）。
- **真实/预报/历史/模拟/用户输入严格区分**，前端明确标注。

## 快速开始
```bash
cd project
python3 -m pip install -r requirements.txt
# 可选：配置 LLM（不配置则纯规则引擎运行）
cp .env.example .env  # 按需填写 LLM_BASE_URL / LLM_API_KEY
bash run.sh           # 或：cd backend && python3 -m uvicorn main:app --host 0.0.0.0 --port 8001
```
浏览器访问 `http://localhost:8001/`（前端由后端同源托管）。

## 测试
```bash
cd project/backend
python3 -m pytest tests -q      # 预期 296 passed
```

## 目录
- `project/backend` 后端（FastAPI + 七 Agent + pv_model + data_sources + 证据链 + 测试）
- `project/frontend/index.html` 单页前端（SSE 实时决策）
- `project/docs` 架构/算法/API/数据源/模拟实验室文档
- `readme/` 完整 README；`ppt/` 答辩材料；`video/` 演示视频；`codearts_proof/` 开发记录；`review/` 审查材料

## 数据来源与限制
天气/空气质量使用 Open-Meteo（免 Key），历史辐照使用 PVGIS；均带超时/重试/缓存与降级。网络不可用时降级为模拟数据并**显式标注**，绝不冒充真实实测。详见 `readme/README.md` 与 `project/docs/DATA_SOURCES.md`。
