"""Internet radio for Pultwerk01.

ffmpeg decodes the station to raw mono PCM at the sound's sample rate. desk_display.Sound reads it in 20 ms
blocks and mixes it with the event tones into the one aplay that is always open, so the amp never pops and
the hour, prayer, game and alarm sounds play over the radio (which dips while they sound).

A second of audio is held back before playing, so short Wi-Fi hiccups are not heard. When the buffer runs dry
the state becomes "reconnecting"; when ffmpeg gives up it is started again after 2, 4, 8 ... 30 s, for as long
as the radio is on. Song titles come from the station's ICY metadata, read every 30 s on a short second
connection (ffmpeg only reports the title it connected with).

Stations are found in the radio-browser.info directory (no account needed).
"""
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from collections import deque

import numpy as np

UA = "Mozilla/5.0 pultwerk01"
PREBUFFER_S = 1.0          # held back before playing, and again after the buffer ran dry
MAX_BUFFER_S = 4.0         # ffmpeg waits when this much is decoded and not yet played
TITLE_EVERY_S = 30
LEVEL_BLOCKS = 5           # one level value per 5 blocks (100 ms) for the screen
DIRECTORY = ["all.api.radio-browser.info", "de1.api.radio-browser.info", "de2.api.radio-browser.info",
             "fi1.api.radio-browser.info"]


def _get(url, timeout=10, extra=None, limit=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(extra or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit) if limit else r.read()


def resolve(url):
    """A .pls or .m3u playlist -> the first stream in it; anything else unchanged (ffmpeg plays HLS .m3u8 itself)."""
    path = urllib.parse.urlparse(url).path.lower()
    if not path.endswith((".pls", ".m3u")):
        return url
    text = _get(url, limit=65536).decode("utf-8", "replace")
    m = re.search(r"https?://[^\s\"'<>]+", text)
    if not m:
        raise ValueError("playlist has no stream in it")
    return m.group(0)


def icy_title(url, timeout=10):
    """The song title the station is sending now, '' if none, None if the station sends no titles."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Icy-MetaData": "1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        every = int(r.headers.get("icy-metaint") or 0)
        if every <= 0 or every > 1 << 20:
            return None
        left = every
        while left > 0:                                   # skip the audio up to the first metadata block
            got = r.read(min(left, 16384))
            if not got:
                return None
            left -= len(got)
        n = r.read(1)
        if not n:
            return None
        meta = r.read(n[0] * 16)
    for enc in ("utf-8", "latin-1"):
        try:
            text = meta.rstrip(b"\0").decode(enc)
            break
        except UnicodeDecodeError:
            continue
    m = re.search(r"StreamTitle='(.*?)';", text, re.S)
    return m.group(1).strip() if m else ""


def search(query, limit=30):
    """Stations from radio-browser.info whose name (or, failing that, tag) matches; most listened first."""
    q = str(query or "").strip()[:60]
    if not q:
        return []
    last = None
    for host in DIRECTORY:
        try:
            out, seen = [], set()
            for field in ("name", "tag"):
                params = urllib.parse.urlencode({field: q, "limit": limit, "hidebroken": "true",
                                                 "order": "clickcount", "reverse": "true"})
                for s in json.loads(_get(f"https://{host}/json/stations/search?{params}", timeout=8)):
                    url = (s.get("url_resolved") or s.get("url") or "").strip()
                    if not url.startswith(("http://", "https://")) or url in seen:
                        continue
                    seen.add(url)
                    out.append({"name": re.sub(r"\s+", " ", str(s.get("name") or "")).strip()[:60] or url,
                                "url": url[:500], "codec": str(s.get("codec") or ""),
                                "bitrate": int(s.get("bitrate") or 0), "country": str(s.get("countrycode") or ""),
                                "tags": str(s.get("tags") or "")[:80]})
                if len(out) >= 8:                         # enough by name: skip the tag search
                    break
            return out[:limit]
        except Exception as e:
            last = e
    raise RuntimeError(f"station directory not reachable ({last!r})")


class Radio:
    def __init__(self, rate, paced=False):
        self.rate = rate
        self.available = shutil.which("ffmpeg") is not None
        self.lock = threading.Lock()
        self.buf = bytearray()
        self.on = False
        self.url = self.name = None
        self.state = "off"                    # off, connecting, playing, reconnecting
        self.title = ""
        self.volume = 50
        self.gen = 0                          # bumps on every play and stop; older threads see it and end
        self.proc = None
        self.levels = deque(maxlen=60)        # 100 ms peaks, 0..1, for the screen
        self._lv, self._lv_n = 0.0, 0
        self.changed = 0.0                    # time.time() of the last play/stop, for the screen
        if not self.available:
            print("[radio] ffmpeg not found; run install.sh again", flush=True)
        if paced:                             # no sound output (laptop demo): play into nothing, at real speed
            threading.Thread(target=self._pace, daemon=True).start()

    # -- control (any thread)
    def play(self, url, name):
        if not self.available:
            return False
        with self.lock:
            self.gen += 1
            gen = self.gen
            self.on, self.url, self.name, self.title = True, url, name, ""
            self.state = "connecting"
            self.buf.clear()
            self.levels.clear()
            old, self.proc = self.proc, None
            self.changed = time.time()
        self._kill(old)
        threading.Thread(target=self._run, args=(gen,), daemon=True).start()
        threading.Thread(target=self._titles, args=(gen,), daemon=True).start()
        return True

    def stop(self):
        with self.lock:
            self.gen += 1
            self.on, self.state, self.title = False, "off", ""
            self.buf.clear()
            self.levels.clear()
            old, self.proc = self.proc, None
            self.changed = time.time()
        self._kill(old)

    # -- called by Sound every block (20 ms)
    def read(self, n):
        """n bytes of PCM to mix, or None (not playing, or buffering). Volume is applied here."""
        with self.lock:
            if not self.on:
                return None
            if self.state != "playing":
                if len(self.buf) < int(PREBUFFER_S * self.rate) * 2:
                    return None
                self.state = "playing"
            if len(self.buf) < n:                          # ran dry: hold back a second again
                self.state = "reconnecting"
                self.buf.clear()
                self._level(0.0)
                return None
            chunk = bytes(self.buf[:n])
            del self.buf[:n]
        x = np.frombuffer(chunk, "<i2").astype(np.float32)
        self._level(float(np.sqrt(np.mean(x * x))) / 32768 if len(x) else 0.0)
        return x * ((max(0, min(100, self.volume)) / 100) ** 1.6)

    def _level(self, v):
        self._lv, self._lv_n = max(self._lv, v), self._lv_n + 1
        if self._lv_n >= LEVEL_BLOCKS:
            self.levels.append(min(1.0, self._lv * 3.2))
            self._lv, self._lv_n = 0.0, 0

    def _pace(self):
        block = int(self.rate * 0.02) * 2
        while True:
            self.read(block)
            time.sleep(0.02)

    # -- workers
    def _kill(self, p):
        if p:
            try:
                p.kill()
                p.wait(timeout=3)
            except Exception:
                pass

    def _alive(self, gen):
        return self.gen == gen

    def _run(self, gen):
        delay = 2
        cap = int(MAX_BUFFER_S * self.rate) * 2
        while self._alive(gen):
            got = False
            try:
                url = resolve(self.url)
                cmd = ["ffmpeg", "-nostdin", "-nostats", "-hide_banner", "-loglevel", "error", "-user_agent", UA]
                if not urllib.parse.urlparse(url).path.lower().endswith(".m3u8"):
                    cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
                cmd += ["-rw_timeout", "15000000", "-i", url, "-vn", "-ac", "1", "-ar", str(self.rate), "-f", "s16le", "-"]
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                threading.Thread(target=self._log, args=(p,), daemon=True).start()
                with self.lock:
                    if not self._alive(gen):
                        self._kill(p)
                        return
                    self.proc = p
                while self._alive(gen):
                    chunk = p.stdout.read(4096)
                    if not chunk:
                        break
                    if not got:
                        got, delay = True, 2
                    while self._alive(gen) and len(self.buf) > cap:   # a burst at connect: let ffmpeg wait
                        time.sleep(0.05)
                    with self.lock:
                        if not self._alive(gen):
                            break
                        self.buf += chunk
                self._kill(p)
            except Exception as e:
                print(f"[radio] {self.name}: {e!r}", flush=True)
            if not self._alive(gen):
                return
            with self.lock:
                if self._alive(gen):
                    self.state = "reconnecting"
            print(f"[radio] {self.name}: stream ended; again in {delay} s", flush=True)
            end = time.time() + delay
            while self._alive(gen) and time.time() < end:
                time.sleep(0.2)
            delay = min(30, delay * 2)

    def _log(self, p):
        try:
            for line in p.stderr:
                line = line.decode("utf-8", "replace").strip()
                if line:
                    print(f"[radio] ffmpeg: {line[:200]}", flush=True)
        except Exception:
            pass

    def _titles(self, gen):
        misses = 0
        while self._alive(gen):
            try:
                t = icy_title(resolve(self.url))
                if t is None:                              # this station sends no titles
                    return
                misses = 0
                if self._alive(gen):
                    self.title = t
            except Exception:
                misses += 1
            end = time.time() + (TITLE_EVERY_S if misses < 3 else TITLE_EVERY_S * 4)
            while self._alive(gen) and time.time() < end:
                time.sleep(0.5)

    def status(self):
        return {"available": self.available, "on": self.on, "state": self.state, "name": self.name,
                "title": self.title, "url": self.url}
