#!/usr/bin/env python3
"""事件日历维护引擎 v11.6（按ID去重 + 时区归一化防崩 + 异常时间戳隔离 + 时间排序 + 过期归档 + 周度刷新提醒）"""
import datetime, json
from pathlib import Path

BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))


def parse_beijing_dt(iso_str: str) -> datetime.datetime:
    """将 ISO8601 字符串（含 Z 后缀或无时区本地时间）统一归一化为带 UTC+8 时区的 aware datetime，防混排崩溃。"""
    s = str(iso_str or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=BJ_TZ)
    return dt.astimezone(BJ_TZ)


def maintain_events_payload(payload: dict, now_dt: datetime.datetime) -> dict:
    now_aware = now_dt.replace(tzinfo=BJ_TZ) if now_dt.tzinfo is None else now_dt.astimezone(BJ_TZ)
    by_id = {}
    ordered_valid = []
    for raw_ev in (payload.get("events") or []):
        try:
            ev_dt = parse_beijing_dt(raw_ev["timeISO"])
        except Exception:
            continue
        ev = dict(raw_ev)
        ev_id = ev.get("id")
        if ev_id:
            by_id[ev_id] = (ev_dt, ev)
        else:
            ordered_valid.append((ev_dt, ev))
    all_valid = list(by_id.values()) + ordered_valid
    all_valid.sort(key=lambda pair: pair[0])

    events = []
    upcoming_cnt = 0
    archived_cnt = 0
    for ev_dt, ev in all_valid:
        delta_h = (ev_dt - now_aware).total_seconds() / 3600.0
        is_arch = (delta_h < -24.0)
        ev["archived"] = is_arch
        if is_arch:
            archived_cnt += 1
        if delta_h > 0:
            upcoming_cnt += 1
        events.append(ev)

    out = dict(payload)
    out["events"] = events
    out["upcoming_count"] = upcoming_cnt
    out["archived_count"] = archived_cnt
    out["needs_weekly_refresh"] = (upcoming_cnt == 0)
    out["maintained_at"] = now_aware.strftime("%Y-%m-%d %H:%M:%S")
    return out


def main():
    root = Path(__file__).resolve().parent.parent
    ev_path = root / "data" / "events.json"
    if not ev_path.exists():
        print("events.json not found.")
        return
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    raw = json.loads(ev_path.read_text(encoding="utf-8"))
    updated = maintain_events_payload(raw, now)
    serialized = json.dumps(updated, ensure_ascii=False, indent=2, allow_nan=False)
    tmp = ev_path.with_suffix(".json.tmp")
    tmp.write_text(serialized, encoding="utf-8")
    tmp.replace(ev_path)
    print(f"[OK] Events maintained: total={len(updated['events'])}, upcoming={updated['upcoming_count']}, archived={updated['archived_count']}, needs_refresh={updated['needs_weekly_refresh']}")


if __name__ == "__main__":
    main()
