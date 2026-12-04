"""视觉巡检上传接口测试：现场照片（demo 推理）与 JSON 报告解析。"""

import json

import pytest
from fastapi.testclient import TestClient

import main as main_module

FORM = {
    "capacity_mw": "20",
    "days_since_clean": "20",
    "price_per_kwh": "0.25",
    "cleaning_cost": "4000",
    "scenario": "demo",
}


@pytest.fixture()
def client():
    with TestClient(main_module.app) as c:
        yield c


def test_upload_image_returns_vision_and_workorder(client):
    files = {"file": ("spot.jpg", b"\xff\xd8\xff\xe0fake-image-bytes", "image/jpeg")}
    resp = client.post("/api/vision/upload", files=files, data=FORM)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["input_kind"] == "image"
    assert body["vision"]["available"] is True
    assert body["vision"]["estimate_type"] == "vision_estimate"
    assert body["vision"]["is_simulated"] is True
    assert len(body["vision"]["zones"]) == 9
    assert body["method_plan"]["available"] is True


def test_upload_report_json_is_parsed(client):
    report = {
        "video": "demo.mp4",
        "model": "demo.pt",
        "video_width": 1280,
        "video_height": 720,
        "frames_processed": 30,
        "detections": [
            {"frame": 1, "time_sec": 0.04, "class": "dust", "confidence": 0.6, "xyxy": [10, 10, 50, 50]},
            {"frame": 5, "time_sec": 0.2, "class": "bird_droppings", "confidence": 0.7, "xyxy": [900, 500, 950, 540]},
        ],
        "per_class": {"dust": 1, "bird_droppings": 1},
    }
    files = {"file": ("inspection_report.json", json.dumps(report).encode("utf-8"), "application/json")}
    resp = client.post("/api/vision/upload", files=files, data=FORM)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["input_kind"] == "report"
    assert body["vision"]["available"] is True


def test_upload_empty_file_rejected(client):
    files = {"file": ("empty.jpg", b"", "image/jpeg")}
    resp = client.post("/api/vision/upload", files=files, data=FORM)
    assert resp.status_code == 400


def test_upload_requires_auth_when_enabled(client, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "1")
    files = {"file": ("spot.jpg", b"fake", "image/jpeg")}
    resp = client.post("/api/vision/upload", files=files, data=FORM)
    assert resp.status_code == 401