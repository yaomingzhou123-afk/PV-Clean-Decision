import hashlib
from datetime import datetime, timezone


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


DATA_KINDS = ("forecast", "historical", "user_input", "simulation")
STATUSES = ("ok", "cached", "error")


def gen_source_id(source: str, data_type: str, valid_time, fetched_at: str) -> str:
    """稳定来源标识：同一 source/data_type/valid_time/fetched_at 生成同一 ID，便于证据引用。"""
    raw = f"{source}|{data_type}|{valid_time}|{fetched_at}".encode("utf-8")
    return f"SRC-{data_type}-{hashlib.md5(raw).hexdigest()[:8]}"


def make_record(
    source: str,
    data_type: str,
    data_kind: str,
    latitude: float,
    longitude: float,
    value,
    unit,
    valid_time,
    status: str = "ok",
    fetched_at: str | None = None,
    is_simulated: bool = False,
    is_cached: bool = False,
    error_message: str | None = None,
    source_id: str | None = None,
    trace_id: str | None = None,
    is_expired: bool = False,
    verified: bool = False,
    verification_status: str | None = None,
) -> dict:
    if data_kind not in DATA_KINDS:
        raise ValueError(f"未知数据类型 data_kind: {data_kind}")
    if status not in STATUSES:
        raise ValueError(f"未知状态 status: {status}")
    fetched = fetched_at or now_iso()
    return {
        "source": source,
        "source_id": source_id or gen_source_id(source, data_type, valid_time, fetched),
        "data_type": data_type,
        "data_kind": data_kind,
        "latitude": round(float(latitude), 4),
        "longitude": round(float(longitude), 4),
        "value": value,
        "unit": unit,
        "valid_time": valid_time,
        "fetched_at": fetched,
        "status": status,
        "is_simulated": is_simulated,
        "is_cached": is_cached,
        "error_message": error_message,
        "trace_id": trace_id,
        "is_expired": is_expired,
        "verified": verified,
        "verification_status": verification_status or ("verified" if verified else "unverified"),
    }


def error_record(source: str, data_type: str, data_kind: str, latitude: float, longitude: float, error_message: str) -> dict:
    return make_record(
        source=source,
        data_type=data_type,
        data_kind=data_kind,
        latitude=latitude,
        longitude=longitude,
        value=None,
        unit=None,
        valid_time=None,
        status="error",
        is_simulated=False,
        is_cached=False,
        error_message=error_message,
    )


def simulation_record(source: str, data_type: str, latitude: float, longitude: float, value, unit, valid_time) -> dict:
    return make_record(
        source=source,
        data_type=data_type,
        data_kind="simulation",
        latitude=latitude,
        longitude=longitude,
        value=value,
        unit=unit,
        valid_time=valid_time,
        status="ok",
        is_simulated=True,
        is_cached=False,
    )
