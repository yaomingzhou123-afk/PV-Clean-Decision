"""确定性安全约束校验（纯函数）。

设计原则（P0.1）：
- 只依据 metrics 的**原始数值**与 config 的**阈值**判断安全约束，不信任上游派生的
  布尔标志（如 decision.weather_block / decision.interval_block）。派生标志一旦失效，
  本模块仍能独立识别真实的安全/间隔违规，避免单点标志错误导致绕过。
- 关键数据缺失 / 非法（None、非数值、NaN、bool）一律**按不安全处理**，绝不默认放行。
- 优先级与原 Operation & Safety Agent 一致：data_quality > weather > interval。

被 agent_team.run_safety_agent / finalize_decision 与 agents.apply_partial 共用，
保证三个模块对「是否安全」采用同一套确定性判据。
"""


def _num(value):
    """把值安全转换为 float；None / bool / 非数值 / NaN 返回 None（表示不可用）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num:  # NaN
        return None
    return num


def check_interval(metrics: dict, config: dict) -> dict:
    """最小清洗间隔确定性校验。

    直接比较 soiling.days 与 config.soiling.min_clean_interval_days，
    缺失/非法时返回 violate=True、data_ok=False（不得默认视为安全）。
    """
    soiling = metrics.get("soiling") or {}
    raw_days = soiling.get("days")
    days = _num(raw_days)
    min_days = _num((config.get("soiling") or {}).get("min_clean_interval_days"))
    if days is None or min_days is None:
        return {
            "violate": True,
            "data_ok": False,
            "days": raw_days,
            "min_days": min_days,
            "reason": (
                f"清洗间隔关键数据缺失或非法（days={raw_days!r}, "
                f"min_clean_interval_days={min_days!r}），按不安全处理"
            ),
        }
    violate = days < min_days
    return {
        "violate": violate,
        "data_ok": True,
        "days": days,
        "min_days": min_days,
        "reason": (
            f"距上次清洗 {days:g} 天 < 最小间隔 {min_days:g} 天"
            if violate
            else f"清洗间隔满足（{days:g} ≥ {min_days:g} 天）"
        ),
    }


def check_weather(metrics: dict, config: dict) -> dict:
    """天气安全确定性校验：直接比较 rain_next48 / wind_max 与用户配置阈值。"""
    weather = metrics.get("weather") or {}
    safety = config.get("safety") or {}
    rain = _num(weather.get("rain_next48"))
    wind = _num(weather.get("wind_max"))
    rain_limit = _num(safety.get("rain_limit_mm"))
    wind_limit = _num(safety.get("wind_limit_ms"))
    missing = [
        name
        for name, val in (
            ("rain_next48", rain),
            ("wind_max", wind),
            ("rain_limit_mm", rain_limit),
            ("wind_limit_ms", wind_limit),
        )
        if val is None
    ]
    if missing:
        return {
            "violate": True,
            "data_ok": False,
            "rain": rain,
            "wind": wind,
            "rain_limit": rain_limit,
            "wind_limit": wind_limit,
            "exceed_rain": None,
            "exceed_wind": None,
            "reason": f"天气安全关键参数缺失或非法：{', '.join(missing)}，按不安全处理",
        }
    exceed_rain = rain >= rain_limit
    exceed_wind = wind >= wind_limit
    parts = []
    if exceed_rain:
        parts.append(f"降水 {rain:g}mm ≥ {rain_limit:g}mm")
    if exceed_wind:
        parts.append(f"风速 {wind:g}m/s ≥ {wind_limit:g}m/s")
    violate = exceed_rain or exceed_wind
    return {
        "violate": violate,
        "data_ok": True,
        "rain": rain,
        "wind": wind,
        "rain_limit": rain_limit,
        "wind_limit": wind_limit,
        "exceed_rain": exceed_rain,
        "exceed_wind": exceed_wind,
        "reason": (
            "天气超安全阈值：" + "、".join(parts)
            if violate
            else f"天气安全（降水 {rain:g}mm < {rain_limit:g}，风速 {wind:g}m/s < {wind_limit:g}）"
        ),
    }


def check_data_quality(metrics: dict, config: dict) -> dict:
    """数据质量确定性校验（与原 Safety Agent 一致：live 模式不得基于模拟/降级数据决策）。"""
    data_quality = metrics.get("data_quality") or {}
    quality = data_quality.get("overall_quality")
    sources = data_quality.get("data_sources") or []
    simulated_present = any(bool(s.get("is_simulated")) for s in sources)
    veto = config.get("scenario") == "live" and (quality in ("demo", "fallback") or simulated_present)
    return {
        "violate": veto,
        "data_ok": True,
        "quality": quality,
        "simulated_present": simulated_present,
        "reason": (
            "live 模式下关键数据源含模拟记录或降级质量，不基于模拟数据执行真实决策"
            if veto
            else f"数据质量 {quality} 可用于决策"
        ),
    }


def evaluate_safety(metrics: dict, config: dict) -> dict:
    """综合安全判定（优先级 data_quality > weather > interval）。

    返回 {veto_type, reason, data_quality, weather, interval}，供 Safety Agent 与终审复用。
    """
    dq = check_data_quality(metrics, config)
    weather = check_weather(metrics, config)
    interval = check_interval(metrics, config)
    if dq["violate"]:
        veto_type, reason = "data_quality", dq["reason"]
    elif weather["violate"]:
        veto_type, reason = "weather", weather["reason"]
    elif interval["violate"]:
        veto_type, reason = "interval", interval["reason"]
    else:
        veto_type, reason = None, "安全校验通过"
    return {
        "veto_type": veto_type,
        "reason": reason,
        "data_quality": dq,
        "weather": weather,
        "interval": interval,
    }
