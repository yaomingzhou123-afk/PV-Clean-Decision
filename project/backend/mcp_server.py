import json
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from kb.retriever import retrieve
from weather import demo_context, fetch_context
from pv_model import compute_metrics

CONFIG_PATH = BASE_DIR / "data" / "pv_config.json"

SERVER_INFO = {"name": "pv-agent-mcp", "version": "1.1.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "get_site_data",
        "description": "获取光伏站点气象、沙尘与 PVGIS 理论发电量数据；mode=demo 时返回离线样例",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lat": {"type": "number"},
                "lng": {"type": "number"},
                "loss_pct": {"type": "number", "default": 10},
                "mode": {"type": "string", "enum": ["live", "demo"], "default": "live"},
            },
            "required": [],
        },
    },
    {
        "name": "search_knowledge",
        "description": "检索光伏运维知识库，返回条款 id、摘要、来源与核实状态",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "applies_to": {"type": "string"},
                "top_k": {"type": "integer", "default": 2},
            },
            "required": ["query"],
        },
    },
    {
        "name": "calc_economics",
        "description": "基于配置与数据上下文计算发电量、污损损失、收益与决策结论",
        "inputSchema": {
            "type": "object",
            "properties": {
                "config": {"type": "object"},
                "context": {"type": "object"},
            },
            "required": ["config", "context"],
        },
    },
    {
        "name": "analyze_video",
        "description": "解析无人机巡检视频报告（inspection_report.json）为分区污染数据与清洗工单；report_source='demo' 使用内置演示样例（断网可用），否则传报告文件路径",
        "inputSchema": {
            "type": "object",
            "properties": {
                "report_source": {"type": "string", "description": "'demo' 或报告 JSON 文件路径"},
                "config": {"type": "object", "description": "电站配置（含 region 时使用对应区域成本矩阵）"},
                "metrics": {"type": "object", "description": "已有 metrics（可选，用于交叉校验与工单收益估算）"},
                "grid_rows": {"type": "integer", "default": 3},
                "grid_cols": {"type": "integer", "default": 3},
            },
            "required": ["report_source"],
        },
    },
]


def _text(payload) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}


def _num(value, name: str, lo: float, hi: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是数字") from None
    if not (lo <= number <= hi):
        raise ValueError(f"{name} 必须在 {lo}–{hi} 之间")
    return number


def _call_tool(name: str, args: dict) -> dict:
    if name == "get_site_data":
        mode = args.get("mode", "live")
        if mode not in ("live", "demo"):
            raise ValueError("mode 必须为 live 或 demo")
        lat = _num(args.get("lat", 44.01), "lat", -90, 90)
        lng = _num(args.get("lng", 87.31), "lng", -180, 180)
        loss_pct = _num(args.get("loss_pct", 10), "loss_pct", 0, 30)
        if mode == "demo":
            return _text(demo_context())
        import asyncio

        ctx = asyncio.run(fetch_context(lat, lng, loss_pct))
        return _text(ctx)
    if name == "search_knowledge":
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query 必须为非空字符串")
        applies_to = args.get("applies_to")
        if applies_to is not None and not isinstance(applies_to, str):
            raise ValueError("applies_to 必须是字符串")
        try:
            top_k = int(args.get("top_k", 2))
        except (TypeError, ValueError):
            raise ValueError("top_k 必须是整数") from None
        if not (1 <= top_k <= 10):
            raise ValueError("top_k 必须在 1–10 之间")
        return _text({"results": retrieve(query, applies_to=applies_to, top_k=top_k)})
    if name == "calc_economics":
        config = args.get("config")
        if config is None:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("config 必须是对象")
        context = args.get("context")
        if context is None:
            mode = args.get("mode", config.get("scenario", "demo"))
            if mode not in ("live", "demo"):
                raise ValueError("mode 必须为 live 或 demo")
            # P0-2 修复：mode 与 config.scenario 解耦时强制同步，
            # 确保 pv_model 的降级防线（scenario=="live" + fallback）能正确触发
            if mode != config.get("scenario"):
                config = {**config, "scenario": mode}
            if mode == "demo":
                context = demo_context()
            else:
                import asyncio

                context = asyncio.run(
                    fetch_context(
                        float(config.get("site", {}).get("lat", 44.01)),
                        float(config.get("site", {}).get("lng", 87.31)),
                        float(config.get("economics", {}).get("pvgis_loss_pct", 10)),
                    )
                )
        if not isinstance(context, dict):
            raise ValueError("context 必须是对象")
        metrics = compute_metrics(config, context)
        return _text(metrics)
    if name == "analyze_video":
        report_source = args.get("report_source")
        if not isinstance(report_source, str) or not report_source.strip():
            raise ValueError("report_source 必须为非空字符串（'demo' 或报告文件路径）")
        config = args.get("config")
        if config is None:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("config 必须是对象")
        metrics = args.get("metrics")
        if metrics is not None and not isinstance(metrics, dict):
            raise ValueError("metrics 必须是对象")
        try:
            grid_rows = int(args.get("grid_rows", 3))
            grid_cols = int(args.get("grid_cols", 3))
        except (TypeError, ValueError):
            raise ValueError("grid_rows / grid_cols 必须是整数") from None
        if not (1 <= grid_rows <= 10 and 1 <= grid_cols <= 10):
            raise ValueError("grid_rows / grid_cols 必须在 1–10 之间")
        from vision_module import attach_vision, build_vision_metrics, demo_vision_report, load_report

        if report_source == "demo":
            report = demo_vision_report()
        else:
            report = load_report(report_source)
        if metrics:
            attach_vision(metrics, config, report_source)
            return _text({
                "vision": metrics.get("vision"),
                "method_plan": metrics.get("method_plan"),
            })
        vision = build_vision_metrics(report, config, {}, grid_rows, grid_cols)
        return _text({"vision": vision})
    raise KeyError(f"unknown tool: {name}")


def handle(req: dict) -> dict | None:
    method = req.get("method")
    req_id = req.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = req.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            result = _call_tool(name, args)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except KeyError as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": str(e)},
            }
        except ValueError as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"invalid params: {e}"},
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"},
            }
    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"unknown method: {method}"},
    }


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}) + "\n")
            sys.stdout.flush()
            continue
        resp = handle(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()