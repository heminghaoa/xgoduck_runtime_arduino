"""DRADUCK: the motion library played on the duck at 50 Hz, with the motion process's real controller."""
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
sys.path.insert(0, str(ROOT / 'python/vendor/luwu_os/apps/voice_chat'))
import body_motion
from body_motion import BLEND_S, HOME_S, RESUME_IDLE_S, SERVER_HOLD_S, BodyMotion, lively_setting
from draduck_motion_player import MotionLibrary, MotionPlayer
from motion_access import MotionAccess
from local_ipc import JsonServer
from duck_thing import DuckThing
from iot.thing import ThingManager
from mcp_server import McpServer
from rl_core import MOUTH_MIN_DEG
import test_voice_motion as motion_fixture

LIB = MotionLibrary.load(str(body_motion.LIBRARY))


class BodyMotionTest(unittest.TestCase):
    def setUp(self, lively=False):
        self.f = motion_fixture.VoiceMotionTest()
        self.f.setUp()
        self.c = self.f.c
        self.lively = lively
        self.f.access = self.access = MotionAccess(self.c, clock=lambda: self.f.now, lively=lambda: self.lively)
        self.body = self.access.body
        self.body.player.variation = False          # every clip exactly as designed, so it can be compared
        self.chat = 'listening'                    # the voice server talks to the duck in a conversation
        self.access.heartbeat(101, chat=self.chat)
        self.access.tick()
        self.c.head, self.c.mouth = [0.] * 4, 0.

    def run_for(self, seconds, chat=None):
        """The 20 Hz lease tick and the 50 Hz motion tick, on the fixture's clock."""
        if chat is not None:
            self.chat = chat
        heads = []
        for _ in range(round(seconds / .02)):
            self.f.now = round(self.f.now + .02, 6)
            if round(self.f.now / .02) % 2 == 0:
                self.access.heartbeat(101, chat=self.chat)
                self.access.tick()
            self.access.tick_body()
            heads.append(list(self.c.head))
        return heads

    def test_library_has_the_twenty_clips_and_refuses_those_that_step_or_sit(self):
        self.assertEqual(len(LIB.clips), 20)
        for name in ('idle_wag', 'emo_happy_dance', 'idle_doze'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'steps or sits'):
                self.access.body_motion('play', name, session=101)
        with self.assertRaisesRegex(ValueError, 'unknown motion'):
            self.access.body_motion('play', 'moonwalk', session=101)
        with self.assertRaisesRegex(ValueError, 'one-shot'):
            self.access.body_motion('state', 'nod', session=101)
        with self.assertRaisesRegex(ValueError, 'is a state'):
            self.access.body_motion('play', 'listen', session=101)
        with self.assertRaisesRegex(ValueError, 'name required'):
            self.access.body_motion('play', None, session=101)
        with self.assertRaisesRegex(ValueError, 'session'):
            self.access.body_motion('state', 'listen', session=102)
        with self.assertRaisesRegex(ValueError, 'expired'):
            self.access.body_motion('state', 'listen', session=101, issued_at=self.f.now - 2)
        # Server names (the voice server's body.py) resolve to the clips.
        for alias, clip in (('happy', 'emo_happy'), ('agree', 'nod'), ('surprised', 'emo_surprised')):
            reply = self.access.body_motion('play', alias, session=101)
            self.assertEqual(reply['clip'], clip)

    def test_state_eases_in_from_the_current_head_then_plays_the_clip_exactly(self):
        self.c.head = [.1, 0., -.2, 0.]
        reply = self.access.body_motion('state', 'listen', session=101)
        self.assertTrue(reply['playing'])
        heads = self.run_for(2.)
        listen = MotionPlayer(LIB, state='idle_breathe', variation=False)
        listen.set_state('listen')
        ref = [listen.tick(.02).head for _ in range(100)]
        # First step: close to where the head was, not a jump to the clip.
        self.assertLess(max(abs(a - b) for a, b in zip(heads[0], [.1, 0., -.2, 0.])), .02)
        # After the ease-in, exactly the clip.
        n = round(BLEND_S / .02) + 1
        for got, want in zip(heads[n:], ref[n:]):
            for a, b in zip(got, want):
                self.assertAlmostEqual(a, b, delta=1e-9)
        # Never a big step between two ticks.
        steps = [max(abs(a - b) for a, b in zip(x, y)) for x, y in zip(heads, heads[1:])]
        self.assertLess(max(steps), .05)
        self.assertEqual(self.access.state()['body_motion']['state'], 'listen')

    def test_nothing_moves_while_off_on_a_duck_that_is_not_lively(self):
        heads = self.run_for(30.)
        self.assertTrue(all(h == [0.] * 4 for h in heads))
        self.assertFalse(self.body.on)

    def test_no_writes_while_another_owner_or_a_check_blocks_and_ease_in_afterwards(self):
        self.access.body_motion('state', 'talk', session=101)
        self.run_for(1.)
        blocks = (
            ('mode', 'shadow'), ('sitstand_phase', 'sit'), ('pick_active', True), ('kick_until', 5.),
            ('roller_mode', True), ('fault_hold', True), ('battery_phase', 'warning'),
        )
        for name, value in blocks:
            with self.subTest(block=name):
                old = getattr(self.c, name)
                setattr(self.c, name, value)
                self.c.head = [0., 0., 0., 0.]
                heads = self.run_for(.4)
                self.assertTrue(all(h == [0.] * 4 for h in heads), name)
                self.assertFalse(self.body.status()['owns_head'])
                setattr(self.c, name, old)
                heads = self.run_for(.02)
                self.assertLess(max(map(abs, heads[0])), .02)    # takes the head back gently
                self.run_for(1.)
        # Status-based checks: servos off, head feedback missing, not upright, no fresh status.
        for change in (dict(enabled=False), dict(missing=True), dict(angle=40.)):
            with self.subTest(check=change):
                if 'enabled' in change:
                    self.c.feedback.enabled = False
                if 'missing' in change:
                    self.f.motion_status.update(full_robot_ready=False, missing_joint_ids=[32])
                if 'angle' in change:
                    self.c.recovery.angle_deg = 40.
                self.c.head = [0.] * 4
                self.assertTrue(all(h == [0.] * 4 for h in self.run_for(.4)))
                self.c.feedback.enabled = True
                self.f.motion_status.update(full_robot_ready=True)
                self.f.motion_status.pop('missing_joint_ids', None)
                self.c.recovery.angle_deg = 0.
                self.run_for(.5)
        for _ in range(20):                       # the 20 Hz tick stops: after .3 s nothing is written
            self.f.now += .02
            self.access.tick_body()
        self.c.head = [0.] * 4
        for _ in range(10):
            self.f.now += .02
            self.access.tick_body()
        self.assertEqual(self.c.head, [0.] * 4)
        self.assertIn('status', self.body.status()['reason'])

    def test_walking_eases_the_head_home_and_drops_the_one_shot(self):
        self.access.body_motion('state', 'listen', session=101)
        self.run_for(1.)
        self.access.body_motion('play', 'tilt', session=101)
        self.run_for(.3)
        self.assertNotEqual(self.c.head, [0.] * 4)
        self.c.twist = [.1, 0., 0.]
        heads = self.run_for(HOME_S + .1)
        self.assertEqual(heads[-1], [0.] * 4)
        steps = [max(abs(a - b) for a, b in zip(x, y)) for x, y in zip(heads, heads[1:])]
        self.assertLess(max(steps), .05)
        self.assertIsNone(self.body.player.fg)            # the tilt is not replayed later
        self.assertFalse(self.body.status()['owns_head'])
        self.c.twist = [0.] * 3
        self.run_for(.6)
        self.assertEqual(self.body.player.state, 'listen')
        self.assertTrue(self.body.status()['owns_head'])

    def test_voice_move_pauses_it_and_it_resumes_after(self):
        self.access.body_motion('state', 'talk', session=101)
        self.run_for(1.5)                         # standing confirmed for a second: walking is allowed
        self.assertEqual(self.f.move(duration=1)['status'], 'accepted')
        self.run_for(.8)
        self.assertEqual(self.c.head, [0.] * 4)
        self.run_for(1.)
        self.assertTrue(self.body.status()['owns_head'])

    def test_set_head_wins_and_the_head_stays_where_it_was_put(self):
        self.access.body_motion('state', 'talk', session=101)
        self.run_for(1.)
        reply = self.access.start_action(kind='head', head=[None, None, .3, None], session=101)
        self.assertEqual(reply['status'], 'accepted')
        target = list(self.c.head)
        self.assertEqual(target[2], .3)
        self.run_for(3.)
        self.assertEqual(self.c.head, target)
        self.assertFalse(self.body.on)
        self.assertIn('SetHead', self.body.status()['reason'])

    def test_a_head_written_elsewhere_is_left_alone(self):
        self.access.body_motion('state', 'talk', session=101)
        self.run_for(1.)
        self.access.web_command(head=[0., 0., -.2, 0.], twist=[0., 0., 0.])
        self.run_for(1.)
        self.assertEqual(self.c.head, [0., 0., -.2, 0.])
        self.assertFalse(self.body.on)
        # The cockpit's head preset as well.
        self.access.body_motion('state', 'listen', session=101)
        self.run_for(1.)
        self.c.head = [0., 0., .25, 0.]           # anything else that writes the head directly
        self.run_for(1.)
        self.assertEqual(self.c.head, [0., 0., .25, 0.])

    def test_stop_eases_home_and_the_conversation_end_lets_go(self):
        self.access.body_motion('state', 'talk', session=101)
        self.run_for(1.)
        self.access.start_action(kind='stop', session=101)
        heads = self.run_for(HOME_S + .1)
        self.assertEqual(heads[-1], [0.] * 4)
        self.assertFalse(self.body.on)
        # The chat goes idle: what the server asked for ends SERVER_HOLD_S later.
        self.access.body_motion('state', 'talk', session=101)
        self.run_for(1., chat='speaking')
        self.assertTrue(self.body.on)
        self.run_for(SERVER_HOLD_S - .2, chat='idle')
        self.assertTrue(self.body.on)
        heads = self.run_for(.2 + HOME_S + .1)
        self.assertFalse(self.body.on)
        self.assertEqual(heads[-1], [0.] * 4)
        # A new voice session (the voice app restarted) ends it at once.
        self.access.body_motion('state', 'talk', session=101)
        self.run_for(1., chat='speaking')
        self.access.heartbeat(202, chat='idle')
        self.assertFalse(self.body.on)

    def test_beak_moves_only_while_the_speech_mouth_is_quiet_and_is_closed_after(self):
        self.access.body_motion('play', 'emo_happy', session=101)
        mouths = []
        for _ in range(60):
            self.run_for(.02)
            mouths.append(self.c.mouth)
        self.assertGreater(max(mouths), 5.)
        self.run_for(3.)
        self.assertEqual(self.c.mouth, MOUTH_MIN_DEG)
        self.assertIsNone(self.body.mouth_applied)
        # The speech mouth has the beak: the clip leaves it alone.
        self.c.mouth = 4.
        self.access.speech_mouth.deadline = self.f.now + 10.
        self.access.body_motion('play', 'emo_happy', session=101)
        self.run_for(1.5)
        self.assertEqual(self.c.mouth, 4.)

    def test_lively_duck_breathes_and_plays_idle_clips_only_while_nobody_talks(self):
        self.lively = True
        self.body.lively_read = -math.inf
        clips = set()
        for _ in range(int(25 / .1)):
            self.run_for(.1, chat='idle')
            if self.body.player.fg:
                clips.add(self.body.player.fg.name)
        self.assertTrue(self.body.on)
        self.assertEqual(self.body.player.state, 'idle_breathe')
        self.assertTrue(clips)
        self.assertTrue(clips <= set(self.body.idle.weights))
        self.assertNotIn('idle_doze', clips)
        # A conversation: no idle clips while it listens or speaks.
        self.body.player.stop()
        for _ in range(int(25 / .1)):
            self.run_for(.1, chat='listening')
            self.assertIsNone(self.body.player.fg)
        # SetHead: idle life waits RESUME_IDLE_S, then eases back in.
        self.run_for(1., chat='idle')
        self.access.start_action(kind='head', head=[None, None, .3, None], session=101)
        self.run_for(RESUME_IDLE_S - 1.)
        self.assertEqual(self.c.head[2], .3)
        self.assertFalse(self.body.on)
        self.run_for(2.)
        self.assertTrue(self.body.on)

    def test_lively_setting_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'draduck.json'
            self.assertFalse(lively_setting(path))
            path.write_text('{"wake": "nee", "body_motion": "lively"}')
            self.assertTrue(lively_setting(path))
            path.write_text('[1]')
            self.assertFalse(lively_setting(path))
            out = subprocess.run([sys.executable, str(ROOT / 'tools/configure-ai.py'), '--data-dir', folder,
                                  '--draduck-wake', 'short'], capture_output=True, text=True, check=True)
            self.assertIn('idle head motion: off', out.stdout)
            subprocess.run([sys.executable, str(ROOT / 'tools/configure-ai.py'), '--data-dir', folder,
                            '--body-motion', 'lively'], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(path.read_text()), {'wake': 'short', 'body_motion': 'lively'})
            subprocess.run([sys.executable, str(ROOT / 'tools/configure-ai.py'), '--data-dir', folder,
                            '--draduck-wake', 'nee'], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(path.read_text()), {'wake': 'nee', 'body_motion': 'lively'})

    def test_mcp_state_and_motion_reach_the_motion_process(self):
        def dispatch(method, path, body):
            if path == '/body-motion':
                return self.access.body_motion(**body)
            if path == '/action':
                return self.access.start_action(**body)
            raise ValueError('Unknown path')
        server = JsonServer(0, 'test-token', dispatch)
        server.start()
        self.addCleanup(server.close)
        manager = ThingManager()
        manager.add_thing(DuckThing(server.server.server_port, 'test-token', session=101, clock=lambda: self.f.now))
        mcp = McpServer(manager)
        tools = {t['name']: t for t in mcp.handle_message({'id': 1, 'method': 'tools/list'})['result']['tools']}
        self.assertEqual(tools['Duck.State']['inputSchema']['required'], ['name'])
        self.assertEqual(tools['Duck.Motion']['inputSchema']['required'], ['name'])
        call = lambda tool, name: mcp.handle_message({'id': 2, 'method': 'tools/call', 'params': {
            'name': tool, 'arguments': {'name': name}}})['result']
        reply = call('Duck.State', 'listen')
        self.assertFalse(reply['isError'])
        self.assertEqual(json.loads(reply['content'][0]['text'])['body_motion']['state'], 'listen')
        reply = json.loads(call('Duck.Motion', 'happy')['content'][0]['text'])
        self.assertEqual(reply['body_motion']['clip'], 'emo_happy')
        self.assertEqual(reply['message'], 'Playing on the duck.')
        self.assertNotIn('action', reply)
        reply = call('Duck.Motion', 'idle_doze')
        self.assertTrue(reply['isError'])
        self.assertIn('steps or sits', reply['error'])
        self.c.mode = 'shadow'
        reply = json.loads(call('Duck.Motion', 'nod')['content'][0]['text'])
        self.assertIn('not playing now', reply['message'])
        reply = json.loads(call('Duck.State', 'off')['content'][0]['text'])
        self.assertEqual(reply['message'], 'Head motion off.')
        self.assertFalse(self.body.on)


class BodyMotionLibraryMissingTest(unittest.TestCase):
    def test_a_missing_library_disables_it_without_breaking_motion(self):
        f = motion_fixture.VoiceMotionTest()
        f.setUp()
        body = BodyMotion(f.c, lambda status: True, clock=lambda: f.now, library='/nonexistent.json')
        self.assertFalse(body.status()['available'])
        body.tick()
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            body.command('state', 'listen')


if __name__ == '__main__':
    unittest.main()
