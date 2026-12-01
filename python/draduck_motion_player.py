"""DRADUCK motion player for the duck (standard library only; copy this file and draduck_motions.json).

Call tick() every 20 ms and pass the result on:
  head / mouth / twist  ->  controller.command(head=..., mouth=..., twist=...)
  sounds                ->  DuckSoundPlayer.call(kind)          (the duck's own seven calls)
  actions (sit / stand) ->  the duck's sit / stand actions

Two layers:
  state  a loop (idle_breathe / listen / talk / think). Changing state crossfades over 0.35 s.
  clip   a one-shot (idle, emotion, gesture). layer=pose blends in from the state's pose over 0.25 s and back
         over 0.35 s at the end; layer=additive is added on top (a nod while listening).
No two plays are quite the same (variation=True, the default): each one-shot and each state change picks a side at
random (yaw and roll mirrored, so the head turns and tilts left or right) and a one-shot plays at 90-110% of its
size. Pass variation=False to play every clip exactly as designed (the simulator's checks do).
mouth is only returned when the clip itself moves the jaw; otherwise None and the speaking jaw keeps it.
twist is only returned when the clip walks or turns; otherwise None and remote driving is not cancelled.

The simulator (motion/sim) drives the simulated duck with this same class, so the videos show what the
duck would play.
"""
from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, field

HEAD_LIMITS = ((-0.6, 0.6), (-0.6, 0.6), (-1.0, 1.0), (-0.3, 0.3))
VARY_SCALE = (0.9, 1.1)      # one-shots play at this share of their designed size
BLEND_IN_S = 0.25
BLEND_OUT_S = 0.35
STATE_BLEND_S = 0.35


def _smooth(u: float) -> float:
    u = min(1.0, max(0.0, u))
    return 0.5 - 0.5 * math.cos(math.pi * u)


class MotionLibrary:
    def __init__(self, data: dict):
        if data.get("format") != "draduck-motion-library":
            raise ValueError("not a draduck motion library")
        self.rate = float(data["rate_hz"])
        self.clips = data["clips"]
        self.aliases = {}
        for name, c in self.clips.items():
            for a in c.get("server_alias") or ():
                self.aliases.setdefault(a, name)

    @classmethod
    def load(cls, path: str) -> "MotionLibrary":
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f))

    def resolve(self, name: str) -> str:
        """A clip name, or a name the voice server uses (happy, agree, listen ...)."""
        if name in self.clips:
            return name
        if name in self.aliases:
            return self.aliases[name]
        raise KeyError(name)


class _Track:
    """Play head of one clip."""

    def __init__(self, lib: MotionLibrary, name: str, *, mirror=False, scale=1.0):
        self.name = name
        self.mirror, self.scale = mirror, scale
        self.c = lib.clips[name]
        b = self.c["baked"]
        self.rate = b["rate_hz"]
        self.head, self.mouth, self.twist = b["head"], b["mouth"], b["twist"]
        self.loop = bool(self.c["loop"])
        self.duration = float(self.c["duration"])
        self.t = 0.0
        self.events = sorted(self.c.get("events") or [], key=lambda e: e["t"])
        self._next_event = 0

    @property
    def done(self) -> bool:
        return not self.loop and self.t >= self.duration

    def _sample(self, arr, t):
        n = len(arr)
        x = t * self.rate
        if self.loop:
            i0 = int(math.floor(x)) % n
            i1 = (i0 + 1) % n
        else:
            x = min(x, n - 1)
            i0 = int(math.floor(x))
            i1 = min(i0 + 1, n - 1)
        u = x - math.floor(x)
        a, b = arr[i0], arr[i1]
        if isinstance(a, list):
            return [p + (q - p) * u for p, q in zip(a, b)]
        return a + (b - a) * u

    def head_at(self):
        n, p, y, r = self._sample(self.head, self.t)
        s, m = self.scale, (-1.0 if self.mirror else 1.0)
        return [n * s, p * s, y * s * m, r * s * m]

    def mouth_at(self):
        return None if self.mouth is None else self._sample(self.mouth, self.t)

    def twist_at(self):
        return None if self.twist is None else self._sample(self.twist, self.t)

    def advance(self, dt):
        """Move on by dt; return the events that fall in that time."""
        t0, t1 = self.t, self.t + dt
        fired = []
        if self.events:
            if self.loop:          # a loop's events fire every lap
                for k in range(int(math.floor(t0 / self.duration)), int(math.floor(t1 / self.duration)) + 1):
                    fired += [e for e in self.events if t0 <= e["t"] + k * self.duration < t1]
            else:
                while self._next_event < len(self.events) and self.events[self._next_event]["t"] < t1:
                    fired.append(self.events[self._next_event])
                    self._next_event += 1
        self.t = t1
        return fired


@dataclass
class Command:
    head: list
    mouth: float | None = None
    twist: list | None = None
    sounds: list = field(default_factory=list)
    actions: list = field(default_factory=list)
    clip: str | None = None
    state: str = ""


class MotionPlayer:
    def __init__(self, lib: MotionLibrary, *, state: str = "idle_breathe", variation: bool = True, seed=None):
        self.lib = lib
        self.variation = variation
        self.rng = random.Random(seed)
        self.base = _Track(lib, state)
        self.prev_base: _Track | None = None
        self.state_blend = 1.0
        self.fg: _Track | None = None
        self.fg_hold: list | None = None      # head pose held after dozing off while seated
        self.sitting = False

    @property
    def state(self) -> str:
        return self.base.name

    @property
    def busy(self) -> bool:
        return self.fg is not None

    def set_state(self, name: str):
        name = self.lib.resolve(name)
        if name == self.base.name:
            return
        if not self.lib.clips[name]["loop"]:
            raise ValueError(f"{name} is not a state loop")
        mirror = self.variation and self.rng.random() < 0.5
        self.prev_base, self.base, self.state_blend = self.base, _Track(self.lib, name, mirror=mirror), 0.0

    def play(self, name: str, *, mirror: bool | None = None, scale: float | None = None) -> bool:
        """Play a one-shot (or switch to a state loop). mirror / scale: None picks them (see variation)."""
        name = self.lib.resolve(name)
        if self.lib.clips[name]["loop"]:
            self.set_state(name)
            return True
        if mirror is None:
            mirror = self.variation and self.rng.random() < 0.5
        if scale is None:
            scale = self.rng.uniform(*VARY_SCALE) if self.variation else 1.0
        self.fg = _Track(self.lib, name, mirror=mirror, scale=scale)
        self.fg_hold = None
        return True

    def stop(self):
        self.fg = None

    def stand_up(self) -> list:
        """Seated and asked to get up: drop the held pose and return the action to run."""
        self.fg_hold = None
        if self.sitting:
            self.sitting = False
            return ["stand"]
        return []

    def tick(self, dt: float = 0.02) -> Command:
        sounds, actions = [], []
        bh = self.base.head_at()
        sounds += [e["sound"] for e in self.base.advance(dt) if "sound" in e]
        if self.prev_base is not None:
            ph = self.prev_base.head_at()
            self.prev_base.advance(dt)
            self.state_blend = min(1.0, self.state_blend + dt / STATE_BLEND_S)
            w = _smooth(self.state_blend)
            bh = [p + (q - p) * w for p, q in zip(ph, bh)]
            if self.state_blend >= 1.0:
                self.prev_base = None
        head, mouth, twist, name = bh, None, None, None
        if self.fg is not None:
            f = self.fg
            fh = f.head_at()
            name = f.name
            if f.c["layer"] == "additive":
                head = [b + x for b, x in zip(bh, fh)]
            else:
                w_in = _smooth(f.t / BLEND_IN_S)
                w_out = 1.0 if f.c["posture"] == "sit" else _smooth((f.duration - f.t) / BLEND_OUT_S)
                w = min(w_in, w_out)
                head = [b + (x - b) * w for b, x in zip(bh, fh)]
            mouth, twist = f.mouth_at(), f.twist_at()
            for e in f.advance(dt):
                if "sound" in e:
                    sounds.append(e["sound"])
                if "action" in e:
                    actions.append(e["action"])
                    if e["action"] == "sit":
                        self.sitting = True
            if f.done:
                if f.c["posture"] == "sit":
                    self.fg_hold = f.head_at()
                self.fg = None
                if twist is not None:
                    twist = [0.0, 0.0, 0.0]
        elif self.fg_hold is not None:
            head = list(self.fg_hold)
        head = [min(hi, max(lo, v)) for v, (lo, hi) in zip(head, HEAD_LIMITS)]
        return Command(head=head, mouth=mouth, twist=twist, sounds=sounds, actions=actions,
                       clip=name, state=self.base.name)


class IdleScheduler:
    """While nobody talks to it, a random idle clip every few seconds; after a long quiet it sits and dozes."""

    DEFAULT_WEIGHTS = {
        "idle_look_around": 3.0, "idle_preen": 1.2, "idle_stretch": 0.8, "idle_quack_nod": 0.8,
        "idle_shake": 1.0, "emo_curious": 0.6, "tilt": 0.6,
    }

    def __init__(self, player: MotionPlayer, *, seed=None, gap=(4.0, 10.0), weights=None,
                 doze_after_s=120.0, allow_lab_test=False):
        self.p = player
        self.rng = random.Random(seed)
        self.gap = gap
        weights = dict(weights or self.DEFAULT_WEIGHTS)
        if allow_lab_test:
            weights.setdefault("idle_wag", 0.5)
        self.weights = {k: v for k, v in weights.items() if k in player.lib.clips}
        self.doze_after_s = doze_after_s
        self.wait = self.rng.uniform(*gap)
        self.idle_for = 0.0
        self.last = None
        self.dozing = False

    def reset(self):
        """Someone spoke or the duck was told to do something: start counting again."""
        self.idle_for = 0.0
        self.wait = self.rng.uniform(*self.gap)
        self.dozing = False

    def tick(self, dt: float, *, idle: bool) -> str | None:
        if not idle:
            self.reset()
            return None
        self.idle_for += dt
        if self.p.busy or self.dozing:
            return None
        self.wait -= dt
        if self.wait > 0:
            return None
        if self.idle_for >= self.doze_after_s and "idle_doze" in self.p.lib.clips:
            self.dozing = True
            self.p.play("idle_doze")
            return "idle_doze"
        names = [n for n in self.weights if n != self.last] or list(self.weights)
        pick = self.rng.choices(names, [self.weights[n] for n in names])[0]
        self.last = pick
        self.p.play(pick)
        self.wait = self.rng.uniform(*self.gap)
        return pick
