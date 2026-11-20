"""Needle stop: a timing game on a dial, mirrored on the real gauge.

The needle sweeps back and forth across the dial and a zone lights up on it. Press a key while the needle is in
the zone. Each hit makes the zone smaller and the needle faster; a stop in the middle of the zone is PERFECT and
counts double. One miss ends the game.

Like orbit.py it knows nothing about keys or the display loop. The app calls press() with the game time at
which a key went down (worked out from the key's own timestamp, so the frame rate does not decide a hit),
step() with the seconds since the last call, and frame() for a 360x360 picture. needle() is where the needle is,
0..1, which the app sends to the servo while a game runs.
"""
import math
import random

from PIL import Image, ImageDraw

import retro

S = 360
C = S / 2
R = 150                          # dial radius
START_DEG, SPAN_DEG = 135, 270   # the dial runs from bottom left, over the top, to bottom right (PIL angles)
FREEZE_S = 0.6                   # the needle stays where you stopped it this long after a hit
TIMEOUT_S = 25                   # no press for this long ends a game

BG = (6, 8, 18)
FACE = (18, 22, 38)
TICK = (90, 104, 140)
ZONE = retro.PHOSPHOR
HIT = (255, 255, 255)
MISS = retro.RED
NEEDLE = retro.AMBER
SCORE_C = (70, 100, 130)


def _tri(x):
    """0 -> 1 -> 0 as x goes 0 -> 1 -> 2: one sweep per unit."""
    x %= 2.0
    return x if x < 1 else 2 - x


def _deg(f):
    return START_DEG + SPAN_DEG * f


def _xy(f, r):
    a = math.radians(_deg(f))
    return C + r * math.cos(a), C + r * math.sin(a)


class Needle:
    uses_gauge = True            # the app moves the real needle with needle() while a game runs

    def __init__(self, best=0, seed=None):
        self.rnd = random.Random(seed)
        self.best = int(best)
        self.demo()

    # -- state
    def _reset(self):
        self.t = 0.0
        self.score = 0
        self.level = 0               # hits so far; the app shows it nowhere else
        self.speed = 0.45            # sweeps a second
        self.width = 0.16            # zone width, as a share of the dial
        self.phase0, self.t0 = 0.0, 0.0
        self.stop_at = None          # (game time, needle) of the last press
        self.result = None           # "hit", "perfect" or "miss" for the last press
        self.over_t = 0.0
        self.new_best = False
        self.last_press = 0.0
        self.demo_aim = None
        self._pending_zone = False   # a new zone is due once the hit has shown
        self._new_zone()

    def demo(self):
        self.state = "demo"
        self._reset()

    def start(self):
        self.state = "play"
        self._reset()

    # -- the needle
    def _x(self, t):
        """How many sweeps the needle has done by game time t. After a hit it waits at the stop until t0;
        after a miss it stays where it stopped."""
        if self.result == "miss" and self.stop_at:
            t = min(t, self.stop_at[0])
        return self.phase0 + self.speed * max(0.0, t - self.t0)

    def needle_at(self, t):
        return _tri(self._x(t))

    def needle(self):
        return self.needle_at(self.t)

    def _new_zone(self):
        """A new zone well away from where the needle is now."""
        here = self.needle_at(self.t) if hasattr(self, "zone") else 0.0
        lo, hi = self.width / 2 + 0.03, 1 - self.width / 2 - 0.03
        for _ in range(30):
            c = self.rnd.uniform(lo, hi)
            if abs(c - here) > 0.28:
                break
        self.zone = c

    # -- input
    def press(self, key, at):
        """A key went down at game time at."""
        if self.state != "play" or self.result == "miss":
            return []
        if self.stop_at and at < self.stop_at[0] + FREEZE_S:      # still showing the last hit
            return []
        return self._judge(min(at, self.t + 0.25))

    def _judge(self, at):
        f = self.needle_at(at)
        x = self._x(at)
        off = abs(f - self.zone)
        self.stop_at, self.last_press = (at, f), at
        if off <= self.width / 2 + 0.006:                          # a hair of slack for the needle's width
            perfect = off <= self.width * 0.2
            self.result = "perfect" if perfect else "hit"
            self.score += 2 if perfect else 1
            self.level += 1
            # carry on from the stop: the frozen spot is where it starts again, a little faster
            self.phase0, self.t0 = x, at + FREEZE_S
            self.speed = min(1.7, self.speed * 1.07)
            self.width = max(0.035, self.width * 0.88)
            self._pending_zone = True
            return [self.result]
        self.result = "miss"
        return [] if self.state == "demo" else self._end()

    def _end(self):
        self.state, self.over_t = "over", 0.0
        self.new_best = self.score > self.best
        self.best = max(self.best, self.score)
        return ["over"]

    # -- time
    def step(self, dt, left=False, right=False):
        """Move on by dt seconds. Returns cues: "hit", "perfect", "over"."""
        cues = []
        dt = min(dt, 0.25)
        self.t += dt
        if self.state == "over":
            self.over_t += dt
            return cues
        if self._pending_zone and self.stop_at and self.t >= self.stop_at[0] + FREEZE_S * 0.5:
            self._pending_zone = False
            self._new_zone()
        if self.state == "demo":
            self._pilot(dt)
            if self.result == "miss" and self.t > self.stop_at[0] + 2.0:
                self.demo()
        elif self.t - max(self.last_press, self.t0) > TIMEOUT_S:
            self.result = "miss"
            self.stop_at = (self.t, self.needle())
            cues += self._end()
        return cues

    def _pilot(self, dt):
        """Demo: stop the needle in the zone most of the time, and miss now and then."""
        if self.result == "miss" or (self.stop_at and self.t < self.stop_at[0] + FREEZE_S):
            return
        if self.level >= 8:                                            # keep the demo at an easy pace
            self.demo()
            return
        if self.demo_aim is None:
            sloppy = self.rnd.random() < 0.15
            self.demo_aim = self.zone + (self.width * self.rnd.choice((-0.9, 0.9)) if sloppy else
                                         self.rnd.uniform(-0.25, 0.25) * self.width)
        g = lambda t: self.needle_at(t) - self.demo_aim
        a, b = self.t - dt, self.t
        if g(a) * g(b) > 0:
            return
        for _ in range(14):                                            # where it crossed, to the millisecond
            m = (a + b) / 2
            a, b = (a, m) if g(a) * g(m) <= 0 else (m, b)
        self.demo_aim = None
        self._judge(b)

    # -- drawing
    def frame(self):
        im = Image.new("RGB", (S, S), BG)
        d = ImageDraw.Draw(im)
        d.ellipse((C - R - 8, C - R - 8, C + R + 8, C + R + 8), fill=FACE)
        box = (C - R, C - R, C + R, C + R)
        frozen = self.stop_at and (self.result == "miss" or self.t < self.stop_at[0] + FREEZE_S)
        z0, z1 = self.zone - self.width / 2, self.zone + self.width / 2
        zc = ZONE
        if frozen and self.result in ("hit", "perfect"):
            zc = HIT if int(self.t * 12) % 2 == 0 else ZONE
        elif frozen and self.result == "miss":
            zc = MISS
        inner = (C - R + 22, C - R + 22, C + R - 22, C + R - 22)
        d.pieslice(box, _deg(z0), _deg(z1), fill=zc)
        d.ellipse(inner, fill=FACE)
        pz0, pz1 = self.zone - self.width * 0.2, self.zone + self.width * 0.2   # the PERFECT middle
        d.arc(box, _deg(pz0), _deg(pz1), fill=(255, 255, 255) if zc != HIT else ZONE, width=5)
        for i in range(21):                                                    # ticks
            f = i / 20
            r0 = R - (14 if i % 5 == 0 else 8)
            d.line((*_xy(f, r0), *_xy(f, R - 2)), fill=TICK, width=3 if i % 5 == 0 else 2)
        f = self.needle()
        tip, tail = _xy(f, R - 6), _xy(f + 0.5, 22)
        d.line((*tail, *tip), fill=NEEDLE, width=5)
        d.ellipse((C - 13, C - 13, C + 13, C + 13), fill=NEEDLE)
        d.ellipse((C - 5, C - 5, C + 5, C + 5), fill=BG)
        if self.state == "demo":
            retro.put_text(im, C, C - 78, "NEEDLE", 5, retro.AMBER, "m")
            retro.put_text(im, C, C - 38, "STOP", 3, retro.AMBER, "m")
            if int(self.t * 2) % 2 == 0:
                retro.put_text(im, C, C + 52, "PRESS B", 3, (255, 255, 255), "m")
            if self.best:
                retro.put_text(im, C, C + 84, f"BEST {self.best}", 2, SCORE_C, "m")
            return im
        if self.state == "play":
            retro.put_text(im, C, C + 52, str(self.score), 6, (255, 255, 255), "m")
            if frozen and self.result == "perfect":
                retro.put_text(im, C, C - 74, "PERFECT", 3, retro.PHOSPHOR, "m")
            return im
        if self.over_t > 0.8:                                                  # game over card
            d.ellipse((C - 104, C - 104, C + 104, C + 104), fill=(10, 12, 26))
            retro.put_text(im, C, C - 66, "MISSED", 3, MISS, "m")
            retro.put_text(im, C, C - 30, str(self.score), 7, (255, 255, 255), "m")
            if self.new_best:
                if int(self.over_t * 3) % 2 == 0:
                    retro.put_text(im, C, C + 30, "NEW BEST", 3, retro.AMBER, "m")
            else:
                retro.put_text(im, C, C + 30, f"BEST {self.best}", 3, SCORE_C, "m")
            retro.put_text(im, C, C + 62, "B PLAYS AGAIN", 2, (150, 160, 180), "m")
        return im
