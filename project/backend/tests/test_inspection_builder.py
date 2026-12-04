"""inspection_builder 测试：demo 报告结构与后端视觉链路的兼容性。"""

from inspection_builder import build_report
from orchestrator import load_config
from pv_model import compute_metrics
from vision_module import build_vision_metrics
from weather import demo_context


def test_demo_report_structure():
    report = build_report(None, engine="demo")
    assert report["is_simulated"] is True
    assert report["video_width"] == 1280
    assert report["video_height"] == 720
    assert report["frames_processed"] >= 1
    assert len(report["detections"]) > 0
    assert set(report["per_class"]) <= {"dust", "bird_droppings"}
    assert all(len(d["xyxy"]) == 4 for d in report["detections"])


def test_demo_report_compatible_with_vision_module():
    config = load_config({"region_profile": "xinjiang_dust"})
    metrics = compute_metrics(config, demo_context())
    vision = build_vision_metrics(build_report(None, engine="demo"), config, metrics.get("soiling") or {})
    assert vision["available"] is True
    assert len(vision["zones"]) == 9

def test_build_report_missing_source_raises():
    try:
        build_report("/path/does/not/exist.mp4", engine="onnx", model_path=None)
    except FileNotFoundError:
        return
    raise AssertionError("不存在的输入应抛 FileNotFoundError")