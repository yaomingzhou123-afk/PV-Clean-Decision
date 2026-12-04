#!/usr/bin/env python3
"""把无人机视频/图片批量转换成 inspection_report.json（供 /api/vision/upload 使用）。

示例：
  python scripts/video_to_inspection_report.py --source uav.mp4 --engine demo
  python scripts/video_to_inspection_report.py --source uav.mp4 --engine onnx \
      --model models/pv_dust.onnx --sample-fps 1 --output inspection_report.json
  python scripts/video_to_inspection_report.py --source images/ --engine onnx --model models/pv_dust.onnx
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from inspection_builder import build_report  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="视频/图片 → inspection_report.json")
    parser.add_argument("--source", required=True, help="视频文件或图片目录")
    parser.add_argument("--output", default="inspection_report.json", help="输出 JSON 路径")
    parser.add_argument("--engine", default="demo", choices=["demo", "onnx", "ultralytics", "paddle"])
    parser.add_argument("--model", default=None, help="模型路径（onnx/ultralytics/paddle 时必填）")
    parser.add_argument("--sample-fps", type=float, default=1.0, help="视频抽帧频率")
    args = parser.parse_args()

    report = build_report(args.source, engine=args.engine, model_path=args.model, sample_fps=args.sample_fps)
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"已生成 {args.output}：frames={report['frames_processed']} "
        f"detections={len(report['detections'])} per_class={report['per_class']} "
        f"is_simulated={report['is_simulated']}"
    )


if __name__ == "__main__":
    main()