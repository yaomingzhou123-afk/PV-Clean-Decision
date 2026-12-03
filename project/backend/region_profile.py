"""区域参数包（Region Profile）加载框架。

v4.0 三层复用架构的 L1 参数层实现：
同一套决策引擎代码，加载不同区域 profile 即可切换市场，客户侧零代码改动。

- list_profiles()：列出全部可用区域包（元数据）
- get_profile(profile_id)：读取单个 profile 原始定义
- merge_config(base_config, profile)：深度合并到主配置（pv_config.json 为底座）
- load_config_with_profile(profile_id, overrides)：一站式加载

数值口径延续项目"诚实标注"原则：profile 内每个关键参数在 sources 节
标注来源与核实状态（verified=false 表示行业估算，待实测校准）。
"""

import json
from pathlib import Path

PROFILES_DIR = Path(__file__).resolve().parent / "data" / "region_profiles"

_KNOWN_PROFILE_FIELDS = {"profile", "site", "economics", "soiling", "safety", "negotiation", "water", "cleaning_methods", "vision", "sources"}


class ProfileNotFoundError(ValueError):
    """指定的区域 profile 不存在。"""


class ProfileSchemaError(ValueError):
    """profile 文件结构不合规（缺 profile_id / 含未知顶层节）。"""


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def list_profiles() -> list[dict]:
    """列出全部可用区域参数包的元数据（用于前端切换与答辩演示）。"""
    out = []
    for path in sorted(PROFILES_DIR.glob("*.json")):
        try:
            data = _load_json(path)
        except (OSError, json.JSONDecodeError):
            continue
        meta = data.get("profile") or {}
        if not meta.get("profile_id"):
            continue
        out.append({
            "profile_id": meta["profile_id"],
            "region_name": meta.get("region_name", meta["profile_id"]),
            "description": meta.get("description", ""),
            "soiling_model": meta.get("soiling_model", ""),
            "water_constraint": (data.get("water") or {}).get("constraint_level", "unknown"),
            "price_per_kwh": (data.get("economics") or {}).get("price_per_kwh"),
            "is_simulated": False,
        })
    return out


def get_profile(profile_id: str) -> dict:
    """读取单个区域 profile 原始定义。不存在时抛 ProfileNotFoundError。"""
    if not isinstance(profile_id, str) or not profile_id.strip():
        raise ProfileNotFoundError("profile_id 必须是非空字符串")
    if "/" in profile_id or "\\" in profile_id or ".." in profile_id:
        raise ProfileNotFoundError("profile_id 含非法路径字符")
    path = PROFILES_DIR / f"{profile_id}.json"
    if not path.exists():
        available = [p.stem for p in PROFILES_DIR.glob("*.json")]
        raise ProfileNotFoundError(f"未知区域 profile：{profile_id}（可用：{available}）")
    return _load_json(path)


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def merge_config(base_config: dict, profile: dict) -> dict:
    """将区域 profile 深度合并进主配置。

    规则：
    - profile 的每个顶层节只覆盖对应字段，未覆盖字段沿用主配置（底座语义不变）
    - sources 节做并集合并（区域参数来源追加，不覆盖主配置的来源说明）
    - 合并结果写入 region 元信息，供证据链与前端标注
    """
    if not isinstance(profile, dict) or not (profile.get("profile") or {}).get("profile_id"):
        raise ProfileSchemaError("profile 缺少 profile.profile_id")
    unknown = set(profile.keys()) - _KNOWN_PROFILE_FIELDS
    if unknown:
        raise ProfileSchemaError(f"profile 含未知顶层节：{sorted(unknown)}")

    merged = dict(base_config)
    for section in ("site", "economics", "soiling", "safety", "negotiation", "water", "cleaning_methods", "vision"):
        if section in profile:
            merged[section] = _deep_merge(merged.get(section) or {}, profile[section])

    base_sources = dict(merged.get("sources") or {})
    profile_sources = dict(profile.get("sources") or {})
    for key, value in profile_sources.items():
        # 主配置同名来源优先（电站实际合同价 > 区域包估算值）
        base_sources.setdefault(key, value)
    merged["sources"] = base_sources

    merged["region"] = {
        "profile_id": profile["profile"]["profile_id"],
        "region_name": profile["profile"].get("region_name", ""),
        "soiling_model": profile["profile"].get("soiling_model", ""),
        "description": profile["profile"].get("description", ""),
    }
    return merged


def load_config_with_profile(profile_id: str, base_config: dict | None = None, overrides: dict | None = None) -> dict:
    """一站式加载：主配置 + 区域 profile + 用户覆盖。

    优先级：overrides > profile > base_config（主配置）。
    """
    if base_config is None:
        base_config = _load_json(PROFILES_DIR.parent / "pv_config.json")
    config = merge_config(base_config, get_profile(profile_id))
    if overrides:
        config = _deep_merge(config, overrides)
    return config
