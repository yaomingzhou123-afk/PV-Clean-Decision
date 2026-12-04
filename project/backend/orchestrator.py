import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path

import agents
import llm
from agent_team import AGENT_TEAM_META, finalize_decision, run_team, to_speak_event
from data_sources import provenance as provenance_mod
from data_sources.health import update_health as ds_update_health
from mcp_client import MCPClient
from weather import fetch_context, demo_context
from pv_model import compute_metrics

logger = logging.getLogger("pv.orchestrator")

MCP_ENABLED = os.getenv("MCP_ENABLED", "1") == "1"

CONFIG_PATH = Path(__file__).parent / "data" / "pv_config.json"

AGENT_INPUT_KEYS = {
    "weather": ["weather", "decision"],
    "soiling": ["soiling"],
    "economics": ["economics", "decision"],
    "ops": ["decision", "weather", "economics", "soiling"],
}


def load_config(overrides: dict | None = None) -> dict:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    overrides = overrides or {}
    for key in ("capacity_mw", "days_since_clean", "price_per_kwh", "cleaning_cost"):
        value = overrides.get(key)
        if value is None:
            continue
        if key == "capacity_mw":
            config["site"]["capacity_mw"] = float(value)
        elif key == "days_since_clean":
            config["site"]["days_since_clean"] = int(value)
        elif key == "price_per_kwh":
            config["economics"]["price_per_kwh"] = float(value)
        elif key == "cleaning_cost":
            config["economics"]["cleaning_cost"] = float(value)
    config["scenario"] = overrides.get("scenario", "demo")
    # V4.0 区域参数包：region_profile 指定时加载对应区域配置（三层复用 L1 参数层）
    region_profile_id = overrides.get("region_profile")
    if region_profile_id:
        from region_profile import load_config_with_profile

        config = load_config_with_profile(region_profile_id, base_config=config)
        # 重新应用用户显式覆盖（用户输入优先级高于区域包默认值）
        for key in ("capacity_mw", "days_since_clean", "price_per_kwh", "cleaning_cost"):
            value = overrides.get(key)
            if value is None:
                continue
            if key == "capacity_mw":
                config["site"]["capacity_mw"] = float(value)
            elif key == "days_since_clean":
                config["site"]["days_since_clean"] = int(value)
            elif key == "price_per_kwh":
                config["economics"]["price_per_kwh"] = float(value)
            elif key == "cleaning_cost":
                config["economics"]["cleaning_cost"] = float(value)
    # V4.0 视觉链路：vision_report 指定时注入无人机巡检视频报告
    vision_report = overrides.get("vision_report")
    if vision_report is not None:
        if not isinstance(vision_report, str) or not vision_report.strip():
            raise ValueError("vision_report 必须是非空字符串（'demo' 或报告文件路径）")
        config["vision_report"] = vision_report
    # 水资源成本：可选的总水量上限（吨），在预算内按收益/耗水优化出单
    water_budget = overrides.get("water_budget_tons")
    if water_budget is not None:
        water = config.get("water")
        if not isinstance(water, dict):
            water = {}
        water.setdefault("price_per_ton", 30)
        water.setdefault("transport_cost_per_ton", 40)
        water.setdefault("constraint_level", "high")
        water["budget_tons"] = float(water_budget)
        config["water"] = water
    return config


def envelope(kind: str, **payload) -> dict:
    return {"type": kind, "ts": round(time.time(), 3), **payload}


def _agent_input_event(agent: str, metrics: dict) -> dict:
    keys = AGENT_INPUT_KEYS.get(agent, [])
    return envelope("agent_input", agent=agent, input={k: metrics.get(k) for k in keys})


# ---------------------------------------------------------------------------
# P2B-H1：LLM 摘要事实约束——确定性事实摘要 + LLM 解释数值核对
# ---------------------------------------------------------------------------

_SUMMARY_UNIT_RE = re.compile(r"(-?\d[\d,]*(?:\.\d+)?)\s*(%|MWh|kWh/m²|kWh/kWp|kWh|mm|m/s|元|μg/m³)?")
_SUMMARY_STRONG_UNITS = {"%", "MWh", "kWh/m²", "kWh/kWp", "kWh", "mm", "m/s", "元", "μg/m³"}


def _canonical_numbers(metrics: dict) -> dict:
    e = metrics.get("economics") or {}
    s = metrics.get("soiling") or {}
    w = metrics.get("weather") or {}
    site = metrics.get("site") or {}
    fields = {
        "theory_mwh_day": e.get("theory_mwh_day"),
        "recoverable_mwh_day": e.get("recoverable_mwh_day"),
        "horizon_revenue": e.get("horizon_revenue"),
        "cleaning_cost": e.get("cleaning_cost"),
        "downtime_loss": e.get("downtime_loss"),
        "net_gain": e.get("net_gain"),
        "payback_days": e.get("payback_days"),
        "scope_ratio": e.get("scope_ratio"),
        "loss_pct": s.get("loss_pct"),
        "pm10": s.get("pm10"),
        "pm2_5": s.get("pm2_5"),
        "rain_next48": w.get("rain_next48"),
        "wind_max": w.get("wind_max"),
        "avg_irradiance": w.get("avg_irradiance"),
        "horizon_days": e.get("horizon_days"),
        "capacity_mw": site.get("capacity_mw"),
    }
    return {k: float(v) for k, v in fields.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def _summary_num_matches(value: float, allowed: list) -> bool:
    for a in allowed:
        if abs(value - a) <= max(0.5, abs(a) * 0.02):
            return True
        if round(value) == round(a):
            return True
    return False


def build_fact_summary(metrics: dict) -> str:
    """确定性模板摘要：关键数值全部取自 canonical metrics / final decision，是唯一可信摘要来源。"""
    d = metrics.get("decision") or {}
    e = metrics.get("economics") or {}
    s = metrics.get("soiling") or {}
    w = metrics.get("weather") or {}

    def g(v, unit=""):
        return "--" if v is None else (f"{v:g}{unit}" if isinstance(v, (int, float)) else f"{v}{unit}")

    src = "PVGIS 历史均值" if e.get("theoretical_source") == "pvgis" else "预报降级公式（估算）"
    parts = [f"决策 {d.get('action', '--')}"]
    if d.get("reason"):
        parts.append(str(d["reason"]))
    if e.get("theory_mwh_day") is not None:
        parts.append(f"理论日发电量 {g(e['theory_mwh_day'], ' MWh')}（{src}）")
    if s.get("loss_pct") is not None:
        parts.append(f"估算污损损失 {g(s['loss_pct'], '%')}（模型估算，非实测）")
    if e.get("net_gain") is not None:
        parts.append(f"评估期净收益 {g(e['net_gain'], ' 元')}")
    if w.get("rain_next48") is not None and w.get("wind_max") is not None:
        parts.append(f"未来48h降水 {g(w['rain_next48'], ' mm')}、最大风速 {g(w['wind_max'], ' m/s')}")
    if d.get("window"):
        parts.append(f"执行窗口 {d['window']}")
    return "；".join(parts) + "。"


def sanitize_ai_explanation(text: str | None, metrics: dict) -> dict:
    """核对 LLM 解释文本中的关键数值：无法与 canonical metrics 对上的一律判为未核实。

    返回 {text, verified, discarded, reason}；discarded=True 时 text=None（不得作为事实展示）。
    """
    if not text or not str(text).strip():
        return {"text": None, "verified": False, "discarded": False, "reason": "empty"}
    allowed = list(_canonical_numbers(metrics).values())
    unchecked = []
    for m in _SUMMARY_UNIT_RE.finditer(str(text)):
        raw, unit = m.group(1), m.group(2)
        try:
            val = float(raw.replace(",", ""))
        except ValueError:
            continue
        strong = unit in _SUMMARY_STRONG_UNITS
        is_year = (1900 <= val <= 2100) and not strong
        checked = strong or (abs(val) >= 50 and not is_year)
        if not checked:
            continue
        if not _summary_num_matches(val, allowed):
            unchecked.append(val)
    if unchecked:
        return {
            "text": None,
            "verified": False,
            "discarded": True,
            "reason": "包含无法核对/与 metrics 不一致的数值：" + ", ".join(str(x) for x in sorted(set(unchecked))[:5]),
        }
    return {"text": str(text).strip(), "verified": True, "discarded": False, "reason": "ok"}


_SPEAK_REF_SPEC = {
    "weather": {"data_types": ["weather_forecast"]},
    "soiling": {"data_types": ["air_quality_forecast"], "derived": ["soiling.loss_ratio"]},
    "economics": {"derived": ["economics.net_gain", "economics.theory_mwh_day"], "params": ["PARAM-price_per_kwh", "PARAM-cleaning_cost"]},
    "ops": {"data_types": ["weather_forecast"]},
    "arbiter": {"derived": ["soiling.loss_ratio", "economics.net_gain"]},
}


def _speak_evidence_refs(metrics: dict, agent: str | None) -> list:
    """M2：为第二轮 agent_speak 意见生成可追溯的 provenance 引用（真实存在的对象）。"""
    spec = _SPEAK_REF_SPEC.get(agent)
    if not spec:
        return []
    prov = metrics.get("provenance") or {}
    refs: list = []
    for dt in spec.get("data_types", []):
        sid = next((s.get("source_id") for s in (prov.get("sources") or []) if s.get("data_type") == dt and s.get("source_id")), None)
        if sid:
            refs.append(sid)
    fields = {d.get("field") for d in (prov.get("derived") or [])}
    for f in spec.get("derived", []):
        if f in fields:
            refs.append(f"provenance.derived:{f}")
    params = prov.get("params") or {}
    for p in spec.get("params", []):
        if p in params:
            refs.append(p)
    return refs


def _enrich_speak(evt: dict, metrics: dict) -> dict:
    if isinstance(evt, dict) and evt.get("type") == "agent_speak":
        refs = _speak_evidence_refs(metrics, evt.get("agent"))
        if refs:
            evt["evidence_refs"] = refs
    return evt


async def stream_decision(overrides: dict | None = None):
    config = load_config(overrides)
    trace_id = provenance_mod.new_trace_id()
    yield envelope(
        "session_start",
        trace_id=trace_id,
        site=config["site"],
        economics=config["economics"],
        agents=[{"id": k, "name": v["name"], "goal": v["goal"]} for k, v in AGENT_TEAM_META.items()],
        mode=llm.mode(),
    )

    mcp = None
    if MCP_ENABLED:
        try:
            mcp = MCPClient()
            init = await asyncio.to_thread(mcp.initialize)
            tools = await asyncio.to_thread(mcp.list_tools)
            yield envelope(
                "mcp_ready",
                server=(init.get("serverInfo") or {}).get("name"),
                protocol=init.get("protocolVersion"),
                tools=[t["name"] for t in tools],
            )
        except Exception as e:
            if mcp:
                try:
                    await asyncio.to_thread(mcp.close)
                except Exception:
                    logger.exception("关闭失败的 MCP 子进程时出错")
                mcp = None
            logger.warning("MCP 初始化失败，回退进程内直连：%s: %s", type(e).__name__, e)
            yield envelope("mcp_error", message=f"{type(e).__name__}: {e}")

    try:
        if mcp:
            t0 = time.time()
            context = await asyncio.to_thread(
                mcp.call_tool,
                "get_site_data",
                {
                    "lat": config["site"]["lat"],
                    "lng": config["site"]["lng"],
                    "loss_pct": config["economics"].get("pvgis_loss_pct", 10.0),
                    "mode": config.get("scenario", "demo"),
                },
            )
            for r in context.get("data_source_records", []):
                ds_update_health(
                    r["source"],
                    status="ok" if r.get("status") in ("ok", "cached") else "error",
                    error=r.get("error_message"),
                    data_kind=r.get("data_kind"),
                    is_cached=r.get("is_cached", False),
                )
            yield envelope(
                "mcp_tool_call",
                tool="get_site_data",
                ok=True,
                elapsed_ms=round((time.time() - t0) * 1000, 1),
            )
        else:
            context = demo_context() if config.get("scenario") == "demo" else await fetch_context(
                config["site"]["lat"],
                config["site"]["lng"],
                loss_pct=config["economics"].get("pvgis_loss_pct", 10.0),
            )

        if isinstance(context, dict):
            context["trace_id"] = trace_id
        if mcp:
            t0 = time.time()
            metrics = await asyncio.to_thread(
                mcp.call_tool, "calc_economics", {"config": config, "context": context}
            )
            yield envelope(
                "mcp_tool_call",
                tool="calc_economics",
                ok=True,
                elapsed_ms=round((time.time() - t0) * 1000, 1),
            )
        else:
            metrics = compute_metrics(config, context)
    except Exception as e:
        logger.exception("决策主链路执行失败")
        yield envelope(
            "pipeline_error",
            message=f"{type(e).__name__}: {e}",
            hint="数据获取或计算失败，请检查数据源状态后重试",
        )
        return
    finally:
        if mcp:
            await asyncio.to_thread(mcp.close)
            mcp = None

    # V4.0 视觉链路注入：config.vision_report 指定时，把无人机巡检视频解析结果
    # 写入 metrics["vision"] + metrics["method_plan"]，Agent 团队自动切换为九 Agent 序列。
    # 报告缺失/损坏 → available=False 显式降级，链路回到七 Agent（绝不静默失败）。
    if config.get("vision_report"):
        from vision_module import attach_vision

        try:
            attach_vision(metrics, config, config["vision_report"])
        except Exception as e:
            logger.warning("视觉数据注入失败，降级为七 Agent 序列：%s: %s", type(e).__name__, e)
            metrics["vision"] = {"available": False, "estimate_type": "vision_unavailable", "reason": f"{type(e).__name__}: {e}"}
        if metrics.get("vision", {}).get("available"):
            yield envelope(
                "vision_loaded",
                trace_id=trace_id,
                vision={
                    "source": metrics["vision"].get("source"),
                    "is_simulated": metrics["vision"].get("is_simulated"),
                    "total_detections": metrics["vision"].get("total_detections"),
                    "per_class": metrics["vision"].get("per_class"),
                    "heavy_zone_ids": metrics["vision"].get("heavy_zone_ids"),
                    "cross_check": metrics["vision"].get("cross_check"),
                },
                method_plan=metrics.get("method_plan"),
            )

    yield envelope(
        "data_loaded",
        weather=metrics["weather"],
        air=metrics["soiling"],
        data_quality=metrics["data_quality"],
    )
    yield envelope("decision_snapshot", metrics=metrics, trace_id=trace_id)

    # P0-1 修复：数据不足时在 Agent 团队执行前短路，
    # 避免 Agent 把 None 当 0 输出"具备作业窗口/损失 None%"等误导结论
    if metrics["decision"]["action"] == "insufficient_data":
        logger.warning("数据不足，决策短路：%s", metrics["decision"]["reason"])
        yield envelope("round_start", round=1)
        yield agents.speak(
            "critic",
            "object",
            f"数据不足，无法启动协商：{metrics['decision']['reason']}",
            refs=metrics["decision"].get("data_insufficient", []),
            confidence=0.95,
        )
        yield envelope(
            "final",
            metrics=metrics,
            forced=False,
            mode=llm.mode(),
            summary="数据不足，暂时无法判断；请检查数据源状态后重试。",
        )
        return

    await asyncio.sleep(0.4)

    # V3.0-5：七个 Agent 真实执行（含 Critic 与 Decision），LLM 仅增强 Critic 且失败自动跳过
    team = await run_team(metrics, config)
    metrics = team["metrics"]
    yield envelope("round_start", round=1)
    for res in team["agent_results"]:
        meta = AGENT_TEAM_META.get(res["agent_name"], {})
        yield envelope(
            "agent_result",
            trace_id=trace_id,
            agent=res["agent_name"],
            role=res.get("role") or meta.get("name"),
            goal=res.get("goal") or meta.get("goal"),
            result={
                "agent_name": res["agent_name"],
                "status": res["status"],
                "conclusion": res["conclusion"],
                "evidence": res["evidence"],
                "data_sources": res["data_sources"],
                "assumptions": res["assumptions"],
                "uncertainties": res["uncertainties"],
                "recommendation": res["recommendation"],
                "confidence_type": res["confidence_type"],
                "confidence": res.get("confidence"),
                "veto_type": res.get("veto_type"),
                "inputs_read": res.get("inputs_read"),
                "evidence_refs": res.get("evidence_refs"),
            },
        )
        yield to_speak_event(res)
        await asyncio.sleep(0.35)

    if team["critic_issues"]:
        yield envelope("critic_issues", issues=team["critic_issues"])
    yield envelope(
        "agent_decision",
        trace_id=trace_id,
        final_action=team["final_action"],
        veto_applied=team["veto_applied"],
        llm_enhanced=team["llm_enhanced"],
        decision_trace=team["decision_trace"],
    )
    # 第一轮 Decision Agent 调整过决策时，metrics 已同步写回，
    # 补发快照保证前端 KPI/结论与 agent_decision 事件一致
    if metrics["decision"].get("agent_adjusted"):
        yield envelope("decision_snapshot", metrics=metrics, trace_id=trace_id)

    # 第二轮：旧协商层（可视化 + 仲裁）。若 Safety Agent 已否决，直接输出否决结论，不再进入仲裁。
    forced = False
    safety_result = next((r for r in team["agent_results"] if r["agent_name"] == "safety"), None)
    if safety_result and safety_result.get("recommendation") == "veto":
        yield envelope("round_start", round=2)
        yield agents.speak(
            "critic",
            "support",
            f"安全否决生效（{safety_result.get('veto_type')}），最终决策 {team['final_action']}；"
            "安全约束优先级高于经济收益，不进入经济仲裁。",
            refs=["safety_veto"],
            confidence=0.95,
        )
        await asyncio.sleep(0.3)
    else:
        opinions: list[dict] = []
        yield envelope("round_start", round=2)
        for fn, agent_id in (
            (agents.weather_opinion, "weather"),
            (agents.soiling_opinion, "soiling"),
            (agents.economics_opinion, "economics"),
            (agents.ops_opinion, "ops"),
        ):
            yield _agent_input_event(agent_id, metrics)
            event = fn(metrics, config)
            opinions.append(event)
            yield _enrich_speak(event, metrics)
            await asyncio.sleep(0.45)

        passed, critic_evt = agents.critic_judge(metrics, opinions)
        yield critic_evt
        await asyncio.sleep(0.35)

        if not passed and metrics["decision"].get("interval_block"):
            passed = True
            yield agents.speak(
                "critic",
                "support",
                f"距上次清洗不足最小间隔（{metrics['decision']['min_clean_interval_days']} 天），设备与成本约束优先，维持暂不清洗；建议间隔满足后再评估。",
                refs=[f"最小间隔 {metrics['decision']['min_clean_interval_days']} 天"],
                confidence=0.9,
            )
            await asyncio.sleep(0.3)

        if not passed:
            blockers = {o["agent"] for o in opinions if o["stance"] == "object"}
            if "weather" in blockers:
                metrics = agents.defer_plan(metrics, config)
            elif "economics" in blockers or "soiling" in blockers:
                arb_evt = agents.arbitrate(metrics, config)
                yield _enrich_speak(arb_evt, metrics)
                await asyncio.sleep(0.4)
                metrics = agents.apply_partial(metrics, config)
            # 终审关卡：第二轮修订（defer/分区清洗）必须重新执行最终安全校验
            # 与 Critic 高危审查，不得绕过第一轮安全否决与高危结论
            finalized = finalize_decision(
                metrics,
                config,
                agent_results=team["agent_results"],
                veto_applied=team["veto_applied"],
                llm_enhanced=team["llm_enhanced"],
                decision_trace=team["decision_trace"],
                first_round_action=team["final_action"],
                revision_attempted=True,
            )
            yield envelope("decision_snapshot", metrics=metrics, trace_id=trace_id)
            # P0-7 修复：第二轮修订决策后，补发 agent_decision 更新事件，
            # 保证前端/报告与最终 metrics 一致（事件值取自终审合并器，与 final 同源）
            yield envelope(
                "agent_decision",
                trace_id=trace_id,
                final_action=finalized["final_action"],
                veto_applied=finalized["veto_applied"],
                llm_enhanced=team["llm_enhanced"],
                decision_trace=finalized["decision_trace"],
                second_round_revision=True,
                final_gate=finalized["gate_reasons"] or None,
            )
            yield envelope("round_start", round=3)
            await asyncio.sleep(0.3)

            opinions2 = []
            if metrics["decision"]["action"] == "defer":
                yield _agent_input_event("ops", metrics)
                op = agents.ops_opinion(metrics, config)
                opinions2.append(op)
                yield _enrich_speak(op, metrics)
                await asyncio.sleep(0.4)
                passed, critic_evt = agents.critic_defer_review(metrics, config)
                yield critic_evt
                forced = not passed
            else:
                for fn, agent_id in (
                    (agents.weather_opinion, "weather"),
                    (agents.economics_opinion, "economics"),
                    (agents.ops_opinion, "ops"),
                ):
                    yield _agent_input_event(agent_id, metrics)
                    event = fn(metrics, config)
                    opinions2.append(event)
                    yield _enrich_speak(event, metrics)
                    await asyncio.sleep(0.4)
                passed, critic_evt = agents.critic_judge(metrics, opinions2)
                yield critic_evt
                forced = not passed
            await asyncio.sleep(0.3)

    # 唯一终审收口：所有路径（安全否决短路 / 无修订 / 第二轮修订）统一过
    # finalize_decision。agent_execution.first_round_action 保留第一轮 Decision
    # Agent 裁决；final_action 由合并器写回，与 metrics.decision.action 同源一致
    if metrics.get("agent_execution"):
        metrics["agent_execution"]["first_round_action"] = team["final_action"]
    finalized = finalize_decision(
        metrics,
        config,
        agent_results=team["agent_results"],
        veto_applied=team["veto_applied"],
        llm_enhanced=team["llm_enhanced"],
        decision_trace=team["decision_trace"],
        first_round_action=team["final_action"],
    )
    if finalized["gate_reasons"]:
        # 终审阻断时（如修订后的 clean 被安全/高危复查降级），补发快照与
        # 决策事件，保证前端所有模块与最终业务数据一致
        yield envelope("decision_snapshot", metrics=metrics, trace_id=trace_id)
        yield envelope(
            "agent_decision",
            trace_id=trace_id,
            final_action=finalized["final_action"],
            veto_applied=finalized["veto_applied"],
            llm_enhanced=team["llm_enhanced"],
            decision_trace=finalized["decision_trace"],
            final_gate=finalized["gate_reasons"],
        )

    logger.info(
        "决策完成：action=%s net_gain=%s quality=%s forced=%s",
        metrics["decision"].get("action"),
        (metrics.get("economics") or {}).get("net_gain"),
        (metrics.get("data_quality") or {}).get("overall_quality"),
        forced,
    )
    fact_summary = build_fact_summary(metrics)
    ai_text = None
    try:
        ai_text = await llm.chat(
            "你是光伏电站运维决策助手。仅用不超过 80 字补充解释性判断，语气专业克制；"
            "禁止复述或编造任何具体数值（发电量、收益、天气、成本等），所有数值以结构化决策摘要为准。",
            f"决策动作：{metrics['decision'].get('action')}\n决策依据：{metrics['decision'].get('reason')}",
            temperature=0.3,
        )
    except Exception:
        ai_text = None
    checked = sanitize_ai_explanation(ai_text, metrics)
    ai_explanation = checked["text"]
    summary_meta = {
        "ai_generated": ai_explanation is not None,
        "ai_numbers_verified": checked["verified"],
        "ai_discarded": checked["discarded"],
    }
    if checked["discarded"]:
        summary_meta["ai_discarded_reason"] = checked["reason"]
    yield envelope(
        "final",
        trace_id=trace_id,
        metrics=metrics,
        forced=forced,
        mode=llm.mode(),
        summary=fact_summary,
        ai_explanation=ai_explanation,
        summary_meta=summary_meta,
    )