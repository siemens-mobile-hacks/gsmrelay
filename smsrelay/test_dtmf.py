#!/usr/bin/env python3
"""DTMF between two phones: the keys' tones (decoded back, Goertzel), and what the router sends while a key is held.

    python3 smsrelay/test_dtmf.py [-v]
"""
import math, os, struct, subprocess, sys, tempfile, unittest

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
        self.speech = b'\xd0' + bytes(32)           # an uplink frame (libgsm format)
        self.said = relay.rtp_to_dbits(self.speech)

    def talk(self, n):
        for _ in range(n):
            self.r.uplink(self.a, self.speech)

    def test_tone_replaces_speech_frame_for_frame_until_stop(self):
        self.talk(1)
        self.r.dtmf(self.a, '5')
        self.talk(12)                                # held for 240 ms
        self.r.dtmf_stop(self.a)
        self.talk(3)
        tone = relay.DTMF['5']
        self.assertEqual(self.b.got, [self.said] + tone[:12] + [self.said] * 3)
        self.assertEqual(self.a.got, [])             # the presser hears no tone from the network

    def test_short_press_lasts_the_minimum(self):
        self.r.dtmf(self.a, '1')
        self.talk(1)
        self.r.dtmf_stop(self.a)                     # before the minimum
        self.talk(relay.DTMF_MIN + 2)
        tone = relay.DTMF['1']
        self.assertEqual(self.b.got, tone[:relay.DTMF_MIN] + [self.said] * 3)

    def test_held_key_stops_after_its_length(self):
        self.r.dtmf(self.a, '#')
        n = len(relay.DTMF['#'])
        self.talk(n + 5)
        self.assertEqual(self.b.got, relay.DTMF['#'] + [self.said] * 5)

    def test_call_end_drops_the_tone(self):
        self.r.dtmf(self.a, '2')
        self.r.end_media(self.b)
        self.talk(1)
        self.assertEqual(self.b.got, [self.said])

    def test_calls_the_pc_answered_keep_the_menu(self):
        self.r.peer[self.a] = self.a                 # alone, answered here: keys drive the menu, no tone
        self.r.dtmf(self.a, '9')
        self.assertNotIn(self.a, self.r.tones)


if __name__ == '__main__':
    unittest.main()
