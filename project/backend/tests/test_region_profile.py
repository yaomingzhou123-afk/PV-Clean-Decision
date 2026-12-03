"""区域参数包（region_profiles）加载框架测试。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from region_profile import (
    ProfileNotFoundError,
    ProfileSchemaError,
    get_profile,
    list_profiles,
    load_config_with_profile,
    merge_config,
)

CONFIG_PATH = Path(__file__).resolve().parents[1] / "data" / "pv_config.json"
BASE_CONFIG = __import__("json").loads(CONFIG_PATH.read_text(encoding="utf-8"))

EXPECTED_PROFILES = {"xinjiang_dust", "coastal_salt", "industrial_oil", "desert_scarcity"}


def test_list_profiles_contains_four_regions():
    profiles = list_profiles()
    ids = {p["profile_id"] for p in profiles}
    assert EXPECTED_PROFILES <= ids
    for p in profiles:
        assert p["region_name"]
        assert p["water_constraint"] in ("low", "medium", "high", "extreme", "unknown")
        assert p["price_per_kwh"] is not None


def test_get_profile_returns_dict_with_meta():
    profile = get_profile("xinjiang_dust")
    assert profile["profile"]["profile_id"] == "xinjiang_dust"
    assert profile["water"]["constraint_level"] == "high"
    assert "cleaning_methods" in profile
    assert profile["cleaning_methods"]["dry_robot"]["cost_per_mw"] > 0


def test_get_profile_unknown_raises():
    with pytest.raises(ProfileNotFoundError):
        get_profile("not_exist_region")
    with pytest.raises(ProfileNotFoundError):
        get_profile("../etc/passwd")


def test_merge_config_overrides_economics_and_keeps_base():
    profile = get_profile("coastal_salt")
    merged = merge_config(BASE_CONFIG, profile)
    assert merged["economics"]["price_per_kwh"] == 0.75
    # 未覆盖字段沿用主配置（底座语义不变）
    assert merged["economics"]["cleaning_cost"] == BASE_CONFIG["economics"]["cleaning_cost"]
    assert merged["site"]["capacity_mw"] == BASE_CONFIG["site"]["capacity_mw"]
    # 区域元信息写入
    assert merged["region"]["profile_id"] == "coastal_salt"
    # sources 并集：主配置来源保留，区域来源追加
    assert "base_rate_per_day" in merged["sources"]
    assert any("沿海" in v or "工商业" in v for v in merged["sources"].values())


def test_merge_config_rejects_bad_structure():
    with pytest.raises(ProfileSchemaError):
        merge_config(BASE_CONFIG, {"economics": {"price_per_kwh": 1}})
    with pytest.raises(ProfileSchemaError):
        merge_config(BASE_CONFIG, {"profile": {"profile_id": "x"}, "unknown_section": {}})


def test_load_config_with_profile_full_chain():
    config = load_config_with_profile("desert_scarcity")
    assert config["region"]["profile_id"] == "desert_scarcity"
    assert config["water"]["constraint_level"] == "extreme"
    assert config["economics"]["price_per_kwh"] == 0.22
    assert "dry_robot" in config["cleaning_methods"]
    # 合并结果须通过主模型参数校验（同一套引擎零代码切换区域）
    from pv_model import validate_config

    validate_config(config)


def test_all_four_profiles_pass_validate_config():
    from pv_model import validate_config

    for profile_id in EXPECTED_PROFILES:
        config = load_config_with_profile(profile_id)
        validate_config(config)


def test_load_config_with_profile_overrides_win():
    config = load_config_with_profile("coastal_salt", overrides={"economics": {"price_per_kwh": 0.9}})
    assert config["economics"]["price_per_kwh"] == 0.9


def test_water_constraint_differs_across_profiles():
    levels = {pid: get_profile(pid)["water"]["constraint_level"] for pid in EXPECTED_PROFILES}
    assert levels["coastal_salt"] == "low"
    assert levels["desert_scarcity"] == "extreme"
    assert levels["xinjiang_dust"] == "high"
