"""MCP analyze_video 工具测试：tools/list 注册、demo 调用、参数校验、降级错误。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json

from mcp_server import TOOLS, handle

CONFIG_PATH = Path(__file__).resolve().parents[1] / "data" / "pv_config.json"


def _call(name, args, req_id=9):
    resp = handle({"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": args}})
    assert resp is not None
    return resp


def _payload(resp):
    return json.loads(resp["result"]["content"][0]["text"])


def test_tools_list_contains_analyze_video():
    names = {t["name"] for t in TOOLS}
    assert "analyze_video" in names
    tool = next(t for t in TOOLS if t["name"] == "analyze_video")
    assert tool["inputSchema"]["type"] == "object"
    assert tool["description"]


def test_analyze_video_demo_returns_vision_block():
    resp = _call("analyze_video", {"report_source": "demo"})
    assert "error" not in resp
    data = _payload(resp)
    assert data["vision"]["available"] is True
    assert data["vision"]["estimate_type"] == "vision_estimate"
    assert data["vision"]["is_simulated"] is True
    assert len(data["vision"]["zones"]) == 9


def test_analyze_video_with_config_uses_profile_matrix():
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    from region_profile import load_config_with_profile

    cfg = load_config_with_profile("desert_scarcity", base_config=config)
    resp = _call("analyze_video", {"report_source": "demo", "config": cfg})
    data = _payload(resp)
    assert data["vision"]["available"] is True


def test_analyze_video_with_metrics_attaches_plan():
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    metrics = {"soiling": {"loss_pct": 8.0}, "economics": {"recoverable_mwh_day": 2.5}}
    resp = _call("analyze_video", {"report_source": "demo", "config": config, "metrics": metrics})
    data = _payload(resp)
    assert data["vision"]["available"] is True
    assert data["method_plan"]["available"] is True
    assert data["method_plan"]["totals"]["planned_zone_count"] >= 1


def test_analyze_video_missing_file_returns_invalid_params():
    resp = _call("analyze_video", {"report_source": "/not/exist/report.json"})
    assert "error" in resp
    assert resp["error"]["code"] == -32602
    assert "不存在" in resp["error"]["message"]


def test_analyze_video_rejects_empty_source():
    resp = _call("analyze_video", {"report_source": ""})
    assert "error" in resp
    assert "report_source" in resp["error"]["message"]


def test_analyze_video_rejects_bad_grid():
    resp = _call("analyze_video", {"report_source": "demo", "grid_rows": 99})
    assert "error" in resp
    assert "grid_rows" in resp["error"]["message"]


def test_analyze_video_rejects_non_string_source():
    resp = _call("analyze_video", {"report_source": 123})
    assert "error" in resp


def test_analyze_video_custom_grid():
    resp = _call("analyze_video", {"report_source": "demo", "grid_rows": 2, "grid_cols": 2})
    data = _payload(resp)
    assert len(data["vision"]["zones"]) == 4
    for zone in data["vision"]["zones"]:
        assert zone["area_ratio"] == 0.25
