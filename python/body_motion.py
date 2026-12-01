"""DRADUCK: the motion library played on the duck itself at 50 Hz (owner 2026-12-01: 「把这些动作都接进去」).

The clips (draduck_motion_player.py and assets/draduck_motions.json, copied unchanged from developer-jp/dragon-robot
motion/, where they were made and checked in the MuJoCo sim with this duck's own walking policy) move the head and,
in some of them, the beak. Like SpeechMouthMotion, this writes controller.head / controller.mouth directly. It never
arms, stands or takes the legs, and it plays only while the duck already balances in policy mode, stands still (no
travel command and no voice action) and nothing else owns the head (sit/stand, kicks, pick, roll, roller feet,
calibration, a feedback pause, low battery).

Who asks for what:
- The voice server, during a conversation: Duck.State(listen / think / talk / idle_breathe / off) and
  Duck.Motion(happy, nod, ...). What the server asked for ends by itself SERVER_HOLD_S after the duck's chat has
  gone idle, or when the voice session ends.
- The duck itself, only with data/draduck.json {"body_motion": "lively"}: it breathes, and plays an idle clip every
  few seconds while nobody talks to it (IdleScheduler).
An explicit head command (Duck.SetHead, the control page's head presets, /api/command with a head) wins: the motion
stops, and the duck's own idle life waits RESUME_IDLE_S before it starts again. When the motion takes the head back,
it eases in from wherever the head is (BLEND_S). When it stops, or the duck starts walking, it eases the head back to
the middle first (HOME_S). The beak moves only while the speech mouth is quiet.
Not yet: the clips' duck calls (sounds) are not played, and the clips that step (idle_wag, emo_happy_dance) or sit
(idle_doze) are refused.
"""
import json
import math
import time
from pathlib import Path

from draduck_motion_player import HEAD_LIMITS, IdleScheduler, MotionLibrary, MotionPlayer
from motion_feedback import HEAD_IDS, MOUTH_ID, feedback_ready
from recovery import Recovery
from rl_core import MOUTH_MIN_DEG

LIBRARY = Path(__file__).with_name('assets') / 'draduck_motions.json'
PERIOD_S = .02
BLEND_S = .4            # taking the head back: ease in from where it is
HOME_S = .6             # stopping or starting to walk: ease the head back to the middle
SERVER_HOLD_S = 2.      # the server's states end this long after the chat has gone idle
SERVER_LEASE_S = 60.    # ... or this long after its last command, if the chat state is unknown
RESUME_IDLE_S = 20.     # after an explicit head command, the duck's own idle life waits this long
STATUS_STALE_S = .3     # the status-based checks (feedback, link, upright) come from MotionAccess.tick at 20 Hz
SETTINGS_EVERY_S = 5.
MOUTH_MAX_DEG = 30.
CONVERSATION_STATES = ('listen', 'think', 'talk')
CHAT_STATES = ('idle', 'connecting', 'listening', 'speaking')


def lively_setting(path):
    """data/draduck.json {"body_motion": "lively"} turns the duck's own idle life on (tools/configure-ai.py)."""
    try:
        return json.loads(Path(path).read_text()).get('body_motion') == 'lively'
    except (OSError, ValueError, AttributeError):
        return False


def _ease(u):
    u = min(1., max(0., u))
    return .5 - .5 * math.cos(math.pi * u)


class BodyMotion:
    def __init__(self, controller, link_ready, clock=time.monotonic, *, lively=lambda: False,
                 library=LIBRARY, seed=None):
        self.controller, self.link_ready, self.clock = controller, link_ready, clock
        self.lively_setting = lively
        try:
            self.lib = MotionLibrary.load(str(library))
            self.error = ''
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.lib, self.error = None, 'motion library unavailable: ' + type(exc).__name__
        self.player = MotionPlayer(self.lib, seed=seed) if self.lib else None
        # Never doze: idle_doze sits down, which this does not do.
        self.idle = IdleScheduler(self.player, seed=seed, doze_after_s=math.inf) if self.lib else None
        self.on = False                  # a state plays (asked by the server, or the duck's idle life)
        self.by_server = False           # the server asked for what plays now
        self.server_state = None         # listen / think / talk, while the server holds it
        self.server_at = -math.inf
        self.chat, self.chat_idle_since = None, None
        self.lively, self.lively_read = False, -math.inf
        self.paused_until = -math.inf
        self.applied = None              # the head this wrote last (None: the head is not ours)
        self.mouth_applied = self.mouth_baseline = None
        self.blend_from, self.blend_t = None, 0.
        self.home_from, self.home_t = None, 0.
        self.guard, self.guard_at = 'no motion status yet', -math.inf
        self.mouth_ready = False
        self.last_tick = None
        self.reason = self.error or 'off'
        self.played = 0

    # ---------- what is asked ----------
    def _clip(self, name):
        if self.lib is None:
            raise ValueError(self.error)
        if not isinstance(name, str) or not 0 < len(name) <= 40:
            raise ValueError('motion name required')
        try:
            name = self.lib.resolve(name)
        except KeyError:
            raise ValueError('unknown motion ' + name) from None
        clip = self.lib.clips[name]
        if clip['baked']['twist'] is not None or clip['posture'] != 'stand':
            raise ValueError(name + ' steps or sits; it is not played on the duck yet')
        return name, clip

    def command(self, op, name=None):
        """From the voice server: op 'state' (a loop, or 'off'), 'play' (a one-shot) or 'off'."""
        now = self.clock()
        if op == 'state' and name == 'off':
            op = 'off'
        if op == 'off':
            if self.lib is None:
                raise ValueError(self.error)
            self.by_server, self.server_state = False, None
            self._idle_or_off(now)
            return self.status()
        if op not in ('state', 'play'):
            raise ValueError('unknown body motion request')
        name, clip = self._clip(name)
        if op == 'state':
            if not clip['loop']:
                raise ValueError(name + ' is a one-shot; use Motion')
            self.player.set_state(name)
            self.server_state = name if name in CONVERSATION_STATES else None
        else:
            if clip['loop']:
                raise ValueError(name + ' is a state; use State')
            self.player.play(name)
            self.played += 1
        self.on = self.by_server = True
        self.server_at = now
        self.paused_until = -math.inf
        self.idle.reset()
        blocked = self._hard_block(now)
        return dict(self.status(), playing=not blocked, **({'reason': blocked} if blocked else {}))

    def override(self, reason='explicit head command'):
        """Someone commanded the head: it is theirs. Leave it where they put it."""
        if self.player is None:
            return
        self.player.stop()
        self.on = self.by_server = False
        self.server_state = None
        self.applied = self.blend_from = self.home_from = None
        self._release_mouth()
        self.paused_until = self.clock() + RESUME_IDLE_S
        self.reason = reason

    def stop(self, reason='stopped'):
        """Stop: no more motion; the head eases back to the middle while it is still ours."""
        if self.player is None:
            return
        self.player.stop()
        self.on = self.by_server = False
        self.server_state = None
        self.paused_until = self.clock() + RESUME_IDLE_S
        self.reason = reason

    def fail(self, reason):
        """An error, or the app stops: write nothing more."""
        if self.player is not None:
            self.player.stop()
        self.on = self.by_server = False
        self.server_state = None
        self.applied = self.mouth_applied = self.mouth_baseline = self.blend_from = self.home_from = None
        self.paused_until = self.clock() + RESUME_IDLE_S
        self.reason = reason

    def session_ended(self):
        """The voice session changed or ended: what the server asked for ends."""
        if self.by_server:
            self.by_server, self.server_state = False, None
            self._idle_or_off(self.clock())

    def observe_chat(self, chat):
        """The voice app's state (idle / connecting / listening / speaking), from its heartbeat."""
        chat = chat if chat in CHAT_STATES else None
        if chat == 'idle' and self.chat != 'idle':
            self.chat_idle_since = self.clock()
        elif chat != 'idle':
            self.chat_idle_since = None
        self.chat = chat

    def observe(self, status):
        """The checks that need the controller's status, from MotionAccess.tick (20 Hz)."""
        recovery = status.get('recovery') or {}
        angle = recovery.get('angle_deg')
        if status.get('enabled') is not True:
            guard = 'servos not enabled'
        elif not feedback_ready(status, HEAD_IDS):
            guard = 'head feedback not ready'
        elif not self.link_ready(status):
            guard = 'motion command link not ready'
        elif (isinstance(angle, bool) or not isinstance(angle, (int, float)) or not math.isfinite(angle)
              or not 0 <= angle < Recovery.STAND_DEG):
            guard = 'not upright'
        else:
            guard = ''
        self.mouth_ready = feedback_ready(status, (MOUTH_ID,))
        self.guard, self.guard_at = guard, self.clock()

    # ---------- 50 Hz ----------
    def _lively(self, now):
        if now - self.lively_read >= SETTINGS_EVERY_S:
            self.lively_read = now
            try:
                self.lively = bool(self.lively_setting())
            except Exception:
                self.lively = False
        return self.lively

    def _idle_or_off(self, now):
        if self._lively(now):
            self.player.set_state('idle_breathe')
            self.on = True
            self.idle.reset()
        else:
            self.player.stop()
            self.on = False

    def _hard_block(self, now):
        """Why the head is not ours to move at all, or ''."""
        c = self.controller
        if c.mode != 'policy':
            return 'not balancing (' + str(c.mode) + ')'
        if c.fault_hold or getattr(c, 'bridge_recovery', False):
            return 'motion feedback paused'
        if getattr(c, 'battery_phase', 'normal') != 'normal':
            return 'low battery'
        if getattr(getattr(c, 'stall', None), 'phase', 'idle') in ('retreat', 'disarmed'):
            return 'stall protection'
        if (c.pick_active or c.roulade_until or c.kick_until or c.sitstand_phase != 'idle'
                or c.action_preparation):
            return 'another action owns the head'
        if getattr(c, 'roller_mode', False):
            return 'roller feet'
        if c.recovery.phase != 'walk':
            return 'getting up'
        if (getattr(c, '_imu_job', None) or {}).get('active'):
            return 'IMU calibration'
        if now - self.guard_at > STATUS_STALE_S:
            return 'no fresh motion status'
        return self.guard

    def _expire_server(self, now):
        if not self.by_server:
            return
        idle_long = (self.chat == 'idle' and self.chat_idle_since is not None
                     and now - max(self.chat_idle_since, self.server_at) >= SERVER_HOLD_S)
        if idle_long or (self.chat is None and now - self.server_at >= SERVER_LEASE_S):
            self.by_server, self.server_state = False, None
            self._idle_or_off(now)

    def _release_mouth(self):
        c = self.controller
        if self.mouth_applied is not None and c.mouth == self.mouth_applied and not c.pick_active:
            c.mouth = MOUTH_MIN_DEG if not self.mouth_baseline else self.mouth_baseline
        self.mouth_applied = self.mouth_baseline = None

    def _let_go(self, reason):
        """Something else owns the head (or nothing may move it): write nothing, and take it back gently later."""
        self.player.stop()
        self.applied = self.mouth_applied = self.mouth_baseline = self.blend_from = self.home_from = None
        self.reason = reason

    def _ease_home(self, dt, reason):
        self._release_mouth()
        self.blend_from = None
        self.reason = reason
        if self.applied is None:
            self.home_from = None
            return
        if self.home_from is None:
            self.home_from, self.home_t = list(self.applied), 0.
        self.home_t += dt
        w = _ease(self.home_t / HOME_S)
        head = [v * (1. - w) for v in self.home_from]
        self.controller.head = head
        if w >= 1.:
            self.applied = self.home_from = None
        else:
            self.applied = list(head)

    def tick(self, *, busy=False, mouth_free=False):
        """One 50 Hz step, under the controller lock. busy: travel, a voice action or a cockpit drive."""
        now = self.clock()
        dt = PERIOD_S if self.last_tick is None else min(.1, max(0., now - self.last_tick))
        self.last_tick = now
        if self.player is None:
            return
        c = self.controller
        self._expire_server(now)
        lively = self._lively(now)
        if not self.on and lively and now >= self.paused_until:
            self._idle_or_off(now)
        blocked = self._hard_block(now)
        if blocked:
            self._let_go(blocked)
            return
        if self.applied is not None and list(c.head) != self.applied:
            self.override('head commanded elsewhere')
            return
        if self.mouth_applied is not None and c.mouth != self.mouth_applied:
            self.mouth_applied = self.mouth_baseline = None      # the beak was commanded elsewhere
        if busy or any(c.twist):
            self.player.stop()
            if self.on or self.applied is not None:
                self._ease_home(dt, 'walking or a voice action runs')
            return
        if not self.on:
            if self.applied is not None or self.mouth_applied is not None:
                self._ease_home(dt, 'off')
            return
        quiet = self.chat in (None, 'idle') and not self.by_server and self.player.state == 'idle_breathe'
        if lively:
            self.idle.tick(dt, idle=quiet)
        cmd = self.player.tick(dt)
        head = [min(hi, max(lo, v)) for v, (lo, hi) in zip(cmd.head, HEAD_LIMITS)]
        if self.applied is None:
            self.blend_from, self.blend_t = list(c.head), 0.
        if self.blend_from is not None:
            self.blend_t += dt
            w = _ease(self.blend_t / BLEND_S)
            head = [a + (b - a) * w for a, b in zip(self.blend_from, head)]
            if self.blend_t >= BLEND_S:
                self.blend_from = None
        self.home_from = None
        c.head = head
        self.applied = list(head)
        if cmd.mouth is not None and mouth_free and self.mouth_ready and self.chat != 'speaking':
            if self.mouth_applied is None:
                self.mouth_baseline = c.mouth
            c.mouth = self.mouth_applied = min(MOUTH_MAX_DEG, max(MOUTH_MIN_DEG, float(cmd.mouth)))
        else:
            self._release_mouth()
        self.reason = 'playing ' + (cmd.clip or cmd.state)

    def status(self):
        p = self.player
        return dict(available=p is not None, on=self.on, state=p.state if p else None,
                    clip=p.fg.name if p and p.fg else None, owns_head=self.applied is not None,
                    by_server=self.by_server, lively=self.lively, reason=self.reason[:80])
