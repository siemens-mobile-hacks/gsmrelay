#!/usr/bin/env python3
"""DTMF between two phones: the keys' tones (decoded back, Goertzel), and what the router sends while a key is held.

    python3 smsrelay/test_dtmf.py [-v]
"""
import math, os, struct, subprocess, sys, tempfile, time, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import relay  # noqa: E402

relay.log = lambda *a: None
relay.DTMF.update(relay.load_dtmf())


def decode(frames):
    """GSM-FR frames in the phone's bit order -> 8 kHz samples"""
    with tempfile.TemporaryDirectory() as t:
        g = os.path.join(t, 'a.gsm')
        with open(g, 'wb') as w:
            w.write(b''.join(relay.dbits_to_rtp(f) for f in frames))
        raw = subprocess.check_output(['ffmpeg', '-loglevel', 'error', '-f', 'gsm', '-i', g,
                                       '-f', 's16le', '-ar', '8000', '-ac', '1', '-'])
    return struct.unpack('<%dh' % (len(raw) // 2), raw)


def power(x, f, sr=8000):
    k = 2 * math.cos(2 * math.pi * f / sr)
    a = b = 0.0
    for v in x:
        a, b = v + k * a - b, a
    return a * a + b * b - k * a * b


class Phone:
    def __init__(self, number):
        self.number, self.name, self.got = number, number, []

    def speech(self, frames):
        self.got += frames


class Tones(unittest.TestCase):
    def test_each_key_is_its_pair(self):
        self.assertEqual(sorted(relay.DTMF), sorted('0123456789*#ABCD'))
        freqs = sorted({f for pair in relay.DTMF_FREQ.values() for f in pair})
        for key, (lo, hi) in relay.DTMF_FREQ.items():
            frames = relay.DTMF[key]
            self.assertEqual(len(frames), 50 * relay.DTMF_SECS)
            x = decode(frames[10:30])                 # 400 ms from the middle, past the ramp
            p = {f: power(x, f) for f in freqs}
            top = sorted(p, key=p.get)[-2:]
            self.assertEqual(sorted(top), [lo, hi], key)


class Router(unittest.TestCase):
    def setUp(self):
        self.r = relay.Router()
        self.a, self.b = Phone('1001'), Phone('1002')
        self.r.peer[self.a], self.r.peer[self.b] = self.b, self.a
        self.speech = b'\xd0' + bytes(32)            # an uplink frame (libgsm format)

    def test_tone_replaces_speech_until_stop(self):
        self.r.uplink(self.a, self.speech)
        self.assertEqual(len(self.b.got), 1)         # speech goes through before the key
        self.b.got.clear()
        self.r.dtmf(self.a, '5')
        self.r.pump()
        tone = relay.DTMF['5']
        self.assertTrue(self.b.got and self.b.got == tone[:len(self.b.got)])
        n = len(self.b.got)
        self.r.uplink(self.a, self.speech)           # held: the speech is dropped, the tone goes on
        self.assertEqual(len(self.b.got), n)
        self.assertEqual(self.a.got, [])             # the presser hears no tone from the network
        self.r.dtmf_stop(self.a)
        self.r.pump()
        self.assertNotIn(self.b, self.r.players)     # stopped: the tone ends with what was already sent
        self.r.uplink(self.a, self.speech)
        self.assertEqual(len(self.b.got), n + 1)     # and the speech is back

    def test_short_press_lasts_the_minimum(self):
        self.r.dtmf(self.a, '1')
        self.r.dtmf_stop(self.a)                     # before anything was sent
        self.r.pump()
        self.assertEqual(self.b.got, relay.DTMF['1'][:relay.DTMF_MIN])

    def test_held_key_stops_after_its_length(self):
        now = [time.time()]
        with mock.patch.object(relay.time, 'time', lambda: now[0]):
            self.r.dtmf(self.a, '#')
            for _ in range(10 * (relay.DTMF_SECS + 1)):   # held past its length, the relay pumping every 100 ms
                self.r.pump()
                now[0] += 0.1
        self.assertNotIn(self.b, self.r.players)
        self.assertEqual(self.b.got, relay.DTMF['#'])

    def test_calls_the_pc_answered_keep_the_menu(self):
        self.r.peer[self.a] = self.a                 # alone, answered here: keys drive the menu, no tone
        self.r.dtmf(self.a, '9')
        self.assertFalse(getattr(self.r.players.get(self.a), 'dtmf', False))


if __name__ == '__main__':
    unittest.main()
