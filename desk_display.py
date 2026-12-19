#!/usr/bin/env python3
"""Pultwerk01 desk display: rotating slides, needle gauge, speaker, web control.

Hardware: EstarDyn 2.10" round TFT (GC9B72, 360x360) + SG90 gauge + MAX98357A speaker
+ two keys, on a Raspberry Pi Zero 2 W.  config.toml = hardware,
settings.json = everything the web page changes (http://<pi>:8080).

    python desk_display.py                  # run on the Pi
    python desk_display.py --preview out/   # render every slide to PNGs with demo data
    python desk_display.py --gauge-test     # sweep the needle
    python desk_display.py --sound-test     # play every event sound
"""
import argparse
import io
import json
import math
import os
import queue
import random
import shutil
import socket
import struct
import subprocess
import threading
import time
import tomllib
import urllib.request
import zlib
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps, features

import needle
import orbit
import places
import radio
import retro
import wake
from settings import GAUGE_METRICS, RETRO_ANIMATIONS, SCREENS, Settings, _merge as merge_settings
from wifi_setup import HOTSPOT_IP, WifiSetup

HERE = Path(__file__).resolve().parent
DATA = HERE.parent.parent if HERE.parent.name == "releases" else HERE   # config and settings outlive a release
S = 360
BG = (0, 0, 0)
FG = (255, 255, 255)
DIM = (120, 120, 126)
FAINT = (52, 52, 58)
UP = (74, 214, 142)
DOWN = (255, 94, 94)
ORANGE = (232, 89, 12)
UA = {"User-Agent": "Mozilla/5.0 pultwerk01"}
START = time.time()


# --------------------------------------------------------------------------- drawing
_fonts = {}


def font(weight, px):
    key = (weight, px)
    if key not in _fonts:
        _fonts[key] = ImageFont.truetype(str(HERE / "fonts" / f"Inter-{weight}.otf"), px)
    return _fonts[key]


# Arabic: Noto Kufi Arabic (variable weight, bundled, OFL) - geometric, sits well next to Inter.
AR_WEIGHT = {"Thin": 100, "ExtraLight": 200, "Light": 300, "Regular": 400}
AR_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
AR_WEEKDAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
HAVE_RAQM = features.check("raqm")


def ar_font(weight, px):
    key = ("ar", weight, px)
    if key not in _fonts:
        f = ImageFont.truetype(str(HERE / "fonts" / "NotoKufiArabic-VF.ttf"), px)
        try:
            f.set_variation_by_axes([AR_WEIGHT.get(weight, 300)])
        except Exception:
            pass
        _fonts[key] = f
    return _fonts[key]


def ar_shape(t):
    """Return (text, kwargs) ready for ImageDraw.text. With libraqm Pillow shapes Arabic itself;
    without it, arabic-reshaper + python-bidi produce the visual form."""
    if HAVE_RAQM:
        return t, {"direction": "rtl", "language": "ar"}
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(t)), {}
    except Exception:
        return t, {}


def ar_num(n):
    return str(n).translate(AR_DIGITS)


class Canvas:
    """Draw in 360x360 coordinates; rendered k times larger then reduced for smooth edges."""

    def __init__(self, k=2):
        self.k = k
        self.im = Image.new("RGB", (S * k, S * k), BG)
        self.d = ImageDraw.Draw(self.im)

    def _xy(self, pts):
        return [c * self.k for p in pts for c in p]

    def text(self, x, y, t, weight="Light", size=20, fill=FG, anchor="mm", track=0):
        f = font(weight, max(1, round(size * self.k)))
        if not track:
            self.d.text((x * self.k, y * self.k), t, font=f, fill=fill, anchor=anchor)
            return
        widths = [self.d.textlength(c, font=f) for c in t]
        total = sum(widths) + track * self.k * (len(t) - 1)
        x0 = x * self.k - (total / 2 if anchor[0] == "m" else total if anchor[0] == "r" else 0)
        for c, w in zip(t, widths):
            self.d.text((x0, y * self.k), c, font=f, fill=fill, anchor="l" + anchor[1])
            x0 += w + track * self.k

    def ar(self, x, y, t, weight="Light", size=24, fill=FG, anchor="mm"):
        try:
            txt, kw = ar_shape(t)
            self.d.text((x * self.k, y * self.k), txt, font=ar_font(weight, max(1, round(size * self.k))),
                        fill=fill, anchor=anchor, **kw)
        except Exception as e:
            print(f"[arabic] {e!r}", flush=True)

    def text_width(self, t, weight, size):
        return self.d.textlength(t, font=font(weight, round(size * self.k))) / self.k

    def line(self, pts, fill=FG, width=1.0):
        self.d.line(self._xy(pts), fill=fill, width=max(1, round(width * self.k)), joint="curve")

    def circle(self, cx, cy, r, outline=None, fill=None, width=1.0):
        k = self.k
        self.d.ellipse([(cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k],
                       outline=outline, fill=fill, width=max(1, round(width * k)))

    def arc(self, cx, cy, r, a0, a1, fill=FG, width=1.0):
        k = self.k
        self.d.arc([(cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k], a0, a1,
                   fill=fill, width=max(1, round(width * k)))

    def poly(self, pts, fill=FG):
        self.d.polygon(self._xy(pts), fill=fill)

    def outline_mask(self, draw_fn, box, lw, color=FG, clear=True):
        k = self.k
        x0, y0, x1, y1 = [int(v * k) for v in box]
        m = Image.new("L", (x1 - x0, y1 - y0), 0)
        draw_fn(ImageDraw.Draw(m), k, x0, y0)
        n = 2 * max(1, round(lw * k)) + 1
        edge = ImageChops.subtract(m, m.filter(ImageFilter.MinFilter(n)))
        if clear:
            self.im.paste(BG, (x0, y0), m)
        self.im.paste(color, (x0, y0), edge)

    def cloud(self, cx, cy, w, lw=1.6, color=FG):
        def shape(md, k, x0, y0):
            def circ(ox, oy, r):
                md.ellipse([(cx + (ox - r) * w) * k - x0, (cy + (oy - r) * w) * k - y0,
                            (cx + (ox + r) * w) * k - x0, (cy + (oy + r) * w) * k - y0], fill=255)
            circ(-0.26, 0.02, 0.17)
            circ(-0.02, -0.10, 0.26)
            circ(0.27, 0.04, 0.15)
            md.rectangle([(cx - 0.26 * w) * k - x0, (cy + 0.02 * w) * k - y0,
                          (cx + 0.27 * w) * k - x0, (cy + 0.19 * w) * k - y0], fill=255)
        self.outline_mask(shape, (cx - 0.6 * w, cy - 0.5 * w, cx + 0.6 * w, cy + 0.5 * w), lw, color)

    def moon(self, cx, cy, r, lw=1.6, color=FG):
        def shape(md, k, x0, y0):
            md.ellipse([(cx - r) * k - x0, (cy - r) * k - y0, (cx + r) * k - x0, (cy + r) * k - y0], fill=255)
            o = 0.45 * r
            md.ellipse([(cx + o - r * 0.85) * k - x0, (cy - o * 0.6 - r * 0.85) * k - y0,
                        (cx + o + r * 0.85) * k - x0, (cy - o * 0.6 + r * 0.85) * k - y0], fill=0)
        self.outline_mask(shape, (cx - 1.3 * r, cy - 1.3 * r, cx + 1.3 * r, cy + 1.3 * r), lw, color, clear=False)

    def sun(self, cx, cy, r, lw=1.6, a0=0, a1=360, color=FG):
        self.arc(cx, cy, r, a0, a1, fill=color, width=lw)
        for i in range(8):
            a = math.radians(i * 45)
            if not (a0 <= i * 45 <= a1):
                continue
            self.line([(cx + math.cos(a) * r * 1.5, cy + math.sin(a) * r * 1.5),
                       (cx + math.cos(a) * r * 2.0, cy + math.sin(a) * r * 2.0)], color, lw)

    def moon_phase(self, cx, cy, r, phase, lit=(230, 230, 234), dark=(34, 34, 38)):
        """Disc with a correct terminator. phase 0 = new, 0.5 = full, waxing lights the right side."""
        k = self.k
        box = [(cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k]
        self.d.ellipse(box, fill=dark)
        waxing = phase < 0.5
        m = Image.new("L", (int(2 * r * k) + 2, int(2 * r * k) + 2), 0)
        md = ImageDraw.Draw(m)
        md.ellipse([0, 0, 2 * r * k, 2 * r * k], fill=255)
        hm = Image.new("L", m.size, 0)
        hd = ImageDraw.Draw(hm)
        hd.rectangle([r * k if waxing else 0, 0, 2 * r * k if waxing else r * k, 2 * r * k], fill=255)
        w = abs(math.cos(2 * math.pi * phase)) * r * k
        ill = (1 - math.cos(2 * math.pi * phase)) / 2
        if ill > 0.5:                                  # gibbous: lit half plus a lit ellipse on the dark side
            hd.ellipse([r * k - w, 0, r * k + w, 2 * r * k], fill=255)
        else:                                          # crescent: lit half minus a dark ellipse
            hd.ellipse([r * k - w, 0, r * k + w, 2 * r * k], fill=0)
        litmask = ImageChops.multiply(m, hm)
        self.im.paste(lit, (int((cx - r) * k), int((cy - r) * k)), litmask)
        self.d.ellipse(box, outline=(90, 90, 96), width=max(1, round(1.2 * k)))

    def image(self):
        return self.im.reduce(self.k) if self.k > 1 else self.im


def fit_text(canvas, t, weight, size, max_w):
    while size > 20 and canvas.text_width(t, weight, size) > max_w:
        size -= 2
    return size


def placeholder():
    c = Canvas()
    c.text(180, 180, "···", "Thin", 80, FAINT)
    return c.image()


# --------------------------------------------------------------------------- network
def http_json(url, timeout=8):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.load(r)


def fetch_quote(symbol):
    j = http_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1d&interval=15m")
    res = j["chart"]["result"][0]
    meta = res["meta"]
    closes = [c for c in res["indicators"]["quote"][0].get("close", []) if c is not None]
    price = meta["regularMarketPrice"]
    prev = meta.get("chartPreviousClose") or meta.get("previousClose") or price
    return {"price": price, "prev": prev, "closes": closes[-40:], "t": time.time(),
            "currency": meta.get("currency", "")}


def fetch_weather(lat, lon):
    j = http_json("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
                  "&current=temperature_2m,relative_humidity_2m,weather_code,is_day,wind_speed_10m,wind_direction_10m,uv_index"
                  "&daily=weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,uv_index_max"
                  "&timezone=auto&forecast_days=4" % (lat, lon))
    c, d = j["current"], j["daily"]
    return {"temp": c["temperature_2m"], "code": c["weather_code"], "day": bool(c["is_day"]),
            "humidity": c["relative_humidity_2m"], "wind": c["wind_speed_10m"], "wind_dir": c["wind_direction_10m"],
            "uv": c.get("uv_index"), "uv_max": (d.get("uv_index_max") or [None])[0],
            "hi": d["temperature_2m_max"][0], "lo": d["temperature_2m_min"][0],
            "sunrise": d["sunrise"], "sunset": d["sunset"],
            "forecast": [{"date": d["time"][i], "code": d["weather_code"][i], "hi": d["temperature_2m_max"][i],
                          "lo": d["temperature_2m_min"][i]} for i in range(1, min(4, len(d["time"])))],
            "t": time.time()}


def fetch_aqi(lat, lon):
    j = http_json("https://air-quality-api.open-meteo.com/v1/air-quality?latitude=%s&longitude=%s"
                  "&current=european_aqi,pm2_5,pm10&timezone=auto" % (lat, lon))
    c = j["current"]
    return {"aqi": c["european_aqi"], "pm25": c["pm2_5"], "pm10": c["pm10"], "t": time.time()}


PRAYERS = ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"]


def fetch_prayer(day, cfg, tz):
    loc = cfg["location"]
    j = http_json("https://api.aladhan.com/v1/timings/%s?latitude=%s&longitude=%s&method=%s&calendarMethod=UAQ"
                  % (day.strftime("%d-%m-%Y"), loc["lat"], loc["lon"], cfg["prayer"]["method"]))
    out = {}
    for name in PRAYERS:
        hh, mm = j["data"]["timings"][name][:5].split(":")
        out[name] = datetime(day.year, day.month, day.day, int(hh), int(mm), tzinfo=tz)
    h = j["data"]["date"].get("hijri")
    hijri = None
    if h:
        m = int(h["month"]["number"])
        hijri = {"day": int(h["day"]), "month": m, "month_en": HIJRI_MONTHS[m - 1], "month_ar": HIJRI_MONTHS_AR[m - 1],
                 "year": int(h["year"]), "weekday_ar": h["weekday"]["ar"]}
    return out, hijri


def fetch_h2g(hd, hm, hy):
    """Umm al-Qura Hijri -> Gregorian date (official Saudi calendar)."""
    j = http_json("https://api.aladhan.com/v1/hToG/%02d-%02d-%d?calendarMethod=UAQ" % (hd, hm, hy))
    dd, mm, yy = j["data"]["gregorian"]["date"].split("-")
    return date(int(yy), int(mm), int(dd))


def fetch_planes(lat, lon, radius):
    last = None
    for host in ("api.airplanes.live", "api.adsb.lol"):
        try:
            return http_json(f"https://{host}/v2/point/{lat}/{lon}/{int(radius)}", timeout=6).get("ac", [])
        except Exception as e:
            last = e
    raise last


def cpu_temp():
    """The Pi's CPU temperature in °C, or None where there is no sensor (a Mac)."""
    try:
        return int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000
    except Exception:
        return None


# --------------------------------------------------------------------------- astronomy (offline)
def moon_phase(now_utc):
    """0 = new, 0.25 = first quarter, 0.5 = full, 0.75 = last quarter."""
    ref = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    days = (now_utc - ref).total_seconds() / 86400
    return (days / 29.530588853) % 1.0


def moon_name(p):
    names = ["NEW MOON", "WAXING CRESCENT", "FIRST QUARTER", "WAXING GIBBOUS",
             "FULL MOON", "WANING GIBBOUS", "LAST QUARTER", "WANING CRESCENT"]
    return names[int((p * 8 + 0.5) % 8)]


HIJRI_MONTHS = ["Muharram", "Safar", "Rabi' al-Awwal", "Rabi' al-Thani", "Jumada al-Ula", "Jumada al-Akhirah",
                "Rajab", "Sha'ban", "Ramadan", "Shawwal", "Dhu al-Qi'dah", "Dhu al-Hijjah"]
HIJRI_MONTHS_AR = ["محرم", "صفر", "ربيع الأول", "ربيع الثاني", "جمادى الأولى", "جمادى الآخرة",
                   "رجب", "شعبان", "رمضان", "شوال", "ذو القعدة", "ذو الحجة"]


def hijri_tabular(d):
    """Arithmetic (tabular) Islamic date: within a day of Umm al-Qura. Used until the API answers."""
    jd = (1461 * (d.year + 4800 + (d.month - 14) // 12)) // 4 + (367 * (d.month - 2 - 12 * ((d.month - 14) // 12))) // 12 \
        - (3 * ((d.year + 4900 + (d.month - 14) // 12) // 100)) // 4 + d.day - 32075
    l = jd - 1948440 + 10632
    n = (l - 1) // 10631
    l = l - 10631 * n + 354
    j = ((10985 - l) // 5316) * ((50 * l) // 17719) + (l // 5670) * ((43 * l) // 15238)
    l = l - ((30 - j) // 15) * ((17719 * j) // 50) - (j // 16) * ((15238 * j) // 43) + 29
    m = (24 * l) // 709
    day = l - (709 * m) // 24
    year = 30 * n + j - 30
    return {"day": day, "month": m, "month_en": HIJRI_MONTHS[m - 1], "month_ar": HIJRI_MONTHS_AR[m - 1], "year": year,
            "weekday_ar": "", "estimate": True}


# Occasions: Hijri ones come from the Umm al-Qura calendar (the actual day can still move with the moon sighting)
OCCASIONS_H = [(9, 1, "RAMADAN", "رمضان"), (10, 1, "EID AL-FITR", "عيد الفطر"), (12, 9, "DAY OF ARAFAH", "يوم عرفة"),
               (12, 10, "EID AL-ADHA", "عيد الأضحى"), (1, 1, "HIJRI NEW YEAR", "رأس السنة الهجرية")]
OCCASIONS_G = [(2, 22, "FOUNDING DAY", "يوم التأسيس"), (9, 23, "NATIONAL DAY", "اليوم الوطني")]


# --------------------------------------------------------------------------- shared state
def radar_area(cfg, st):
    """(lat, lon, radius_nm) for the radar: the web page's choice, else config.toml."""
    r, loc = st.get("radar") or {}, cfg["location"]
    custom = not r.get("home", True) and r.get("lat") is not None and r.get("lon") is not None
    lat, lon = (r["lat"], r["lon"]) if custom else (loc["lat"], loc["lon"])
    return float(lat), float(lon), float(r.get("radius_nm") or cfg["radar"]["radius_nm"])


class Data:
    def __init__(self, cfg, settings, tz):
        self.cfg, self.settings, self.tz = cfg, settings, tz
        self.lock = threading.Lock()
        self.quotes, self.weather, self.aqi, self.prayer = {}, None, None, {}
        self.hijri = {}                                  # iso date -> dict
        self.occ, self.occ_cache = {}, (None, [])        # (hm, hd, hy) -> Gregorian date from Umm al-Qura; per-day list
        self.kick = set()                                # jobs to run now (e.g. tickers changed on the web page)
        self.gen = 0                                     # bumps when the location changes: older answers are dropped
        self.planes, self.trails = {}, {}
        self.planes_ok = False
        self.new_plane = threading.Event()               # set when an aircraft enters the inner ring
        self.radar_on = threading.Event()
        self.stop = threading.Event()
        self.area = radar_area(cfg, settings.get())     # (lat, lon, radius_nm) the radar covers

    def moved(self, tz):
        """The display is somewhere else now: forget what was fetched for the old place and fetch it again."""
        with self.lock:
            self.gen += 1
            self.tz = tz
            self.weather = self.aqi = None
            self.prayer.clear()
            self.hijri.clear()
            self.kick.update({"weather", "aqi", "prayer"})

    def set_area(self, area):
        """Move or resize the radar: aircraft and trails from the old area are dropped, the new one is fetched now."""
        if area == self.area:
            return
        with self.lock:
            self.area = area
            self.planes.clear()
            self.trails.clear()
            self.planes_ok = False
            self.kick.add("planes")

    def to_nm(self, lat, lon):
        lat0, lon0, _ = self.area
        return ((lon - lon0) * 60 * math.cos(math.radians(lat0)), (lat - lat0) * 60)

    def ingest_planes(self, acs):
        now, seen = time.time(), set()
        inner = self.area[2] / 3
        with self.lock:
            for a in acs:
                if "lat" not in a or "lon" not in a or a.get("alt_baro") == "ground":
                    continue
                h = a.get("hex")
                alt = a.get("alt_baro")
                x, y = self.to_nm(a["lat"], a["lon"])
                was_inner = self.planes.get(h, {}).get("inner", False)
                is_inner = math.hypot(x, y) <= inner
                if is_inner and not was_inner:
                    self.new_plane.set()
                self.planes[h] = {
                    "lat": a["lat"], "lon": a["lon"], "track": a.get("track", a.get("true_heading", 0)) or 0,
                    "gs": a.get("gs", 0) or 0, "alt": alt if isinstance(alt, (int, float)) else None,
                    "name": (a.get("flight") or a.get("r") or h or "").strip(), "type": a.get("t", ""),
                    "t": now, "inner": is_inner}
                self.trails.setdefault(h, deque(maxlen=8)).append((x, y))
                seen.add(h)
            for h in [h for h, p in self.planes.items() if now - p["t"] > 20]:
                self.planes.pop(h, None)
                self.trails.pop(h, None)
            self.planes_ok = True

    def plane_count(self):
        rad = self.area[2]
        with self.lock:
            return sum(1 for p in self.planes.values() if math.hypot(*self.to_nm(p["lat"], p["lon"])) <= rad)

    def worker(self):
        cfg = self.cfg
        loc = cfg["location"]
        next_run = {"quotes": 0, "weather": 0, "aqi": 0, "prayer": 0, "occasions": 20, "planes": 0}
        fails = {"planes": 0}
        while not self.stop.is_set():
            with self.lock:
                for j in self.kick:
                    next_run[j] = 0
                self.kick.clear()
            now = time.time()
            for job in list(next_run):
                if now < next_run[job]:
                    continue
                gen = self.gen
                try:
                    if job == "quotes":
                        for t in self.settings.get()["tickers"]:
                            try:
                                q = fetch_quote(t["symbol"])
                            except Exception as e:                  # one bad symbol must not block the others
                                print(f"[quotes] {t['symbol']}: {e!r}", flush=True)
                                continue
                            with self.lock:
                                self.quotes[t["symbol"]] = q
                        next_run[job] = now + 60
                    elif job == "weather":
                        w = fetch_weather(loc["lat"], loc["lon"])
                        with self.lock:
                            if gen == self.gen:
                                self.weather = w
                        next_run[job] = now + 900
                    elif job == "aqi":
                        a = fetch_aqi(loc["lat"], loc["lon"])
                        with self.lock:
                            if gen == self.gen:
                                self.aqi = a
                        next_run[job] = now + 1800
                    elif job == "prayer":
                        today = datetime.now(self.tz).date()
                        for d in (today, today + timedelta(days=1)):
                            if d.isoformat() not in self.prayer:
                                p, h = fetch_prayer(d, cfg, self.tz)
                                with self.lock:
                                    if gen != self.gen:
                                        break
                                    self.prayer[d.isoformat()] = p
                                    if h:
                                        self.hijri[d.isoformat()] = h
                        next_run[job] = now + 1800
                    elif job == "occasions":
                        today = datetime.now(self.tz).date()
                        for (hm, hd, hy) in self.occasion_keys(today):
                            if (hm, hd, hy) not in self.occ:
                                g = fetch_h2g(hd, hm, hy)
                                with self.lock:
                                    self.occ[(hm, hd, hy)] = g
                                    self.occ_cache = (None, [])
                        next_run[job] = now + 43200
                    elif job == "planes" and self.radar_on.is_set():
                        lat, lon, rad = self.area
                        self.ingest_planes(fetch_planes(lat, lon, rad * 1.15))
                        fails["planes"] = 0
                        next_run[job] = now + cfg["radar"]["poll_seconds"]
                except Exception as e:
                    print(f"[{job}] {e!r}", flush=True)
                    if job == "planes":
                        fails["planes"] += 1
                        next_run[job] = now + min(120, 5 * 2 ** fails["planes"])
                    else:
                        next_run[job] = now + 45
            self.stop.wait(0.5)

    def hijri_for(self, d):
        with self.lock:
            h = self.hijri.get(d.isoformat())
        return h or hijri_tabular(d)

    def occasion_keys(self, today):
        h = self.hijri_for(today)
        return [(m, d, h["year"] + (0 if (m, d) >= (h["month"], h["day"]) else 1)) for m, d, _, _ in OCCASIONS_H]

    def occasions(self, today):
        """Upcoming occasions, soonest first: (date, english, arabic, exact)."""
        if self.occ_cache[0] == today:
            return self.occ_cache[1]
        out = []
        for (m, d, hy), (_, _, en, ar) in zip(self.occasion_keys(today), OCCASIONS_H):
            g = self.occ.get((m, d, hy))
            exact = g is not None
            if g is None:                                  # tabular estimate until the API answers
                for k in range(0, 400):
                    x = today + timedelta(days=k)
                    t = hijri_tabular(x)
                    if (t["year"], t["month"], t["day"]) == (hy, m, d):
                        g = x
                        break
            if g and g >= today:
                out.append((g, en, ar, exact))
        for m, d, en, ar in OCCASIONS_G:
            g = date(today.year, m, d)
            if g < today:
                g = date(today.year + 1, m, d)
            out.append((g, en, ar, True))
        out.sort()
        self.occ_cache = (today, out)
        return out

    def sun_times(self, now):
        """(sunrise, sunset) datetimes for today, from the weather fetch."""
        w = self.weather
        if not w:
            return None, None
        try:
            idx = 0 if now.date().isoformat() == w["sunrise"][0][:10] else 1
            return (datetime.fromisoformat(w["sunrise"][idx]).replace(tzinfo=self.tz),
                    datetime.fromisoformat(w["sunset"][idx]).replace(tzinfo=self.tz))
        except Exception:
            return None, None


# --------------------------------------------------------------------------- slides
def draw_ring_dot(c, frac, r=167):
    a = math.radians(frac * 360 - 90)
    c.circle(180 + math.cos(a) * r, 180 + math.sin(a) * r, 2.2, fill=FG)


def slide_clock(app, now, arg=None):
    c = Canvas()
    t = now.strftime("%H:%M") if app.st["display"].get("clock_24h", True) else now.strftime("%I:%M").lstrip("0")
    c.text(180, 165, t, "Thin", 124)
    c.text(180, 246, now.strftime("%A").upper(), "Light", 15, DIM, track=5)
    c.text(180, 270, now.strftime("%-d %B").upper(), "Light", 15, DIM, track=5)
    draw_ring_dot(c, (now.second + now.microsecond / 1e6) / 60)
    return c.image()


def slide_date(app, now, arg=None):
    c = Canvas()
    c.text(180, 96, now.strftime("%A").upper(), "Light", 16, DIM, track=6)
    c.text(180, 182, str(now.day), "Thin", 150)
    c.text(180, 268, now.strftime("%B %Y").upper(), "Light", 15, DIM, track=5)
    doy = now.timetuple().tm_yday
    c.arc(180, 180, 167, 0, 360, FAINT, 1)
    c.arc(180, 180, 167, -90, -90 + 360 * doy / 366, FG, 1.6)
    return c.image()


def slide_hijri(app, now, arg=None):
    h = app.data.hijri_for(now.date())
    c = Canvas()
    c.text(180, 88, h["month_en"].upper(), "Light", 15, DIM, track=5)
    c.text(180, 172, str(h["day"]), "Thin", 140)
    c.text(180, 246, f"{h['year']} AH", "Light", 15, DIM, track=4)
    c.ar(180, 284, f"{ar_num(h['day'])} {h['month_ar']} {ar_num(h['year'])}", "Light", 19, DIM)
    c.arc(180, 180, 167, 0, 360, FAINT, 1)
    c.arc(180, 180, 167, -90, -90 + 360 * h["day"] / 30, FG, 1.6)
    return c.image()


def slide_arabic(app, now, arg=None):
    """The whole date in Arabic: weekday, Gregorian day/month/year, Hijri date."""
    h = app.data.hijri_for(now.date())
    c = Canvas()
    c.ar(180, 80, AR_WEEKDAYS[now.weekday()], "Light", 26, DIM)
    c.ar(180, 168, ar_num(now.day), "ExtraLight", 118)
    c.ar(180, 246, f"{AR_MONTHS[now.month - 1]} {ar_num(now.year)}", "Light", 22, FG)
    c.line([(156, 276), (204, 276)], FAINT, 1)
    c.ar(180, 304, f"{ar_num(h['day'])} {h['month_ar']} {ar_num(h['year'])} هـ", "Light", 17, DIM)
    return c.image()


def slide_occasions(app, now, arg=None):
    today = now.date()
    h = app.data.hijri_for(today)
    occ = app.data.occasions(today)
    c = Canvas()
    if h["month"] == 9:                                            # Ramadan in progress: count the days
        c.text(180, 84, "RAMADAN", "Light", 15, DIM, track=6)
        c.ar(180, 112, "رمضان", "Light", 20, DIM)
        c.text(180, 190, str(h["day"]), "Thin", 130)
        c.text(180, 262, "DAY", "Light", 14, DIM, track=5)
        c.arc(180, 180, 167, 0, 360, FAINT, 1)
        c.arc(180, 180, 167, -90, -90 + 360 * h["day"] / 30, FG, 1.6)
        eid = next((o for o in occ if o[1] == "EID AL-FITR"), None)
        if eid:
            c.text(180, 290, f"EID IN ABOUT {(eid[0] - today).days} DAYS", "Light", 12, FAINT, track=3)
        return c.image()
    if not occ:
        return placeholder()
    g, en, ar, exact = occ[0]
    days = (g - today).days
    c.text(180, 84, en, "Light", 15, DIM, track=5)
    c.ar(180, 113, ar, "Light", 20, DIM)
    if days == 0:
        c.text(180, 190, "TODAY", "Thin", 64)
    else:
        c.text(180, 190, str(days), "Thin", 130)
        c.text(180, 262, "DAY TO GO" if days == 1 else "DAYS TO GO", "Light", 14, DIM, track=5)
    c.text(180, 290, ("" if exact else "≈ ") + g.strftime("%-d %B %Y").upper(), "Light", 13, FAINT, track=3)
    return c.image()


def slide_price(app, now, idx):
    tks = app.st["tickers"]
    if idx >= len(tks):
        return placeholder()
    tk = tks[idx]
    c = Canvas()
    c.text(180, 92, tk.get("label", tk["symbol"]).upper(), "Regular", 16, DIM, track=6)
    q = app.data.quotes.get(tk["symbol"])
    if not q:
        c.text(180, 180, "···", "Thin", 80, FAINT)
        return c.image()
    chg = (q["price"] / q["prev"] - 1) * 100 if q["prev"] else 0
    col = UP if chg >= 0 else DOWN
    p = f"{q['price']:,.2f}"
    c.text(180, 168, p, "Thin", fit_text(c, p, "Thin", 92, 270))
    c.text(180, 230, f"{'+' if chg >= 0 else '−'}{abs(chg):.2f}%", "Light", 26, col)
    cl = q["closes"]
    if len(cl) > 3:
        lo, hi = min(cl), max(cl)
        span = (hi - lo) or 1
        pts = [(85 + 190 * i / (len(cl) - 1), 296 - 34 * (v - lo) / span) for i, v in enumerate(cl)]
        c.line(pts, col, 1.3)
    return c.image()


def weather_icon(c, code, day, cx, cy):
    s = 62
    if code == 0:
        c.sun(cx, cy, 15) if day else c.moon(cx, cy, 21)
    elif code in (1, 2):
        if day:
            c.sun(cx - 14, cy - 12, 11, a0=170, a1=320)
        else:
            c.moon(cx - 14, cy - 10, 14)
        c.cloud(cx + 6, cy + 6, s * 0.9)
    elif code in (45, 48):
        for i, w in enumerate((46, 36, 46)):
            c.line([(cx - w / 2, cy - 14 + i * 14), (cx + w / 2, cy - 14 + i * 14)], FG, 1.6)
    else:
        c.cloud(cx, cy - 6, s)
        if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
            for dx in (-14, 0, 14):
                c.line([(cx + dx + 3, cy + 16), (cx + dx - 3, cy + 28)], FG, 1.6)
        elif code in (71, 73, 75, 77, 85, 86):
            for dx in (-14, 0, 14):
                c.circle(cx + dx, cy + 23, 1.8, fill=FG)
        elif code in (95, 96, 99):
            c.line([(cx + 3, cy + 13), (cx - 5, cy + 24), (cx + 2, cy + 24), (cx - 4, cy + 35)], FG, 1.6)


def weather_word(code):
    for codes, w in (((0,), "CLEAR"), ((1, 2), "PARTLY CLOUDY"), ((3,), "OVERCAST"), ((45, 48), "FOG"),
                     ((51, 53, 55, 56, 57), "DRIZZLE"), ((61, 63, 65, 66, 67, 80, 81, 82), "RAIN"),
                     ((71, 73, 75, 77, 85, 86), "SNOW"), ((95, 96, 99), "THUNDERSTORM")):
        if code in codes:
            return w
    return ""


def slide_weather(app, now, arg=None):
    w = app.data.weather
    if not w:
        return placeholder()
    c = Canvas()
    weather_icon(c, w["code"], w["day"], 180, 88)
    c.text(180, 188, f"{round(w['temp'])}°", "Thin", 112)
    c.text(180, 252, weather_word(w["code"]), "Light", 14, DIM, track=5)
    c.text(180, 284, f"H {round(w['hi'])}°     L {round(w['lo'])}°", "Light", 15, DIM)
    return c.image()


def icon_into(c, code, day, cx, cy, size):
    """Draw a weather icon at any size: render it full size on its own canvas, scale it, paste it."""
    ic = Canvas()
    weather_icon(ic, code, day, 180, 180)
    k = ic.k
    im = ic.im.crop(((180 - 60) * k, (180 - 60) * k, (180 + 60) * k, (180 + 60) * k))
    px = max(1, int(size * c.k))
    im = im.resize((px, px), Image.LANCZOS)
    c.im.paste(im, (int((cx - size / 2) * c.k), int((cy - size / 2) * c.k)), im.convert("L"))


def slide_forecast(app, now, arg=None):
    w = app.data.weather
    if not w or not w.get("forecast"):
        return placeholder()
    c = Canvas()
    rows = w["forecast"][:3]
    for f, y in zip(rows, [112, 180, 248][:len(rows)]):
        d = date.fromisoformat(f["date"])
        c.text(78, y, d.strftime("%a").upper(), "Light", 15, DIM, anchor="lm", track=4)
        icon_into(c, f["code"], True, 160, y, 46)
        c.text(250, y, f"{round(f['hi'])}°", "Thin", 38, FG, anchor="rm")
        c.text(258, y + 3, f"{round(f['lo'])}°", "Light", 17, DIM, anchor="lm")
    return c.image()


def uv_word(v):
    for lim, w in ((3, "LOW"), (6, "MODERATE"), (8, "HIGH"), (11, "VERY HIGH")):
        if v < lim:
            return w
    return "EXTREME"


def slide_uv(app, now, arg=None):
    w = app.data.weather
    if not w or w.get("uv") is None:
        return placeholder()
    c = Canvas()
    uv = w["uv"]
    c.text(180, 86, "UV INDEX", "Light", 15, DIM, track=6)
    c.text(180, 168, f"{uv:.0f}", "Thin", 120)
    c.text(180, 240, uv_word(uv), "Light", 15, DIM, track=5)
    if w.get("uv_max") is not None:
        c.text(180, 282, f"PEAK TODAY {w['uv_max']:.0f}", "Light", 13, FAINT, track=3)
    c.arc(180, 180, 167, 0, 360, FAINT, 1)
    c.arc(180, 180, 167, -90, -90 + 360 * min(1, uv / 11), FG, 1.6)
    return c.image()


def slide_calendar(app, now, arg=None):
    import calendar
    c = Canvas()
    c.text(180, 66, now.strftime("%B").upper(), "Light", 15, DIM, track=6)
    weeks = calendar.Calendar(firstweekday=6).monthdayscalendar(now.year, now.month)   # Sunday first
    cw = 33
    x0 = 180 - 3 * cw
    rh = 30 if len(weeks) <= 5 else 26
    for i, hd in enumerate("SMTWTFS"):
        c.text(x0 + i * cw, 100, hd, "Regular", 11, DIM if i < 5 else FAINT)
    for r, wk in enumerate(weeks):
        y = 132 + r * rh
        for i, d in enumerate(wk):
            if not d:
                continue
            x = x0 + i * cw
            if d == now.day:
                c.circle(x, y, 12.5, fill=ORANGE)
                c.text(x, y, str(d), "Regular", 15, FG)
            else:
                c.text(x, y, str(d), "Light", 15, FG if i < 5 else DIM)      # Friday and Saturday dimmed
    return c.image()


def local_ip():
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect(("10.255.255.255", 1))                  # no packet is sent; picks the outgoing interface
        ip = sk.getsockname()[0]
        sk.close()
        return ip
    except Exception:
        return None


def qr_matrix(text):
    try:
        import qrcode
        q = qrcode.QRCode(border=0, error_correction=qrcode.constants.ERROR_CORRECT_M)
        q.add_data(text)
        q.make(fit=True)
        return q.get_matrix()
    except Exception:
        return None


def draw_qr(c, app, text):
    """Draw a QR code in the upper middle of the screen; False if it could not be made."""
    if app.qr[0] != text:
        app.qr = (text, qr_matrix(text))
    m = app.qr[1]
    if not m:
        return False
    side = 144
    mod = side / len(m)
    x0, y0 = 180 - side / 2, 140 - side / 2
    c.d.rounded_rectangle([(x0 - 9) * c.k, (y0 - 9) * c.k, (x0 + side + 9) * c.k, (y0 + side + 9) * c.k],
                          radius=8 * c.k, fill=(242, 240, 233))
    for r, row in enumerate(m):
        for q, on in enumerate(row):
            if on:
                c.d.rectangle([(x0 + q * mod) * c.k, (y0 + r * mod) * c.k,
                               (x0 + (q + 1) * mod) * c.k - 1, (y0 + (r + 1) * mod) * c.k - 1], fill=BG)
    return True


CONNECT_SCREEN_S = 60                                    # both keys held 10 s while online: the control page QR


def slide_wifi(app, now=None, arg=None):
    """Wi-Fi setup: join the hotspot, then open the page, then wait while it tries the network."""
    c = Canvas()
    w = app.wifi
    v = w.view()
    if v["stage"] == "starting":
        c.text(180, 150, "WI-FI SETUP", "Light", 14, DIM, track=4)
        c.text(180, 190, "OPENING", "Light", 22, FG)
        return c.image()
    if v["stage"] == "joining":
        c.text(180, 150, "CONNECTING", "Light", 14, DIM, track=4)
        c.text(180, 190, (v["ssid"] or "SAVED WI-FI")[:22], "Light", 22, FG)
        return c.image()
    if v["stage"] == "open":
        url = f"http://{HOTSPOT_IP}:{app.cfg.get('web', {}).get('port', 8080)}/wifi"
        c.text(180, 42, "OPEN SETUP", "Regular", 12, ORANGE, track=3)
        draw_qr(c, app, url)
        c.text(180, 246, url.replace("http://", ""), "Light", 17, FG)
        c.text(180, 272, "CHOOSE YOUR WI-FI ON THE PHONE", "Light", 10, DIM, track=1.5)
        return c.image()
    c.text(180, 42, "SCAN TO SET UP", "Regular", 12, ORANGE, track=3)
    draw_qr(c, app, w.join_qr())
    c.text(180, 246, w.hotspot_ssid, "Light", 17, FG)
    c.text(180, 270, f"PASSWORD  {w.hotspot_password}", "Light", 13, DIM, track=1)
    if v["error"]:
        c.text(180, 298, "COULD NOT JOIN, TRY AGAIN", "Regular", 10, DOWN, track=1.5)
    return c.image()


def night_clock(app, now, arg=None):
    """All night while asleep: the time in deep red on black, with the backlight at the sleep level."""
    c = Canvas()
    t = now.strftime("%H:%M") if app.st["display"].get("clock_24h", True) else now.strftime("%I:%M").lstrip("0")
    c.text(180, 170, t, "Light", 112, NIGHT_RED)
    c.text(180, 250, now.strftime("%a %-d %b").upper(), "Light", 14, NIGHT_RED_DIM, track=4)
    return c.image()


def slide_system(app, now, arg=None):
    """Where to find the control page: a QR code to scan with the phone, the address, a few vitals."""
    c = Canvas()
    if time.time() - app.ip_t > 60:
        app.ip, app.ip_t = local_ip(), time.time()
    port = app.cfg.get("web", {}).get("port", 8080)
    url = f"http://{app.ip}:{port}" if app.ip else None
    if not (url and draw_qr(c, app, url)):
        c.text(180, 140, "NO NETWORK" if not url else url.replace("http://", ""), "Light", 16, DIM, track=3)
    c.text(180, 246, f"{app.ip}:{port}" if app.ip else "", "Light", 17, FG)
    c.text(180, 270, f"{socket.gethostname()}.local:{port}".upper(), "Light", 11, DIM, track=2)
    temp = cpu_temp()
    vit = f"CPU {temp:.0f}°" if temp is not None else ""
    up = int(time.time() - START)
    vit += f"   UP {up // 86400}D {up % 86400 // 3600}H" if up >= 86400 else f"   UP {up // 3600}H {up % 3600 // 60}M"
    c.text(180, 298, vit.strip(), "Light", 12, FAINT, track=3)
    return c.image()


def has_arabic(t):
    return any("\u0600" <= ch <= "\u06ff" or "\ufb50" <= ch <= "\ufeff" for ch in t)


def radio_text(c, y, t, size, fill, max_w, weight="Light", lines=1):
    """Station names and song titles: Arabic or Latin, made smaller to fit, then cut with an ellipsis."""
    t = " ".join(str(t or "").split())
    if not t:
        return
    if has_arabic(t):
        txt, kw = ar_shape(t)
        while size > 14 and c.d.textlength(txt, font=ar_font(weight, round(size * c.k)), **kw) / c.k > max_w:
            size -= 1
        while len(t) > 4 and c.d.textlength(ar_shape(t)[0], font=ar_font(weight, round(size * c.k)),
                                             **ar_shape(t)[1]) / c.k > max_w:
            t = t[:-2].rstrip() + "…"
        return c.ar(180, y, t, weight, size, fill)
    size = fit_text(c, t, weight, size, max_w)
    words, rows = t.split(" "), []
    while words and len(rows) < lines:                 # greedy wrap, the last row takes the rest
        row = words.pop(0)
        while words and c.text_width(row + " " + words[0], weight, size) <= max_w:
            row += " " + words.pop(0)
        rows.append(row)
    if words:
        rows[-1] += " " + " ".join(words)
    while c.text_width(rows[-1], weight, size) > max_w and len(rows[-1]) > 2:
        rows[-1] = rows[-1][:-2].rstrip() + "…"
    y0 = y - (len(rows) - 1) * size * 0.62
    for i, row in enumerate(rows):
        c.text(180, y0 + i * size * 1.24, row, weight, size, fill)


def slide_radio(app, now, arg=None):
    """The station, the song it is playing, a scrolling level band, and the favourites as dots on a tuner arc."""
    c, r = Canvas(), app.radio
    stations = app.st["radio"]["stations"]
    cur = app.st["radio"]["current"] if stations else -1
    if not r.available:
        c.text(180, 160, "RADIO", "Light", 15, DIM, track=6)
        c.text(180, 200, "NEEDS FFMPEG", "Light", 13, FAINT, track=3)
        return c.image()
    if not stations and not r.on:
        c.text(180, 150, "RADIO", "Light", 15, DIM, track=6)
        c.text(180, 196, "ADD STATIONS ON", "Light", 13, FAINT, track=3)
        c.text(180, 218, "THE CONTROL PAGE", "Light", 13, FAINT, track=3)
        return c.image()
    playing = r.on and r.state == "playing"
    dots = "." * (int(time.time() * 2) % 4)
    label, col = {"playing": ("● LIVE", UP), "connecting": ("CONNECTING" + dots, DIM),
                  "reconnecting": ("RECONNECTING" + dots, ORANGE)}.get(r.state if r.on else "", ("RADIO", DIM))
    c.text(180, 84, label, "Light", 13, col, track=5)
    name = r.name if r.on else stations[cur]["name"]
    radio_text(c, 136, name, 30, FG if r.on else DIM, 270, "Light")
    if r.on and r.title:
        radio_text(c, 190, r.title, 15, DIM, 250, "Light", lines=2)
    levels = list(r.levels)[-36:] if playing else []
    levels = [0.0] * (36 - len(levels)) + levels
    for i, lv in enumerate(levels):                    # newest on the right
        x, hh = 92 + i * 5, 1 + lv * 26
        c.line([(x, 250 - hh), (x, 250 + hh)], FG if playing else FAINT, 2.2 if playing else 1.2)
    if len(stations) > 1:                              # favourites on the arc at the top, like a tuner scale
        c.arc(180, 180, 167, -150, -30, FAINT, 1)
        for i in range(len(stations)):
            a = math.radians(-150 + 120 * i / (len(stations) - 1))
            x, y = 180 + math.cos(a) * 167, 180 + math.sin(a) * 167
            on = i == cur and (not r.on or r.url == stations[i]["url"])
            c.circle(x, y, 4.5 if on else 2.4, fill=ORANGE if on else DIM)
    hint = "B  STOP" if r.on else "B  PLAY"
    if len(stations) > 1:
        hint += "   ·   HOLD B  NEXT"
    c.text(180, 300, hint, "Light", 11, FAINT, track=3)
    if stations and cur >= 0 and (not r.on or r.url == stations[cur]["url"]):   # not while trying one from the page
        c.text(180, 322, f"{cur + 1} / {len(stations)}", "Light", 11, FAINT, track=3)
    return c.image()


def compass(deg):
    return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][int((deg + 22.5) // 45) % 8]


def slide_wind(app, now, arg=None):
    w = app.data.weather
    if not w:
        return placeholder()
    c = Canvas()
    c.text(180, 86, "WIND", "Light", 15, DIM, track=6)
    c.text(180, 160, f"{round(w['wind'])}", "Thin", 112)
    c.text(180, 222, f"KM/H  ·  {compass(w['wind_dir'])}", "Light", 14, DIM, track=4)
    a = math.radians(w["wind_dir"] + 180 - 90)                       # arrow points where the wind goes
    cx, cy, r = 180, 180, 167
    c.circle(cx + math.cos(a) * r, cy + math.sin(a) * r, 3, fill=FG)
    c.text(180, 276, f"HUMIDITY {round(w['humidity'])}%", "Light", 15, DIM, track=3)
    return c.image()


def aqi_word(v):
    for lim, w in ((20, "GOOD"), (40, "FAIR"), (60, "MODERATE"), (80, "POOR"), (100, "VERY POOR")):
        if v <= lim:
            return w
    return "EXTREMELY POOR"


def slide_aqi(app, now, arg=None):
    a = app.data.aqi
    if not a:
        return placeholder()
    c = Canvas()
    c.text(180, 86, "AIR QUALITY", "Light", 15, DIM, track=6)
    c.text(180, 168, f"{round(a['aqi'])}", "Thin", 120)
    c.text(180, 240, aqi_word(a["aqi"]), "Light", 15, DIM, track=5)
    c.text(180, 282, f"PM2.5  {a['pm25']:.0f}     PM10  {a['pm10']:.0f}", "Light", 14, DIM)
    c.arc(180, 180, 167, 0, 360, FAINT, 1)
    c.arc(180, 180, 167, -90, -90 + 360 * min(1, a["aqi"] / 100), FG, 1.6)
    return c.image()


def slide_sun(app, now, arg=None):
    rise, sset = app.data.sun_times(now)
    if not rise:
        return placeholder()
    c = Canvas()
    day = rise <= now < sset
    total = (sset - rise).total_seconds()
    frac = max(0, min(1, (now - rise).total_seconds() / total)) if day else 0
    c.arc(180, 180, 167, 180, 360, FAINT, 1)                           # day arc, horizon to horizon
    if day:
        c.arc(180, 180, 167, 180, 180 + 180 * frac, FG, 1.6)
        a = math.radians(180 + 180 * frac)
        c.sun(180 + math.cos(a) * 167, 180 + math.sin(a) * 167, 7, lw=1.4)
    else:
        c.moon(180, 70, 14)
    c.text(180, 150, "SUNRISE" if not day else "SUNSET", "Light", 14, DIM, track=5)
    c.text(180, 196, (rise if not day and now < rise else sset).strftime("%H:%M"), "Thin", 84)
    left = (sset - now) if day else (rise + timedelta(days=1 if now > sset else 0) - now)
    h, m = int(left.total_seconds() // 3600), int(left.total_seconds() % 3600 // 60)
    c.text(180, 258, f"{h}H {m:02d}M {'OF DAYLIGHT LEFT' if day else 'TO SUNRISE'}", "Light", 13, DIM, track=3)
    c.text(180, 290, f"↑ {rise.strftime('%H:%M')}     ↓ {sset.strftime('%H:%M')}", "Light", 14, DIM)
    return c.image()


def slide_moon(app, now, arg=None):
    p = moon_phase(now.astimezone(timezone.utc))
    ill = (1 - math.cos(2 * math.pi * p)) / 2
    c = Canvas()
    c.moon_phase(180, 150, 72, p)
    c.text(180, 262, moon_name(p), "Light", 15, DIM, track=5)
    c.text(180, 292, f"{round(ill * 100)}% ILLUMINATED", "Light", 13, DIM, track=3)
    return c.image()


def prayer_events(app):
    ev = []
    with app.data.lock:
        for day in sorted(app.data.prayer):
            ev += [(dt, n) for n, dt in app.data.prayer[day].items()]
    return sorted(ev)


def slide_prayer(app, now, arg=None):
    """Countdown to the next prayer; with a prayer's name as arg (its time has come), that prayer now."""
    ev = prayer_events(app)
    if isinstance(arg, str):
        due = max((e for e in ev if e[1] == arg and e[0] <= now), default=None, key=lambda e: e[0])
        if due:
            c = Canvas()
            c.arc(180, 180, 167, 0, 360, ORANGE, 1.6)
            c.text(180, 116, "PRAYER TIME", "Light", 13, DIM, track=6)
            c.text(180, 180, arg.upper(), "Thin", fit_text(c, arg.upper(), "Thin", 72, 290))
            c.text(180, 250, due[0].strftime("%H:%M"), "Light", 22, FG)
            return c.image()
    nxt = next(((dt, n) for dt, n in ev if dt > now), None)
    if not nxt:
        return placeholder()
    c = Canvas()
    dt, name = nxt
    prev = max((e for e in ev if e[0] <= now), default=None, key=lambda e: e[0])
    start = prev[0] if prev else dt - timedelta(hours=6)
    frac = max(0, min(1, (now - start).total_seconds() / max(1, (dt - start).total_seconds())))
    c.arc(180, 180, 167, 0, 360, FAINT, 1)
    c.arc(180, 180, 167, -90, -90 + 360 * frac, FG, 1.6)
    secs = int((dt - now).total_seconds())
    h, m = secs // 3600, (secs % 3600) // 60
    c.text(180, 104, name.upper(), "Regular", 18, DIM, track=8)
    if h:
        c.text(180, 182, f"{h}:{m:02d}", "Thin", 110)
        c.text(180, 248, "HOURS", "Light", 12, DIM, track=5)
    else:
        c.text(180, 182, f"{max(m, 1)}", "Thin", 120)
        c.text(180, 248, "MINUTES", "Light", 12, DIM, track=5)
    c.text(180, 284, dt.strftime("%H:%M"), "Light", 17, DIM)
    return c.image()


def slide_worldclock(app, now, arg=None):
    cities = app.st.get("worldclock", [])[:3]
    c = Canvas()
    if not cities:
        return placeholder()
    ys = {1: [180], 2: [140, 220], 3: [112, 180, 248]}[len(cities)]
    for (city, y) in zip(cities, ys):
        try:
            t = now.astimezone(ZoneInfo(city["tz"]))
        except Exception:
            continue
        off = round((t.utcoffset() - now.utcoffset()).total_seconds() / 3600)
        c.text(84, y - 8, city["name"], "Light", 13, DIM, anchor="lm", track=4)
        c.text(84, y + 10, f"{off:+d} H" if off else "SAME", "Light", 10, FAINT, anchor="lm", track=3)
        c.text(276, y, t.strftime("%H:%M"), "Thin", 40, anchor="rm")
    return c.image()


def slide_countdown(app, now, arg=None):
    cd = app.st.get("countdown", {})
    try:
        target = date.fromisoformat(cd.get("date", ""))
    except Exception:
        return placeholder()
    days = (target - now.date()).days
    c = Canvas()
    c.text(180, 92, cd.get("label", "").upper()[:16], "Light", 15, DIM, track=6)
    c.text(180, 178, str(abs(days)), "Thin", 140)
    c.text(180, 262, "DAYS TO GO" if days > 0 else ("TODAY" if days == 0 else "DAYS AGO"), "Light", 14, DIM, track=5)
    c.text(180, 292, target.strftime("%-d %B %Y").upper(), "Light", 13, FAINT, track=3)
    return c.image()


def slide_progress(app, now, arg=None):
    c = Canvas()
    yday = now.timetuple().tm_yday
    ylen = 366 if (now.year % 4 == 0 and (now.year % 100 or not now.year % 400)) else 365
    import calendar
    mlen = calendar.monthrange(now.year, now.month)[1]
    rows = [("DAY", (now.hour * 60 + now.minute) / 1440), ("MONTH", (now.day - 1 + now.hour / 24) / mlen),
            ("YEAR", (yday - 1 + now.hour / 24) / ylen)]
    for i, (label, f) in enumerate(rows):
        y = 112 + i * 68
        c.text(84, y - 18, label, "Light", 12, DIM, anchor="lm", track=5)
        c.text(276, y - 18, f"{f * 100:.0f}%", "Light", 14, FG, anchor="rm")
        c.line([(84, y + 4), (276, y + 4)], FAINT, 2)
        c.line([(84, y + 4), (84 + 192 * f, y + 4)], FG, 2)
    return c.image()


# --------------------------------------------------------------------------- photo
class Photos:
    EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

    def __init__(self, cfg):
        self.folder = Path(cfg["photos"]["folder"]).expanduser()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.shuffle = cfg["photos"].get("shuffle", True)
        self.queue, self.current, self.current_name, self.pinned = [], None, "", None

    def files(self):
        return [p for p in sorted(self.folder.rglob("*"))
                if p.suffix.lower() in self.EXT and p.is_file()
                and not any(part.startswith(".") for part in p.relative_to(self.folder).parts)]   # skips .thumbs/

    def load(self, p):
        try:
            im = Image.open(p)
            im.draft("RGB", (S * 2, S * 2))
            im = ImageOps.exif_transpose(im).convert("RGB")
            self.current = ImageOps.fit(im, (S, S), Image.LANCZOS)
            self.current_name = p.name
            return True
        except Exception as e:
            print(f"[photo] {p.name}: {e!r}", flush=True)
            return False

    def next(self):
        if self.pinned is not None:                      # chosen on the web page: shown on the next photo slide
            p, self.pinned = self.pinned, None
            if self.load(p):
                return True
        if not self.queue:
            self.queue = self.files()
            if self.shuffle:
                random.shuffle(self.queue)
        while self.queue:
            p = self.queue.pop()
            if p.exists() and self.load(p):
                return True
        return False

    def show(self, p):
        """Show this photo now (the web page then jumps to the photo slide)."""
        self.pinned = Path(p)
        return Path(p).is_file()

    def add_next(self, p):
        self.queue.append(Path(p))                       # pop() takes from the end: a fresh upload comes up next

    def forget(self, p):
        self.queue = [q for q in self.queue if q != Path(p)]


# --------------------------------------------------------------------------- radar
def fmt_alt(alt):
    if alt is None:
        return ""
    return f"FL{int(alt / 100):03d}" if alt >= 18000 else f"{int(alt):,} ft"


def slide_radar(app, now, arg=None):
    cfg, data = app.cfg, app.data
    R, cx, cy, rad = 168, 180, 180, data.area[2]
    scale = R / rad
    c = Canvas()
    for f in (1 / 3, 2 / 3, 1):
        c.circle(cx, cy, R * f, outline=FAINT, width=1)
    c.text(cx, cy - R + 14, "N", "Light", 11, DIM)
    c.circle(cx, cy, 2.5, outline=DIM, width=1)
    t_now = time.time()
    rows = []
    with data.lock:
        for h, p in data.planes.items():
            dt = t_now - p["t"]
            x, y = data.to_nm(p["lat"], p["lon"])
            if p["gs"]:
                d_nm = p["gs"] * dt / 3600
                a = math.radians(p["track"])
                x += d_nm * math.sin(a)
                y += d_nm * math.cos(a)
            dist = math.hypot(x, y)
            if dist <= rad * 1.02:
                rows.append((dist, h, p, x, y, list(data.trails.get(h, []))))
    rows.sort(key=lambda r: r[0])
    for i, (dist, h, p, x, y, trail) in enumerate(rows):
        px, py = cx + x * scale, cy - y * scale
        pts = [(cx + tx * scale, cy - ty * scale) for tx, ty in trail] + [(px, py)]
        for j in range(len(pts) - 1):
            g = int(30 + 90 * (j + 1) / (len(pts) - 1))
            c.line([pts[j], pts[j + 1]], (g, g, g + 4), 1)
        a = math.radians(p["track"])
        ux, uy = math.sin(a), -math.cos(a)
        L, Wd = 9.5, 4.6
        tip = (px + ux * L, py + uy * L)
        l = (px - ux * L * 0.6 - uy * Wd, py - uy * L * 0.6 + ux * Wd)
        r = (px - ux * L * 0.6 + uy * Wd, py - uy * L * 0.6 - ux * Wd)
        c.poly([tip, l, (px - ux * L * 0.2, py - uy * L * 0.2), r], FG if i == 0 else (205, 205, 210))
        if i == 0:
            c.circle(px, py, 12, outline=DIM, width=1)
    if rows:
        dist, h, p = rows[0][:3]
        c.text(cx, 300, p["name"] or h.upper(), "Regular", 17, FG, track=3)
        sub = "  ·  ".join(s for s in (fmt_alt(p["alt"]), f"{dist:.1f} nm") if s)
        c.text(cx, 322, sub, "Light", 13, DIM)
    else:
        c.text(cx, 306, "NO AIRCRAFT" if data.planes_ok else "···", "Light", 12, DIM, track=5)
    return c.image()


def boot_title():
    """PULTWERK BIOS and the first letters of the running release."""
    name = HERE.name if HERE.parent.name == "releases" else "DEV"
    return f"PULTWERK BIOS {'LOCAL' if name.startswith('install') else name[:6]}"


def post_checks(app):
    """Lines for the start-up check, each (label, fn) with fn() -> (text, ok). They read the live state."""
    def memory():
        try:
            kb = next(int(l.split()[1]) for l in open("/proc/meminfo") if l.startswith("MemTotal"))
            return f"{kb // 1024}MB", True
        except Exception:
            return "OK", True

    def sound():
        if not (app.sound and app.sound.enabled):
            return "NONE", False
        return ("MUTED", True) if app.st["sound"]["muted"] else ("OK", True)

    def network():
        if app.wifi and app.wifi.active:
            return "SETUP", False
        ip = local_ip()
        return (ip, True) if ip else ("NO LINK", False)

    def clock():
        now = datetime.now(app.tz)
        return (now.strftime("%H:%M"), True) if now.year >= 2025 else ("NOT SET", False)

    return [("MEMORY", memory), ("DISPLAY", lambda: (f"{S}X{S}", True)),
            ("GAUGE", lambda: ("NONE", True) if isinstance(app.gauge, NullGauge) else ("OK", True)),
            ("SOUND", sound), ("NETWORK", network), ("CLOCK", clock)]


RENDERERS = {"photo": None, "orbit": None, "needle": None, "clock": slide_clock, "date": slide_date, "hijri": slide_hijri, "arabic": slide_arabic,
             "occasions": slide_occasions, "price": slide_price, "weather": slide_weather, "forecast": slide_forecast,
             "uv": slide_uv, "wind": slide_wind, "aqi": slide_aqi, "sun": slide_sun, "moon": slide_moon,
             "prayer": slide_prayer, "worldclock": slide_worldclock, "countdown": slide_countdown,
             "calendar": slide_calendar, "progress": slide_progress, "system": slide_system, "radio": slide_radio,
             "retro": None}
ANNOUNCE_SECONDS = 15                  # how long an announcement's screen stays up
RETRO_FPS = 15                         # frame rate asked for while something moves; the Pi manages about 10-15
SLEEP_FPS = 6                          # sleep animations move slowly
SLEEP_ROTATE_S = 120                   # each sleep animation plays this long, then the next
ALARM_EVERY_S = 5                      # how often the CPU temperature is checked
ALARM_SIREN_S = 30                     # the siren repeats this often while the alarm shows
ALARM_SNOOZE_S = 600                   # a key hides the alarm this long (unless it gets 3 °C hotter)
ALARM_CLEAR_C = 5                      # the alarm ends this far under the limit
GAMES = {"orbit": orbit.Orbit, "needle": needle.Needle}   # screen id -> game; each is its own screen
SLEEP_PREVIEW_S = 5                    # and this long each in the preview from the page
NIGHT_RED = (200, 0, 0)                # the red clock at night: deep red only, so little light and no blue
NIGHT_RED_DIM = (90, 0, 0)
RADIO_FPS = 8                          # the radio screen's level band moves at this rate
WAKE_RING_S = 900                      # a wake-up alarm nobody answers stops after this
WAKE_LATE_S = 600                      # an alarm missed by a restart still rings within this long
WAKE_RAMP_S = 30                       # it gets louder over this long
WAKE_CHIME_S = 2                       # the tone repeats this often
WAKE_RADIO_S = 12                      # this long without the radio playing: the tone rings instead
RADIO_RESUME_S = 600                   # after a restart (an update) within this long, the radio plays on


# --------------------------------------------------------------------------- gauge
class Gauge:
    """SG90 on a GPIO. Powered only while moving, then released, so it neither hums nor jitters."""

    def __init__(self, cfg):
        from gpiozero import AngularServo, LED
        g = cfg["gauge"]
        self.cfg = g
        self.servo = AngularServo(g["servo_pin"], min_angle=-90, max_angle=90,
                                  min_pulse_width=0.5 / 1000, max_pulse_width=2.5 / 1000)
        self.servo.detach()
        self.led = LED(g["backlight_pin"]) if g.get("backlight_pin", -1) >= 0 else None
        self.angle = None
        self.lock = threading.Lock()

    def move(self, angle):
        angle = max(-90, min(90, angle))
        if self.angle is not None and abs(angle - self.angle) < 1.0:
            return
        with self.lock:
            self.servo.angle = angle
            time.sleep(self.cfg.get("settle_seconds", 0.6) * (1 if self.angle is not None else 2))
            self.servo.detach()
            self.angle = angle

    def park(self):
        self.move(self.cfg.get("park_angle", self.cfg["min_angle"]))

    def frac_angle(self, frac):
        a0, a1 = self.cfg["min_angle"], self.cfg["max_angle"]
        return a0 + (a1 - a0) * max(0.0, min(1.0, frac))

    def show(self, frac):
        self.move(self.frac_angle(frac))

    def follow(self, frac):
        """Keep the servo powered and on frac, for a game; never waits (skips while a move is running)."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            self.angle = max(-90, min(90, self.frac_angle(frac)))
            self.servo.angle = self.angle
        finally:
            self.lock.release()

    def release(self):
        """After follow(): let the servo go limp again."""
        with self.lock:
            self.servo.detach()

    def backlight(self, on):
        if self.led:
            (self.led.on if on else self.led.off)()

    def sweep(self):
        for a in (self.cfg["min_angle"], self.cfg["max_angle"], (self.cfg["min_angle"] + self.cfg["max_angle"]) / 2):
            self.move(a)
            time.sleep(0.4)


class NullGauge:
    angle = None
    def move(self, a): self.angle = a
    def park(self): pass
    def show(self, f): self.angle = f
    def follow(self, f): self.angle = f
    def release(self): pass
    def backlight(self, on): pass
    def sweep(self): pass


def gauge_value(app, metric, now):
    """Return (value, fraction 0..1) for the chosen metric, or None if unknown yet."""
    d = app.data
    m = next((m for m in GAUGE_METRICS if m["id"] == metric), None)
    if not m or metric == "off":
        return None
    v = None
    if metric == "temp" and d.weather:
        v = d.weather["temp"]
    elif metric == "humidity" and d.weather:
        v = d.weather["humidity"]
    elif metric == "wind" and d.weather:
        v = d.weather["wind"]
    elif metric == "aqi" and d.aqi:
        v = d.aqi["aqi"]
    elif metric == "price_change":
        tks = app.st["tickers"]
        q = d.quotes.get(tks[0]["symbol"]) if tks else None
        if q and q["prev"]:
            v = (q["price"] / q["prev"] - 1) * 100
    elif metric == "prayer":
        ev = prayer_events(app)
        nxt = next(((dt, n) for dt, n in ev if dt > now), None)
        prev = max((e for e in ev if e[0] <= now), default=None, key=lambda e: e[0])
        if nxt and prev:
            v = 100 * (now - prev[0]).total_seconds() / max(1, (nxt[0] - prev[0]).total_seconds())
    elif metric == "daylight":
        rise, sset = d.sun_times(now)
        if rise:
            v = 100 * max(0, min(1, (sset - now).total_seconds() / max(1, (sset - rise).total_seconds())))
    elif metric == "moon":
        v = 100 * (1 - math.cos(2 * math.pi * moon_phase(now.astimezone(timezone.utc)))) / 2
    elif metric == "planes":
        v = d.plane_count() if d.planes_ok else None
    elif metric == "uv" and d.weather and d.weather.get("uv") is not None:
        v = d.weather["uv"]
    elif metric == "year":
        yday = now.timetuple().tm_yday
        v = 100 * (yday - 1 + now.hour / 24) / (366 if now.year % 4 == 0 and (now.year % 100 or not now.year % 400) else 365)
    elif metric == "hijri_month":
        v = 100 * d.hijri_for(now.date())["day"] / 30
    elif metric == "day":
        v = 100 * (now.hour * 60 + now.minute) / 1440
    elif metric == "cpu_temp":
        try:
            v = int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000
        except Exception:
            v = None
    if v is None:
        return None
    return v, (v - m["min"]) / (m["max"] - m["min"])


# --------------------------------------------------------------------------- sound
class Sound:
    """Short tones played with aplay on the I2S amp.

    keep_open (default): one aplay runs all the time and gets silence between sounds, so the I2S clock
    never stops and the MAX98357A does not pop. Otherwise each sound starts its own aplay."""

    BLOCK_S = 0.02                                       # 20 ms blocks to the open aplay
    MAX_WAITING_S = 3                                    # drop a sound when this much is already queued
    DUCK = 0.3                                           # the radio drops to this while a tone plays
    RADIO_PIPE_S = 0.15                                  # more in the pipe while the radio plays: no gaps when busy

    def __init__(self, cfg):
        self.cfg = cfg["sound"]
        self.rate = int(self.cfg.get("sample_rate", 22050))
        self.lock = threading.Lock()
        self.enabled = bool(self.cfg.get("enabled", True)) and shutil.which("aplay") is not None
        self.keep_open = bool(self.cfg.get("keep_open", True))
        self.pending = bytearray()                       # raw PCM waiting for the open aplay
        self.cache = {}
        self.radio = None                                # radio.Radio, mixed under the tones
        self.duck = 1.0
        if not self.enabled:
            print("[sound] aplay not found or sound disabled; silent", flush=True)
        elif self.keep_open:
            threading.Thread(target=self._stream, daemon=True).start()

    def _stream(self):
        block = int(self.rate * self.BLOCK_S) * 2
        silence = b"\0" * block
        cmd = ["aplay", "-q", "-D", self.cfg.get("device", "default"), "-t", "raw", "-f", "S16_LE", "-c", "1",
               "-r", str(self.rate), "--buffer-time=100000", "-"]
        while True:
            p = None
            try:
                p = subprocess.Popen(cmd, stdin=subprocess.PIPE)          # its errors go to the journal
                pipe = self._pipe_size(p, 4096)
                while True:
                    with self.lock:
                        chunk = bytes(self.pending[:block])
                        del self.pending[:block]
                    radio = self.radio.read(block) if self.radio else None
                    want = max(4096, int(self.rate * self.RADIO_PIPE_S) * 2) if radio is not None else 4096
                    if want != pipe:
                        pipe = self._pipe_size(p, want, pipe)
                    if radio is not None:
                        out = self._mix(radio, chunk, block)
                    else:
                        self.duck = 1.0
                        out = chunk.ljust(block, b"\0") if chunk else silence
                    p.stdin.write(out)                   # blocks: paces the loop
                    p.stdin.flush()
            except Exception as e:
                print(f"[sound] aplay stopped: {e!r}; reopening", flush=True)
            if p:
                try:
                    p.stdin.close()
                except OSError:
                    pass
                p.kill()
                p.wait()
            time.sleep(2)

    @staticmethod
    def _pipe_size(p, size, old=None):
        """A 64 KB pipe would hold ~1.5 s of silence ahead of each sound, so keep it small; a bit larger
        while the radio plays, so a busy moment does not leave a gap."""
        try:
            import fcntl
            fcntl.fcntl(p.stdin, fcntl.F_SETPIPE_SZ, size)
            return size
        except (ImportError, AttributeError, OSError):
            return old if old is not None else size      # shrinking fails while the pipe is fuller: later

    def _mix(self, radio, chunk, block):
        """Radio (float samples, volume applied) plus the tones; the radio dips while a tone plays."""
        target = self.DUCK if chunk else 1.0
        new = target if target < self.duck else self.duck + (target - self.duck) * 0.25   # quick down, slow up
        x = radio * np.linspace(self.duck, new, len(radio), dtype=np.float32)
        self.duck = new
        if chunk:
            x += np.frombuffer(chunk.ljust(block, b"\0"), "<i2")
        return np.clip(x, -32768, 32767).astype("<i2").tobytes()

    def _tone(self, notes, vol):
        """notes: list of (freq_hz, seconds, gap_seconds[, voice]) with a soft envelope on each note.
        voice "sine" (the default) is a soft sine; "chip" is a band-limited pulse wave, like old consoles."""
        r, parts = self.rate, []
        for f, dur, gap, *voice in notes:
            n = int(r * dur)
            i = np.arange(n)
            att, rel = max(1, int(r * 0.008)), max(1, int(r * min(0.08, dur / 2)))
            env = np.minimum(1.0, np.minimum(i / att, (n - i) / rel))
            ph = 2 * np.pi * f * i / r
            if voice and voice[0] == "chip":                     # 25 % pulse, harmonics kept under Nyquist
                s = sum(2 / (k * np.pi) * np.sin(k * np.pi * 0.25) * np.cos(k * ph)
                        for k in range(1, min(10, int(r / 2 / f) + 1)))
            else:
                s = np.sin(ph) * 0.8 + np.sin(2 * ph) * 0.15
            parts.append((s * env * vol * 32000).astype("<i2").tobytes())
            parts.append(b"\0\0" * int(r * gap))
        return b"".join(parts)

    def _wav(self, pcm):
        pad = b"\0\0" * int(self.rate * 0.06)                # 60 ms of silence each side hides the amp's start click
        pcm = pad + pcm + pad
        hdr = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ", 16, 1, 1,
                          self.rate, self.rate * 2, 2, 16, b"data", len(pcm))
        return hdr + pcm

    PATTERNS = {
        "key":    [(1900, 0.018, 0)],
        "hour":   [(880, 0.28, 0)],
        "prayer": [(660, 0.22, 0.08), (880, 0.34, 0)],
        "price":  [(988, 0.10, 0.05), (1319, 0.10, 0.05), (988, 0.16, 0)],
        "plane":  [(1200, 0.03, 0.06), (1200, 0.03, 0)],
        "boot":   [(392, 0.07, 0, "chip"), (523, 0.07, 0, "chip"), (659, 0.07, 0, "chip"), (784, 0.07, 0, "chip"),
                   (1047, 0.08, 0.05, "chip"), (784, 0.07, 0, "chip"), (1047, 0.38, 0, "chip")],
        "game_start": [(523, 0.05, 0, "chip"), (659, 0.05, 0, "chip"), (784, 0.05, 0, "chip"), (1047, 0.12, 0, "chip")],
        "game_hit":   [(1047, 0.05, 0, "chip")],
        "game_perfect": [(1319, 0.05, 0.02, "chip"), (1760, 0.09, 0, "chip")],
        "game_level": [(784, 0.05, 0.02, "chip"), (1175, 0.08, 0, "chip")],
        "alarm":      [(880, 0.16, 0, "chip"), (622, 0.16, 0, "chip")] * 3,
        "wake":       [(659, 0.12, 0.03, "chip"), (784, 0.12, 0.03, "chip"), (988, 0.12, 0.03, "chip"), (1319, 0.34, 0, "chip")],
        "game_over":  [(659, 0.10, 0, "chip"), (523, 0.10, 0, "chip"), (415, 0.10, 0, "chip"), (330, 0.32, 0, "chip")],
    }

    def pcm(self, event, volume):
        """The event's sound as raw PCM, made once per volume."""
        vol = (max(1, min(100, volume)) / 100) ** 1.6                   # perceptual-ish volume curve
        key = (event, round(vol, 4))
        if key not in self.cache:
            self.cache[key] = self._tone(self.PATTERNS[event], vol)
        return self.cache[key]

    def hush(self):
        """Drop the sounds still waiting to play."""
        with self.lock:
            self.pending.clear()

    def play(self, event, volume):
        if not self.enabled or event not in self.PATTERNS:
            return
        pcm = self.pcm(event, volume)
        if self.keep_open:
            with self.lock:
                if len(self.pending) > self.MAX_WAITING_S * self.rate * 2:
                    return
                self.pending += pcm
            return
        data = self._wav(pcm)

        def run():
            with self.lock:
                try:
                    subprocess.run(["aplay", "-q", "-D", self.cfg.get("device", "default"), "-"],
                                   input=data, timeout=5, check=False)
                except Exception as e:
                    print(f"[sound] {e!r}", flush=True)
        threading.Thread(target=run, daemon=True).start()


# --------------------------------------------------------------------------- hardware
class Screen:
    def __init__(self, cfg):
        from gc9b72 import GC9B72
        d = cfg["display"]
        self.lcd = GC9B72(dc=d["dc"], rst=d["rst"], bl=d["bl"], speed_hz=d["speed_hz"], rotation=d.get("rotation", 0))
        self.level = 80
        self.on(True)

    def show(self, im):
        self.lcd.show_image(im)

    def on(self, state):
        if state:
            try:
                self.lcd.reset()
                self.lcd.init()
            except Exception as e:
                print(f"[display] re-init failed: {e!r}", flush=True)
            self.lcd.backlight_pwm(self.level)
        else:
            self.lcd.backlight_pwm(0)
            self.lcd.backlight(False)

    def set_level(self, pct):
        if pct != self.level:
            self.level = pct
            self.lcd.backlight_pwm(pct)

    def close(self):
        self.lcd.close()


class NullScreen:
    level = 80
    def show(self, im): pass
    def set_level(self, pct): self.level = pct
    def on(self, state): pass
    def close(self): pass


def setup_buttons(cfg, events):
    from gpiozero import Button
    b = cfg["buttons"]
    a = Button(b["cycle"], pull_up=True, bounce_time=0.03, hold_time=b.get("long_press_seconds", 1.5))
    r = Button(b["radar"], pull_up=True, bounce_time=0.03, hold_time=b.get("long_press_seconds", 1.5))
    both_s = b.get("both_seconds", 3)
    setup_s = b.get("setup_seconds", 10)                       # keep holding both: the Wi-Fi setup screen
    st = {"held": False, "b_held": False, "both": False, "timers": []}   # both: the keys were down together; no single action
    lock = threading.Lock()

    def both_down():
        with lock:
            if st["both"]:
                return
            st["both"] = True
            st["timers"] = []
            for secs, ev in ((both_s, "AB_long"), (setup_s, "AB_setup")):
                if secs and secs > 0:
                    t = threading.Timer(secs, lambda ev=ev: a.is_pressed and r.is_pressed and events.put(ev))
                    t.daemon = True
                    t.start()
                    st["timers"].append(t)

    def released():
        with lock:
            if st["both"] and not a.is_pressed and not r.is_pressed:
                st["both"] = False
                for t in st["timers"]:
                    t.cancel()

    def a_pressed():
        events.put(f"A_down@{time.monotonic():.4f}")                                    # raw key state, for the game
        if r.is_pressed:
            both_down()

    def a_held():
        if st["both"] or r.is_pressed:
            return
        st["held"] = True
        events.put("A_long")

    def a_released():
        events.put(f"A_up@{time.monotonic():.4f}")
        if not st["held"] and not st["both"]:
            events.put("A_short")
        st["held"] = False
        released()

    def r_pressed():
        events.put(f"B_down@{time.monotonic():.4f}")
        if a.is_pressed:
            both_down()

    def r_held():                                               # the radio screen: next station; elsewhere as B
        if st["both"] or a.is_pressed:
            return
        st["b_held"] = True
        events.put("B_long")

    def r_released():                                           # on release, so holding both does not open the radar
        events.put(f"B_up@{time.monotonic():.4f}")
        if not st["both"] and not st["b_held"]:
            events.put("B")
        st["b_held"] = False
        released()

    a.when_pressed, a.when_held, a.when_released = a_pressed, a_held, a_released
    r.when_pressed, r.when_held, r.when_released = r_pressed, r_held, r_released
    return a, r


# --------------------------------------------------------------------------- app
class App:
    def __init__(self, cfg, settings, screen, events, gauge=None, sound=None):
        self.cfg, self.settings, self.screen, self.events = cfg, settings, screen, events
        self.home = dict(cfg["location"]), cfg["prayer"]["method"]   # config.toml, when the page sets no location
        self.wifi = None                                         # WifiSetup: the hotspot takes over the screen
        self.st = settings.get()
        self.st_version = settings.version
        self.apply_location()
        self.tz = ZoneInfo(cfg["location"]["timezone"])
        self.data = Data(cfg, settings, self.tz)
        self.photos = Photos(cfg)
        self.gauge = gauge or NullGauge()
        self.sound = sound
        self.brightness = self.st["display"]["brightness"]
        self.slides, self.idx, self.slide_t = [], -1, 0.0
        self.radar, self.radar_t = False, 0.0
        self.override, self.override_sched = None, None
        self.asleep = False
        self.last_img, self.last_crc = None, None
        self.gauge_t, self.gauge_value = 0.0, None
        self.last_hour, self.prayer_done, self.price_alerted = None, set(), {}
        self.ip, self.ip_t, self.qr = None, 0.0, (None, None)
        self.offline = False                                     # demo mode: no network fetches
        self.boot_until = 0.0                                    # System screen (QR to the web page) after start-up
        self.joined_until = 0.0                                  # monotonic: keep the QR up after joining a network
        self.boot_seq, self.boot_t0 = None, 0.0                  # retro.BootSequence while it plays
        self.takeover = None                                     # a screen shown for a while outside the rotation
        self.fade_next = False
        self.last_input = 0.0                                    # a key or the web page; announcements hold back
        self.anim, self.anim_key, self.anim_id, self.anim_t0 = None, None, None, 0.0
        self.sleep_on, self.sleep_t0, self.sleep_until, self.sleep_first = False, 0.0, 0.0, 0
        self.sleep_anim, self.sleep_key, self.sleep_kt, self.sleep_name = None, None, 0.0, None
        self.sleep_clock = False                                 # the red clock instead of the animations
        self.retro_on_wake = False
        self.games = {gid: cls(best=self.load_best(gid)) for gid, cls in GAMES.items()}   # each demos until B
        self.game_id = "orbit"                                   # the game on screen, or the last one shown
        self.game_t, self.game_keys, self.game_taps, self.game_presses = 0.0, {"A": False, "B": False}, set(), []
        self.temp_fn = cpu_temp
        self.cpu_c, self.alarm, self.alarm_check, self.alarm_hits = None, None, 0.0, 0
        self.wake, self.wake_note = None, None                   # the wake-up alarm ringing or snoozed; what a key did
        self.wake_seen, self.wake_fired = 0.0, 0.0               # last look at the alarms; the last one that rang
        self.wake_mask = (None, None)
        self.radio_mixed = mixed = bool(sound and sound.enabled and sound.keep_open)
        self.radio = radio.Radio(sound.rate if sound else 22050, paced=not mixed)   # paced: plays into nothing
        if mixed:
            sound.radio = self.radio
        self.radio.volume = self.st["radio"]["volume"]
        self.radio_saved = 0.0
        self.lock = threading.Lock()
        self.rebuild_slides()

    # -- settings
    def rebuild_slides(self):
        slides = []
        for s in self.st["screens"]:
            if not s["enabled"]:
                continue
            if s["id"] == "price":
                slides += [("price", i, s["seconds"]) for i in range(len(self.st["tickers"]))]
            else:
                slides.append((s["id"], 0, s["seconds"]))
        if not slides:
            slides = [("clock", 0, 10)]
        cur = self.slides[self.idx][:2] if self.slides and 0 <= self.idx < len(self.slides) else None
        self.slides = slides
        self.idx = next((i for i, s in enumerate(slides) if s[:2] == cur), -1) if cur else -1

    def apply_settings(self):
        if self.settings.version == self.st_version:
            return
        old_tickers = [t["symbol"] for t in self.st["tickers"]]
        self.st = self.settings.get()
        self.st_version = self.settings.version
        self.last_input = time.time()                            # someone is on the page: announcements wait
        if [t["symbol"] for t in self.st["tickers"]] != old_tickers:
            with self.data.lock:
                self.data.kick.add("quotes")                     # fetch new tickers now, not in a minute
        if self.apply_location():
            self.tz = ZoneInfo(self.cfg["location"]["timezone"])
            self.data.moved(self.tz)
        self.rebuild_slides()
        self.data.set_area(radar_area(self.cfg, self.st))
        self.brightness = self.st["display"]["brightness"]
        self.radio.volume = self.st["radio"]["volume"]
        if not self.asleep:                                      # asleep: used when it wakes
            self.screen.set_level(self.brightness)
        self.gauge.backlight(self.st["gauge"]["backlight"] and not self.asleep)
        self.gauge_t = 0                                         # re-evaluate the needle now
        self.last_crc = None

    def apply_location(self):
        """Use the location from the page, or config.toml's. True when it changed. cfg["location"] is changed in
        place, because the data thread holds on to it."""
        lo = self.st.get("location") or {}
        if lo.get("country"):
            loc = {"name": lo["name"] or places.country_name(lo["country"]), "lat": lo["lat"], "lon": lo["lon"],
                   "timezone": lo["timezone"], "country": lo["country"]}
            method = places.prayer_method(lo["country"])
        else:
            loc, method = dict(self.home[0]), self.home[1]
        if loc == self.cfg["location"] and method == self.cfg["prayer"]["method"]:
            return False
        self.cfg["location"].clear()
        self.cfg["location"].update(loc)
        self.cfg["prayer"]["method"] = method
        print(f"[location] {loc.get('name')} ({loc['lat']}, {loc['lon']}, {loc['timezone']}), prayer method {method}",
              flush=True)
        if self.wifi and loc.get("country"):                     # the Wi-Fi rules of where it is now
            threading.Thread(target=self.wifi.set_country, args=(loc["country"],), daemon=True).start()
        return True

    def set_brightness(self, pct):
        self.brightness = pct
        self.screen.set_level(pct)

    # -- sleep logic
    def schedule_asleep(self, now):
        n = self.st["display"]
        if not n.get("night_enabled"):
            return False
        hm = lambda s: tuple(int(v) for v in s.split(":"))
        cur, a, b = (now.hour, now.minute), hm(n["sleep_at"]), hm(n["wake_at"])
        return (cur >= a or cur < b) if a > b else (a <= cur < b)

    def effective_asleep(self, now):
        sch = self.schedule_asleep(now)
        if self.override is not None:
            if self.override_sched != sch:
                self.override = None
            else:
                return self.override == "sleep"
        return sch

    def toggle_sleep(self, now):
        sch = self.schedule_asleep(now)
        self.override = "wake" if self.effective_asleep(now) else "sleep"
        self.override_sched = sch

    def quiet(self, now):
        s = self.st["sound"]
        hm = lambda t: tuple(int(v) for v in t.split(":"))
        cur, a, b = (now.hour, now.minute), hm(s["quiet_from"]), hm(s["quiet_to"])
        return (cur >= a or cur < b) if a > b else (a <= cur < b)

    def beep(self, event, now=None, force=False):
        s = self.st["sound"]
        if not self.sound or (not force and (s["muted"] or not s["events"].get(event))):
            return
        now = now or datetime.now(self.tz)
        if not force and event != "key" and self.quiet(now):
            return
        self.sound.play(event, s["volume"])

    # -- slide logic
    def advance(self, step=1):
        for _ in range(len(self.slides)):
            self.idx = (self.idx + step) % len(self.slides)
            kind = self.slides[self.idx][0]
            if kind == "photo" and not self.photos.next():
                continue
            self.slide_t = time.time()
            return

    def render(self, now):
        if self.alarm_shown() and not (self.wifi and self.wifi.active):
            al = self.alarm
            return retro.alarm(time.time() - al["t0"], al["temp"], self.st["display"].get("cpu_alarm_c", 80), al["test"])
        if self.wake_shown():
            return self.wake_frame(now)
        if self.boot_seq:
            try:
                return self.boot_seq.frame(time.monotonic() - self.boot_t0)
            except Exception as e:                               # never let the start-up stop the display
                print(f"[boot] {e!r}", flush=True)
                self.boot_seq = None
                self.slide_t = time.time()
        if self.wifi and self.wifi.active:
            return slide_wifi(self)
        if self.radar:
            return slide_radar(self, now)
        if self.boot_until:
            return slide_system(self, now)
        if self.takeover:
            return self.render_takeover(now)
        kind, arg, _ = self.slides[self.idx]
        if kind == "retro":
            return self.retro_frame(("slide", self.idx, self.slide_t))
        if kind in self.games:
            try:
                im = self.game.frame()
            except Exception as e:
                print(f"[{kind}] {e!r}", flush=True)
                return placeholder()
            return retro.crt(im) if self.st["retro"].get("crt", True) else im
        if kind == "photo":
            return self.photos.current or placeholder()
        fn = RENDERERS.get(kind)
        try:
            return fn(self, now, arg) if fn else placeholder()
        except Exception as e:
            print(f"[slide {kind}] {e!r}", flush=True)
            return placeholder()

    def render_takeover(self, now):
        tk = self.takeover
        if tk["kind"] == "retro":
            return self.retro_frame(("takeover", tk["t0"]), tk["arg"])
        if tk["kind"] == "nightclock":
            return night_clock(self, now)
        if tk["kind"] == "sleep":                                # preview from the page: each one for a few seconds
            if tk.get("first") is None:
                tk["first"], self.sleep_first, self.sleep_key = True, 0, None
            return self.sleep_frame(time.time() - tk["t0"], SLEEP_PREVIEW_S)
        fn = RENDERERS.get(tk["kind"])
        try:
            im = fn(self, now, tk["arg"])
        except Exception as e:
            print(f"[takeover {tk['kind']}] {e!r}", flush=True)
            return placeholder()
        return retro.power_on(im, time.time() - tk["t0"]) if tk.get("flourish") else im

    def retro_frame(self, key, want=None):
        """The current retro animation; a new key (a new turn of the slide) picks a new one."""
        if key != self.anim_key:
            pool = self.st["retro"]["animations"] or list(retro.ANIMATIONS)
            if want not in retro.ANIMATIONS:
                others = [a for a in pool if a != self.anim_id]
                want = random.choice(others or pool)
            self.anim, self.anim_key, self.anim_id, self.anim_t0 = retro.make(want), key, want, time.monotonic()
        try:
            im = self.anim.frame(time.monotonic() - self.anim_t0)
        except Exception as e:
            print(f"[retro {self.anim_id}] {e!r}", flush=True)
            return placeholder()
        return retro.crt(im) if self.st["retro"].get("crt", True) else im

    def animating(self):
        """True while the screen needs fast frames."""
        if self.boot_seq or self.alarm_shown() or self.wake_shown():
            return True
        if self.radar or self.boot_until or (self.wifi and self.wifi.active):
            return False
        if self.takeover:
            return self.takeover["kind"] in ("retro", "sleep") or (self.takeover.get("flourish") and time.time() - self.takeover["t0"] < 1)
        kind = self.slides[self.idx][0]
        return kind == "retro" or kind in self.games or (kind == "radio" and self.radio.state == "playing")

    def show_for(self, kind, arg, seconds, flourish=False):
        self.takeover = {"kind": kind, "arg": arg, "t0": time.time(), "until": time.time() + seconds, "flourish": flourish}
        self.fade_next = not flourish

    def announce(self, event, kind, arg=None, now=None, flourish=False):
        """An event's sound, and its screen for a while when that is switched on and nobody is using the display."""
        if not self.st["sound"]["events"].get(event):
            return
        self.beep(event, now)
        if (not self.st["display"].get("announce_screens", True) or self.radar or self.boot_seq or self.boot_until
                or self.wake_shown() or (self.wifi and self.wifi.active) or time.time() - self.last_input < 60
                or (self.on_game() and self.game.state != "demo")):
            return
        self.show_for(kind, arg, ANNOUNCE_SECONDS, flourish)

    # -- sleep animations
    def start_sleep(self):
        """Going to sleep: a dim sleep animation for a while (rotating through all of them), or straight to dark."""
        mode = self.st["display"].get("sleep_animation", "10")
        if mode == "off":
            self.sleep_on = False
            self.screen.on(False)
            return
        self.sleep_clock = mode == "clock"
        self.sleep_on, self.sleep_t0 = True, time.monotonic()
        self.sleep_until = math.inf if mode in ("night", "clock") else self.sleep_t0 + int(mode) * 60
        self.sleep_first = random.randrange(len(retro.SLEEP))   # a different one first each night
        self.sleep_key = None
        self.screen.set_level(self.st["display"].get("sleep_brightness", 8))

    def sleep_frame(self, e, step):
        """The sleep animation e seconds in, moving to the next one every step seconds."""
        names = list(retro.SLEEP)
        k = (self.sleep_first + int(e // step)) % len(names)
        if k != self.sleep_key:
            phase = moon_phase(datetime.now(timezone.utc))
            self.sleep_anim, self.sleep_key, self.sleep_kt = retro.make_sleep(names[k], phase), k, e
            self.sleep_name = names[k]
        return self.sleep_anim.frame(e - self.sleep_kt)

    def tick_sleep(self):
        if time.monotonic() > self.sleep_until:
            self.sleep_on = False
            self.screen.on(False)
            return
        if self.sleep_clock:
            self.sleep_name = "Red clock"
            try:
                im = night_clock(self, datetime.now(self.tz))
            except Exception as e:                               # never keep the screen lit on an error
                print(f"[sleep] {e!r}", flush=True)
                self.sleep_on = False
                self.screen.on(False)
                return
            if zlib.crc32(im.tobytes()) != self.last_crc:        # once a minute; the panel need not be rewritten
                self.push(im)
            return
        key = self.sleep_key
        try:
            im = self.sleep_frame(time.monotonic() - self.sleep_t0, SLEEP_ROTATE_S)
        except Exception as e:                                   # never keep the screen lit on an error
            print(f"[sleep] {e!r}", flush=True)
            self.sleep_on = False
            self.screen.on(False)
            return
        self.push(im, fade=key is not None and key != self.sleep_key)

    def start_boot(self):
        self.boot_seq, self.boot_t0 = retro.BootSequence(boot_title(), post_checks(self)), time.monotonic()
        if self.sound:
            self.sound.pcm("boot", self.st["sound"]["volume"])          # made now, so the chime is not late

    def boot_cues(self):
        t = time.monotonic() - self.boot_t0
        for cue in self.boot_seq.due(t):
            if cue == "sweep":
                self.gauge_t = time.time() + 10                          # keep tick_gauge off the needle meanwhile
                def run():
                    self.gauge.sweep()
                    self.gauge_t = 0
                threading.Thread(target=run, daemon=True).start()
            elif cue == "chime":
                self.beep("boot", force=not self.st["sound"]["muted"] and self.st["sound"]["events"].get("boot"))
        if self.boot_seq.done(t):
            self.boot_seq = None
            if self.st["display"].get("boot_info", True):
                self.boot_until = time.time() + 20
            self.slide_t = time.time()
            return True
        return False

    def push(self, im, fade=False):
        if fade and self.last_img is not None:
            for i in range(1, 5):
                self.screen.show(Image.blend(self.last_img, im, i / 4))
        else:
            self.screen.show(im)
        self.last_img = im
        self.last_crc = zlib.crc32(im.tobytes())

    def end_takeover(self):
        if self.takeover:
            self.slide_t += time.time() - self.takeover["t0"]          # the rotation carries on where it was
            self.takeover = None

    # -- CPU temperature alarm
    def alarm_shown(self):
        al = self.alarm
        return bool(al) and time.time() >= al["snooze_until"]

    def tick_alarm(self):
        """Check the CPU every few seconds; two readings over the limit in a row raise the alarm."""
        now = time.time()
        al = self.alarm
        if al and al["test"]:
            if now > al["until"]:
                self.alarm = None
                self.last_crc = None
            return
        if now - self.alarm_check < ALARM_EVERY_S:
            if self.alarm_shown() and now - al["siren"] > ALARM_SIREN_S:
                self.alarm_siren()
            return
        self.alarm_check = now
        temp = self.temp_fn()
        self.cpu_c = temp
        d = self.st["display"]
        limit = d.get("cpu_alarm_c", 80)
        if temp is None or not d.get("cpu_alarm", True):
            self.alarm, self.alarm_hits = None, 0
            return
        if al:
            al["temp"] = temp
            if temp < limit - ALARM_CLEAR_C:
                print(f"[alarm] CPU back to {temp:.1f} °C", flush=True)
                self.alarm, self.alarm_hits = None, 0
                self.last_crc = None
                self.slide_t = now
            elif not self.alarm_shown() and temp >= al["ack_temp"] + 3:
                al["snooze_until"] = 0                                    # hotter still: back on screen now
                self.alarm_siren()
            elif self.alarm_shown() and now - al["siren"] > ALARM_SIREN_S:
                self.alarm_siren()
            return
        self.alarm_hits = self.alarm_hits + 1 if temp >= limit else 0
        if self.alarm_hits >= 2:
            print(f"[alarm] CPU at {temp:.1f} °C, limit {limit} °C", flush=True)
            self.alarm = {"temp": temp, "t0": now, "snooze_until": 0, "ack_temp": temp, "siren": 0, "test": False}
            self.alarm_siren()

    def alarm_siren(self):
        self.alarm["siren"] = time.time()
        s = self.st["sound"]
        if self.sound and not s["muted"] and s["events"].get("alarm"):     # also in quiet hours
            self.sound.play("alarm", s["volume"])

    def alarm_test(self):
        temp = self.temp_fn()
        limit = self.st["display"].get("cpu_alarm_c", 80)
        self.alarm = {"temp": limit + 3 if temp is None else temp, "t0": time.time(), "snooze_until": 0,
                      "ack_temp": 0, "siren": 0, "test": True, "until": time.time() + 10}
        self.alarm_siren()

    def alarm_snooze(self):
        al = self.alarm
        if al["test"]:
            self.alarm = None
        else:
            al["snooze_until"], al["ack_temp"] = time.time() + ALARM_SNOOZE_S, al["temp"]
        self.last_crc = None

    # -- wake-up alarms (wake.py says when they are due)
    def wake_ringing(self):
        return bool(self.wake and self.wake["ringing"])

    def wake_shown(self):
        return self.wake_ringing() or bool(self.wake_note)

    def wake_path(self):
        return Path(self.settings.path).with_name("wake.json")

    def wake_save(self):
        """Remember what rings or is snoozed, so a restart (an update) does not lose the alarm."""
        path = self.wake_path()
        try:
            tmp = path.with_suffix(".tmp")
            ring = self.wake if self.wake and not self.wake["test"] else None
            tmp.write_text(json.dumps({"fired": self.wake_fired, "ring": ring}))
            os.replace(tmp, path)
        except Exception as e:
            print(f"[wake] state not saved: {e!r}", flush=True)

    def wake_resume(self, now):
        """After a start: carry on with an alarm that was ringing or snoozed, and catch one missed meanwhile."""
        ts = now.timestamp()
        self.wake_seen = ts - WAKE_LATE_S
        try:                                                     # an alarm set after its time today is for tomorrow
            self.wake_seen = max(self.wake_seen, min(ts, Path(self.settings.path).stat().st_mtime))
        except OSError:
            pass
        try:
            d = json.loads(self.wake_path().read_text())
            self.wake_fired = float(d["fired"])
            al = d["ring"]
            if not al:
                return
            if al["ringing"] and 0 <= ts - al["t0"] < WAKE_RING_S:
                self.wake_ring(al, now)
            elif not al["ringing"] and -1800 <= ts - al["until"] < WAKE_LATE_S:
                self.wake = al                                   # tick_wake rings it when the snooze is over
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"[wake] state not read: {e!r}", flush=True)

    def wake_ring(self, alarm, now, test=False):
        ts = now.timestamp()
        self.stop_game()
        self.boot_seq, self.boot_until, self.takeover, self.wake_note = None, 0, None, None
        self.last_input = time.time()
        sound = alarm["sound"]
        stations = self.st["radio"]["stations"]
        own = False
        if sound == "radio" and not (self.radio_mixed and self.radio.available and (stations or self.radio.on)):
            sound = "tone"
        if sound == "radio" and not self.radio.on:
            st = stations[min(self.st["radio"]["current"], len(stations) - 1)]
            own = self.radio.play(st["url"], st["name"])
        self.wake = {"time": alarm["time"], "label": alarm["label"], "sound": sound, "ringing": True, "t0": ts,
                     "until": 0, "heard": ts, "chime": 0, "radio_own": own, "test": test}
        if not test:
            print(f"[wake] {alarm['time']} alarm, {sound}", flush=True)
            self.wake_save()

    def tick_wake(self, now):
        ts = now.timestamp()
        if self.wake_note and not 0 <= ts - self.wake_note["t0"] < 3:
            self.wake_note, self.last_crc = None, None
        seen, self.wake_seen = max(min(self.wake_seen, ts), ts - WAKE_LATE_S), ts   # the clock may jump (no RTC)
        alarms = self.st["wake"]["alarms"]
        due = [(wake.last_due(a, now), i) for i, a in enumerate(alarms) if a["enabled"]]
        due = [(d, i) for d, i in due if d and seen < d <= ts and d != self.wake_fired]
        if due:
            self.wake_fired = max(d for d, _ in due)
            first = alarms[due[0][1]]
            if not self.wake_ringing() or self.wake["test"]:
                self.wake_silence()
                self.wake_ring(first, now)
            if any(not alarms[i]["days"] for _, i in due):       # a one-time alarm switches itself off
                for _, i in due:
                    if not alarms[i]["days"]:
                        alarms[i]["enabled"] = False
                try:
                    self.settings.update({"wake": {"alarms": alarms}})
                except Exception as e:
                    print(f"[wake] one-time alarm not switched off: {e!r}", flush=True)
        al = self.wake
        if not al:
            return
        if not al["ringing"]:
            if ts >= al["until"]:
                self.wake_ring(al, now)
            return
        t = ts - al["t0"]
        if t > (10 if al["test"] else WAKE_RING_S):              # nobody there: back to the usual sleep times
            self.wake_silence()
            self.wake, self.last_crc = None, None
            self.slide_t = time.time()
            self.wake_save()
            return
        vol = self.st["wake"]["volume"] * (0.4 + 0.6 * max(0, min(WAKE_RAMP_S, t)) / WAKE_RAMP_S)
        if al["sound"] == "radio":
            self.radio.volume = vol
            if self.radio.state == "playing":
                al["heard"] = ts
            if ts - al["heard"] < WAKE_RADIO_S:
                return
        if not 0 <= ts - al["chime"] < WAKE_CHIME_S:
            al["chime"] = ts
            if self.sound:                                       # also when muted and in quiet hours
                self.sound.play("wake", max(1, round(vol / 5) * 5))

    def wake_silence(self):
        if self.wake and self.wake["radio_own"]:
            self.radio.stop()
            self.wake["radio_own"] = False
        self.radio.volume = self.st["radio"]["volume"]
        if self.sound:
            self.sound.hush()

    def wake_snooze(self, now):
        if self.wake["test"]:
            return self.wake_stop(now)
        self.wake_silence()
        mins = self.st["wake"]["snooze_min"]
        self.wake.update(ringing=False, until=now.timestamp() + mins * 60)
        until = datetime.fromtimestamp(self.wake["until"], self.tz)
        self.wake_note = {"title": "SNOOZE", "line": f"UNTIL {self.clock_text(until)}", "t0": now.timestamp()}
        self.wake_save()

    def wake_stop(self, now):
        """Stop the alarm (also a snoozed one); the display then stays awake for the day."""
        test = self.wake["test"]
        self.wake_silence()
        self.wake = None
        self.slide_t = self.last_input = time.time()
        if test:
            self.last_crc = None
            return
        self.override_sched = self.schedule_asleep(now)
        self.override = "wake" if self.override_sched else None
        self.wake_note = {"title": "ALARM OFF", "line": "GOOD MORNING" if now.hour < 12 else "", "t0": now.timestamp()}
        self.wake_save()

    def clock_text(self, dt):
        return dt.strftime("%H:%M") if self.st["display"].get("clock_24h", True) else dt.strftime("%I:%M").lstrip("0")

    def wake_frame(self, now):
        if not self.wake_ringing():
            return retro.wake_note(self.wake_note["title"], self.wake_note["line"])
        label = self.wake["label"].upper()
        mask = None
        if not retro.drawable(label):                            # Arabic or accents: drawn with the real fonts
            if self.wake_mask[0] != label:
                c = Canvas()
                radio_text(c, 94, label, 26, FG, 240)
                self.wake_mask = (label, c.image().convert("L"))
            mask = self.wake_mask[1]
        return retro.wake(now.timestamp() - self.wake["t0"], self.clock_text(now), label, mask)

    def wake_status(self):
        now = datetime.now(self.tz)
        al, nxt = self.wake, wake.next_due(self.st["wake"]["alarms"], now)
        out = {"state": "off" if not al else "ringing" if al["ringing"] else "snoozed", "alarms": self.st["wake"]["alarms"],
               "until": self.clock_text(datetime.fromtimestamp(al["until"], self.tz)) if al and not al["ringing"] else None,
               "next": None}
        if nxt:
            days = (nxt[0].date() - now.date()).days
            out["next"] = {"day": {0: "today", 1: "tomorrow"}.get(days, nxt[0].strftime("%A")),
                           "time": self.clock_text(nxt[0]), "minutes": math.ceil((nxt[0].timestamp() - now.timestamp()) / 60)}
        return out

    # -- radio (radio.py; Sound mixes it under the tones)
    def on_radio(self):
        """The radio screen is up, not covered by anything."""
        return (not self.wake_shown() and not self.radar and not self.takeover and not self.boot_seq and not self.boot_until
                and not self.alarm_shown() and not (self.wifi and self.wifi.active) and 0 <= self.idx < len(self.slides)
                and self.slides[self.idx][0] == "radio")

    def radio_play(self, idx=None):
        """Play a favourite (the current one when idx is None)."""
        stations = self.st["radio"]["stations"]
        if not stations:
            return False
        self.wake_let_go()
        idx = self.st["radio"]["current"] if idx is None else int(idx) % len(stations)
        st = stations[idx]
        if not self.radio.play(st["url"], st["name"]):
            return False
        if idx != self.st["radio"]["current"]:
            self.settings.update({"radio": {"current": idx}})
            self.st["radio"]["current"] = idx
        if len(stations) > 1 and not self.asleep:                # the needle tunes across the dial to it
            frac = idx / (len(stations) - 1)
            self.gauge_t = time.time() + 6                       # tick_gauge leaves it there ~10 s

            def tune():
                self.gauge.show(0 if frac > 0.5 else 1)
                self.gauge.show(frac)
            threading.Thread(target=tune, daemon=True).start()
        self.radio_save()
        self.last_crc = None
        return True

    def wake_let_go(self):
        """Someone chose what the radio does: the alarm no longer stops it."""
        if self.wake:
            self.wake["radio_own"] = False

    def radio_stop(self):
        self.wake_let_go()
        self.radio.stop()
        self.radio_save()
        self.last_crc = None

    def radio_next(self, step=1):
        n = len(self.st["radio"]["stations"])
        return bool(n) and self.radio_play((self.st["radio"]["current"] + step) % n)

    def radio_try(self, arg):
        """Play a station from the search on the page without adding it."""
        url, name = str((arg or {}).get("url") or "").strip(), str((arg or {}).get("name") or "").strip()[:60]
        if not url.startswith(("http://", "https://")):
            return False
        self.wake_let_go()
        ok = self.radio.play(url, name or url)
        self.last_crc = None
        return ok

    def radio_save(self):
        """Remember whether the radio is on, so a restart (an update) carries on playing."""
        self.radio_saved = time.time()
        path = Path(self.settings.path).with_name("radio.json")
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"on": self.radio.on and not (self.wake and self.wake["radio_own"]), "t": self.radio_saved}))
            os.replace(tmp, path)
        except Exception as e:
            print(f"[radio] state not saved: {e!r}", flush=True)

    def radio_resume(self):
        try:
            d = json.loads(Path(self.settings.path).with_name("radio.json").read_text())
        except Exception:
            return
        if d.get("on") and time.time() - float(d.get("t", 0)) < RADIO_RESUME_S:
            print("[radio] playing on after a restart", flush=True)
            self.radio_play()

    # -- games (orbit.py, needle.py)
    @property
    def game(self):
        """The game on screen (or the one last shown)."""
        if 0 <= self.idx < len(self.slides) and self.slides[self.idx][0] in self.games:
            self.game_id = self.slides[self.idx][0]
        return self.games[self.game_id]

    def best_path(self, gid):
        return Path(self.settings.path).with_name(f"{gid}.json")

    def load_best(self, gid):
        try:
            return int(json.loads(self.best_path(gid).read_text())["best"])
        except Exception:
            return 0

    def save_best(self):
        path = self.best_path(self.game_id)
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"best": self.game.best}))
            os.replace(tmp, path)
        except Exception as e:
            print(f"[{self.game_id}] best score not saved: {e!r}", flush=True)

    def on_game(self):
        """A game screen is up, not covered by the radar, an announcement, an alarm or the start-up."""
        return (not self.wake_shown() and not self.radar and not self.takeover and not self.boot_seq and not self.boot_until
                and not self.alarm_shown() and not (self.wifi and self.wifi.active) and 0 <= self.idx < len(self.slides)
                and self.slides[self.idx][0] in self.games)

    def game_sound(self, name):
        s = self.st["sound"]
        if self.sound and not s["muted"] and s["events"].get("game"):   # also in quiet hours: someone is playing
            self.sound.play(name, s["volume"])

    def game_needle(self, frac):
        self.gauge_t = time.time() + 3600                       # tick_gauge leaves the needle alone meanwhile
        threading.Thread(target=self.gauge.show, args=(frac,), daemon=True).start()

    def start_game(self):
        g = self.game
        g.start()
        self.game_t, self.last_input = time.monotonic(), time.time()
        self.game_taps.clear()
        self.game_presses.clear()
        self.game_sound("game_start")
        if getattr(g, "uses_gauge", False):
            self.gauge_t = time.time() + 3600                    # the game drives the needle (tick_game)
        else:
            self.game_needle(0)

    def stop_game(self):
        """Every game back to its demo; the rotation carries on from now."""
        for g in self.games.values():
            if g.state != "demo":
                g.demo()
                self.slide_t = time.time()
                self.gauge_t = 0
                if getattr(g, "uses_gauge", False):
                    threading.Thread(target=self.gauge.release, daemon=True).start()

    def tick_game(self):
        g = self.game
        t = time.monotonic()
        prev = self.game_t or t
        dt, self.game_t = t - prev, t
        cues = []
        if hasattr(g, "press"):                                  # timing games: judged at the moment the key went down
            for key, p in self.game_presses:
                cues += g.press(key, g.t + (p - prev))
        self.game_presses.clear()
        k, taps = self.game_keys, self.game_taps
        cues += g.step(dt, left=k["A"] or "A" in taps, right=k["B"] or "B" in taps)
        taps.clear()                                             # a tap shorter than a frame still moves the ship
        gauge_game = getattr(g, "uses_gauge", False)
        for c in cues:
            if c == "level":
                self.game_sound("game_level")
                if not gauge_game:
                    self.game_needle(min(1.0, g.level / 8))
            elif c in ("hit", "perfect"):
                self.game_sound("game_perfect" if c == "perfect" else "game_hit")
            elif c == "over":
                self.game_sound("game_over")
                if gauge_game:
                    threading.Thread(target=self.gauge.release, daemon=True).start()
                else:
                    self.game_needle(0)
                if g.new_best:
                    self.save_best()
        if g.state == "play":
            self.last_input = time.time()
            if gauge_game:
                self.gauge.follow(g.needle())                    # the real needle sweeps with the one on screen
        elif g.state == "over" and g.over_t > 12:
            self.stop_game()

    def game_event(self, ev):
        """Keys while a game screen is up. True/False: handled; None: carry on as usual."""
        st = self.game.state
        if ev in ("prev", "boot", "sleep_preview", "sleep") or ev.startswith(("show:", "retro:")):
            self.stop_game()                                     # the web page takes over
            return None
        if st == "demo":
            if ev == "B":
                self.start_game()
                return True
            return None
        if ev == "AB_long":                                      # both keys held: quit the game
            self.stop_game()
            return True
        if st == "play":
            return False if ev in ("A_short", "B", "A_long") else None
        if ev == "B":                                            # game over: B plays again
            self.start_game()
            return True
        if ev in ("A_short", "A_long"):                          # A moves on (or holds for sleep) as usual
            self.stop_game()
        return None

    def handle(self, ev, now):
        ev = str(ev)
        if ev.startswith(("A_down", "A_up", "B_down", "B_up")):   # raw key state (@ when it moved): games only
            name, _, at = ev.partition("@")
            down = name.endswith("_down")
            self.game_keys[name[0]] = down
            if down and self.on_game() and self.game.state == "play":
                self.game_taps.add(name[0])
                self.game_presses.append((name[0], float(at) if at else time.monotonic()))
            return False
        if ev in ("A_short", "B", "A_long", "B_long", "AB_long") and not self.alarm_shown():
            if self.wake_ringing():                              # a press snoozes, holding stops
                self.beep("key", now)
                (self.wake_snooze if ev in ("A_short", "B") else self.wake_stop)(now)
                return True
            if self.wake and ev == "A_long" and not (self.on_game() and self.game.state == "play"):
                self.beep("key", now)                            # holding A also ends a snoozed alarm
                self.wake_stop(now)
                return True
            if self.wake_note:
                self.wake_note = None
                return True
        if ev in ("wake_stop", "wake_snooze") or ev.startswith("wake_test:"):   # from the page
            if ev == "wake_stop" and self.wake:
                self.wake_stop(now)
            elif ev == "wake_snooze" and self.wake_ringing():
                self.wake_snooze(now)
            elif ev.startswith("wake_test:") and not self.wake:
                self.wake_ring({"time": "", "label": "TEST", "sound": ev[10:]}, now, test=True)
            return True
        if ev == "AB_setup":                                    # both keys held 10 s: how to connect to Pultwerk
            self.beep("key", now)
            self.stop_game()
            self.boot_seq = None
            self.end_takeover()
            self.set_radar(False)
            self.last_input = time.time()
            if self.asleep:
                self.toggle_sleep(now)
            if self.wifi and self.wifi.active:
                return True
            offline = bool(self.wifi and self.wifi.enabled and self.wifi.online() is False)
            if not (offline and self.wifi.request_setup()):     # online: the QR code to the control page
                self.ip_t, self.joined_until = 0.0, time.monotonic() + CONNECT_SCREEN_S
            return True
        if ev == "B_long" and not (self.on_radio() and not self.asleep):
            ev = "B"                                             # a long B is only special on the radio screen
        if self.alarm_shown() and ev in ("A_short", "B", "A_long", "AB_long"):
            self.beep("key", now)
            self.alarm_snooze()
            return True
        if ev == "alarm_test":
            self.alarm_test()
            return True
        if ev.startswith("radio_"):                              # from the page; also while asleep
            name, _, arg = ev.partition(":")
            arg = json.loads(arg or "null")
            if name == "radio_play":
                self.radio_play(arg if isinstance(arg, int) else None)
            elif name == "radio_stop":
                self.radio_stop()
            elif name == "radio_next":
                self.radio_next(-1 if arg == -1 else 1)
            elif name == "radio_try":
                self.radio_try(arg)
            return self.on_radio()
        if self.on_game() and not self.asleep:
            r = self.game_event(ev)
            if r is not None:
                return r
        if ev == "AB_long":                                     # both keys held: a retro animation, even from sleep
            self.beep("key", now)
            if self.asleep:
                self.toggle_sleep(now)
                self.retro_on_wake = True                       # played once the loop has woken the screen
                return False
            ev = "retro:"
        if ev in ("A_short", "B", "prev", "A_long") or ev.startswith(("show:", "retro:")):
            self.last_input = time.time()
        if ev in ("B", "B_long") and self.on_radio() and not self.asleep:
            self.beep("key", now)
            self.last_input = time.time()
            if ev == "B_long":
                self.radio_next()
            elif self.radio.on:
                self.radio_stop()
            else:
                self.radio_play()
            self.slide_t = time.time()                           # stay on the radio screen a while longer
            return True
        if self.boot_seq and (ev in ("A_short", "B", "prev", "sleep_preview") or ev.startswith(("show:", "retro:"))):
            self.boot_seq = None                                       # a key or the page skips the start-up
            self.slide_t = time.time()
            self.gauge_t = 0
            if not ev.startswith(("show:", "retro:")) and ev != "sleep_preview":
                return True
        if self.boot_until and ev in ("A_short", "B", "prev", "sleep_preview") or ev.startswith(("show:", "retro:")):
            self.boot_until = self.joined_until = 0
        if ev == "sleep":
            if not self.effective_asleep(now):
                self.toggle_sleep(now)
            return False
        if ev == "wake":
            if self.effective_asleep(now):
                self.toggle_sleep(now)
            return False
        if self.asleep:
            if ev in ("A_short", "B", "A_long"):
                self.toggle_sleep(now)
            return False
        if ev == "sleep_preview":
            self.set_radar(False)
            self.end_takeover()
            if self.st["display"].get("sleep_animation") == "clock":
                self.show_for("nightclock", None, 10)
            else:
                self.show_for("sleep", None, SLEEP_PREVIEW_S * len(retro.SLEEP))
            return True
        if ev == "boot":
            self.end_takeover()
            self.set_radar(False)
            self.start_boot()
            return True
        if ev.startswith("retro:"):
            self.set_radar(False)
            self.end_takeover()
            secs = next((sc["seconds"] for sc in self.st["screens"] if sc["id"] == "retro"), 20)
            self.show_for("retro", ev[6:], secs)
            self.anim_key = None
            return True
        if ev == "A_long":
            self.toggle_sleep(now)
        elif ev == "A_short" and self.takeover:                       # NEXT closes what an announcement put up
            self.beep("key", now)
            self.end_takeover()
            return True
        elif ev == "A_short":
            self.beep("key", now)
            if self.radar:
                self.radar = False
                self.data.radar_on.clear()
            else:
                self.advance()
            return True
        elif ev == "B":
            self.beep("key", now)
            self.end_takeover()
            self.set_radar(not self.radar)
            return True
        elif ev == "prev":
            self.end_takeover()
            if self.radar:
                self.set_radar(False)
            self.advance(-1)
            return True
        elif ev.startswith("show:"):                              # jump to a slide (from the web page)
            self.end_takeover()
            want = ev[5:]
            for i, sl in enumerate(self.slides):
                if f"{sl[0]}:{sl[1]}" == want or sl[0] == want:
                    if self.radar:
                        self.set_radar(False)
                    if sl[0] == "photo" and not self.photos.next():
                        return False
                    self.idx, self.slide_t = i, time.time()
                    return True
        return False

    def set_radar(self, on):
        self.radar = on
        self.radar_t = time.time()
        (self.data.radar_on.set if on else self.data.radar_on.clear)()

    # -- periodic jobs that are not slides
    def tick_gauge(self, now):
        if time.time() - self.gauge_t < 5:
            return
        self.gauge_t = time.time()
        metric = self.st["gauge"]["metric"]
        if self.asleep or metric == "off":
            self.gauge_value = None
            self.gauge.park()
            return
        gv = gauge_value(self, metric, now)
        if gv is None:
            return
        self.gauge_value = gv[0]
        threading.Thread(target=self.gauge.show, args=(gv[1],), daemon=True).start()

    def tick_events(self, now):
        # hourly tone
        if now.minute == 0 and self.last_hour != now.hour:
            self.last_hour = now.hour
            self.announce("hour", "clock", now=now, flourish=True)
        elif now.minute != 0:
            self.last_hour = None
        # prayer time
        for dt, name in prayer_events(self):
            key = dt.isoformat()
            if 0 <= (now - dt).total_seconds() < 90 and key not in self.prayer_done:
                self.prayer_done.add(key)
                self.announce("prayer", "prayer", name, now)
        # price move past the threshold (once per direction per ticker per day)
        thr = self.st["sound"].get("price_threshold_pct", 2.0)
        for i, t in enumerate(self.st["tickers"]):
            q = self.data.quotes.get(t["symbol"])
            if q and q["prev"]:
                chg = (q["price"] / q["prev"] - 1) * 100
                tag = (t["symbol"], now.date().isoformat(), chg > 0)
                if abs(chg) >= thr and tag not in self.price_alerted:
                    self.price_alerted[tag] = True
                    self.announce("price", "price", i, now)
        # aircraft entering the inner ring (only while the radar is up)
        if self.data.new_plane.is_set():
            self.data.new_plane.clear()
            if self.radar:
                self.beep("plane", now)

    # -- called from the web server thread
    def action(self, name, arg=None):
        if name in ("next", "prev", "radar", "sleep", "wake", "toggle_sleep"):
            self.events.put({"next": "A_short", "prev": "prev", "radar": "B", "toggle_sleep": "A_long"}.get(name, name))
        elif name == "show" and arg:
            self.events.put(f"show:{arg}")
        elif name == "retro":
            self.events.put(f"retro:{arg or ''}")
        elif name == "boot":
            self.events.put("boot")
        elif name == "alarm_test":
            self.events.put("alarm_test")
        elif name in ("wake_stop", "wake_snooze"):
            self.events.put(name)
        elif name == "wake_test":
            self.events.put(f"wake_test:{'radio' if arg == 'radio' else 'tone'}")
        elif name == "sleep_preview":
            self.events.put("sleep_preview")
        elif name in ("radio_play", "radio_stop", "radio_next", "radio_try"):   # done on the display thread
            if not self.radio.available:
                return False
            if name == "radio_play" and not self.settings.get()["radio"]["stations"]:   # saved, maybe not applied yet
                return False
            if name == "radio_try" and not str((arg or {}).get("url", "")).startswith(("http://", "https://")):
                return False
            self.events.put(f"{name}:{json.dumps(arg)}")
        elif name == "sound_test" and self.sound:
            self.sound.play(str(arg), self.st["sound"]["volume"])
        elif name == "gauge_test":
            def run():
                self.gauge.sweep()
                self.gauge_t = 0
            threading.Thread(target=run, daemon=True).start()
        elif name == "refresh":
            with self.data.lock:
                self.data.kick.update({"quotes", "weather", "aqi"})
        elif name == "wifi_setup":
            return bool(self.wifi and self.wifi.request_setup())
        else:
            return False
        return True

    def place(self):
        """Where the display is, for the page."""
        loc = self.cfg["location"]
        return {"name": loc.get("name", ""), "country": loc.get("country", ""), "lat": loc.get("lat"),
                "lon": loc.get("lon"), "timezone": loc.get("timezone", ""), "from_page": bool(self.st["location"]["country"]),
                "prayer_method": places.method_name(self.cfg["prayer"]["method"])}

    def preview_png(self):
        shown = self.last_img is not None and (not self.asleep or self.sleep_on)
        im = self.last_img if shown else Image.new("RGB", (S, S), BG)
        buf = io.BytesIO()
        im.save(buf, "PNG", optimize=False, compress_level=1)
        return buf.getvalue()

    def status(self):
        """For the web page."""
        kind, arg, secs = self.slides[self.idx] if 0 <= self.idx < len(self.slides) else ("", 0, 0)
        label = kind
        if kind == "price" and arg < len(self.st["tickers"]):
            label = f"price · {self.st['tickers'][arg]['label']}"
        if kind == "photo":
            label = f"photo · {self.photos.current_name}"
        if self.ip is None or time.time() - self.ip_t > 60:
            self.ip, self.ip_t = local_ip(), time.time()
        if kind == "retro":
            label = f"retro · {self.anim_id}" if self.anim_id else "retro"
        if kind == "radio" and self.radio.on:
            label = f"radio · {self.radio.name}"
        if kind in self.games:
            g = self.game
            label = {"demo": f"{kind} · best {g.best}" if g.best else kind, "play": f"{kind} · playing, {g.score}",
                     "over": f"{kind} · game over, {g.score}"}[g.state]
        if self.takeover and not self.radar:
            kind = label = self.takeover["kind"]
            if kind == "retro":
                label = f"retro · {self.anim_id}"
            if kind == "sleep":
                label = f"sleep · {self.sleep_name}"
        if self.boot_until and not self.radar:
            kind = label = "system"
        if self.boot_seq:
            kind = label = "start-up"
        if self.wake_ringing():
            kind = label = "wake"
        if self.alarm_shown():
            kind, label = "alarm", f"alarm · CPU {self.alarm['temp']:.0f} °C"
        return {"slide": "radar" if self.radar else label, "slide_id": "radar" if self.radar else kind,
                "radar": self.radar, "asleep": self.asleep, "ip": self.ip,
                "sleep_anim": self.sleep_name if self.asleep and self.sleep_on else None,
                "brightness": self.brightness,
                "gauge_value": None if self.gauge_value is None else round(self.gauge_value, 1),
                "gauge_angle": getattr(self.gauge, "angle", None), "uptime_s": int(time.time() - START),
                "planes": self.data.plane_count() if self.data.planes_ok else None,
                "photos": len(self.photos.files()), "quotes_ok": sorted(self.data.quotes),
                "weather_ok": self.data.weather is not None,
                "cpu_temp": None if self.cpu_c is None else round(self.cpu_c, 1),
                "games": {gid: {"state": g.state, "score": g.score, "best": g.best} for gid, g in self.games.items()},
                "radio": self.radio.status(), "wake": self.wake_status(), "time": datetime.now(self.tz).strftime("%H:%M:%S"),
                "place": self.place()}

    def run(self):
        if not self.offline:
            threading.Thread(target=self.data.worker, daemon=True).start()
        self.advance()
        self.screen.set_level(self.brightness)                   # the level from the page, from the start
        if self.effective_asleep(datetime.now(self.tz)):
            pass                                                 # restarted at night (an update): stay dark and quiet
        elif self.st["display"].get("boot_animation", True):
            self.start_boot()                                    # its chime and the QR screen come at its end
        else:
            if self.st["display"].get("boot_info", True):
                self.boot_until = time.time() + 20
            self.beep("boot", force=not self.st["sound"]["muted"] and self.st["sound"]["events"].get("boot"))
        self.gauge.backlight(self.st["gauge"]["backlight"])
        self.radio_resume()
        self.wake_resume(datetime.now(self.tz))
        try:
            while True:
                now = datetime.now(self.tz)
                self.apply_settings()
                if self.radio.on and time.time() - self.radio_saved > 60:
                    self.radio_save()
                changed = False
                while True:
                    try:
                        changed |= self.handle(self.events.get_nowait(), now)
                    except queue.Empty:
                        break
                if self.wifi and self.wifi.take_connected():
                    self.action("refresh")
                    self.ip_t, self.joined_until = 0.0, time.monotonic() + 180
                    changed = True
                if time.monotonic() < self.joined_until:             # the clock may jump now, so not boot_until alone
                    self.boot_until = time.time() + 5
                self.tick_alarm()
                self.tick_wake(now)
                asleep = (self.effective_asleep(now) and not (self.wifi and self.wifi.active) and not self.alarm_shown()
                          and not self.wake_shown())
                if asleep != self.asleep:
                    self.asleep = asleep
                    self.gauge.backlight(self.st["gauge"]["backlight"] and not asleep)
                    self.gauge_t = 0
                    if asleep:
                        self.boot_seq = self.takeover = None
                        self.stop_game()
                        self.last_crc = None
                        self.start_sleep()
                    else:
                        self.sleep_on = False
                        self.screen.set_level(self.brightness)
                        self.screen.on(True)
                        self.last_crc = None
                        if self.retro_on_wake:
                            self.retro_on_wake = False
                            changed |= self.handle("retro:", now)
                self.tick_gauge(now)
                if asleep:
                    t0 = time.time()
                    if self.sleep_on:
                        self.tick_sleep()
                    time.sleep(max(0.01, (1 / SLEEP_FPS if self.sleep_on else 0.15) - (time.time() - t0)))
                    continue
                if self.boot_seq:
                    changed |= self.boot_cues()
                self.tick_events(now)
                changed |= self.fade_next
                self.fade_next = False
                if self.takeover and time.time() > self.takeover["until"]:
                    self.end_takeover()
                    changed = True
                tmo = self.cfg["radar"].get("timeout_minutes", 0)
                if self.radar and tmo and time.time() - self.radar_t > tmo * 60:
                    self.set_radar(False)
                    changed = True
                if self.boot_until and time.time() > self.boot_until:
                    self.boot_until, self.slide_t = 0, time.time()
                    changed = True
                game = self.on_game()
                if game:
                    try:
                        self.tick_game()
                    except Exception as e:                       # a game error must not stop the display
                        print(f"[{self.game_id}] {e!r}", flush=True)
                        self.stop_game()
                if (not self.radar and not self.boot_until and not self.boot_seq and not self.takeover
                        and not (game and self.game.state != "demo")
                        and time.time() - self.slide_t > self.slides[self.idx][2]):
                    self.advance()
                    changed = True
                t0 = time.time()
                im = self.render(now)
                if changed:
                    self.push(im, fade=True)
                elif zlib.crc32(im.tobytes()) != self.last_crc:
                    self.push(im)
                period = 1 / RETRO_FPS if self.animating() else 0.1 if self.radar else 0.5
                if self.on_radio() and self.radio.state == "playing":
                    period = 1 / RADIO_FPS
                time.sleep(max(0.01, period - (time.time() - t0)))
        finally:
            self.data.stop.set()


# --------------------------------------------------------------------------- demo / preview
def demo_fill(app):
    d, tz = app.data, app.tz
    now = datetime.now(tz).replace(hour=14, minute=42, second=20)
    random.seed(7)
    for i, t in enumerate(app.st.get("tickers", [])):
        base = 189.42 if i == 0 else 26.35
        walk = [base * (0.985 + 0.02 * (math.sin(j / 4 + i) + 1) / 2 + j * 0.0004) for j in range(36)]
        d.quotes[t["symbol"]] = {"price": walk[-1], "prev": base * (1.004 if i else 0.99), "closes": walk, "t": 0}
    day = now.date()
    d.weather = {"temp": 34.2, "code": 1, "day": True, "hi": 38.4, "lo": 24.1, "humidity": 18, "wind": 14.2,
                 "wind_dir": 320, "uv": 7.4, "uv_max": 9.1,
                 "sunrise": [f"{day}T05:52", f"{day + timedelta(1)}T05:53"],
                 "sunset": [f"{day}T17:21", f"{day + timedelta(1)}T17:20"],
                 "forecast": [{"date": str(day + timedelta(i)), "code": c, "hi": hi, "lo": lo}
                              for i, c, hi, lo in ((1, 0, 37.6, 23.2), (2, 3, 35.1, 22.8), (3, 61, 29.4, 19.9))],
                 "t": 0}
    d.aqi = {"aqi": 46, "pm25": 21.4, "pm10": 88.0, "t": 0}
    times = {"Fajr": (4, 41), "Dhuhr": (11, 38), "Asr": (15, 4), "Maghrib": (17, 36), "Isha": (19, 6)}
    for off in (0, 1):
        dd = day + timedelta(days=off)
        d.prayer[dd.isoformat()] = {n: datetime(dd.year, dd.month, dd.day, h, m, tzinfo=tz) for n, (h, m) in times.items()}
    lat0, lon0, rad = d.area
    names = ["SVA1043", "FDB512", "UAE837", "SVA2217", "KNE334", "ETD401", "THY772", "SVA6", "QTR1129"]
    t = time.time()
    for i, nm in enumerate(names):
        r, th = rad * math.sqrt(random.random()) * 0.95, random.random() * 2 * math.pi
        x, y = r * math.sin(th), r * math.cos(th)
        trk, gs = random.random() * 360, random.uniform(220, 470)
        a = math.radians(trk)
        trail = [(x - gs / 3600 * 3 * k * math.sin(a), y - gs / 3600 * 3 * k * math.cos(a)) for k in range(7, 0, -1)]
        h = f"{i:06x}"
        lat, lon = lat0 + y / 60, lon0 + x / (60 * math.cos(math.radians(lat0)))
        d.planes[h] = {"lat": lat, "lon": lon, "track": trk, "gs": gs, "alt": random.choice([3200, 9800, 24000, 35000, 38000]),
                       "name": nm, "type": "", "t": t, "inner": False}
        d.trails[h] = deque(trail + [(x, y)], maxlen=8)
    d.planes_ok = True
    return now


def preview(cfg, settings, out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    app = App(cfg, settings, NullScreen(), queue.Queue())
    now = demo_fill(app)
    mask = Image.new("L", (S * 2, S * 2), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, S * 2 - 1, S * 2 - 1], fill=255)
    mask = mask.resize((S, S), Image.LANCZOS)

    def save(name, im):
        bg = Image.new("RGB", (S + 20, S + 20), (28, 28, 30))
        bg.paste(im, (10, 10), mask)
        bg.save(out / f"{name}.png")
        return bg

    shots = []
    photo = Image.new("RGB", (S, S))
    gx = ImageDraw.Draw(photo)
    for y in range(S):
        gx.line([(0, y), (S, y)], fill=(int(40 + 140 * y / S), int(70 + 90 * y / S), int(120 + 60 * (1 - y / S))))
    shots.append(save("photo", photo))
    for sc in SCREENS:
        k = sc["id"]
        if k == "photo":
            continue
        if k == "retro":
            for a in retro.ANIMATIONS:
                anim = retro.make(a, 1)
                for i in range(24):
                    im = anim.frame(i / 12)
                shots.append(save(f"retro-{a}", retro.crt(im)))
        elif k == "orbit":
            g = orbit.Orbit(best=42, seed=3)
            for i in range(60):
                g.step(1 / 15)
            shots.append(save("orbit-demo", retro.crt(g.frame())))
            g.start()
            for i in range(130):
                g.step(1 / 15, right=(i // 12) % 3 == 0, left=(i // 12) % 3 == 2)
            shots.append(save("orbit-play", retro.crt(g.frame())))
        elif k == "needle":
            g = needle.Needle(best=12, seed=2)
            for i in range(30):
                g.step(1 / 15)
            shots.append(save("needle-demo", retro.crt(g.frame())))
            g.start()
            for i in range(20):
                g.step(1 / 15)
            g.score = 7
            shots.append(save("needle-play", retro.crt(g.frame())))
        elif k == "price":
            for i, t in enumerate(app.st["tickers"]):
                shots.append(save(f"price-{t['label'].lower()}", slide_price(app, now, i)))
        else:
            shots.append(save(k, RENDERERS[k](app, now, 0)))
    shots.append(save("radar", slide_radar(app, now)))
    shots.append(save("wake", retro.wake(32, "07:00", "WAKE UP")))
    cols = 4
    sheet = Image.new("RGB", (cols * (S + 20), ((len(shots) + cols - 1) // cols) * (S + 20)), (28, 28, 30))
    for i, s in enumerate(shots):
        sheet.paste(s, ((i % cols) * (S + 20), (i // cols) * (S + 20)))
    sheet.save(out / "contact-sheet.png")
    print("wrote", out, len(shots), "slides")


def load_config(path):
    """config.example.toml supplies any key the Pi's own config.toml does not have (yet)."""
    with open(HERE / "config.example.toml", "rb") as f:
        cfg = tomllib.load(f)
    if Path(path).exists():
        with open(path, "rb") as f:
            cfg = merge_settings(cfg, tomllib.load(f))
    return cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(DATA / "config.toml"))
    ap.add_argument("--settings", default=str(DATA / "settings.json"))
    ap.add_argument("--preview", metavar="DIR", help="render all slides with demo data and exit")
    ap.add_argument("--gauge-test", action="store_true", help="sweep the needle and exit")
    ap.add_argument("--sound-test", action="store_true", help="play every sound and exit")
    ap.add_argument("--demo", action="store_true",
                    help="no hardware, no network: demo data + the web page (try it on a laptop)")
    args = ap.parse_args()
    cfg = load_config(args.config)
    settings = Settings(args.settings)
    if args.preview:
        return preview(cfg, settings, args.preview)
    if args.gauge_test:
        g = Gauge(cfg)
        print("min, max, middle, then 0..100 % in steps")
        g.sweep()
        for f in (0, 0.25, 0.5, 0.75, 1.0):
            g.show(f)
            time.sleep(0.8)
        return g.park()
    if args.sound_test:
        snd = Sound(cfg)
        for ev in Sound.PATTERNS:
            print(ev)
            snd.play(ev, 70)
            time.sleep(1.2)
        time.sleep(0.5)                                  # let the last sound finish before exit
        return
    if args.demo:
        cfg["photos"]["folder"] = str(HERE / "photos")
        app = App(cfg, settings, NullScreen(), queue.Queue())
        app.offline = True
        demo_fill(app)
        from web import serve
        threading.Thread(target=serve, args=(app,), daemon=True).start()
        print(f"demo: http://localhost:{cfg.get('web', {}).get('port', 8080)}", flush=True)
        return app.run()
    events = queue.Queue()
    screen = Screen(cfg)
    keep = setup_buttons(cfg, events)  # noqa: F841
    gauge = None
    if cfg.get("gauge", {}).get("enabled"):
        try:
            gauge = Gauge(cfg)
        except Exception as e:
            print(f"[gauge] disabled: {e!r}", flush=True)
    app = App(cfg, settings, screen, events, gauge=gauge, sound=Sound(cfg))
    app.wifi = WifiSetup(cfg)
    if app.wifi.enabled:
        threading.Thread(target=app.wifi.run, daemon=True).start()
    if cfg.get("web", {}).get("enabled", True):
        from web import serve
        threading.Thread(target=serve, args=(app,), daemon=True).start()
    try:
        app.run()
    except KeyboardInterrupt:
        pass
    finally:
        screen.on(False)
        screen.close()


if __name__ == "__main__":
    main()
