"""P3 关键参数实证来源结构专项测试。

验证参数台账新增的实证元数据字段，且诚实标注：未站级实测的参数 verified / empirical_verified 均为 False。
保留既有字段（source/unit/verification_status）以保证向后兼容。
"""

import json
from pathlib import Path

from pv_model import compute_metrics
from weather import demo_context

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
DOC_PATH = Path(__file__).parent.parent.parent / "docs" / "PARAM_EVIDENCE.md"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

ALLOWED_TYPES = {"user_input", "user_policy", "policy_reference", "literature_model", "public_dataset", "model_assumption"}
REQUIRED_KEYS = ("source_type", "source_ref", "applicability", "uncertainty", "empirical_verified")


def ledger():
    m = compute_metrics(json.loads(json.dumps(CONFIG)), demo_context(), trace_id="TRC-PARAM")
    return m["provenance"]["params"]


def test_every_param_has_evidence_metadata():
    params = ledger()
    assert params
    for pid, p in params.items():
        for k in REQUIRED_KEYS:
            assert k in p, f"{pid} 缺少实证字段 {k}"
        assert p["source_type"] in ALLOWED_TYPES, f"{pid} source_type 非法: {p['source_type']}"
        # 诚实：当前无站级实证
        assert p["verified"] is False
        assert p["empirical_verified"] is False
        # 兼容既有字段
        assert p["verification_status"] == "unverified_reference"
        assert "source" in p and "unit" in p and "version" in p


def test_key_params_source_types():
    params = ledger()
    assert params["PARAM-price_per_kwh"]["source_type"] == "policy_reference"
    assert params["PARAM-base_rate_per_day"]["source_type"] == "literature_model"
    assert params["PARAM-recovery_efficiency"]["source_type"] == "literature_model"
    assert params["PARAM-wind_limit_ms"]["source_type"] == "user_policy"
    assert params["PARAM-min_clean_interval_days"]["source_type"] == "user_policy"
    assert params["PARAM-days_since_clean"]["source_type"] == "user_input"
    assert params["PARAM-capacity_mw"]["source_type"] == "user_input"


def test_key_params_have_source_ref_and_applicability():
    params = ledger()
    for pid in ("PARAM-price_per_kwh", "PARAM-cleaning_cost", "PARAM-base_rate_per_day",
                "PARAM-recovery_efficiency", "PARAM-wind_limit_ms"):
        p = params[pid]
        assert p["source_ref"], f"{pid} 应给出可检索的来源引用"
        assert p["applicability"]
        assert p["uncertainty"]


def test_evidence_doc_exists_and_is_honest():
    assert DOC_PATH.exists()
    text = DOC_PATH.read_text(encoding="utf-8")
    assert "未经本站实测" in text
    assert "empirical_verified" in text
    assert "source_type" in text