"""公开实测数据标定（Andasol-3, DOI 10.5281/zenodo.7061913）专项测试。

验证：标定可复现（重算与报告一致）、样本量真实、参数台账含实证对照字段、
默认参数不被替换（诚实原则）、相关文档存在。
"""

import json
from pathlib import Path

from data_sources.calibration import REPORT_PATH, calibrate
from pv_model import compute_metrics
from weather import demo_context

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
DOC_PATH = Path(__file__).parent.parent.parent / "docs" / "PARAM_EVIDENCE.md"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def test_calibration_reproducible():
    live = calibrate()
    saved = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    assert live["samples"]["total"] == saved["samples"]["total"]
    assert live["soiling_rate_pct_per_day"]["adopted"] == saved["soiling_rate_pct_per_day"]["adopted"]
    assert live["cleaning"]["recovery_efficiency"] == saved["cleaning"]["recovery_efficiency"]


def test_calibration_samples_real():
    r = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    assert r["samples"]["total"] == 1891
    assert 0 < r["samples"]["days_min"] < 5
    assert r["samples"]["days_max"] > 100
    assert 60 < r["samples"]["gloss_min"] < 105
    assert r["source"]["doi"] == "10.5281/zenodo.7061913"


def test_calibrated_values_in_reasonable_range():
    r = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    # 湿润气候（西班牙）实测速率应显著低于干旱区文献值 0.4%/天，且为正
    rate = r["soiling_rate_pct_per_day"]["adopted"]
    assert 0 < rate < 0.4
    # 恢复效率应在 (0, 1] 内且接近默认 0.95（交叉验证）
    rec = r["cleaning"]["recovery_efficiency"]
    assert 0.8 <= rec <= 1.0


def test_param_ledger_has_calibration_but_default_unchanged():
    m = compute_metrics(json.loads(json.dumps(CONFIG)), demo_context(), trace_id="TRC-CAL")
    params = m["provenance"]["params"]
    base = params["PARAM-base_rate_per_day"]
    rec = params["PARAM-recovery_efficiency"]
    # 实证对照字段存在且指向 DOI
    assert base["calibration"]["doi"] == "10.5281/zenodo.7061913"
    assert rec["calibration"]["metric"] == "recovery_efficiency"
    assert rec["calibration"]["calibrated_value"] > 0.8
    # 诚实原则：默认值不替换、verified/empirical 语义不变
    assert base["value"] == 0.004  # 仍为文献保守值 0.4%/天
    assert base["verified"] is False and base["empirical_verified"] is False
    assert "非本站" in base["calibration"]["note"]
    # 台账校验仍通过
    assert m["provenance"]["validation"]["valid"] is True


def test_evidence_doc_mentions_calibration():
    text = DOC_PATH.read_text(encoding="utf-8")
    assert "Andasol" in text
    assert "10.5281/zenodo.7061913" in text
