"""Live settings for Pultwerk01: everything the web page can change.

Hardware (pins, SPI speed, I2C address) stays in config.toml and needs a restart.
Everything here is read by the display loop on every pass and saved to settings.json
atomically, so a change on the phone shows on the screen within a second.
"""
import copy
import json
import os
import re
import threading
from pathlib import Path

# Every screen the display knows, in the default order. "kind" is what the renderer
# dispatches on; a kind may appear once (ticker slides are expanded from the ticker list).
SCREENS = [
    {"id": "photo",      "group": "Time & photos", "name": "Photos",          "desc": "Your pictures, one at a time"},
    {"id": "clock",      "group": "Time & photos", "name": "Clock",           "desc": "Time, weekday and date"},
    {"id": "date",       "group": "Time & photos", "name": "Date",            "desc": "Day of the month, big"},
    {"id": "calendar",   "group": "Time & photos", "name": "Month calendar",  "desc": "This month, today in orange"},
    {"id": "worldclock", "group": "Time & photos", "name": "World clocks",    "desc": "Three cities"},
    {"id": "progress",   "group": "Time & photos", "name": "Day, month, year","desc": "How far through each"},
    {"id": "countdown",  "group": "Time & photos", "name": "Countdown",       "desc": "Days to a date you set"},
    {"id": "hijri",      "group": "Islamic",       "name": "Hijri date",      "desc": "Umm al-Qura, with the Arabic month"},
    {"id": "arabic",     "group": "Islamic",       "name": "Arabic date",     "desc": "Weekday, date and Hijri date in Arabic"},
    {"id": "prayer",     "group": "Islamic",       "name": "Next prayer",     "desc": "Countdown ring to the next prayer"},
    {"id": "occasions",  "group": "Islamic",       "name": "Occasions",       "desc": "Days to Ramadan, Eid, Arafah, New Year, Founding and National Day"},
    {"id": "price",      "group": "Markets",       "name": "Share prices",    "desc": "One slide per ticker"},
    {"id": "weather",    "group": "Weather & sky", "name": "Weather",         "desc": "Now, high and low"},
    {"id": "forecast",   "group": "Weather & sky", "name": "Forecast",        "desc": "The next three days"},
    {"id": "uv",         "group": "Weather & sky", "name": "UV index",        "desc": "Now and today's peak"},
    {"id": "wind",       "group": "Weather & sky", "name": "Wind & humidity", "desc": "Speed, direction, humidity"},
    {"id": "aqi",        "group": "Weather & sky", "name": "Air quality",     "desc": "European AQI and PM2.5"},
    {"id": "sun",        "group": "Weather & sky", "name": "Sun",             "desc": "Sunrise, sunset, daylight left"},
    {"id": "moon",       "group": "Weather & sky", "name": "Moon",            "desc": "Phase and illumination"},
    {"id": "retro",      "group": "Retro",         "name": "Retro animations","desc": "A random one from the Retro list"},
    {"id": "orbit",      "group": "Retro",         "name": "Orbit (game)",    "desc": "Dodge the rocks: press B on this screen to play, then A and B steer"},
    {"id": "needle",     "group": "Retro",         "name": "Needle stop (game)", "desc": "Stop the needle in the zone: press B on this screen to play, then any key stops it"},
    {"id": "radio",      "group": "Radio",         "name": "Radio",           "desc": "Station and song: B plays or stops, hold B for the next favourite"},
    {"id": "system",     "group": "System",        "name": "System",          "desc": "QR code to this page, address, CPU temperature"},
]

SLEEP_ANIMATION_TIMES = ("off", "10", "30", "night", "clock")   # clock: the time in red all night

# The retro animation screen picks one of these at random (retro.py draws them).
RETRO_ANIMATIONS = [
    {"id": "scope",     "name": "Oscilloscope",     "desc": "Green Lissajous curves with a fading glow"},
    {"id": "plasma",    "name": "Plasma",           "desc": "Flowing colours, demoscene style"},
    {"id": "starfield", "name": "Starfield",        "desc": "Flying through stars"},
    {"id": "rain",      "name": "Code rain",        "desc": "Falling green characters"},
    {"id": "bounce",    "name": "Bouncing logo",    "desc": "Bounces off the round edge, new colour each time"},
    {"id": "synthwave", "name": "Synthwave sunset", "desc": "Striped sun over a neon grid"},
]

# What the needle can show. value_fn is resolved in desk_display.py; min/max map to the dial ends.
GAUGE_METRICS = [
    {"id": "off",          "name": "Parked (needle at rest)",            "unit": "",     "min": 0,   "max": 1},
    {"id": "temp",         "name": "Outdoor temperature",                 "unit": "°C",   "min": 0,   "max": 50},
    {"id": "humidity",     "name": "Humidity",                            "unit": "%",    "min": 0,   "max": 100},
    {"id": "wind",         "name": "Wind speed",                          "unit": "km/h", "min": 0,   "max": 60},
    {"id": "aqi",          "name": "Air quality (EU AQI)",                "unit": "",     "min": 0,   "max": 100},
    {"id": "price_change", "name": "First ticker, day change",            "unit": "%",    "min": -5,  "max": 5},
    {"id": "prayer",       "name": "Time to next prayer",                 "unit": "%",    "min": 0,   "max": 100},
    {"id": "daylight",     "name": "Daylight remaining",                  "unit": "%",    "min": 0,   "max": 100},
    {"id": "moon",         "name": "Moon illumination",                   "unit": "%",    "min": 0,   "max": 100},
    {"id": "planes",       "name": "Aircraft within radar range",         "unit": "",     "min": 0,   "max": 20},
    {"id": "uv",           "name": "UV index",                            "unit": "",     "min": 0,   "max": 11},
    {"id": "year",         "name": "Year progress",                       "unit": "%",    "min": 0,   "max": 100},
    {"id": "hijri_month",  "name": "Hijri month progress",                "unit": "%",    "min": 0,   "max": 100},
    {"id": "day",          "name": "Day progress (midnight to midnight)", "unit": "%",    "min": 0,   "max": 100},
    {"id": "cpu_temp",     "name": "Pi CPU temperature",                  "unit": "°C",   "min": 30,  "max": 80},
]

SOUND_EVENTS = [
    {"id": "key",    "name": "Key click",                    "desc": "A soft tick on NEXT and RADAR"},
    {"id": "hour",   "name": "Hourly tone",                  "desc": "One note on the hour, not during quiet hours"},
    {"id": "prayer", "name": "Prayer time",                  "desc": "Two notes when a prayer time arrives"},
    {"id": "price",  "name": "Share price move",             "desc": "Chime when a ticker moves past the threshold"},
    {"id": "plane",  "name": "Aircraft overhead",            "desc": "Tick when a new aircraft enters the inner ring"},
    {"id": "boot",   "name": "Start-up",                     "desc": "A chiptune when the display starts, also in quiet hours"},
    {"id": "alarm",  "name": "CPU temperature alarm",        "desc": "A siren with the overheat screen, also in quiet hours"},
    {"id": "game",   "name": "Game sounds",                  "desc": "Start, hits and game over in the games, also in quiet hours"},
]

DEFAULTS = {
    "version": 1,
    "screens": [  # order matters; every id from SCREENS appears exactly once
        {"id": "photo",      "enabled": True,  "seconds": 12},
        {"id": "clock",      "enabled": True,  "seconds": 12},
        {"id": "price",      "enabled": True,  "seconds": 10},
        {"id": "weather",    "enabled": True,  "seconds": 12},
        {"id": "prayer",     "enabled": True,  "seconds": 12},
        {"id": "hijri",      "enabled": True,  "seconds": 8},
        {"id": "arabic",     "enabled": True,  "seconds": 8},
        {"id": "occasions",  "enabled": True,  "seconds": 8},
        {"id": "moon",       "enabled": True,  "seconds": 8},
        {"id": "forecast",   "enabled": False, "seconds": 10},
        {"id": "uv",         "enabled": False, "seconds": 8},
        {"id": "date",       "enabled": False, "seconds": 8},
        {"id": "calendar",   "enabled": False, "seconds": 10},
        {"id": "wind",       "enabled": False, "seconds": 8},
        {"id": "aqi",        "enabled": False, "seconds": 8},
        {"id": "sun",        "enabled": False, "seconds": 8},
        {"id": "worldclock", "enabled": False, "seconds": 10},
        {"id": "countdown",  "enabled": False, "seconds": 8},
        {"id": "progress",   "enabled": False, "seconds": 8},
        {"id": "retro",      "enabled": False, "seconds": 20},
        {"id": "orbit",      "enabled": False, "seconds": 20},
        {"id": "needle",     "enabled": False, "seconds": 20},
        {"id": "radio",      "enabled": False, "seconds": 15},
        {"id": "system",     "enabled": False, "seconds": 10},
    ],
    "tickers": [
        {"symbol": "AAPL",    "label": "AAPL"},
        {"symbol": "2222.SR", "label": "ARAMCO"},
    ],
    "display": {
        "brightness": 100,         # backlight %, the same all day; at night the screen sleeps instead
        "clock_24h": True,
        "night_enabled": True,
        "sleep_at": "03:00",
        "wake_at": "09:00",
        "boot_info": True,         # show the System screen (QR code to this page) for 20 s after start-up
        "boot_animation": True,    # the retro start-up sequence (retro.py) every time the app starts
        "announce_screens": True,  # the hour, a prayer or a price move also brings up its screen for a while
        "cpu_alarm": True,         # a warning screen (and siren) when the CPU gets too hot
        "cpu_alarm_c": 80,         # at this temperature; the Pi itself slows down from 80 °C
        "sleep_animation": "10",   # while asleep: "off", "10" or "30" minutes of sleepy pixel art, "night", or "clock" (red)
        "sleep_brightness": 8,     # backlight % meanwhile
    },
    "gauge": {
        "metric": "temp",
        "backlight": False,
    },
    "sound": {
        "muted": False,
        "volume": 60,              # 1-100
        "quiet_from": "22:00",
        "quiet_to": "07:00",
        "events": {"key": True, "hour": False, "prayer": True, "price": True, "plane": False, "boot": True, "game": True, "alarm": True},
        "price_threshold_pct": 2.0,
    },
    "worldclock": [
        {"name": "LONDON", "tz": "Europe/London"},
        {"name": "CAIRO",  "tz": "Africa/Cairo"},
        {"name": "TOKYO",  "tz": "Asia/Tokyo"},
    ],
    "countdown": {"label": "HOLIDAY", "date": "2027-01-01"},
    "retro": {
        "animations": [a["id"] for a in RETRO_ANIMATIONS],   # the ones the screen may pick
        "crt": True,               # scanlines and a dark rim over them
    },
    "radio": {
        "stations": [],            # favourites, in order: {"name", "url"}, up to 8
        "current": 0,              # the one B plays
        "volume": 40,              # 1-100, the radio's own level; mute and quiet hours are for event sounds only
    },
    "wake": {
        "alarms": [],              # up to 8: {"time", "days" (Monday = 0; none = once), "enabled", "label", "sound"}
        "volume": 70,              # 1-100, reached over 30 s; mute and quiet hours do not silence a wake-up alarm
        "snooze_min": 9,
    },
    "location": {                  # where the display is; country "" = [location] in config.toml
        "country": "",             # ISO code, e.g. "SA"; also sets the prayer method and the Wi-Fi country
        "name": "",
        "lat": None,
        "lon": None,
        "timezone": "",
    },
    "radar": {
        "home": True,              # centre on the location
        "lat": None,               # otherwise here
        "lon": None,
        "radius_nm": None,         # None = [radar] radius_nm in config.toml
    },
}


def _merge(base, new):
    """Fill missing keys from base; keep user values. Lists are taken whole from new."""
    out = copy.deepcopy(base)
    for k, v in (new or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


_HM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _hm(v, default):
    v = str(v or "").strip()
    return v if _HM.match(v) else default


def _num(v, default, lo, hi, kind=float):
    try:
        return kind(max(lo, min(hi, float(v))))
    except (TypeError, ValueError):
        return default


def _fix_screens(lst):
    """Make sure every known screen appears once, unknown ids are dropped, numbers are sane."""
    known = {s["id"] for s in SCREENS}
    seen, out = set(), []
    for s in lst or []:
        if not isinstance(s, dict) or s.get("id") not in known or s["id"] in seen:
            continue
        seen.add(s["id"])
        out.append({"id": s["id"], "enabled": bool(s.get("enabled", True)),
                    "seconds": _num(s.get("seconds"), 10, 3, 600, int)})
    for d in DEFAULTS["screens"]:
        if d["id"] not in seen:
            out.append(dict(d))
    return out


def _tz(v):
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(str(v))
        return str(v)
    except Exception:
        return "UTC"


class Settings:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.version = 0                      # bumps on every change; the app watches it
        self._d = copy.deepcopy(DEFAULTS)
        self.load()

    # -- persistence
    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self._d = _merge(DEFAULTS, json.load(f))
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"[settings] {self.path.name} unreadable ({e!r}); using defaults", flush=True)
        self._d["screens"] = _fix_screens(self._d.get("screens"))
        self.version += 1

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._d, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    # -- access
    def get(self):
        with self.lock:
            return copy.deepcopy(self._d)

    def update(self, patch):
        """Merge a partial dict (as sent by the web page), validate, save, bump version."""
        with self.lock:
            d = _merge(self._d, patch)
            d["screens"] = _fix_screens(d.get("screens"))
            d["tickers"] = [{"symbol": str(t.get("symbol", "")).strip().upper()[:16],
                             "label": str(t.get("label") or t.get("symbol", "")).strip().upper()[:12]}
                            for t in d.get("tickers", []) if isinstance(t, dict) and str(t.get("symbol", "")).strip()][:8]
            disp, old = d["display"], self._d["display"]
            disp["brightness"] = _num(disp.get("brightness"), 100, 1, 100, int)
            for k in ("auto_brightness", "min_brightness", "max_brightness"):   # the light sensor is gone
                disp.pop(k, None)
            disp["sleep_at"] = _hm(disp.get("sleep_at"), old.get("sleep_at", "03:00"))
            if disp.get("sleep_animation") not in SLEEP_ANIMATION_TIMES:
                disp["sleep_animation"] = old.get("sleep_animation", "10")
            disp["cpu_alarm_c"] = _num(disp.get("cpu_alarm_c"), 80, 60, 90, int)
            disp["sleep_brightness"] = _num(disp.get("sleep_brightness"), 8, 1, 50, int)
            disp["wake_at"] = _hm(disp.get("wake_at"), old.get("wake_at", "09:00"))
            for k in ("clock_24h", "night_enabled", "boot_info", "boot_animation", "announce_screens", "cpu_alarm"):
                disp[k] = bool(disp.get(k))
            d["gauge"]["backlight"] = bool(d["gauge"].get("backlight"))
            if d["gauge"].get("metric") not in {m["id"] for m in GAUGE_METRICS}:
                d["gauge"]["metric"] = "off"
            snd = d["sound"]
            snd["volume"] = _num(snd.get("volume"), 60, 1, 100, int)
            snd["muted"] = bool(snd.get("muted"))
            snd["price_threshold_pct"] = _num(snd.get("price_threshold_pct"), 2.0, 0.1, 50)
            snd["quiet_from"] = _hm(snd.get("quiet_from"), self._d["sound"].get("quiet_from", "22:00"))
            snd["quiet_to"] = _hm(snd.get("quiet_to"), self._d["sound"].get("quiet_to", "07:00"))
            snd["events"] = {e["id"]: bool(snd.get("events", {}).get(e["id"], False)) for e in SOUND_EVENTS}
            d["worldclock"] = [{"name": str(w.get("name", ""))[:10].upper(), "tz": _tz(w.get("tz"))}
                               for w in d.get("worldclock", []) if isinstance(w, dict)][:3]
            cd = d.get("countdown") or {}
            d["countdown"] = {"label": str(cd.get("label", ""))[:16].upper(),
                              "date": cd.get("date") if re.match(r"^\d{4}-\d{2}-\d{2}$", str(cd.get("date", ""))) else "2027-01-01"}
            rt = d.get("retro") or {}
            known = [a["id"] for a in RETRO_ANIMATIONS]
            picked = [a for a in known if a in (rt.get("animations") or [])]
            d["retro"] = {"animations": picked or known, "crt": bool(rt.get("crt", True))}
            ro = d.get("radio") or {}
            stations = [{"name": " ".join(str(x.get("name") or x.get("url")).split())[:60],
                         "url": str(x.get("url")).strip()[:500]}
                        for x in ro.get("stations") or [] if isinstance(x, dict)
                        and str(x.get("url") or "").strip().startswith(("http://", "https://"))][:8]
            d["radio"] = {"stations": stations, "volume": _num(ro.get("volume"), 40, 1, 100, int),
                          "current": _num(ro.get("current"), 0, 0, max(0, len(stations) - 1), int)}
            wk = d.get("wake") or {}
            d["wake"] = {"alarms": [{"time": _hm(a.get("time"), "07:00"),
                                     "days": sorted({x for x in a.get("days") or [] if x in range(7)}),
                                     "enabled": bool(a.get("enabled")),
                                     "label": " ".join(str(a.get("label") or "").split())[:20],
                                     "sound": "radio" if a.get("sound") == "radio" else "tone"}
                                    for a in wk.get("alarms") or [] if isinstance(a, dict)][:8],
                         "volume": _num(wk.get("volume"), 70, 1, 100, int),
                         "snooze_min": _num(wk.get("snooze_min"), 9, 1, 30, int)}
            lo = d.get("location") or {}
            country = str(lo.get("country") or "").strip().upper()
            lat, lon = _num(lo.get("lat"), None, -90, 90), _num(lo.get("lon"), None, -180, 180)
            tz = str(lo.get("timezone") or "")
            if re.match(r"^[A-Z]{2}$", country) and lat is not None and lon is not None and _tz(tz) == tz:
                d["location"] = {"country": country, "name": " ".join(str(lo.get("name") or "").split())[:40],
                                 "lat": round(lat, 4), "lon": round(lon, 4), "timezone": tz}
            else:
                d["location"] = copy.deepcopy(DEFAULTS["location"])
            r = d.get("radar") or {}
            lat, lon = _num(r.get("lat"), None, -90, 90), _num(r.get("lon"), None, -180, 180)
            d["radar"] = {"home": bool(r.get("home", True)) or lat is None or lon is None, "lat": lat, "lon": lon,
                          "radius_nm": None if r.get("radius_nm") is None else _num(r.get("radius_nm"), None, 2, 150)}
            self._d = d
            self.save()
            self.version += 1
            return copy.deepcopy(self._d)

    def catalogue(self):
        """Static lists the web page needs to build its controls."""
        return {"screens": SCREENS, "gauge_metrics": GAUGE_METRICS, "sound_events": SOUND_EVENTS,
                "retro_animations": RETRO_ANIMATIONS}
