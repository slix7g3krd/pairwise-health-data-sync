"""健康数据同步核心模块。

修复要点：
- 分桶按原始时区：按记录自带的时区偏移换算本地日期，不随设备当前时区变化而拆桶。
- 写入按权限结果：只有系统返回已授权且写入无错误才上报成功，静默失败必须暴露。
- 去重按数据指纹：以来源 + 时间区间 + 数值生成指纹，前台/后台并发刷新不产生重复条目。
- 撤销按清空缓存：授权被撤销后立即清空本地缓存，不再展示旧数据。
- 合并按来源优先级：区间重叠时按来源优先级取舍，而不是取最大值抬高步数。
- 展示按同步状态：界面文案由真实同步状态驱动，未成功不得显示“同步完成”。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

# 来源优先级：数值越大越可信。手机本机传感器优先于外设。
SOURCE_PRIORITY = {
    "phone": 3,
    "watch": 2,
    "band": 1,
    "unknown": 0,
}

# 同步状态机：只有 SUCCESS 允许界面显示“同步完成”。
SYNC_STATES = ("idle", "syncing", "success", "failed", "stale", "revoked")

_STATE_LABELS = {
    "idle": "待同步",
    "syncing": "同步中…",
    "success": "同步完成",
    "failed": "同步失败，请重试",
    "stale": "数据可能已过期",
    "revoked": "健康授权已撤销",
}


def _is_record(obj):
    return isinstance(obj, dict) and "start" in obj and "end" in obj


def _fingerprint(record):
    """数据指纹：来源 + 时间区间 + 数值，与本地主键无关，跨刷新稳定。"""
    payload = {
        "source": record.get("source", "unknown"),
        "start": record.get("start"),
        "end": record.get("end"),
        "value": record.get("value"),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _source_rank(record):
    return SOURCE_PRIORITY.get(record.get("source", "unknown"), 0)


def _overlaps(a, b):
    return a["start"] < b["end"] and b["start"] < a["end"]


def hds_timezone_bucket(records):
    """按记录原始时区的本地日期分桶。

    每条记录携带 ``tz_offset``（小时，记录产生时的时区偏移）。分桶一律用该
    偏移换算本地日期，用户跨时区飞行后同一天的记录不会被拆成两桶重复累加。
    返回 ``{本地日期字符串: [记录...]}``，按键排序以保证确定性。
    """
    if not isinstance(records, (list, tuple)):
        return {}
    buckets = {}
    for rec in records:
        if not _is_record(rec):
            continue
        offset = rec.get("tz_offset", 0)
        tz = timezone(timedelta(hours=offset))
        day = datetime.fromtimestamp(rec["start"], tz=tz).date().isoformat()
        buckets.setdefault(day, []).append(rec)
    return {day: buckets[day] for day in sorted(buckets)}


def hds_write_permission(result):
    """按系统返回的权限与写入结果判定写回状态。

    输入为系统写回调用的结果 ``{"granted": bool, "error": str|None,
    "written": int}``。只有已授权且无错误才算成功；只读权限或静默失败
    （granted 但 written 为 0 且有 error）都必须反映为失败，不得谎报。
    返回 ``{"ok": bool, "state": str, "reason": str|None}``。
    """
    if not isinstance(result, dict):
        return {"ok": False, "state": "failed", "reason": "no_result"}
    if not result.get("granted", False):
        return {"ok": False, "state": "failed", "reason": "permission_denied"}
    error = result.get("error")
    if error:
        return {"ok": False, "state": "failed", "reason": str(error)}
    if result.get("written", 0) <= 0:
        return {"ok": False, "state": "failed", "reason": "nothing_written"}
    return {"ok": True, "state": "success", "reason": None}


def hds_concurrent_dedupe(records):
    """按数据指纹去重。

    前台手动刷新与后台定时刷新可能并发写入同一段数据。以数据指纹为键做
    幂等去重：指纹相同的记录只保留第一条，与到达顺序、本地主键无关。
    返回去重后的列表，保持原有相对顺序。
    """
    if not isinstance(records, (list, tuple)):
        return []
    seen = set()
    unique = []
    for rec in records:
        if not _is_record(rec):
            continue
        fp = _fingerprint(rec)
        if fp in seen:
            continue
        seen.add(fp)
        unique.append(rec)
    return unique


def hds_revoke_refresh(state):
    """授权撤销时刷新本地状态。

    输入 ``{"authorized": bool, "cache": {...}}``。一旦授权被撤销，立即清空
    缓存并把状态置为 ``revoked``——界面上不得再展示缓存里的旧数据。
    返回新的状态字典（不修改入参）。
    """
    if not isinstance(state, dict):
        return {"authorized": False, "cache": {}, "state": "revoked"}
    if not state.get("authorized", False):
        return {"authorized": False, "cache": {}, "state": "revoked"}
    return {
        "authorized": True,
        "cache": dict(state.get("cache") or {}),
        "state": state.get("state", "idle"),
    }


def hds_source_conflict(samples):
    """按来源优先级合并时间区间重叠的样本。

    手环与手机记录区间重叠时，重叠部分只保留优先级更高来源的样本，
    而不是取最大值（取最大值会把实际步数抬高）。不同来源按
    ``SOURCE_PRIORITY`` 排序，高优先级样本覆盖与其重叠的低优先级样本。
    返回合并后的样本列表，按开始时间排序。
    """
    if not isinstance(samples, (list, tuple)):
        return []
    valid = [s for s in samples if _is_record(s)]
    # 优先级高的先占位；低优先级样本若与任一高优先级样本重叠则丢弃。
    ordered = sorted(valid, key=lambda s: (-_source_rank(s), s["start"]))
    kept = []
    for sample in ordered:
        if any(_overlaps(sample, other) for other in kept):
            continue
        kept.append(sample)
    return sorted(kept, key=lambda s: (s["start"], s["end"]))


def hds_sync_state(status):
    """按真实同步状态生成界面展示模型。

    输入 ``{"state": str, "detail": str|None}``。只有 ``success`` 状态才
    显示“同步完成”；失败、过期、撤销都有各自文案，写入静默失败时绝不
    显示完成。返回 ``{"label": str, "ok": bool, "state": str}``。
    """
    if not isinstance(status, dict):
        status = {"state": "failed", "detail": "unknown_status"}
    state = status.get("state", "failed")
    if state not in SYNC_STATES:
        state = "failed"
    return {
        "state": state,
        "label": _STATE_LABELS[state],
        "ok": state == "success",
    }


def load_healthsync(source):
    """加载健康记录。

    支持列表（直接返回其中的合法记录）与包含 ``records`` 键的字典。
    其他输入返回空列表。
    """
    if isinstance(source, dict):
        source = source.get("records", [])
    if not isinstance(source, (list, tuple)):
        return []
    return [r for r in source if _is_record(r)]


def build_healthsync(records):
    """构建同步结果：去重 → 冲突合并 → 按原始时区分桶 → 汇总。

    返回 ``{"buckets": {日期: 总步数}, "total": int, "count": int}``。
    """
    records = load_healthsync(records if isinstance(records, (list, tuple, dict)) else [])
    unique = hds_concurrent_dedupe(records)
    merged = hds_source_conflict(unique)
    buckets = hds_timezone_bucket(merged)
    daily = {
        day: sum(int(r.get("value", 0)) for r in day_records)
        for day, day_records in buckets.items()
    }
    return {
        "buckets": daily,
        "total": sum(daily.values()),
        "count": len(merged),
    }


def render_healthsync(view):
    """渲染展示模型为文本行。输入为 ``build_healthsync`` 的结果或同步状态。"""
    if not isinstance(view, dict):
        return _STATE_LABELS["failed"]
    if "label" in view:
        return str(view["label"])
    buckets = view.get("buckets")
    if not isinstance(buckets, dict):
        return _STATE_LABELS["idle"]
    lines = [f"{day}: {steps} 步" for day, steps in sorted(buckets.items())]
    lines.append(f"总计: {view.get('total', 0)} 步")
    return "\n".join(lines)


def validate_healthsync(records):
    """校验记录，返回错误信息列表（空列表表示全部合法）。"""
    if not isinstance(records, (list, tuple)):
        return ["records_not_a_list"]
    errors = []
    for i, rec in enumerate(records):
        if not _is_record(rec):
            errors.append(f"record_{i}:missing_time_range")
            continue
        if rec["end"] <= rec["start"]:
            errors.append(f"record_{i}:end_before_start")
        if not isinstance(rec.get("value", 0), (int, float)) or rec.get("value", 0) < 0:
            errors.append(f"record_{i}:invalid_value")
    return errors


def metrics_healthsync(result):
    """统计同步结果指标：去重率、覆盖天数、总量。"""
    built = result if isinstance(result, dict) and "buckets" in result else build_healthsync(result)
    buckets = built.get("buckets", {})
    return {
        "days": len(buckets),
        "total": built.get("total", 0),
        "count": built.get("count", 0),
        "max_daily": max(buckets.values()) if buckets else 0,
    }


def audit_healthsync(events):
    """审计同步事件流，返回每个事件的处理结论列表。"""
    if not isinstance(events, (list, tuple)):
        return []
    entries = []
    for event in events:
        if not isinstance(event, dict):
            entries.append({"event": None, "decision": "rejected"})
            continue
        kind = event.get("type")
        if kind == "write":
            outcome = hds_write_permission(event.get("result"))
            entries.append({"event": kind, "decision": outcome["state"], "reason": outcome["reason"]})
        elif kind == "revoke":
            entries.append({"event": kind, "decision": "cache_cleared"})
        else:
            entries.append({"event": kind, "decision": "applied"})
    return entries


def fallback_healthsync(context):
    """同步失败时的兜底：有缓存则展示缓存并标记 stale，无缓存则 failed。"""
    if not isinstance(context, dict):
        return {"state": "failed", "data": None}
    cache = context.get("cache")
    if cache:
        return {"state": "stale", "data": cache}
    return {"state": "failed", "data": None}


def determinism_healthsync(records):
    """确定性校验：同一输入跑两遍构建，结果必须完全一致。"""
    first = build_healthsync(records)
    second = build_healthsync(records)
    return json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def replay_healthsync(events):
    """按序回放同步事件流，返回最终状态（确定性，可重放）。"""
    state = {"authorized": True, "cache": {}, "state": "idle", "records": []}
    if not isinstance(events, (list, tuple)):
        return state
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "ingest":
            state["records"] = hds_concurrent_dedupe(
                state["records"] + load_healthsync(event.get("records", []))
            )
            state["state"] = "syncing"
        elif kind == "write":
            outcome = hds_write_permission(event.get("result"))
            state["state"] = outcome["state"]
        elif kind == "revoke":
            state = {**hds_revoke_refresh({"authorized": False}), "records": []}
    return state
