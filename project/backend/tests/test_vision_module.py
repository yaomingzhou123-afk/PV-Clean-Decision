"""视觉模块（vision_module）测试：报告解析、分区聚合、交叉校验、降级。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json

import pytest

from vision_module import (
    attach_vision,
    build_vision_metrics,
    cross_check_soiling,
    demo_vision_report,
    load_report,
    parse_report,
)

CONFIG = json.loads((Path(__file__).resolve().parents[1] / "data" / "pv_config.json").read_text(encoding="utf-8"))


def test_demo_report_is_simulated_and_has_detections():
    report = demo_vision_report()
    assert report["is_simulated"] is True
    assert isinstance(report["detections"], list)
    assert report["total_detections"] == len(report["detections"])
    assert report["per_class"]["dust"] > 0
    assert report["per_class"]["bird_droppings"] > 0


def test_parse_report_aggregates_nine_zones():
    parsed = parse_report(demo_vision_report())
    assert len(parsed["zones"]) == 9
    for zone in parsed["zones"]:
        assert zone["zone_id"].startswith("Z")
        assert zone["area_ratio"] == pytest.approx(1 / 9, abs=1e-6)
        assert zone["severity"] >= 0
        assert zone["severity"] <= 1
        assert zone["severity_level"] in ("clean", "light", "medium", "heavy")
    # 检测总数守恒：分区计数之和 = 报告总数
    assert parsed["total_detections"] == demo_vision_report()["total_detections"]
    # demo 场景设计含重度区
    assert len(parsed["heavy_zone_ids"]) >= 1


def test_parse_report_severity_is_normalized():
    parsed = parse_report(demo_vision_report())
    severities = [z["severity"] for z in parsed["zones"]]
    assert max(severities) == pytest.approx(1.0, abs=1e-6)


def test_cross_check_consistent_when_both_significant():
    parsed = parse_report(demo_vision_report())
    soiling = {"loss_pct": 8.0}
    cross = cross_check_soiling(parsed, soiling, CONFIG)
    assert cross["conflict"] is False
    assert cross["conflict_type"] == "consistent"


def test_cross_check_conflict_when_vision_empty_but_soiling_high():
    empty_parsed = parse_report({"detections": [], "frames_processed": 10})
    cross = cross_check_soiling(empty_parsed, {"loss_pct": 9.0}, CONFIG)
    assert cross["conflict"] is True
    assert cross["conflict_type"] == "data_conflict"
    assert "视觉巡检未发现" in cross["reason"]


def test_cross_check_conflict_when_vision_heavy_but_soiling_low():
    parsed = parse_report(demo_vision_report())
    cross = cross_check_soiling(parsed, {"loss_pct": 2.0}, CONFIG)
    assert cross["conflict"] is True


def test_build_vision_metrics_honest_labels():
    metrics = build_vision_metrics(demo_vision_report(), CONFIG, {"loss_pct": 8.0})
    assert metrics["available"] is True
    assert metrics["estimate_type"] == "vision_estimate"
    assert metrics["is_simulated"] is True
    assert metrics["source"] == "uav_video_vision"
    assert "vision_estimate" in metrics["limitations"][0]
    assert "assumptions" in metrics


def test_attach_vision_none_ref_keeps_metrics_clean():
    metrics = {"soiling": {"loss_pct": 8.0}}
    result = attach_vision(metrics, CONFIG, None)
    assert "vision" not in result


def test_attach_vision_demo_attaches_method_plan():
    metrics = {
        "soiling": {"loss_pct": 8.0},
        "economics": {"recoverable_mwh_day": 2.5},
    }
    result = attach_vision(metrics, CONFIG, "demo")
    assert result["vision"]["available"] is True
    assert result["method_plan"]["available"] is True
    assert "zones_planned" in result["method_plan"]


def test_attach_vision_bad_path_degrades_explicitly():
    metrics = {"soiling": {"loss_pct": 8.0}}
    result = attach_vision(metrics, CONFIG, "/not/exist/report.json")
    assert result["vision"]["available"] is False
    assert "不存在" in result["vision"]["reason"] or "失败" in result["vision"]["reason"]


def test_load_report_rejects_invalid_json(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_report(str(bad))
    struct = tmp_path / "struct.json"
    struct.write_text(json.dumps({"foo": 1}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_report(str(struct))


def test_parse_report_ignores_unknown_class():
    report = demo_vision_report()
    known_total = report["total_detections"]
    report["detections"].append({"frame": 5, "class": "alien", "confidence": 0.9, "xyxy": [10, 10, 50, 50]})
    parsed = parse_report(report)
    # 未知类别不进入分区统计（known_total 不受 alien 影响；列表多 1 条但未映射）
    assert "alien" not in parsed["per_class"]
    assert parsed["total_detections"] == known_total
    assert parsed["mapped_detections"] == known_total
    assert len(report["detections"]) == known_total + 1
