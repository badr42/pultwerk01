"""When the wake-up alarms ring. An alarm is {"time": "07:00", "days": [0..6, Monday = 0], ...}; no days = once."""
from datetime import datetime, timedelta


def _at(day, alarm, tz):
    h, m = (int(v) for v in alarm["time"].split(":"))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=tz)


def last_due(alarm, now):
    """Timestamp of the alarm's latest time today or yesterday that has passed, or None."""
    for back in (0, 1):
        dt = _at(now.date() - timedelta(days=back), alarm, now.tzinfo)
        if dt.timestamp() <= now.timestamp() and (not alarm["days"] or dt.weekday() in alarm["days"]):
            return dt.timestamp()
    return None


def next_due(alarms, now):
    """(datetime, alarm) of the next alarm to ring, or None."""
    out = []
    for alarm in alarms:
        if not alarm["enabled"]:
            continue
        for ahead in range(9):
            dt = _at(now.date() + timedelta(days=ahead), alarm, now.tzinfo)
            if dt.timestamp() > now.timestamp() and (not alarm["days"] or dt.weekday() in alarm["days"]):
                out.append((dt, alarm))
                break
    return min(out, key=lambda x: x[0].timestamp()) if out else None
