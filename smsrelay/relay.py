#!/usr/bin/env python3
"""relay.py - SMS relay between EL71 phones on the gsmnet virtual cells (stage 4).

Every phone runs its own virtual cell (dspfake vnet.c); an SMS the phone sends lands in the cell's bridge
mailbox (dspfake/src/vnbox.h). The smsbridge elf on the phone carries it over bt-pan (TCP) to this relay,
which hands it to the phone it is addressed to; that phone's cell pages its phone and delivers it.

Phone numbers: the last 4 digits of the phone's IMSI (vsim IMSI = 00101 + IMEI digits 5-14). A destination
number that ends with a connected phone's number goes to that phone; any other number goes to another connected
phone (with two phones: "the other one"), or back to the sender when it is alone.

Modes:
  relay.py [--port 4725]                 TCP server for the phones' bridges (vnlink in the VKP / smsbridge elf),
                                         PC end of bt-pan, 192.168.7.1
  relay.py --gdb 127.0.0.1:1241[=9000],127.0.0.1:1242
                                         emulator only: reads/writes the mailboxes of pmb887x qemu instances
                                         over their gdb stubs (bridge emulated here); "=N" gives it number N
  relay.py --port 4725 --gdb 127.0.0.1:1241=9000
                                         both: a real phone over bt-pan and an emulator (number 9000) together
  relay.py --port 0 --ws-port 4726 --ws-origins https://emu.example.org --trusted-proxies 2
                                         the web emulator's pages directly, no serve.mjs: a WebSocket at
                                         /gsmrelay (one binary stream of the frames below), and a plain GET of it
                                         answers {"relay": true}, which the page asks first; behind nginx

Sound (stage 5b): number 300 (--pc-number) = the echo test bot: greeting (--prompt file, else espeak-ng, else a
chime) + beep, records 6 s of what you say, plays it back, again until you hang up; also a phone alone with the
relay, whatever it dials. Number 301 (--music-number) and console calls play --play <any audio file ffmpeg reads>
(default a built-in melody). Downlink = 'V' frames (GSM-FR, 50/s) into the phone's cell; uplink = 'U' frames (the
phone's microphone, from its DSP encoder): echo bot, the other phone of the call, and, with --record, calls/<number>-<time>.wav.
Keys pressed in a call between two phones (CC START / STOP DTMF) reach the other phone as the key's tone, as a
network plays it: frame for frame in place of the presser's speech until STOP DTMF (at least 100 ms, at most 3 s).

Console (stdin), calls from the PC itself:
  call <phone> [from]    ring <phone> (its number) with caller id <from> (default 555); answer it -> the sound plays
  play <phone> [file]    play the sound (or a file) into the phone's current call
  stop <phone>           stop playing
  hangup <phone>         hang up the phone's call (whoever it is with)
  list                   phones and calls

Wire protocol (TCP, both ways): frames [type u8][len u8][payload len bytes]
  'H' phone -> relay: hello, payload = IMSI mobile identity (LV as in the LU, from VnBox.imsi)
  'N' relay -> phone: the phone's number (ASCII digits), informational
  'S' phone -> relay: SMS-SUBMIT TPDU as the phone sent it
  'D' relay -> phone: [oa_len][oa address field][TPDU]  (oa = digit count, TOA, BCD); the relay sends an
      SMS-DELIVER with the PC's time (to_deliver); old cells also took an SMS-SUBMIT and stamped a fixed date
  'R' phone -> relay: [state] delivery result of the last 'D' (VNB_MT_*: 2 delivered, 3 failed)
  'P' both: keepalive, empty
  'V' relay -> phone: one 20 ms GSM-FR speech frame, 33 bytes in TCH/FS d-bit order (gsmnet/clip/build.py)
  'U' phone -> relay: one 20 ms GSM-FR frame of the phone's own speech, 33 bytes libgsm/RTP format
  'T' phone -> relay: cell trace entry [kind][data] (logged): U/D L3 from/to the phone, R RACH, A on the TCH,
      E channel end (0 normal, 1 TCH silent 6 s, 2 new access over it)
  'C' both: call event [ev][cause][digits] (stage 5a, signalling only, no speech):
      ev 1 SETUP (phone -> relay: called number; relay -> phone: calling number), 2 ALERT, 3 CONNECT,
      4 DISC (cause = GSM 04.08 cause: 16 normal, 17 busy, 18 no answer, 41 peer gone)
      One call per phone. A phone alone with the relay: it answers itself (ALERT, CONNECT after 2 s).
  'O' phone -> relay: presence, [flags][nickname UTF-8], flags bit 0 = show my number in the other phones'
      Online now lists. The web emulator's page adds it to its cell's stream (between the cell's frames) when the
      link opens and on every change. The nickname is optional: characters outside the S75 Medium font
      (NICK_CPS) are dropped, then at most 16 are kept. A link that never sends one is counted, not listed.
  'o' relay -> phone: Online now, only to a link that sent 'O': [part][parts][others u16 BE][entries], the
      entries [number len][number ASCII][nick len][nick UTF-8] of the other phones that show their number
      (ascending, at most ONLINE_MAX) split over `parts` frames sent back to back; others = every other phone
      connected, shown or not. Sent after the first 'O' and whenever this link's list changes, changes within
      ONLINE_DELAY going out together.
"""
import json, os, socket, struct, sys, time, select, argparse, binascii, threading

CC_SETUP, CC_ALERT, CC_CONNECT, CC_DISC = 1, 2, 3, 4
CALLBACK_NUMBER = '100'   # the network hangs up and calls the phone back 5 s later (caller "100")
PC_NUMBER = '300'         # the echo test bot: prompt, records what you say, plays it back
MUSIC_NUMBER = '301'      # the PC plays --play (default: a built-in melody)
SOUND = []                # the PC's sound: GSM-FR frames in d-bit order
VOICE_NUMBER = '111'      # the PC plays clip/voice200.wav
VOICE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'clip', 'voice200.wav')
VOICE = []
MENU_NUMBER = '400'       # voice menu: keys 1 voice, 2 melody, 3 echo test, 0 menu again, # hang up (DTMF)
MENU_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'clip', 'menu.wav')
MENU = []                 # the menu prompt (clip/menu.wav, piper irina)
ECHO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'clip', 'echo.wav')   # echo bot (irina)
GREET_NUMBER = '8989'     # Irina greets Viktor 89 (clip/viktor89.wav), looped
GREET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'clip', 'viktor89.wav')
GREET = []
LEAD = [bytes(33)] * 50   # 1 s of silence before a voice starts after the answer
MELODY = []               # the built-in melody (menu key 2)
TALK = []                 # menu key 1: the --play file, else VOICE
JUNK = []                 # --junk: [t0, frames sent]
PROMPT = []               # the echo bot's prompt (espeak-ng / --prompt / tones)
BEEP = []                 # start-of-recording beep
DTMF = {}                 # key -> its tone (GSM-FR frames, DTMF_SECS): what the other phone hears while it is held
DTMF_SECS = 3             # a key held longer goes quiet after this
DTMF_MIN = 5              # frames: a tone lasts at least 100 ms, however short the press
DTMF_FREQ = {k: (lo, hi) for row, lo in zip(('123A', '456B', '789C', '*0#D'), (697, 770, 852, 941))
             for k, hi in zip(row, (1209, 1336, 1477, 1633))}
REC_FRAMES = 6 * 50       # the echo bot records 6 s
RECORD = [False]          # --record: save every call's phone speech as calls/*.wav (off by default)
REC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'calls')
SP_PREFILL = 25           # frames sent ahead (the cell starts after 16; its ring holds 64)
SP_BATCH = 25             # TCP phones get speech in batches of 25 frames (0.5 s): BT reception during a call
OUT_SPEECH_MAX = SP_BATCH + 15   # speech frames waiting for a TCP phone that does not read (older dropped)
OUT_MAX = 64 * 1024        # bytes waiting for a TCP phone: more = it is gone (dropped)
MAX_PHONES = 64            # --max-phones: TCP and WebSocket phones at once (an open emulator tab is one, idle or not)
MAX_PHONES_CAP = 900       # select() cannot watch descriptors past 1024
MAX_PER_IP = 8             # --per-ip: phones from one address
ALLOW = []                 # --allow: ip_network list for the TCP port; empty = everyone may connect
# frame type: at most n per s seconds per connection (a token bucket: n at once, then n/s a second);
# 'connect' = new connections per address. A frame type without an entry has the '*' one, so ignored types
# cannot flood either. 'U' is 50 a second in a call, twice that is allowed (an emulator catching up)
RATE = {'S': (20, 60), 'C': (20, 60), 'Q': (20, 60), 'H': (10, 60), 'T': (3000, 60),
        'U': (6000, 60), 'P': (20, 60), 'R': (300, 60), 'O': (30, 60), '*': (300, 60),
        'connect': (30, 60),
        'ws': (15000, 60), 'ping': (60, 60)}   # WebSocket messages and pings per connection
# 127.0.0.1 (serve.mjs: every browser tab of the web emulator) is exempt from the per-address limits
WS_PATH = '/gsmrelay'      # the page asks <its directory>/gsmrelay; nginx passes the path as is
WS_ORIGINS = []            # --ws-origins: the pages' origins that may connect; empty = the host the request names
TRUSTED_PROXIES = [0]      # --trusted-proxies: proxies in front that each append to X-Forwarded-For
WS_MSG_MAX = 64 * 1024     # a page sends a few hundred bytes at a time
WS_HEAD_MAX = 8192         # request head
WS_HS_MAX = 64             # handshakes under way at once
WS_HS_TIMEOUT = 10         # seconds for the request head
OUT_STUCK = 30             # seconds a TCP phone may take no bytes at all while some wait: then dropped
FWD_MAX = 2 * SP_BATCH     # phone -> phone speech: frames kept for a TCP phone at most (older ones dropped)
SP_BATCH_AHEAD = 15       # makes the phone's speech worse (PHONE 2026-11-22); ring fill swings ~15..40+ of 64
ONLINE_MAX = 100           # numbers in one phone's Online now list at most (the lowest)
ONLINE_DELAY = 1.0         # s: Online now changes this close together go out as one list ('o')
NICK_MAX = 16              # characters of a nickname
# the S75 Medium font's code points, the nickname's character set: MEDIUM_CPS of the web emulator's
# site/ui-s75/fontcps.js (numbers and (first, last) ranges)
NICK_CPS = [(32, 126), (160, 383), (416, 417), (431, 432), (768, 796), (798, 799), (801, 802), (805, 808),
            (810, 816), (819, 825), (827, 836), (838, 839), (841, 846), (864, 866), (902, 974), (1024, 1119),
            (1425, 1524), 1548, 1563, 1567, (1632, 1642), (2305, 2416), (3585, 3675), (7840, 7929), 8211, 8226, 8230,
            8252, 8265, (8352, 8367), 8482, 8592, 8594, (8596, 8601), 8629, 8986, 9198, 9200, 9203, 9205, 9208, 9650,
            9654, 9658, 9660, 9664, 9668, (9686, 9687), (9728, 9729), (9742, 9746), (9748, 9749), (9785, 9786), 9788,
            (9800, 9811), 9824, 9827, (9829, 9830), 9832, 9834, 9851, 9855, (9888, 9889), (9917, 9918), 9924, 9971,
            9973, 9986, (9992, 9996), 9999, (10003, 10006), 10024, 10071, 10084, 10160, (10548, 10549), 12336, 12953,
            (58368, 58427), (58429, 58479), (58545, 58547), (58942, 58961), (58963, 59001), (59007, 59045),
            (59086, 59223), (59648, 59679), (59681, 59711), 59722, (59728, 59729), (59732, 59735), (59745, 59746),
            (59776, 59900), (62338, 62447), (62496, 62565), (62593, 62636), (64342, 64345), (64358, 64365),
            (64378, 64381), (64392, 64397), (64402, 64405), (64414, 64415), (65152, 65276), 127377, (127379, 127383),
            (127538, 127541), 127744, 127754, 127761, (127763, 127765), 127769, 127793, (127799, 127800),
            (127808, 127809), 127820, 127822, 127826, 127828, 127833, 127836, 127838, 127856, (127860, 127864),
            127866, (127872, 127874), 127876, 127904, (127908, 127909), 127918, (127925, 127926), 127934,
            (127936, 127939), 127968, (127970, 127971), (127973, 127976), (127978, 127979), 128012, 128031, 128036,
            128039, 128049, 128052, (128054, 128055), 128064, 128066, 128074, 128077, 128081, 128083,
            (128085, 128086), (128091, 128092), (128095, 128096), 128099, 128132, (128139, 128141), (128147, 128149),
            (128160, 128161), (128163, 128164), (128167, 128168), 128176, 128180, 128187, 128191, 128206, 128214,
            (128221, 128224), (128228, 128229), 128233, (128241, 128242), 128247, 128250, 128264, (128269, 128270),
            (128273, 128274), (128276, 128277), 128295, 128507, (128643, 128644), 128652, 128663, 128665, 128674,
            128677, (128681, 128682), (128684, 128685), 128690, 128699]
NICK_SET = frozenset(c for x in NICK_CPS for c in (range(x[0], x[1] + 1) if isinstance(x, tuple) else (x,)))
# GSM 05.03 table 2 (libosmocore gsm610_bitorder): d-bit k = codec frame bit GSM610_BITORDER[k]
GSM610_BITORDER = [0, 47, 103, 159, 215, 1, 6, 12, 2, 7, 13, 17, 36, 92, 148, 204, 48, 104, 160, 216, 8, 22, 26, 37, 93, 149, 205, 38, 94, 150, 206, 39, 95, 151, 207, 40, 96, 152, 208, 49, 105, 161, 217, 3, 18, 30, 41, 97, 153, 209, 23, 27, 43, 99, 155, 211, 42, 98, 154, 210, 45, 101, 157, 213, 4, 9, 14, 33, 19, 24, 31, 44, 100, 156, 212, 50, 106, 162, 218, 53, 56, 59, 62, 65, 68, 71, 74, 77, 80, 83, 86, 89, 109, 112, 115, 118, 121, 124, 127, 130, 133, 136, 139, 142, 145, 165, 168, 171, 174, 177, 180, 183, 186, 189, 192, 195, 198, 201, 221, 224, 227, 230, 233, 236, 239, 242, 245, 248, 251, 254, 257, 46, 102, 158, 214, 51, 107, 163, 219, 54, 57, 60, 63, 66, 69, 72, 75, 78, 81, 84, 87, 90, 110, 113, 116, 119, 122, 125, 128, 131, 134, 137, 140, 143, 146, 166, 169, 172, 175, 178, 181, 184, 187, 190, 193, 196, 199, 202, 222, 225, 228, 231, 234, 237, 240, 243, 246, 249, 252, 255, 258, 5, 10, 15, 28, 32, 34, 35, 16, 20, 21, 25, 52, 108, 164, 220, 55, 58, 61, 64, 67, 70, 73, 76, 79, 82, 85, 88, 91, 111, 114, 117, 120, 123, 126, 129, 132, 135, 138, 141, 144, 147, 167, 170, 173, 176, 179, 182, 185, 188, 191, 194, 197, 200, 203, 223, 226, 229, 232, 235, 238, 241, 244, 247, 250, 253, 256, 259, 11, 29]


def melody_wav(path):
    """built-in sound: an original little tune, ~7 s, 8 kHz"""
    import math, wave
    sr = 8000
    notes = [(0, .25), (4, .25), (7, .25), (12, .5), (11, .25), (7, .25), (9, .5), (5, .25), (9, .25), (12, .25),
             (16, .5), (14, .25), (12, .25), (11, .5), (7, .25), (11, .25), (14, .25), (19, .75), (None, .25),
             (12, .25), (7, .25), (4, .25), (0, 1.0)]
    out = [0.0] * int(sr * (sum(d for _, d in notes) + 0.6))
    t0 = 0.0
    for n, d in notes:
        if n is not None:
            f = 261.63 * 2 ** (n / 12)
            for i in range(int(sr * (d + 0.4))):
                t = i / sr
                env = math.exp(-t * 5) * min(1, t * 200)
                k = int((t0 + t) * sr)
                if k < len(out):
                    out[k] += 0.45 * env * (math.sin(2 * math.pi * f * t) + 0.3 * math.sin(4 * math.pi * f * t))
        t0 += d
    peak = max(abs(x) for x in out) or 1
    with wave.open(path, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b''.join(struct.pack('<h', int(x / peak * 26000)) for x in out))


def dbits_to_rtp(f33):
    """33 bytes in TCH/FS d-bit order -> libgsm / RTP frame (0xD nibble + 260 bits)"""
    d = [(f33[k >> 3] >> (7 - (k & 7))) & 1 for k in range(260)]
    b = [0] * 260
    for k in range(260):
        b[GSM610_BITORDER[k]] = d[k]
    bits = [1, 1, 0, 1] + b
    out = bytearray(33)
    for i, v in enumerate(bits):
        out[i >> 3] |= v << (7 - (i & 7))
    return bytes(out)


def rtp_to_dbits(f):
    """libgsm / RTP GSM-FR frame (0xD nibble + 260 bits) -> 33 bytes in TCH/FS d-bit order ('V' frames)"""
    b = [(f[(j + 4) >> 3] >> (7 - ((j + 4) & 7))) & 1 for j in range(260)]
    d = bytearray(33)
    for k in range(260):
        d[k >> 3] |= b[GSM610_BITORDER[k]] << (7 - (k & 7))
    return bytes(d)


def tone_wav(path, parts):
    """parts = [(freq or 0, seconds)] -> 8 kHz wav"""
    import math, wave
    sr, out = 8000, []
    for f, d in parts:
        n = int(sr * d)
        for i in range(n):
            env = min(1, i / 80, (n - i) / 80)
            out.append(int(14000 * env * math.sin(2 * math.pi * f * i / sr)) if f else 0)
    with wave.open(path, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b''.join(struct.pack('<h', x) for x in out))


PROMPT_TEXT = 'Здравствуйте! Это эхо-тест. После сигнала скажите что-нибудь, и мы проиграем это в ответ.'


def load_prompt(path):
    """the echo bot's words: --prompt file, else clip/echo.wav (piper irina), else espeak-ng (Russian) if installed,
    else a two-tone chime"""
    if not path and os.path.exists(ECHO_FILE):
        path = ECHO_FILE
    import shutil, tempfile
    with tempfile.TemporaryDirectory() as t:
        if not path and shutil.which('espeak-ng'):
            path = os.path.join(t, 'p.wav')
            import subprocess
            try:
                subprocess.check_call(['espeak-ng', '-v', 'ru', '-s', '140', '-w', path, PROMPT_TEXT])
            except (OSError, subprocess.CalledProcessError):
                path = None
        if not path:
            path = os.path.join(t, 'chime.wav')
            tone_wav(path, [(660, .25), (0, .05), (880, .25), (0, .05), (660, .25), (0, .4)])
        frames = load_sound(path)
        b = os.path.join(t, 'beep.wav')
        tone_wav(b, [(0, .3), (1000, .4), (0, .1)])
        BEEP[:] = load_sound(b)
    return frames


def load_dtmf():
    """the 16 keys' tones (ITU-T Q.23 pairs), encoded in one ffmpeg run; {} if ffmpeg cannot"""
    import math, tempfile, wave
    sr, n = 8000, 8000 * DTMF_SECS
    pcm = bytearray()
    for lo, hi in DTMF_FREQ.values():
        for i in range(n):
            env = min(1, i / 80, (n - i) / 80)
            x = 7000 * env * (math.sin(2 * math.pi * lo * i / sr) + math.sin(2 * math.pi * hi * i / sr))
            pcm += struct.pack('<h', int(x))
    with tempfile.TemporaryDirectory() as t:
        path = os.path.join(t, 'dtmf.wav')
        with wave.open(path, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(bytes(pcm))
        frames = load_sound(path)
    per = 50 * DTMF_SECS
    if len(frames) < per * len(DTMF_FREQ):
        return {}
    return {k: frames[i * per:(i + 1) * per] for i, k in enumerate(DTMF_FREQ)}


def load_sound(path):
    """any audio file -> GSM-FR frames (ffmpeg libgsm) -> d-bit order; [] if ffmpeg cannot"""
    import subprocess, tempfile, os
    with tempfile.TemporaryDirectory() as t:
        if not path:
            path = os.path.join(t, 'melody.wav')
            melody_wav(path)
        g = os.path.join(t, 'a.gsm')
        try:
            subprocess.check_call(['ffmpeg', '-loglevel', 'error', '-y', '-i', path, '-ar', '8000', '-ac', '1',
                                   '-c:a', 'libgsm', '-f', 'gsm', g])
        except (OSError, subprocess.CalledProcessError) as e:
            log('sound: ffmpeg failed (%s): no sound' % e)
            return []
        raw = open(g, 'rb').read()
    return [rtp_to_dbits(raw[i:i + 33]) for i in range(0, len(raw) - 32, 33)]


class Player:
    def __init__(self, frames, loop=True, then=None):
        self.frames, self.t0, self.sent, self.loop, self.then = frames, time.time(), 0, loop, then

    def due(self):
        return int((time.time() - self.t0) * 50) + SP_PREFILL - self.sent

    def done(self):
        return not self.loop and self.sent >= len(self.frames)


class Echo:
    """the echo test bot of one call: prompt + beep -> record REC_FRAMES of the caller -> play them back -> again"""
    def __init__(self, r, p):
        self.r, self.p, self.state, self.rec = r, p, None, []
        self.prompt()

    def prompt(self):
        self.state = 'prompt'
        log('echo %s: prompt' % self.p.number)
        self.r.play(self.p, PROMPT + BEEP, loop=False, then=self.record)

    def record(self):
        self.state, self.rec, self.t0 = 'rec', [], time.time()
        log('echo %s: recording %d s' % (self.p.number, REC_FRAMES // 50))

    def feed(self, f):
        if self.state == 'rec':
            self.rec.append(f)
            if len(self.rec) >= REC_FRAMES:
                self.playback()

    def tick(self):                   # no uplink frames at all (old patch / phone not sending): do not hang
        limit = 120 if hasattr(self.p, 'backlog') else REC_FRAMES / 50 + 4   # emulators run slower than real time
        if self.state == 'rec' and time.time() - self.t0 > limit:
            log('echo %s: got only %d frames of speech from the phone' % (self.p.number, len(self.rec)))
            self.playback()

    def playback(self):
        self.state = 'play'
        log('echo %s: playing back %.1f s' % (self.p.number, len(self.rec) / 50))
        frames = [rtp_to_dbits(f) for f in self.rec] or BEEP
        self.r.play(self.p, frames + [bytes(33)] * 25, loop=False, then=self.prompt)


COIN = 'SieCoin'             # the network's money (fake: a new phone starts with START_BALANCE)
START_BALANCE = 1000000
PRICE = {'sms': 1, 'service': 5, 'picture': 2999, 'minute': 2}   # SieCoin: an SMS, a 7777 answer, a 7777 picture,
                                                             # a started minute of an outgoing call
WALLET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'balances.json')


def coins(n):
    return '{:,}'.format(n).replace(',', ' ') + ' ' + COIN


def save_json(path, data):
    """data -> path, whole or not at all (a crash leaves the old file)"""
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f, indent=0, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Wallet:
    """balances by IMSI (the number may move to the next free one), kept in balances.json.
    A charge marks it dirty; the main loop saves at most once a second (flush), so a stream of
    charges does not rewrite the file for each one"""
    def __init__(self, path=WALLET_FILE):
        self.path = path
        self.b = {}
        self.dirty = False
        self.saved = 0.0
        try:
            with open(path) as f:
                self.b = {str(k): int(v) for k, v in json.load(f).items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            # starting empty would make the next save reset every balance for good
            sys.exit('balances file %s cannot be read (%s): repair or move it' % (path, e))

    @staticmethod
    def key(p):
        imsi = getattr(p, 'imsi', None)
        return 'imsi:' + imsi if imsi else 'number:%s' % p.number

    def balance(self, p):
        return self.b.get(self.key(p), START_BALANCE)

    def charge(self, p, n, what):
        """take n SieCoin for `what`; False (nothing taken) if the balance is too low"""
        if isinstance(p, ConsolePeer) or n <= 0:
            return True
        have = self.balance(p)
        if have < n:
            log('balance %s: %s, %s refused (costs %d)' % (p.number, coins(have), what, n))
            return False
        self.b[self.key(p)] = have - n
        self.dirty = True
        return True

    def add(self, p, n):
        self.b[self.key(p)] = self.balance(p) + n
        self.dirty = True

    def flush(self, force=False):
        if not self.dirty or (not force and time.time() - self.saved < 1):
            return
        self.saved = time.time()
        try:
            save_json(self.path, self.b)
            self.dirty = False
        except OSError as e:
            log('balances not saved: %s' % e)


NUMBERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'numbers.json')
NUMBER_KEEP_S = 30 * 86400     # a phone away this long gives its number up
NUMBERS_MAX = 5000             # IMSIs remembered (the oldest seen go first)


class Numbers:
    """IMSI -> its number, kept in numbers.json: a number stays its phone's while the phone is away,
    so another IMSI with the same last digits does not get its SMS and calls"""
    def __init__(self, path=NUMBERS_FILE):
        self.path = path
        self.m = {}               # imsi -> [number, time last seen]
        self.dirty = False
        self.saved = 0.0
        try:
            with open(path) as f:
                self.m = {str(k): [str(v[0]), float(v[1])] for k, v in json.load(f).items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, IndexError, AttributeError) as e:
            log('numbers file %s cannot be read (%s): numbers are given afresh' % (path, e))

    def assign(self, imsi, base, online):
        """the number of a phone saying hello: its own if it had one and nobody online holds it, else the first
        from base on that neither an online phone nor another phone's reservation holds"""
        now = time.time()
        for k in [k for k, v in self.m.items() if now - v[1] > NUMBER_KEEP_S]:
            del self.m[k]
        held = {v[0] for k, v in self.m.items() if k != imsi}
        own = self.m.get(imsi)
        n = own[0] if own and own[0] not in online else base
        step = lambda x: '%0*d' % (NUMBER_DIGITS, (int(x) + 1) % 10 ** NUMBER_DIGITS)
        for _ in range(10 ** NUMBER_DIGITS):
            if n not in online and n not in held:
                break
            n = step(n)
        else:                                       # every number reserved: only the online ones count
            n = base
            while n in online:
                n = step(n)
        self.m[imsi] = [n, now]
        if len(self.m) > NUMBERS_MAX:
            for k, _ in sorted(self.m.items(), key=lambda kv: kv[1][1])[:len(self.m) - NUMBERS_MAX]:
                del self.m[k]
        self.dirty = True
        return n

    def seen(self, imsi):
        if imsi in self.m:
            self.m[imsi][1] = time.time()
            self.dirty = True

    def flush(self, force=False):
        if not self.dirty or (not force and time.time() - self.saved < 1):
            return
        self.saved = time.time()
        try:
            save_json(self.path, self.m)
            self.dirty = False
        except OSError as e:
            log('numbers not saved: %s' % e)


NUMBERS = []


def numbers():
    if not NUMBERS:
        NUMBERS.append(Numbers())
    return NUMBERS[0]


WALLET = []


def wallet():
    if not WALLET:
        WALLET.append(Wallet())
    return WALLET[0]


class Recorder:
    """everything a phone says in a call -> calls/<number>-<time>.wav (ffmpeg at the end of the call)"""
    def __init__(self, p):
        os.makedirs(REC_DIR, exist_ok=True)
        self.path = os.path.join(REC_DIR, '%s-%s' % (p.number, time.strftime('%Y%m%d-%H%M%S')))
        self.f = open(self.path + '.gsm', 'wb')
        self.n = 0

    def add(self, f):
        self.f.write(f)
        self.f.flush()
        self.n += 1

    def close(self):
        self.f.close()
        if not self.n:
            os.unlink(self.path + '.gsm')
            return
        import subprocess
        try:
            subprocess.check_call(['ffmpeg', '-loglevel', 'error', '-y', '-f', 'gsm', '-i', self.path + '.gsm',
                                   self.path + '.wav'])
            log('recorded %.1f s of the phone: %s.wav' % (self.n / 50, self.path))
        except (OSError, subprocess.CalledProcessError) as e:
            log('recording kept as %s.gsm (%s)' % (self.path, e))

CC_NAMES = {1: 'SETUP', 2: 'ALERT', 3: 'CONNECT', 4: 'DISC'}

NUMBER_DIGITS = 4


LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'relay.log')   # copy of the console log
_logf = None
LOG_MAX = 20 * 1024 * 1024   # bytes of relay.log; then it becomes relay.log.1


_log_lock = threading.Lock()   # the picture server's thread logs too


def log(*a):
    line = ' '.join([time.strftime('%H:%M:%S')] + [str(x) for x in a])
    # text from the network (SMS, numbers, USSD) must not reach the terminal as control codes (escape sequences)
    line = ''.join(c if c >= ' ' and not ('\x7f' <= c <= '\x9f') else '?' for c in line)
    with _log_lock:
        print(line, flush=True)
        _log_file(line)


def _log_file(line):
    global _logf
    if not LOG_FILE:
        return
    try:
        if _logf is not None and _logf.tell() > LOG_MAX:      # the disk must not fill up: keep one old log
            _logf.close()
            os.replace(LOG_FILE, LOG_FILE + '.1')
            _logf = None
        if _logf is None:
            _logf = open(LOG_FILE, 'a', buffering=1)
            _logf.write('---- %s relay start\n' % time.strftime('%Y-%m-%d %H:%M:%S'))
        _logf.write(line + '\n')
    except OSError:
        pass


def imsi_digits(lv):
    """mobile identity LV (len, type/odd + digit 1, BCD...) -> IMSI string"""
    if not lv or lv[0] == 0 or len(lv) < 1 + lv[0] or (lv[1] & 7) != 1:
        return None
    d = [lv[1] >> 4]
    for b in lv[2:1 + lv[0]]:
        d += [b & 15, b >> 4]
    d = [x for x in d if x != 15]
    if not (lv[1] & 8) and d:      # even number of digits: the last high nibble is the F filler (removed above)
        pass
    return ''.join(str(x) for x in d if x < 10)


def addr_digits(t, i):
    """address field at t[i] (digit count, TOA, BCD) -> (digits, field length)"""
    n = t[i]
    flen = 2 + (n + 1) // 2
    out = ''
    for b in t[i + 2:i + flen]:
        for x in (b & 15, b >> 4):
            if len(out) < n:
                out += '0123456789*#abc'[x] if x < 15 else ''
    return out, flen


def addr_field(digits):
    b = bytearray([len(digits), 0x81])
    for k in range(0, len(digits), 2):
        lo = int(digits[k])
        hi = int(digits[k + 1]) if k + 1 < len(digits) else 15
        b.append(lo | hi << 4)
    return bytes(b)


def to_deliver(oa, t):
    """SMS-SUBMIT t -> SMS-DELIVER from oa (address field) stamped with the PC's local time; other TPDUs as is"""
    if not t or (t[0] & 3) != 1:
        return t
    try:
        i = 2
        _, flen = addr_digits(t, i)
        i += flen
        pid, dcs = t[i], t[i + 1]
        i += 2 + {0: 0, 2: 1}.get((t[0] >> 3) & 3, 7)
        ud = t[i:]
    except Exception:
        return t
    lt = time.localtime()
    q = (lt.tm_gmtoff or 0) // 900

    def bcd(v):
        return (v % 10) << 4 | (v // 10) % 10
    tz = bcd(abs(q)) | (0x08 if q < 0 else 0)
    scts = bytes([bcd(lt.tm_year % 100), bcd(lt.tm_mon), bcd(lt.tm_mday), bcd(lt.tm_hour), bcd(lt.tm_min),
                  bcd(lt.tm_sec), tz])
    return bytes([0x04 | (t[0] & 0x40)]) + oa + bytes([pid, dcs]) + scts + ud


def submit_text(t):
    """best-effort text of a 7-bit SMS-SUBMIT for the log"""
    try:
        i = 2
        _, flen = addr_digits(t, i)
        i += flen
        dcs = t[i + 1]
        vpf = (t[0] >> 3) & 3
        i += 2 + {0: 0, 2: 1}.get(vpf, 7)
        udl = t[i]
        ud = t[i + 1:]
        if t[0] & 0x40 or dcs & 0x0C:
            return '<%d bytes, dcs %02x>' % (udl, dcs)
        bits = int.from_bytes(ud, 'little')
        return ''.join(chr((bits >> (7 * k)) & 0x7F) for k in range(udl))
    except Exception:
        return '?'


def sms_text(t):
    """text of an SMS-SUBMIT: 7-bit (no UDH) or UCS2 (UDH skipped); None if neither"""
    try:
        i = 2
        _, flen = addr_digits(t, i)
        i += flen
        dcs = t[i + 1]
        i += 2 + {0: 0, 2: 1}.get((t[0] >> 3) & 3, 7)
        udl, ud = t[i], t[i + 1:]
        if dcs & 0x0C == 0x08:
            if t[0] & 0x40:
                ud = ud[1 + ud[0]:]
            n = len(ud) // 2 * 2
            return ud[:n].decode('utf-16-be', 'replace')
        if dcs & 0x0C == 0 and not t[0] & 0x40:
            bits = int.from_bytes(ud, 'little')
            return ''.join(chr((bits >> (7 * k)) & 0x7F) for k in range(udl))
    except Exception:
        pass
    return None


SMS_REF = [0]


def sms_submits(text):
    """SMS-SUBMIT TPDU(s) carrying text in UCS2 (concatenated parts of 67 chars when longer than 70)"""
    da = addr_field('0')
    if len(text) <= 70:
        ud = text.encode('utf-16-be')
        return [bytes([0x01, 0]) + da + bytes([0, 0x08, len(ud)]) + ud]
    parts = [text[k:k + 67] for k in range(0, len(text), 67)]
    SMS_REF[0] = (SMS_REF[0] + 1) & 0xFF
    out = []
    for k, part in enumerate(parts):
        ud = bytes([5, 0, 3, SMS_REF[0], len(parts), k + 1]) + part.encode('utf-16-be')
        out.append(bytes([0x41, 0]) + da + bytes([0, 0x08, len(ud)]) + ud)
    return out


SMS_SERVICE = '7777'   # "paid" short number (free): the digit in the SMS chooses the answer
JOKES = [
    'Программист звонит в библиотеку: "Здравствуйте, можно мне книгу про паранойю?" Шёпотом: "Она уже за вами..."',
    'Купил телефон без SIM-карты. Друзья спрашивают, как я звоню. Отвечаю: у меня своя сотовая сеть.',
    'Сколько программистов нужно, чтобы вкрутить лампочку? Ни одного, это аппаратная проблема.',
    'Блютуз - это когда два устройства в метре друг от друга двадцать секунд решают, знакомы ли они.',
    'Старый Siemens не тормозит. Он просто даёт вам время подумать.',
]
HOROSCOPE = [
    'Звёзды советуют не перепрошивать телефон в пятницу вечером.',
    'Сегодня удачный день для пайки. Канифоль на вашей стороне.',
    'Вас ждёт неожиданная встреча с давно забытым патчем.',
    'Марс в доме блютуза: соединение будет стабильным, если не трогать наушники.',
    'День подходит для бэкапа. Особенно если вы его давно не делали.',
]
SMS_HELP = ('7777 (ответ %s): 1 анекдот, 2 время, 3 гороскоп, 4 номер, 5 картинка за %s, 0 меню.' % (
            coins(PRICE['service']), coins(PRICE['picture'])))
PIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'clip', 'pics')   # pictures for "5"
PIC_HOST = '192.168.7.1:8089'   # --pic-host: address in the picture links; relay's own HTTP server serves PIC_DIR on its port


def sms_binary(udh, data):
    """8-bit SMS-SUBMIT(s): udh = information elements (without the length byte), concatenated when too long"""
    da = addr_field('0')
    room = 140 - 1 - len(udh)
    if len(data) <= room:
        ud = bytes([len(udh)]) + udh + data
        return [bytes([0x41, 0]) + da + bytes([0, 0x04, len(ud)]) + ud]
    room -= 5
    parts = [data[k:k + room] for k in range(0, len(data), room)]
    SMS_REF[0] = (SMS_REF[0] + 1) & 0xFF
    out = []
    for k, part in enumerate(parts):
        h = udh + bytes([0, 3, SMS_REF[0], len(parts), k + 1])
        ud = bytes([len(h)]) + h + part
        out.append(bytes([0x41, 0]) + da + bytes([0, 0x04, len(ud)]) + ud)
    return out


def wap_push_si(url, text):
    """WAP Push Service Indication (WSP push to port 2948, WBXML SI 1.0): the phone offers to open url"""
    href = url[7:] if url.startswith('http://') else url
    si = (bytes([0x02, 0x05, 0x6A, 0x00, 0x45, 0xC6, 0x0C, 0x03]) + href.encode() + b'\0' + bytes([0x01, 0x03]) +
          text.encode('utf-8') + b'\0' + bytes([0x01, 0x01]))
    wsp = bytes([0x01, 0x06, 0x04, 0x03, 0xAE, 0x81, 0xEA]) + si
    return sms_binary(bytes([0x05, 0x04, 0x0B, 0x84, 0x23, 0xF0]), wsp)


def pic_list():
    try:
        return sorted(f for f in os.listdir(PIC_DIR) if f.lower().endswith(('.jpg', '.jpeg', '.png', '.gif', '.bmp')))
    except OSError:
        return []


def http_serve(port):
    """tiny HTTP server for PIC_DIR (the phone's browser over bt-pan), in a thread"""
    import threading, http.server, functools
    class H(http.server.SimpleHTTPRequestHandler):
        server_version = 'relay'
        sys_version = ''

        def send_head(self):
            # only the pictures themselves: no directory listing, no other path
            name = self.path.split('?', 1)[0].lstrip('/')
            if '/' in name or '\\' in name or name not in pic_list():
                self.send_error(404)
                return None
            return super().send_head()

        def log_message(self, f, *a):
            log('http %s %s' % (self.client_address[0], f % a))
    h = functools.partial(H, directory=PIC_DIR)
    try:
        srv = http.server.ThreadingHTTPServer(('', port), h)
    except OSError as e:
        log('http server on %d failed: %s' % (port, e))
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log('pictures: http://%s/ serves %s (%d files)' % (PIC_HOST, os.path.abspath(PIC_DIR), len(pic_list())))


def sms_service(text, src):
    """answer of the short number to the SMS text"""
    import random
    k = (text or '').strip()[:1]
    if k == '1':
        a = random.choice(JOKES)
    elif k == '2':
        a = time.strftime('Сейчас %d.%m.%Y, %H:%M:%S (время компьютера).')
    elif k == '3':
        a = 'Гороскоп: ' + random.choice(HOROSCOPE)
    elif k == '4':
        a = 'Ваш номер в нашей сети: %s.' % src.number
    elif k == '5':
        return None
    else:
        return SMS_HELP
    return a + ' Списано %d %s.' % (PRICE['service'], COIN)


USSD_JOKES = [
    'Старый Siemens не тормозит. Он даёт вам время подумать.',
    'Лучший оператор - тот, что живёт у тебя в телефоне.',
    'Роуминг у нас бесплатный: дальше блютуза всё равно не уехать.',
    'Связь отличная: сота в кармане, вышка на столе.',
]
USSD_HELP = 'Коды: *100# баланс, *101# номер, *102# тариф, *103# время, *104# анекдот'


def ussd_text(code, phone):
    """the relay's answer to a USSD code (the phone shows it; <= 80 characters)"""
    import random
    if code == '*100#':
        return 'Баланс: %s. Спасибо, что вы с нами!' % coins(wallet().balance(phone))
    if code == '*101#':
        return 'Ваш номер: %s' % (phone.number or '?')
    if code == '*102#':
        return 'Тариф "Сименсовод": SMS %d, минута %d, 7777 %d %s.' % (PRICE['sms'], PRICE['minute'], PRICE['service'], COIN)
    if code == '*103#':
        return time.strftime('Сейчас %H:%M:%S, %d.%m.%Y')
    if code == '*104#':
        return random.choice(USSD_JOKES)
    return USSD_HELP


def ussd_answer(phone, req):
    """request bytes from the cell -> answer as UCS2 bytes (<= 160)"""
    code = req.decode('latin-1', 'replace').strip()
    text = ussd_text(code, phone)[:80]
    log('USSD %s: %r -> %r' % (phone.number, code, text))
    return text.encode('utf-16-be')


class Router:
    def __init__(self):
        self.phones = []          # objects with .number, .name, .deliver(oa, tpdu), .cc(ev, cause, num)
        self.peer = {}            # phone -> the other phone of its call (itself: alone, answered here)
        self.timers = []          # (time, phone, ev): the self-answer of a phone alone
        self.players = {}         # phone -> Player: the PC's sound going into its call
        self.echo = {}            # phone -> Echo: the echo bot in its call
        self.recs = {}            # phone -> Recorder of its speech
        self.answer = {}          # phone alone -> 'echo' / 'music': what the PC does when it answers
        self.later = []           # (time, fn): call-backs of number 100
        self.bill = {}            # caller -> time its call was answered (None: not yet): minutes charged at the end
        self.fwd = {}             # TCP phone -> [frames, time of the oldest]: the other phone's speech, batched
        self.tones = {}           # phone -> [frames, next, held]: a key's tone in place of the other phone's speech
        self.watchers = []        # links that sent 'O' (with or without a hello yet): they get Online now ('o')
        self.online_at = None     # when the changed Online now lists go out

    def online_changed(self):
        if self.online_at is None:
            self.online_at = time.time() + ONLINE_DELAY

    def presence(self, p, show, nick):
        """a link's 'O': whether the others see its number, and its nickname (already cleaned)"""
        new = p not in self.watchers
        if new:
            self.watchers.append(p)
            p.online_sent = None
        if (show, nick) != (p.show, p.nick):
            log('presence', p.number or p.name, 'shown' if show else 'hidden', *([repr(nick.decode())] if nick else []))
            p.show, p.nick = show, nick
        elif not new:
            return
        self.online_changed()

    def send_online(self):
        """each watcher's Online now, if it changed: the others that show their number, and how many others"""
        shown = sorted((q for q in self.phones if getattr(q, 'show', False) and q.number),
                       key=lambda q: (len(q.number), q.number))
        for w in self.watchers:
            frames = online_frames(sum(1 for q in self.phones if q is not w),
                                   [(q.number, q.nick) for q in shown if q is not w][:ONLINE_MAX])
            if frames != w.online_sent:
                w.online_sent = frames
                for f in frames:
                    w.send('o', f)

    def add(self, p):
        if p not in self.phones:
            self.phones.append(p)
        # by IMSI alone: the old link may hold a number other than the IMSI's tail
        for q in [q for q in self.phones if q is not p and q.same_imsi_replaces(p)]:
            log('phone', q.name, 'replaced by', p.name, '(same IMSI, reconnected)')
            self.move_call(q, p)
            q.drop()
            self.remove(q)
        online = {q.number for q in self.phones if q is not p and q.number}
        if p.number and getattr(p, 'imsi', None) and isinstance(p, TcpPhone):
            p.number = numbers().assign(p.imsi, p.number, online)
        while p.number and p.number in online:
            # same IMSI tail (emulators share one flash image = one IMEI): next free number
            p.number = ('%0*d' % (NUMBER_DIGITS, (int(p.number) + 1) % 10 ** NUMBER_DIGITS))
        log('phone', p.name, 'number', p.number)
        self.online_changed()

    def move_call(self, q, p):
        """the phone's link reconnected (bt-pan stalls while it rings): its call goes on, on the new link p.
        PHONE 2026-11-22: a 40 s stall during an MT call -> reconnect -> 'peer gone' hung the call up (cause 41)"""
        o = self.peer.pop(q, None)
        if o is None:
            return
        self.peer[p] = p if o is q else o
        if o is not q and self.peer.get(o) is q:
            self.peer[o] = p
        if isinstance(o, ConsolePeer) and getattr(o, 'dst', None) is q:
            o.dst = p
        for d in (self.players, self.echo, self.recs, self.answer, self.fwd, self.bill):
            if q in d:
                d[p] = d.pop(q)
        if p in self.echo:
            self.echo[p].p = p
        self.timers = [(t, p if x is q else x, ev) for t, x, ev in self.timers]
        log('call of %s kept on the new link' % p.number)

    def remove(self, p):
        if p in self.phones:
            self.phones.remove(p)
            log('phone gone', p.name)
            if isinstance(p, TcpPhone) and p.imsi:
                numbers().seen(p.imsi)
            self.online_changed()
        if p in self.watchers:
            self.watchers.remove(p)
        q = self.peer.pop(p, None)
        self.timers = [t for t in self.timers if t[1] is not p]
        self.end_media(p)
        if q is not None:
            self.end_media(q)
        if q is not None and q is not p and self.peer.get(q) is p:
            del self.peer[q]
            log('call %s: peer gone' % q.number)
            q.cc(CC_DISC, 41)

    def call(self, src, ev, cause, num):
        """a call event from a phone's cell"""
        log('call %s: %s%s' % (src.number, CC_NAMES.get(ev, ev),
            ' "%s"' % num if ev == CC_SETUP else ' cause %d' % cause if ev == CC_DISC else ''))
        if ev == CC_SETUP:
            if src in self.peer:                           # a new call while we think it has one: drop the old
                self.end(src, 16)
            if num == CALLBACK_NUMBER:
                log('call %s -> %s: hung up, calling back in 5 s' % (src.number, num))
                src.cc(CC_DISC, 16)
                self.later.append((time.time() + 5, lambda: self.call_back(src)))
                return
            known = [p for p in self.phones if p.number]
            dst = next((p for p in known if num and num.endswith(p.number)), None)
            if num in (PC_NUMBER, MUSIC_NUMBER, VOICE_NUMBER, MENU_NUMBER, GREET_NUMBER):
                dst = src
            if dst is None:
                log('call %s -> %s: no such number' % (src.number, num))
                src.cc(CC_DISC, 1)                         # unassigned (unallocated) number
                return
            if wallet().balance(src) < PRICE['minute'] and not isinstance(src, ConsolePeer):
                log('call %s -> %s: balance too low' % (src.number, num))
                src.cc(CC_DISC, 21)                        # call rejected
                return
            if dst is src and src.number and num.endswith(src.number):
                log('call %s -> %s: own number, busy' % (src.number, num))
                src.cc(CC_DISC, 17)
                return
            if dst is src:
                self.bill[src] = None
                self.peer[src] = src
                self.answer[src] = ('voice' if num == VOICE_NUMBER else 'music' if num == MUSIC_NUMBER
                                    else 'menu' if num == MENU_NUMBER else 'greet' if num == GREET_NUMBER else 'echo')
                log('call %s -> the PC (%s): answered here, %s' % (src.number, num,
                    'plays the sound' if num in (MUSIC_NUMBER, VOICE_NUMBER, GREET_NUMBER) else
                    'voice menu' if num == MENU_NUMBER else 'echo test'))
                now = time.time()
                self.timers += [(now + 1, src, CC_ALERT), (now + 3, src, CC_CONNECT)]
                return
            if dst in self.peer:
                log('call %s -> %s: busy' % (src.number, dst.number))
                src.cc(CC_DISC, 17)
                return
            self.peer[src], self.peer[dst] = dst, src
            self.bill[src] = None
            log('call %s -> %s' % (src.number, dst.number))
            dst.cc(CC_SETUP, 0, src.number or '0')
            return
        q = self.peer.get(src)
        if q is None:
            return
        if ev == CC_DISC:
            self.end(src, cause)
            return
        if ev == CC_CONNECT and q in self.bill and self.bill[q] is None:
            self.bill[q] = time.time()                     # the callee answered: the caller pays from now
        if isinstance(q, ConsolePeer) and ev == CC_CONNECT:
            self.menu(src)
        if q is not src:
            q.cc(ev, cause)

    def call_back(self, p):
        """number 100: an MT call from "100" (the voice menu when answered, as a console call)"""
        if p not in self.phones:
            return
        if p in self.peer:
            log('call-back to %s: busy' % p.number)
            return
        c = ConsolePeer(CALLBACK_NUMBER)
        self.peer[p], self.peer[c] = c, p
        log('call %s -> %s (call-back)' % (c.number, p.number))
        p.cc(CC_SETUP, 0, c.number)

    def play(self, p, frames=None, loop=True, then=None):
        frames = frames or SOUND
        if not frames:
            log('no sound to play')
            return
        self.players[p] = Player(frames, loop, then)
        if loop:
            log('playing into %s\'s call (%.1f s, looped)' % (p.number, len(frames) / 50))

    def uplink(self, p, f):
        """one 20 ms GSM-FR frame of what the phone p says (libgsm format)"""
        if len(f) != 33 or f[0] >> 4 != 0xD or p not in self.peer:
            return
        if RECORD[0]:
            if p not in self.recs:
                self.recs[p] = Recorder(p)
            self.recs[p].add(f)
        q = self.peer.get(p)
        d = self.tone_frame(q) if q is not None else None
        if p in self.echo:
            self.echo[p].feed(f)
        elif q is not None and q is not p and isinstance(q, TcpPhone):
            # phone -> phone voice to a TCP phone: in batches of SP_BATCH like the PC's sound (pump), not one
            # TCP write per 20 ms frame (50 a second over bt-pan stalled the phone's link: speech seconds late,
            # call signalling a minute late, link dropped; PHONE 2026-11-23, EL71 <-> browser emulator).
            # A source faster than real time (an emulator catching up) cannot pile up a delay: older frames go.
            b = self.fwd.setdefault(q, [[], time.time()])
            if not b[0]:
                b[1] = time.time()
            b[0].append(d or rtp_to_dbits(f))
            if len(b[0]) > FWD_MAX:
                del b[0][:len(b[0]) - FWD_MAX]
        elif q is not None and q is not p and hasattr(q, 'speech'):
            q.speech([d or rtp_to_dbits(f)])  # phone -> phone voice (gdb phones)

    def menu(self, p):
        """voice menu (400 / console 'call'): the prompt, then what the caller's keys (DTMF) choose"""
        self.stop_sound(p)
        self.echo.pop(p, None)
        if MENU:
            log('menu %s: prompt' % p.number)
            self.play(p, MENU + [bytes(33)] * 25, loop=False)
        else:
            self.play(p)

    def dtmf(self, p, key):
        """the phone p pressed key during a call (CC START DTMF): acts in calls the PC answered; between two
        phones the other one hears the key's tone, as a network plays it, until STOP DTMF"""
        q = self.peer.get(p)
        log('call %s: key %s' % (p.number, key))
        if q is not p and not isinstance(q, ConsolePeer):
            if q is not None and DTMF.get(key):
                self.tones[q] = [DTMF[key], 0, True]
                log('call %s: key %s, its tone to %s' % (p.number, key, q.number))
            return
        if key == '1':
            self.stop_sound(p); self.echo.pop(p, None)
            self.play(p, TALK or None)
        elif key == '2':
            self.stop_sound(p); self.echo.pop(p, None)
            self.play(p, MELODY or None)
        elif key == '3':
            self.stop_sound(p)
            self.echo[p] = Echo(self, p)
        elif key in '0*':
            self.menu(p)
        elif key == '#':
            log('menu %s: hang up' % p.number)
            self.end(p, 16)
            p.cc(CC_DISC, 16)

    def dtmf_stop(self, p):
        """CC STOP DTMF from phone p: the other phone's tone ends, after DTMF_MIN frames at least"""
        q = self.peer.get(p)
        t = self.tones.get(q)
        if t:
            t[2] = False
            if t[1] >= DTMF_MIN:
                del self.tones[q]

    def tone_frame(self, q):
        """the frame of a key's tone that replaces the next speech frame going to q, if a key is held: frame for
        frame, so the other phone gets its usual 50 a second and the tone lasts as long as the press"""
        t = self.tones.get(q)
        if not t:
            return None
        d = t[0][t[1]]
        t[1] += 1
        if t[1] >= len(t[0]) or (not t[2] and t[1] >= DTMF_MIN):
            del self.tones[q]
        return d

    def end_media(self, p):
        t0 = self.bill.pop(p, None)
        if t0 is not None:
            mins = int((time.time() - t0) // 60) + 1
            w = wallet()
            cost = min(mins * PRICE['minute'], w.balance(p))
            w.charge(p, cost, 'call')
            log('call %s: %d min, %s, balance %s' % (p.number, mins, coins(cost), coins(w.balance(p))))
        self.stop_sound(p)
        self.echo.pop(p, None)
        self.answer.pop(p, None)
        self.fwd.pop(p, None)
        self.tones.pop(p, None)
        r = self.recs.pop(p, None)
        if r:
            r.close()

    def stop_sound(self, p):
        pl = self.players.pop(p, None)
        if pl and pl.loop:
            log('sound to %s stopped' % p.number)

    def pump(self):
        for e in list(self.echo.values()):
            e.tick()
        for q, b in list(self.fwd.items()):
            if b[0] and (len(b[0]) >= SP_BATCH or time.time() - b[1] >= SP_BATCH / 50):
                q.speech(b[0])
                b[0] = []
        if JUNK:                               # --junk: load test, 50 ignored frames/s to every TCP phone
            due = int((time.time() - JUNK[0]) * 50) - JUNK[1]
            if due > 0:
                JUNK[1] += due
                for p in self.phones:
                    if isinstance(p, TcpPhone) and p not in self.players:
                        t = time.time()
                        p.queue(b''.join(b'X\x21' + bytes(33) for _ in range(min(due, 40))), True)
                        JUNK[2] += min(due, 40)
                        if time.time() - t > 0.2:
                            log('junk: send to %s blocked %.1f s (link stalled)' % (p.number, time.time() - t))
            if time.time() - JUNK[3] >= 3:
                if JUNK[2]:
                    log('junk: %d frames sent in the last %.0f s' % (JUNK[2], time.time() - JUNK[3]))
                JUNK[2], JUNK[3] = 0, time.time()
        for p, pl in list(self.players.items()):
            if hasattr(p, 'backlog'):          # emulator: runs slower than real time, fed by its ring's room
                n = 32 - p.backlog()
            else:
                n = pl.due() + SP_BATCH_AHEAD
                if n > SP_PREFILL + SP_BATCH_AHEAD + 15:   # the link stalled: skip what is late instead of a burst
                    skip = n - SP_PREFILL - SP_BATCH_AHEAD  # that overflows the phone's 64-frame ring (bridge drops)
                    pl.sent += skip
                    n -= skip
                if pl.sent and n < SP_BATCH:       # 2 TCP packets/s instead of 10: BT traffic hurts the phone's speech
                    n = 0
            if not pl.loop:
                n = min(n, len(pl.frames) - pl.sent)
            if n > 0:
                p.speech([pl.frames[(pl.sent + i) % len(pl.frames)] for i in range(n)])
                pl.sent += n
            if pl.done() and self.players.get(p) is pl:
                del self.players[p]
                if pl.then:
                    pl.then()

    def end(self, src, cause):
        q = self.peer.pop(src, None)
        self.timers = [t for t in self.timers if t[1] is not src]
        self.end_media(src)
        if q is not None:
            self.end_media(q)
        if q is not None and q is not src and self.peer.get(q) is src:
            del self.peer[q]
            q.cc(CC_DISC, cause)

    def tick(self):
        wallet().flush()
        numbers().flush()
        now = time.time()
        if self.online_at is not None and now >= self.online_at:
            self.online_at = None
            self.send_online()
        for t in [t for t in self.later if t[0] <= now]:
            self.later.remove(t)
            t[1]()
        due = [t for t in self.timers if t[0] <= now]
        self.timers = [t for t in self.timers if t[0] > now]
        for _, p, ev in due:
            if self.peer.get(p) is p:
                log('call %s: %s (self-answer)' % (p.number, CC_NAMES[ev]))
                p.cc(ev, 0)
                if ev == CC_CONNECT and p in self.bill and self.bill[p] is None:
                    self.bill[p] = time.time()
                if ev == CC_CONNECT:
                    if self.answer.get(p) == 'music':
                        self.play(p)
                    elif self.answer.get(p) == 'voice':
                        self.play(p, VOICE or None)
                    elif self.answer.get(p) == 'menu':
                        self.menu(p)
                    elif self.answer.get(p) == 'greet':
                        self.play(p, (GREET + [bytes(33)] * 50) if GREET else None)
                    else:
                        self.echo[p] = Echo(self, p)

    def submit(self, src, tpdu):
        try:
            if (tpdu[0] & 3) != 1:
                raise ValueError('not a SUBMIT')
            da, _ = addr_digits(tpdu, 2)
        except Exception as e:
            log('bad SMS from', src.name, e, binascii.hexlify(tpdu).decode())
            return
        if da == SMS_SERVICE:
            text = sms_text(tpdu)
            reply = sms_service(text, src)
            price = PRICE['picture'] if reply is None and pic_list() else PRICE['service'] if reply != SMS_HELP else 0
            if not wallet().charge(src, price, 'SMS to 7777'):
                for t in sms_submits('Недостаточно средств: на счёте %s.' % coins(wallet().balance(src))):
                    src.deliver(addr_field(SMS_SERVICE), t)
                return
            if reply is None:                                  # "5": a picture link (WAP Push SI)
                import random
                pics = pic_list()
                if pics:
                    url = 'http://%s/%s' % (PIC_HOST, random.choice(pics))
                    log('SMS %s -> service %s: %r -> WAP push %s' % (src.number, da, text, url))
                    for t in wap_push_si(url, 'Эксклюзивная картинка от 7777! Списано %s.' % coins(PRICE['picture'])):
                        src.deliver(addr_field(SMS_SERVICE), t)
                    return
                reply = 'Картинок пока нет.'
            log('SMS %s -> service %s: %r -> %r' % (src.number, da, text, reply))
            for t in sms_submits(reply):
                src.deliver(addr_field(SMS_SERVICE), t)
            return
        known = [p for p in self.phones if p.number]
        dst = next((p for p in known if da and da.endswith(p.number)), None)
        if dst is None:
            log('SMS %s -> %s: no such number: %s' % (src.number, da, submit_text(tpdu)))
            for t in sms_submits('Сообщение не доставлено: номер %s не существует.' % (da or '?')):
                src.deliver(addr_field(SMS_SERVICE), t)
            return
        if not wallet().charge(src, PRICE['sms'], 'SMS'):
            for t in sms_submits('Сообщение не отправлено: недостаточно средств (%s).' % coins(wallet().balance(src))):
                src.deliver(addr_field(SMS_SERVICE), t)
            return
        log('SMS %s -> %s (to "%s"): %s' % (src.number, dst.number, da, submit_text(tpdu)))
        dst.deliver(addr_field(src.number or '0'), tpdu)


class ConsolePeer:
    """the PC as the far end of a call (console 'call'; the --play sound starts when the phone answers)"""

    def __init__(self, number):
        self.number, self.name = number, 'console'

    def cc(self, ev, cause, num=''):
        log('call to console %s: %s%s' % (self.number, CC_NAMES.get(ev, ev), ' cause %d' % cause if ev == CC_DISC else ''))


def console(r, line):
    a = line.split()
    if not a:
        return
    if a[0] == 'list':
        for p in r.phones:
            q = r.peer.get(p)
            log('phone %s (%s)%s' % (p.number, p.name, ' in a call with %s' % q.number if q else ''))
        if not r.phones:
            log('no phones')
    elif a[0] == 'call' and len(a) >= 2:
        dst = next((p for p in r.phones if p.number and a[1].endswith(p.number)), None)
        if dst is None:
            log('no phone', a[1])
        elif dst in r.peer:
            log('phone', dst.number, 'is busy')
        else:
            c = ConsolePeer(a[2] if len(a) > 2 else '555')
            r.peer[dst], r.peer[c] = c, dst
            log('call %s -> %s' % (c.number, dst.number))
            dst.cc(CC_SETUP, 0, c.number)
    elif a[0] in ('play', 'stop') and len(a) >= 2:
        p = next((p for p in r.phones if p.number and a[1].endswith(p.number)), None)
        if p is None:
            log('no phone', a[1])
        elif a[0] == 'stop':
            r.stop_sound(p)
        else:
            r.play(p, load_sound(a[2]) if len(a) > 2 else None)
    elif a[0] == 'hangup' and len(a) >= 2:
        p = next((p for p in r.phones if p.number and a[1].endswith(p.number)), None)
        if p is None or p not in r.peer:
            log('no call on', a[1])
        else:
            log('hangup', p.number)
            r.end(p, 16)                 # the other phone hears it too; sound, echo, recording and bill end
            p.cc(CC_DISC, 16)
    else:
        log('commands: call <phone> [from] | play <phone> [file] | stop <phone> | hangup <phone> | list')


L3_NAMES = {
    (3, 0x01): 'CC ALERTING', (3, 0x02): 'CC CALL PROCEEDING', (3, 0x05): 'CC SETUP', (3, 0x07): 'CC CONNECT',
    (3, 0x08): 'CC CALL CONFIRMED', (3, 0x0F): 'CC CONNECT ACK', (3, 0x25): 'CC DISCONNECT', (3, 0x2D): 'CC RELEASE',
    (3, 0x2A): 'CC RELEASE COMPLETE', (3, 0x34): 'CC STATUS ENQ', (3, 0x3D): 'CC STATUS', (3, 0x35): 'CC START DTMF',
    (3, 0x31): 'CC STOP DTMF', (3, 0x36): 'CC START DTMF ACK', (3, 0x32): 'CC STOP DTMF ACK', (5, 0x24): 'MM CM SERVICE REQ', (5, 0x21): 'MM CM SERVICE ACC',
    (5, 0x22): 'MM CM SERVICE REJ', (5, 0x08): 'MM LU REQ', (5, 0x02): 'MM LU ACC', (5, 0x01): 'MM IMSI DETACH',
    (6, 0x2E): 'RR ASSIGNMENT CMD', (6, 0x29): 'RR ASSIGNMENT COMPLETE', (6, 0x2F): 'RR ASSIGNMENT FAILURE',
    (6, 0x0D): 'RR CHANNEL RELEASE', (6, 0x27): 'RR PAGING RESPONSE', (6, 0x32): 'RR CIPHER MODE COMPLETE',
    (6, 0x12): 'RR STATUS',
    (11, 0x3B): 'SS REGISTER', (11, 0x2A): 'SS RELEASE COMPLETE', (11, 0x3A): 'SS FACILITY',
}


def trace_text(p):
    k, d = chr(p[0]), p[1:]
    if k in 'UD' and len(d) >= 2:
        pd, mt = d[0] & 15, d[1] & (0x3F if d[0] & 15 in (3, 5, 11) else 0xFF)
        return '%s %s  %s' % ('phone ->' if k == 'U' else '-> phone', L3_NAMES.get((pd, mt), 'pd %d mt %02x' % (pd, mt)), d.hex())
    if k == 'R':
        return 'RACH ra=%02x' % d[0] if d else 'RACH'
    if k == 'A':
        return 'phone on the TCH'
    if k == 'W':
        return 'USSD request %r (answered by the cell)' % d.decode('latin-1')
    if k == 'O':
        return 'cell %s' % ('ON the air (bridge up)' if d and d[0] else 'OFF the air: no bridge for 10 s, the phone shows no network')
    if k == 'E':
        return 'channel end (%s)' % {0: 'normal', 1: 'TCH silent 6 s', 2: 'new access over it', 4: 'cell off the air'}.get(d[0] if d else -1, '?')
    if k == 'S' and len(d) >= 13:
        v = struct.unpack_from('<6H', d, 1)
        return 'uplink speech: flag %d, asked %d, copied %d, sent %d, DB81 %04x, words %04x %04x' % ((d[0],) + v)
    if k == 'M' and len(d) >= 10 and d[5] == 0x06 and d[6] == 0x15:
        r = d[7:]
        return ('measurement report: RXLEV full %d sub %d, RXQUAL full %d sub %d (0 = BER < 0.2%%, 4 = 1.6-3.2%%, '
                '7 = > 12.8%%), L1 power %d TA %d%s' % (r[0] & 63, r[1] & 63, (r[2] >> 4) & 7, (r[2] >> 1) & 7,
                                                      d[0] & 31, d[1],
                                                      ', cell level %s' % {0: 'full', 1: 'x1.5 (303)', 2: 'x1.9 (305)'}
                                                      .get(d[10], d[10]) if len(d) > 10 else ''))
    if k == 'L' and len(d) >= 14:
        v = struct.unpack_from('<7H', d, 0)
        hk = lambda x: 'ran into the next frame' if x == 0xFFFF else '%d' % x
        return ('L1/DSP: frame handler entry max qbit %d (L1 SExits past 2166), DSP windows with the hook late '
                '(FN corrected): %d; cell hook run time max (qbits): plain TCH %s, coding %s, interleaving %s, SACCH/idle %s; '
                'downlink check position %d' % (v[0], v[1], hk(v[2]), hk(v[3]), hk(v[4]), hk(v[6]), v[5]))
    if k == 'L' and len(d) >= 12:
        v = struct.unpack_from('<6H', d, 0)
        return ('L1/DSP: frame handler entry max qbit %d (L1 SExits past 2166), entered past qbit 1024: %d frames; '
                'DSP CCH/FACCH results %d, CRC bad %d, bit errors %d; downlink check position %d' % v)
    if k == 'Q' and len(d) >= 12:
        v = struct.unpack_from('<5H', d, 0)
        return ('downlink: DSP bursts on time %d, late %d; speech blocks played %d, empty %d, ran dry %d times; '
                'bridge dropped %d; min ring fill %d' % (v + (d[10], d[11])))
    return '%s %s' % (k, d.hex())


class FrameCheck:
    """trace 'F' = the last downlink frame the cell took from its speech ring (3 parts of 11 bytes, every ~3 s):
    compared with the frames sent to that phone -> are the frames in the phone's ring the ones we sent?"""
    def __init__(self):
        self.hist = []
        self.parts = {}

    def sent(self, frames):
        self.hist = (self.hist + list(frames))[-400:]

    def trace(self, d):
        if len(d) < 13:
            return 'frame check: short trace'
        r, part = d[0], d[1]
        if part == 0:
            self.parts = {}
        self.parts[part] = bytes(d[2:13])
        if part != 2 or len(self.parts) != 3:
            return None
        f = self.parts[0] + self.parts[1] + self.parts[2]
        if not self.hist:
            return 'frame check (ring slot %d): nothing sent to compare' % r
        for back, h in enumerate(reversed(self.hist)):
            if h == f:
                return 'frame check (ring slot %d): OK, = the frame sent %d frames ago' % (r, back)
        def bits(x):
            return [(x[k >> 3] >> (7 - (k & 7))) & 1 for k in range(260)]
        fb = bits(f)
        best = min(((sum(a != b for a, b in zip(fb, bits(h))), back, h) for back, h in enumerate(reversed(self.hist[-200:]))),
                   key=lambda t: t[0])
        diff = [k for k, (a, b) in enumerate(zip(fb, bits(best[2]))) if a != b]
        return ('frame check (ring slot %d): MISMATCH, closest = sent %d frames ago, %d bits differ (1a %d, 1b %d, 2 %d), '
                'first %s; got %s' % (r, best[1], len(diff), sum(k < 50 for k in diff), sum(50 <= k < 182 for k in diff),
                                      sum(k >= 182 for k in diff), diff[:12], f.hex()))


FCHECK = {}


def log_trace(p, t):
    """one cell trace entry (kind + data) from phone p -> relay log"""
    if t[0:1] == b'F':
        m = FCHECK.setdefault(p, FrameCheck()).trace(t[1:])
        if m:
            log('cell %s: %s' % (p.number, m))
        return
    log('cell %s: %s' % (p.number, trace_text(t)))
    if t[0:1] == b'U' and len(t) >= 5 and t[1] & 15 == 3 and t[2] & 0x3F == 0x35 and t[3] == 0x2C and ROUTER:
        ROUTER[0].dtmf(p, chr(t[4]))              # CC START DTMF, keypad facility IE
    if t[0:1] == b'U' and len(t) >= 3 and t[1] & 15 == 3 and t[2] & 0x3F == 0x31 and ROUTER:
        ROUTER[0].dtmf_stop(p)                    # CC STOP DTMF
    if t[0:1] == b'L' and len(t) >= 13 and p in DLCHK:
        DLCHK[p].report(p.number, struct.unpack_from('<H', t, 11)[0])


class DlCheck:
    """301 / 200: the cell sends the phone's speech DECODER input (the downlink frame as the phone received it,
    DSP D:3A6C in frames 3,7,11,16,20,24) as 'U' frames -> compare with the frames that were sent (bit errors)"""
    CLS = None

    def __init__(self):
        if DlCheck.CLS is None:
            from_k = [0] * 260
            for k in range(260):
                from_k[GSM610_BITORDER[k]] = k
            DlCheck.CLS = [0 if from_k[j] < 50 else 1 if from_k[j] < 182 else 2 for j in range(260)]
            DlCheck.MASKS = [sum(1 << (259 - j) for j in range(260) if DlCheck.CLS[j] == c) for c in range(3)]
            # class 2 (unprotected) bit at RTP position j -> which of the block's 8 bursts carried it (coded k % 8)
            DlCheck.BURST = {j: (378 + from_k[j] - 182) % 8 for j in range(260) if from_k[j] >= 182}
        self.ref = {}
        for f in (VOICE or []) + (SOUND or []):
            self.ref.setdefault(self.bits(dbits_to_rtp(f)), len(self.ref))
        self.keys = list(self.ref)
        self.reset()
        self.t = time.time()

    @staticmethod
    def bits(rtp):
        return int.from_bytes(rtp, 'big') & ((1 << 260) - 1)

    def reset(self):
        self.n = self.exact = self.err = self.other = 0
        self.cls = [0, 0, 0]
        self.worst = 0
        self.bursts = [0] * 8

    def add(self, f):
        x = self.bits(f)
        self.n += 1
        if x in self.ref:
            self.exact += 1
            return
        d, y = min(((x ^ k).bit_count(), k) for k in self.keys) if self.keys else (999, 0)
        if d > 40:
            self.other += 1
            return
        self.err += 1
        self.worst = max(self.worst, d)
        self.explain(x, y, d)
        for c in range(3):
            self.cls[c] += ((x ^ y) & DlCheck.MASKS[c]).bit_count()

    def explain(self, x, y, d):
        """one line per frame with bit errors: which sent frame (clip index) it is closest to, the differing bit
        positions (RTP order: LARs 0-35, then 4 subframes of 56), and whether it is a TEAR = the start of one sent
        frame + the rest of another (a buffer read while being written) instead of radio-like errors"""
        i = self.ref[y]
        diff = x ^ y
        pos = sorted(259 - b for b in range(260) if diff >> b & 1)
        tear = ''
        for j in (i - 1, i + 1, i - 2, i + 2):
            if not 0 <= j < len(self.keys):
                continue
            z = self.keys[j]
            for cut in range(1, 260):
                lo = (1 << (260 - cut)) - 1          # bits cut..259
                if (x & ~lo) == (y & ~lo) and (x & lo) == (z & lo) or (x & ~lo) == (z & ~lo) and (x & lo) == (y & lo):
                    tear = '; = TEAR of frames %d/%d at bit %d' % (i, j, cut)
                    break
            if tear:
                break
        bu = [DlCheck.BURST[j] for j in pos if j in DlCheck.BURST]
        for x2 in bu:
            self.bursts[x2] += 1
        log('  downlink frame with %d bit errors, closest to sent frame %d, bits %s%s; class 2 errors in bursts %s' % (
            d, i, ','.join(map(str, pos[:40])), tear, ''.join(map(str, sorted(bu))) or '-'))

    def report(self, number, pos):
        """at each trace 'L' of the cell (every ~3 s): the frames copied at multiframe position pos"""
        if self.n:
            log('cell %s: downlink check, position %2d: %d frames as the phone received them: %d exact, %d with bit '
                'errors (class 1a %d, 1b %d, 2 %d bits; worst %d), %d not ours' % (
                    number, pos, self.n, self.exact, self.err, self.cls[0], self.cls[1], self.cls[2], self.worst,
                    self.other))
            if any(self.bursts):
                log('cell %s: downlink check, position %2d: class 2 bit errors per burst of the block (0-7): %s' % (
                    number, pos, ' '.join(map(str, self.bursts))))
        self.reset()


DLCHK = {}


def number_of(imsi):
    return imsi[-NUMBER_DIGITS:] if imsi else None


def clean_nick(b):
    """an 'O' frame's nickname as the others see it (UTF-8): the font's characters only, at most NICK_MAX"""
    s = ''.join(c for c in b.decode('utf-8', 'ignore') if ord(c) in NICK_SET)
    return s.strip()[:NICK_MAX].rstrip().encode()


def online_frames(others, entries):
    """'o' payloads: [part][parts][others u16 BE] + as many [len][number][len][nick] entries as fit in each"""
    parts, cur = [], b''
    for num, nick in entries:
        e = bytes([len(num)]) + num.encode() + bytes([len(nick)]) + nick
        if len(cur) + len(e) > 255 - 4:
            parts.append(cur)
            cur = b''
        cur += e
    parts.append(cur)
    head = min(others, 0xFFFF).to_bytes(2, 'big')
    return [bytes([i, len(parts)]) + head + x for i, x in enumerate(parts)]


# ---------------- TCP mode (smsbridge elfs) ----------------

_RATE_LOG = {}


def rate_ok(key, typ):
    """at most RATE[typ] events of that type per key (a connection or an address): flood protection.
    A token bucket per (key, type), so a check costs the same at 'U' frames' 50 a second as at 'H''s few"""
    n, s = RATE.get(typ) or RATE['*']
    now = time.time()
    if len(_RATE_LOG) > 4096:                       # forget old keys: their buckets are full again by now
        for k in [k for k, v in _RATE_LOG.items() if now - v[1] > 300]:
            del _RATE_LOG[k]
    b = _RATE_LOG.get((key, typ))
    tokens = n if b is None else min(n, b[0] + (now - b[1]) * n / s)
    if tokens < 1:
        _RATE_LOG[(key, typ)] = [tokens, now]
        return False
    _RATE_LOG[(key, typ)] = [tokens - 1, now]
    return True


def ip_allowed(ip):
    if not ALLOW or ip in ('127.0.0.1', '::1'):       # this machine (serve.mjs of the web emulator) always may
        return True
    import ipaddress
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in net for net in ALLOW)

class TcpPhone:
    serial_n = 0

    def __init__(self, router, sock, addr):
        self.r, self.s, self.name = router, sock, '%s:%d' % addr
        self.ip = addr[0]
        self.born = time.time()
        TcpPhone.serial_n += 1
        self.serial = ('conn', TcpPhone.serial_n)   # rate limit key (id() is reused after a phone goes)
        self.number = None
        self.imsi = None
        self.dead = False
        self.buf = b''
        self.last = time.time()
        # Output never blocks the relay (it is one thread for every phone: a blocking sendall to one link
        # that stopped reading stalled them all, 2 minutes on 2026-11-23). Frames wait here, flushed when
        # the socket takes them: [bytes, speech?]; the head may be half sent (sent bytes of it in self.head).
        self.out = []
        self.head = 0
        self.out_bytes = 0
        self.moved = time.time()  # the last time the socket took bytes, or the queue was empty
        self.kill = None          # why it has to go (main loop drops it)
        self.sp_dropped = 0
        self.show = False         # 'O': its number in the others' Online now, with this nickname (UTF-8)
        self.nick = b''
        self.online_sent = None   # the 'o' payloads it was last sent

    def same_imsi_replaces(self, new):
        """a phone that reconnects (rebooted, bt-pan re-linked) shows up with its IMSI before the old TCP
        connection times out: the old one is stale"""
        return isinstance(new, TcpPhone) and new.imsi is not None and new.imsi == self.imsi

    def drop(self):
        self.dead = True
        try:
            self.s.close()
        except OSError:
            pass

    def send(self, typ, payload=b''):
        self.queue(bytes([ord(typ), len(payload)]) + payload, False)

    def queue(self, data, speech):
        if self.dead or self.kill:
            return
        if not self.out:
            self.moved = time.time()
        self.out.append([data, speech])
        self.out_bytes += len(data)
        if speech:
            # speech late is speech lost: beyond OUT_SPEECH_MAX frames the oldest not yet started go
            n = sum(1 for i, e in enumerate(self.out) if e[1] and not (i == 0 and self.head))
            if n > OUT_SPEECH_MAX:
                drop = n - OUT_SPEECH_MAX
                keep = []
                for i, e in enumerate(self.out):
                    if drop and e[1] and not (i == 0 and self.head):
                        drop -= 1
                        self.out_bytes -= len(e[0])
                        self.sp_dropped += 1
                        continue
                    keep.append(e)
                self.out = keep
        self.flush()
        if self.out_bytes > OUT_MAX:
            self.kill = '%d bytes not taken' % self.out_bytes

    def flush(self):
        while self.out and not self.dead:
            data = self.out[0][0]
            try:
                n = self.s.send(data[self.head:])
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                self.out, self.head, self.out_bytes = [], 0, 0
                break
            if n <= 0:
                break
            self.moved = time.time()
            self.head += n
            self.out_bytes -= n
            if self.head >= len(data):
                self.out.pop(0)
                self.head = 0
        if not self.out:
            self.moved = time.time()
        elif time.time() - self.moved > OUT_STUCK:
            self.kill = 'took nothing for %d s' % OUT_STUCK

    def deliver(self, oa, tpdu):
        self.send('D', bytes([len(oa)]) + oa + to_deliver(oa, tpdu))

    def cc(self, ev, cause, num=''):
        self.send('C', bytes([ev, cause]) + num.encode()[:13])

    def speech(self, frames):
        FCHECK.setdefault(self, FrameCheck()).sent(frames)
        for f in frames:
            self.queue(b'V\x21' + f, True)

    def send_raw(self, data):
        self.queue(data, False)

    def feed(self, data):
        self.buf += data
        self.last = time.time()
        while len(self.buf) >= 2 and len(self.buf) >= 2 + self.buf[1]:
            typ, n = chr(self.buf[0]), self.buf[1]
            p, self.buf = self.buf[2:2 + n], self.buf[2 + n:]
            if not rate_ok(self.serial, typ):
                if not self.kill:
                    self.kill = 'too many %r frames' % typ
                return
            try:
                self.frame(typ, p)
            except Exception as e:                       # a bad frame must not take the relay down
                self.kill = 'bad %r frame (%s: %s)' % (typ, type(e).__name__, e)
                return

    def frame(self, typ, p):
            if typ == 'H':
                imsi = imsi_digits(p)
                if self.imsi is not None:
                    # one IMSI per connection: a link that changes it would mint numbers and balances
                    if imsi != self.imsi:
                        self.kill = 'IMSI changed on the link'
                    else:
                        self.send('N', (self.number or '').encode())
                    return
                self.imsi = imsi
                self.number = number_of(imsi)
                log('hello', self.name, 'IMSI', imsi)
                self.r.add(self)
                self.send('N', (self.number or '').encode())
            elif typ == 'S':
                self.r.submit(self, p)
            elif typ == 'R':
                log('delivery to', self.number, {2: 'OK', 3: 'FAILED'}.get(p[0] if p else -1, p.hex()))
            elif typ == 'P':
                self.send('P')
            elif typ == 'T' and p:
                log_trace(self, p)
            elif typ == 'U':
                self.r.uplink(self, p)
            elif typ == 'C' and len(p) >= 2:
                self.r.call(self, p[0], p[1], p[2:].decode('latin1'))
            elif typ == 'Q':
                self.send('q', ussd_answer(self, p))
            elif typ == 'O' and p:
                self.r.presence(self, bool(p[0] & 1), clean_nick(p[1:]))


# ---------------- WebSocket mode (the web emulator's pages, behind nginx) ----------------
# The page's chardev bytes are the TCP protocol above, carried in binary WebSocket messages (RFC 6455; no
# extensions, no subprotocol). Message boundaries mean nothing: both ends reassemble frames themselves.

def ws_frame(op, data):
    n = len(data)
    head = (bytes([0x80 | op, n]) if n < 126 else bytes([0x80 | op, 126]) + n.to_bytes(2, 'big') if n < 65536
            else bytes([0x80 | op, 127]) + n.to_bytes(8, 'big'))
    return head + data


def ws_unmask(data, mask):
    n = len(data)
    if not n:
        return data
    m = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, 'big') ^ int.from_bytes(m, 'big')).to_bytes(n, 'big')


def http_head(buf):
    """request head -> (method, path, {lower-case header: value}); repeated headers joined with ', '"""
    lines = buf.decode('latin1').split('\r\n')
    method, target, _ = (lines[0].split(' ') + ['', '', ''])[:3]
    h = {}
    for line in lines[1:]:
        k, sep, v = line.partition(':')
        if sep:
            k = k.strip().lower()
            h[k] = h[k] + ', ' + v.strip() if k in h else v.strip()
    return method, target.split('?')[0], h


def origin_ok(h):
    """--ws-origins as given, else the page's own host: the Host (or X-Forwarded-Host) the request was sent to,
    a missing port being the origin scheme's default (as serve.mjs's sameOrigin)"""
    import re
    from urllib.parse import urlsplit
    o = h.get('origin', '')
    if WS_ORIGINS:
        return o in WS_ORIGINS
    try:
        u = urlsplit(o)
        default = '443' if u.scheme == 'https' else '80'
        port = str(u.port or default)
    except ValueError:
        return False
    if u.scheme not in ('http', 'https') or not u.hostname:
        return False
    for host in [h.get('host', '')] + h.get('x-forwarded-host', '').split(','):
        m = re.match(r'^(\[[^\]]+\]|[^:]+)(?::(\d+))?$', host.strip().lower())
        if m and m.group(1).strip('[]') == u.hostname and (m.group(2) or default) == port:
            return True
    return False


def client_ip(h, peer):
    """the address TRUSTED_PROXIES hops back in X-Forwarded-For, the peer being the last hop (as gprs-gw)"""
    import ipaddress
    chain = [x.strip() for x in h.get('x-forwarded-for', '').split(',') if x.strip()] + [peer]
    ip = chain[len(chain) - 1 - TRUSTED_PROXIES[0]] if len(chain) > TRUSTED_PROXIES[0] else chain[0]
    ip = ip[7:] if ip.startswith('::ffff:') else ip
    return str(ipaddress.ip_address(ip))      # ValueError: not an address (a forged header)


class WsPhone(TcpPhone):
    """a page of the web emulator: TcpPhone with the bytes wrapped in WebSocket messages"""

    def __init__(self, router, sock, addr, ip):
        super().__init__(router, sock, addr)
        self.ip = ip
        self.name = 'ws:%s/%d' % (ip, self.serial[1])
        self.wsbuf = b''

    def queue(self, data, speech):
        super().queue(ws_frame(2, data), speech)

    def feed(self, data):
        self.wsbuf += data
        b = self.wsbuf
        while len(b) >= 2 and not self.kill:
            op, masked, n, at = b[0] & 15, b[1] & 128, b[1] & 127, 2
            if n == 126:
                if len(b) < 4:
                    break
                n, at = int.from_bytes(b[2:4], 'big'), 4
            elif n == 127:
                if len(b) < 10:
                    break
                n, at = int.from_bytes(b[2:10], 'big'), 10
            if not masked or n > WS_MSG_MAX:
                self.kill = 'not a page\'s WebSocket message (unmasked or %d bytes)' % n
                break
            if len(b) < at + 4 + n:
                break
            p = ws_unmask(b[at + 4:at + 4 + n], b[at:at + 4])
            b = b[at + 4 + n:]
            if not rate_ok(self.serial, 'ws'):
                self.kill = 'too many WebSocket messages'
            elif op in (0, 2):
                TcpPhone.feed(self, p)
            elif op == 8:
                TcpPhone.queue(self, ws_frame(8, p[:2]), False)
                self.flush()
                self.kill = 'closed by the page'
            elif op == 9:
                if rate_ok(self.serial, 'ping'):
                    TcpPhone.queue(self, ws_frame(10, p), False)
                self.last = time.time()
            elif op == 10:
                self.last = time.time()
            else:
                self.kill = 'WebSocket opcode %d' % op
        self.wsbuf = b


class WsHandshake:
    """a connection to the WebSocket port until its request head is in: becomes a WsPhone, or is answered and
    closed (the page's plain GET, refusals)"""

    def __init__(self, sock, addr):
        self.s, self.addr, self.buf, self.born = sock, addr, b'', time.time()

    def reply(self, status, body=b'', ctype='text/plain'):
        try:
            self.s.send(('HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n'
                         % (status, ctype, len(body))).encode() + body)
        except OSError:
            pass
        self.s.close()

    def feed(self, r, phones):
        """more of the head; True when this connection is done here (closed, or now in phones)"""
        try:
            d = self.s.recv(4096)
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            d = b''
        if not d:
            self.s.close()
            return True
        self.buf += d
        end = self.buf.find(b'\r\n\r\n')
        if end < 0:
            if len(self.buf) > WS_HEAD_MAX:
                self.reply('431 Request Header Fields Too Large')
                return True
            return False
        method, path, h = http_head(self.buf[:end])
        rest = self.buf[end + 4:]
        if path != WS_PATH and not path.endswith(WS_PATH):
            self.reply('404 Not Found')
        elif method not in ('GET', 'HEAD'):
            self.reply('405 Method Not Allowed')
        elif h.get('upgrade', '').lower() != 'websocket':
            self.reply('200 OK', b'{"relay": true}', 'application/json')     # the page's "is there a relay?"
        else:
            self.upgrade(r, phones, h, rest)
        return True

    def upgrade(self, r, phones, h, rest):
        import base64, hashlib
        key = h.get('sec-websocket-key', '')
        if h.get('sec-websocket-version') != '13' or not key:
            return self.reply('400 Bad Request')
        if not origin_ok(h):
            if rate_ok(('refused', self.addr[0]), 'H'):
                log('ws refused', self.addr, 'origin', repr(h.get('origin')))
            return self.reply('403 Forbidden')
        try:
            ip = client_ip(h, self.addr[0])
        except ValueError:
            return self.reply('400 Bad Request')
        local = ip in ('127.0.0.1', '::1')
        why = ('too many phones' if len(phones) >= MAX_PHONES else
               'too many phones from the address' if not local and
               sum(1 for q in phones.values() if q.ip == ip) >= MAX_PER_IP else
               'connecting too often' if not local and not rate_ok(ip, 'connect') else None)
        if why:
            if rate_ok(('refused', ip), 'H'):
                log('ws refused', ip, why)
            return self.reply('503 Service Unavailable', why.encode())
        self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        p = WsPhone(r, self.s, self.addr, ip)
        accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest())
        TcpPhone.queue(p, b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                       b'Sec-WebSocket-Accept: ' + accept + b'\r\n\r\n', False)
        phones[self.s] = p
        log('connect', p.name)
        if rest:
            p.feed(rest)


ROUTER = []


def listener(host, port):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, port))
    s.listen(64)
    return s


def main(port, gdb_targets, ws=None):
    r = Router()
    ROUTER[:] = [r]
    ls = None
    if port:
        ls = listener('0.0.0.0', port)
        log('listening on', port)
    wls = None
    hs = {}                             # WebSocket port: connections whose request head is not in yet
    if ws:
        wls = listener(*ws)
        log('WebSocket on %s:%d%s, origins %s, trusted proxies %d' % (
            ws[0], ws[1], WS_PATH, ', '.join(WS_ORIGINS) or 'the host each request names', TRUSTED_PROXIES[0]))
    gdbs = []
    for t in gdb_targets:
        hp, _, num = t.partition('=')
        while True:                     # the emulator may still be starting: wait for its gdb stub
            try:
                gdbs.append(GdbPhone(r, hp, num or None))
                break
            except OSError as e:
                log('emulator %s: %s, waiting (start it with gsmnet/tools/emu/callemu.sh)' % (hp, e))
                time.sleep(3)
    phones = {}
    stdin = [sys.stdin] if sys.stdin else []
    if stdin:
        log('console: call <phone> [from] | play <phone> [file] | stop <phone> | hangup <phone> | list')
    last_gdb = 0
    while True:
        for s_, p in list(phones.items()):
            if p.dead:
                del phones[s_]
        wr = [s_ for s_, p in phones.items() if p.out and not p.dead]
        rd, wd, _ = select.select([x for x in (ls, wls) if x] + list(phones) + list(hs) + stdin, wr, [], 0.1)
        for s_ in wd:
            p = phones.get(s_)
            if p is not None:
                p.flush()
        for s_ in rd:
            if s_ is wls:
                try:
                    c, a = wls.accept()
                except OSError:
                    continue
                if len(hs) >= WS_HS_MAX:
                    c.close()
                    continue
                c.setblocking(False)
                hs[c] = WsHandshake(c, a)
                continue
            if s_ in hs:
                if hs[s_].feed(r, phones):
                    del hs[s_]
                continue
            if s_ is ls:
                try:
                    c, a = ls.accept()
                except OSError:
                    continue
                local = a[0] in ('127.0.0.1', '::1')
                why = ('not allowed' if not ip_allowed(a[0]) else
                       'too many connections' if len(phones) >= MAX_PHONES or not local and
                       sum(1 for q in phones.values() if q.ip == a[0]) >= MAX_PER_IP else
                       'connecting too often' if not local and not rate_ok(a[0], 'connect') else None)
                if why:
                    if rate_ok(('refused', a[0]), 'H'):            # do not flood the log either
                        log('refused', a, why)
                    c.close()
                    continue
                c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                c.setblocking(False)
                phones[c] = TcpPhone(r, c, a)
                log('connect', a)
                continue
            if s_ is sys.stdin:
                line = sys.stdin.readline()
                if not line:
                    stdin = []
                else:
                    console(r, line)
                continue
            p = phones.get(s_)
            if p is None or p.dead:
                continue
            try:
                d = s_.recv(4096)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                d = b''
            if not d:
                r.remove(p)
                s_.close()
                del phones[s_]
                continue
            p.feed(d)
        for s_, p in list(phones.items()):
            if not p.dead and p.out:
                p.flush()
            if not p.dead and p.kill:
                log('phone %s (%s) dropped: %s' % (p.number, p.name, p.kill))
                r.remove(p)
                p.drop()
                del phones[s_]
                continue
            if p.sp_dropped >= 50:
                log('speech to %s: %d late frames dropped (its link is slow)' % (p.number, p.sp_dropped))
                p.sp_dropped = 0
            if not p.dead and (time.time() - p.last > 120 or (p.imsi is None and time.time() - p.born > 30)):
                log('timeout', p.name)
                r.remove(p)
                s_.close()
                del phones[s_]
        for s_ in [s_ for s_, h in hs.items() if time.time() - h.born > WS_HS_TIMEOUT]:
            s_.close()
            del hs[s_]
        if gdbs and time.time() - last_gdb >= 0.5:
            last_gdb = time.time()
            for p in gdbs:
                p.pending_submit = None
                try:
                    p.poll()
                except (IOError, OSError) as e:
                    log(p.name, 'error', e)
        r.tick()
        r.pump()


# ---------------- gdb mode (emulator) ----------------

class Rsp:
    """minimal gdb remote protocol client for qemu's gdbstub"""

    def __init__(self, hostport):
        h, p = hostport.rsplit(':', 1)
        self.s = socket.create_connection((h, int(p)))
        self.s.settimeout(10)
        self.buf = b''
        self.running = False
        self.cmd('?')
        self.running = False

    def _read_packet(self):
        while True:
            i = self.buf.find(b'$')
            j = self.buf.find(b'#', i + 1) if i >= 0 else -1
            if i >= 0 and j >= 0 and len(self.buf) >= j + 3:
                pkt = self.buf[i + 1:j]
                self.buf = self.buf[j + 3:]
                self.s.sendall(b'+')
                return pkt.decode('latin1')
            self.buf += self.s.recv(65536)

    def cmd(self, c):
        pkt = b'$' + c.encode() + b'#' + b'%02x' % (sum(c.encode()) & 0xFF)
        self.s.sendall(pkt)
        r = self._read_packet()
        while c[0] in 'mM' and r[:1] in ('T', 'S'):   # a late stop reply, not the answer
            r = self._read_packet()
        return r

    def stop(self):
        if self.running:
            self.s.sendall(b'\x03')
            self._read_packet()
            self.running = False

    def cont(self):
        if not self.running:
            pkt = b'$c#63'
            self.s.sendall(pkt)
            self.running = True

    def read(self, addr, n):
        out = b''
        while n:
            k = min(n, 512)
            r = self.cmd('m%x,%x' % (addr, k))
            if r.startswith('E') or not r:
                raise IOError('read %08x: %s' % (addr, r))
            out += bytes.fromhex(r)
            addr += k
            n -= k
        return out

    def write(self, addr, data):
        r = self.cmd('M%x,%x:%s' % (addr, len(data), data.hex()))
        if r != 'OK':
            raise IOError('write %08x: %s' % (addr, r))


# VnBox offsets (dspfake/src/vnbox.h)
B_MAGIC, B_BRIDGE, B_MO_SEQ, B_MO_ACK, B_MO_LEN, B_MO = 0, 4, 8, 9, 10, 11
B_MT_SEQ, B_MT_ACK, B_MT_LEN, B_MT_OA, B_MT, B_MT_STATE, B_IMSI, B_STATS = 187, 188, 189, 190, 202, 378, 379, 388
B_UP_W, B_UP_R, B_DN_W, B_DN_R, B_UP, B_DN = 396, 397, 398, 399, 400, 464
B_TR_W, B_TR, VNB_TR_N = 528, 532, 16
B_SP_W, B_SP_R, B_SP, VNB_SP_N = 788, 789, 792, 64
B_SU_W, B_SU_R, B_SU, VNB_SU_N = 2904, 2905, 2908, 32
B_UQ_SEQ, B_UQ_ACK, B_UA_SEQ, B_UA_ACK, B_UQ_LEN, B_UA_LEN, B_UQ, B_UA, B_SIZE = 3964, 3965, 3966, 3967, 3968, 3969, 3972, 4004, 4164
VNB_CC_N, CC_ENTRY = 4, 16
VNB_MAGIC = 0x31424E56


class GdbPhone:
    def same_imsi_replaces(self, new):
        return False

    def drop(self):
        pass

    def __init__(self, router, hostport, number=None):
        self.r, self.name, self.g = router, hostport, Rsp(hostport)
        self.number = None
        self.fixed = number
        self.outq = []
        self.mt_state = None
        self.ccq = []
        self.ccin = []
        self.tr_r = None
        self.spq = []
        self.g.cont()

    def speech(self, frames):
        FCHECK.setdefault(self, FrameCheck()).sent(frames)
        self.spq += frames

    def backlog(self):
        return len(self.spq)

    def deliver(self, oa, tpdu):
        self.outq.append((oa, to_deliver(oa, tpdu)))

    def cc(self, ev, cause, num=''):
        self.ccq.append((ev, cause, num))

    def poll(self):
        g = self.g
        g.stop()
        try:
            lo, hi = struct.unpack('<HH', g.read(0xF60026EC, 4))
            box = hi << 16 | lo
            if not (0xA8000000 <= box < 0xB0000000):
                return
            b = g.read(box, B_SIZE)
            if struct.unpack_from('<I', b, B_MAGIC)[0] != VNB_MAGIC:
                return
            if not struct.unpack_from('<I', b, B_BRIDGE)[0]:
                g.write(box + B_BRIDGE, struct.pack('<I', 1))
            if self.number is None and b[B_IMSI]:
                imsi = imsi_digits(b[B_IMSI:B_IMSI + 9])
                self.number = self.fixed or number_of(imsi)
                log('IMSI', imsi, 'at', self.name)
                self.r.add(self)
            if b[B_MO_SEQ] != b[B_MO_ACK]:
                tpdu = b[B_MO:B_MO + b[B_MO_LEN]]
                g.write(box + B_MO_ACK, bytes([b[B_MO_SEQ]]))
                self.pending_submit = tpdu
            else:
                self.pending_submit = None
            if b[B_UQ_SEQ] != b[B_UQ_ACK]:                # USSD request -> our answer
                req = bytes(b[B_UQ:B_UQ + min(b[B_UQ_LEN], 32)])
                g.write(box + B_UQ_ACK, bytes([b[B_UQ_SEQ]]))
                a = ussd_answer(self, req)
                g.write(box + B_UA, a)
                g.write(box + B_UA_LEN, bytes([len(a)]))
                g.write(box + B_UA_SEQ, bytes([(b[B_UA_SEQ] + 1) & 0xFF]))
            if self.outq and b[B_MT_SEQ] == b[B_MT_ACK]:
                oa, tpdu = self.outq.pop(0)
                g.write(box + B_MT_OA, oa.ljust(12, b'\0'))
                g.write(box + B_MT, tpdu)
                g.write(box + B_MT_LEN, bytes([len(tpdu)]))
                g.write(box + B_MT_SEQ, bytes([(b[B_MT_SEQ] + 1) & 0xFF]))
            up_w, up_r, dn_w, dn_r = b[B_UP_W:B_UP_W + 4]
            while up_r != up_w:
                e = b[B_UP + (up_r % VNB_CC_N) * CC_ENTRY:][:CC_ENTRY]
                self.ccin.append((e[0], e[1], e[3:3 + min(e[2], 13)].decode('latin1')))
                up_r = (up_r + 1) & 0xFF
            if up_r != b[B_UP_R]:
                g.write(box + B_UP_R, bytes([up_r]))
            while self.ccq and ((dn_w - dn_r) & 0xFF) < VNB_CC_N:
                ev, cause, num = self.ccq.pop(0)
                num = num.encode()[:13]
                g.write(box + B_DN + (dn_w % VNB_CC_N) * CC_ENTRY,
                        bytes([ev, cause, len(num)]) + num.ljust(13, b'\0'))
                dn_w = (dn_w + 1) & 0xFF
                g.write(box + B_DN_W, bytes([dn_w]))
            sw, sr = b[B_SP_W], b[B_SP_R]
            free = VNB_SP_N - ((sw - sr) & 0xFF)
            if self.spq and free > 0:
                k = min(free, len(self.spq))
                for i in range(k):
                    g.write(box + B_SP + ((sw + i) % VNB_SP_N) * 33, self.spq[i])
                del self.spq[:k]
                g.write(box + B_SP_W, bytes([(sw + k) & 0xFF]))
            uw, ur = b[B_SU_W], b[B_SU_R]
            if ((uw - ur) & 0xFF) > VNB_SU_N:
                ur = uw
            while ur != uw:
                self.r.uplink(self, b[B_SU + (ur % VNB_SU_N) * 33:][:33])
                ur = (ur + 1) & 0xFF
            if ur != b[B_SU_R]:
                g.write(box + B_SU_R, bytes([ur]))
            tw = b[B_TR_W]
            if self.tr_r is None or ((tw - self.tr_r) & 0xFF) > VNB_TR_N:
                self.tr_r = (tw - (0 if self.tr_r is None else VNB_TR_N)) & 0xFF
            while self.tr_r != tw:
                e = b[B_TR + (self.tr_r % VNB_TR_N) * 16:][:16]
                log_trace(self, bytes([e[0]]) + e[2:2 + min(e[1], 14)])
                self.tr_r = (self.tr_r + 1) & 0xFF
            st = b[B_MT_STATE]
            if st != self.mt_state:
                self.mt_state = st
                log(self.name, 'mt_state', st, 'stats', struct.unpack_from('<4H', b, B_STATS))
        finally:
            g.cont()
        if self.pending_submit:
            self.r.submit(self, self.pending_submit)
        while self.ccin:
            self.r.call(self, *self.ccin.pop(0))


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=None)
    ap.add_argument('--play', help='sound file the PC plays into calls (default: a built-in melody)')
    ap.add_argument('--pc-number', default=PC_NUMBER, help='number of the echo test bot (default 300)')
    ap.add_argument('--music-number', default=MUSIC_NUMBER, help='number where the PC plays --play (default 301)')
    ap.add_argument('--prompt', help="echo bot's greeting, any audio file (default: espeak-ng if installed, else tones)")
    ap.add_argument('--pic-host', default=PIC_HOST, help='host:port the phones fetch SMS 7777 pictures from '
                    '(this relay\'s HTTP server listens on that port; default %(default)s = the PC on bt-pan)')
    ap.add_argument('--allow', help='comma separated addresses / networks that may connect (e.g. 203.0.113.7,10.0.0.0/8); '
                    'default: anyone')
    ap.add_argument('--balances', default=WALLET_FILE, help='file of the phones\' %s balances (default %%(default)s)' % COIN)
    ap.add_argument('--numbers', default=NUMBERS_FILE, help='file of the numbers kept for phones that are away '
                    '(default %(default)s)')
    ap.add_argument('--record', action='store_true', help='save each call (the phone\'s speech) as calls/<number>-<time>.wav')
    ap.add_argument('--junk', action='store_true', help="load test: send 50 'X' frames/s (ignored by the phone) while no sound plays")
    ap.add_argument('--gdb', help='comma separated host:port of qemu gdb stubs (emulator test)')
    ap.add_argument('--ws-port', metavar='[HOST:]PORT',
                    help='WebSocket for the web emulator\'s pages at %s (default host 0.0.0.0); off by default' % WS_PATH)
    ap.add_argument('--ws-origins', default='', help='comma separated page origins that may use the WebSocket '
                    '(e.g. https://emu.example.org); default: the host the request was sent to')
    ap.add_argument('--trusted-proxies', type=int, default=0, help='proxies in front of the WebSocket that each '
                    'append to X-Forwarded-For (nginx-proxy front + pmb887x-web: 2); the client is that many hops '
                    'back. Too low: every page counts as the proxy\'s address (--per-ip); too high: forged addresses')
    ap.add_argument('--max-phones', type=int, default=MAX_PHONES, help='phones connected at once, TCP and '
                    'WebSocket (default %%(default)s, at most %d)' % MAX_PHONES_CAP)
    ap.add_argument('--per-ip', type=int, default=MAX_PER_IP, help='phones from one address (default %(default)s)')
    ap.add_argument('--log', default=LOG_FILE, help='copy of the console log, "" for none (default %(default)s)')
    a = ap.parse_args()
    if not 1 <= a.max_phones <= MAX_PHONES_CAP:
        ap.error('--max-phones must be 1..%d' % MAX_PHONES_CAP)
    MAX_PHONES, MAX_PER_IP, LOG_FILE = a.max_phones, a.per_ip, a.log
    WS_ORIGINS[:] = [o.strip().rstrip('/') for o in a.ws_origins.split(',') if o.strip()]
    TRUSTED_PROXIES[0] = max(0, a.trusted_proxies)
    ws = None
    if a.ws_port:
        h, _, p = a.ws_port.rpartition(':')
        ws = (h.strip('[]') or '0.0.0.0', int(p))
    PC_NUMBER, MUSIC_NUMBER = a.pc_number, a.music_number
    SOUND[:] = load_sound(a.play)
    PROMPT[:] = LEAD + load_prompt(a.prompt)
    VOICE[:] = LEAD + load_sound(VOICE_FILE) if os.path.exists(VOICE_FILE) else []
    MENU[:] = LEAD + load_sound(MENU_FILE) if os.path.exists(MENU_FILE) else []
    GREET[:] = LEAD + load_sound(GREET_FILE) if os.path.exists(GREET_FILE) else []
    if a.play:
        SOUND[:] = LEAD + SOUND
    MELODY[:] = SOUND if not a.play else load_sound(None)
    TALK[:] = SOUND if a.play else VOICE
    DTMF.update(load_dtmf())
    log('dtmf: %d key tones' % len(DTMF) if DTMF else 'dtmf: no key tones (ffmpeg failed): keys in calls stay silent')
    RECORD[0] = a.record
    WALLET[:] = [Wallet(a.balances)]
    NUMBERS[:] = [Numbers(a.numbers)]
    if a.allow:
        import ipaddress
        ALLOW[:] = [ipaddress.ip_network(x.strip(), strict=False) for x in a.allow.split(',') if x.strip()]
    PIC_HOST = a.pic_host
    if a.junk:
        JUNK[:] = [time.time(), 0, 0, time.time()]
        log('junk load test on: 50 ignored frames/s to every phone while the PC plays nothing into its call')
    log('echo test: %s (greeting %.1f s); music: %s = %s (%.1f s); voice: %s (%.1f s); menu: %s (%.1f s, keys 1-3 0 #, '
        'also console call); Viktor 89: %s (%.1f s); call-back: 100; SMS service: %s; call recording: %s' % (
        PC_NUMBER, len(PROMPT) / 50, MUSIC_NUMBER, a.play or 'built-in melody', len(SOUND) / 50, VOICE_NUMBER,
        len(VOICE) / 50, MENU_NUMBER, len(MENU) / 50, GREET_NUMBER, len(GREET) / 50, SMS_SERVICE, REC_DIR if RECORD[0] else 'off (--record)'))
    a.port_given = a.port is not None
    if a.port is None:
        a.port = 4725
    port = a.port if (a.port_given or not a.gdb) else None
    if not a.gdb:
        http_serve(int(PIC_HOST.split(':')[1]))
    import signal
    # docker stop: SIGTERM ends the loop like ^C, so the finally below still writes balances and numbers
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        main(port, a.gdb.split(',') if a.gdb else [], ws)
    finally:
        wallet().flush(force=True)
        numbers().flush(force=True)
