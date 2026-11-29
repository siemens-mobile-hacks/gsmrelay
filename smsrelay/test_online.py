#!/usr/bin/env python3
"""Online now ('O' presence, 'o' lists) against a relay.py started here, over TCP and the WebSocket.

    python3 smsrelay/test_online.py [-v]
"""
import base64, os, socket, subprocess, sys, tempfile, time, unittest

RELAY = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'relay.py')


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def imsi_lv(imsi):
    d = [int(c) for c in imsi]
    out = [(d[0] << 4) | 1 | (8 if len(d) % 2 else 0)]
    rest = d[1:] + ([15] if len(d) % 2 == 0 else [])
    out += [rest[i] | (rest[i + 1] << 4) for i in range(0, len(rest), 2)]
    return bytes([len(out)] + out)


def frame(typ, payload=b''):
    return bytes([ord(typ), len(payload)]) + payload


def presence(show, nick=''):
    return frame('O', bytes([1 if show else 0]) + nick.encode())


class Link:
    """a phone's link: frames out, the relay's frames in (reassembled), the Online now lists collected"""

    def __init__(self, port, ws=False):
        self.s = socket.create_connection(('127.0.0.1', port))
        self.s.settimeout(0.05)
        self.ws, self.buf, self.wsbuf = ws, b'', b''
        self.number, self.lists, self.parts, self.closed = None, [], [], False
        if ws:
            key = base64.b64encode(os.urandom(16)).decode()
            self.s.sendall(('GET /gsmrelay HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nOrigin: http://127.0.0.1:%d\r\n'
                            'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: %s\r\n'
                            'Sec-WebSocket-Version: 13\r\n\r\n' % (port, port, key)).encode())
            head = b''
            deadline = time.time() + 3
            while b'\r\n\r\n' not in head and time.time() < deadline:
                try:
                    head += self.s.recv(4096)
                except socket.timeout:
                    pass
            assert head.startswith(b'HTTP/1.1 101'), head
            self.wsbuf = head.split(b'\r\n\r\n', 1)[1]

    def send(self, data):
        if self.ws:
            mask = os.urandom(4)
            n = len(data)
            head = bytes([0x82, 0x80 | n]) if n < 126 else bytes([0x82, 0x80 | 126]) + n.to_bytes(2, 'big')
            data = head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.s.sendall(data)

    def hello(self, imsi):
        self.send(frame('H', imsi_lv(imsi)))

    def read(self):
        try:
            d = self.s.recv(65536)
            if not d:
                self.closed = True
        except socket.timeout:
            d = b''
        except OSError:
            self.closed, d = True, b''
        if self.ws:
            self.wsbuf += d
            d = b''
            while len(self.wsbuf) >= 2:
                n, at = self.wsbuf[1] & 127, 2
                if n == 126:
                    n, at = int.from_bytes(self.wsbuf[2:4], 'big'), 4
                if len(self.wsbuf) < at + n:
                    break
                if self.wsbuf[0] & 15 == 8:
                    self.closed = True
                d += self.wsbuf[at:at + n]
                self.wsbuf = self.wsbuf[at + n:]
        self.buf += d
        while len(self.buf) >= 2 and len(self.buf) >= 2 + self.buf[1]:
            typ, p = chr(self.buf[0]), self.buf[2:2 + self.buf[1]]
            self.buf = self.buf[2 + self.buf[1]:]
            if typ == 'N':
                self.number = p.decode()
            elif typ == 'o':
                if p[0] == 0:
                    self.parts = []
                self.parts.append(p)
                if p[0] == p[1] - 1:
                    self.lists.append(decode_online(self.parts))
                    self.parts = []

    def close(self):
        self.s.close()


def decode_online(parts):
    entries = []
    for p in parts:
        i = 4
        while i < len(p):
            num = p[i + 1:i + 1 + p[i]].decode()
            i += 1 + p[i]
            nick = p[i + 1:i + 1 + p[i]].decode()
            i += 1 + p[i]
            entries.append((num, nick))
    return {'others': int.from_bytes(parts[0][2:4], 'big'), 'shown': entries}


class OnlineNow(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.port, self.ws_port = free_port(), free_port()
        self.relay = subprocess.Popen(
            [sys.executable, RELAY, '--port', str(self.port), '--ws-port', '127.0.0.1:%d' % self.ws_port,
             '--pic-host', '127.0.0.1:%d' % free_port(), '--max-phones', '200', '--log', '',
             '--balances', os.path.join(self.dir.name, 'b.json'), '--numbers', os.path.join(self.dir.name, 'n.json')],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=self.dir.name)
        deadline = time.time() + 20
        while True:
            try:
                socket.create_connection(('127.0.0.1', self.port)).close()
                socket.create_connection(('127.0.0.1', self.ws_port)).close()
                break
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.1)
        self.links = []

    def tearDown(self):
        for k in self.links:
            k.close()
        self.relay.terminate()
        self.relay.wait(5)
        self.relay.stdout.close()
        self.dir.cleanup()

    def link(self, imsi=None, ws=False):
        k = Link(self.ws_port if ws else self.port, ws)
        self.links.append(k)
        if imsi:
            k.hello(imsi)
        return k

    def pump(self, secs, until=None):
        deadline = time.time() + secs
        while time.time() < deadline:
            for k in self.links:
                k.read()
            if until and until():
                return True
        return False

    def last(self, k, secs=3, check=None):
        """the link's latest list once it satisfies check (or after secs)"""
        self.pump(secs, lambda: k.lists and (check is None or check(k.lists[-1])))
        self.assertTrue(k.lists, 'no Online now list')
        return k.lists[-1]

    def test_lists_others_not_self(self):
        a = self.link('001010000004821')
        b = self.link('001010000005307', ws=True)
        a.send(presence(True, 'Max'))
        b.send(presence(True, 'Anna'))
        la = self.last(a, check=lambda x: x['shown'])
        lb = self.last(b, check=lambda x: x['shown'])
        self.assertEqual(la, {'others': 1, 'shown': [('5307', 'Anna')]})
        self.assertEqual(lb, {'others': 1, 'shown': [('4821', 'Max')]})

    def test_counted_not_listed_without_presence(self):
        a = self.link('001010000004821')
        old = self.link('001010000006112')        # a phone that never sends 'O'
        a.send(presence(True))
        self.assertEqual(self.last(a, check=lambda x: x['others'] == 1), {'others': 1, 'shown': []})
        self.pump(1.5)
        self.assertEqual((old.lists, old.parts), ([], []))

    def test_hide_and_disconnect_remove(self):
        a = self.link('001010000004821')
        b = self.link('001010000005307')
        c = self.link('001010000007390', ws=True)
        for k, n in ((a, 'A'), (b, 'B'), (c, 'C')):
            k.send(presence(True, n))
        self.assertEqual(self.last(a, check=lambda x: len(x['shown']) == 2)['shown'], [('5307', 'B'), ('7390', 'C')])
        b.send(presence(False, 'B'))
        self.assertEqual(self.last(a, check=lambda x: len(x['shown']) == 1),
                         {'others': 2, 'shown': [('7390', 'C')]})
        c.close()
        self.links.remove(c)
        self.assertEqual(self.last(a, check=lambda x: x['others'] == 1), {'others': 1, 'shown': []})
        b.send(presence(True, 'Bee'))
        self.assertEqual(self.last(a, check=lambda x: x['shown'])['shown'], [('5307', 'Bee')])

    def test_nickname_cleaned(self):
        a = self.link('001010000004821')
        b = self.link('001010000005307')
        a.send(presence(True))
        # controls, a bidi override and a character the font lacks go; then 16 are kept, no spaces at the ends
        b.send(presence(True, '  Ан\x00на‮\U0001F600 ' + 'x' * 30))
        shown = self.last(a, check=lambda x: x['shown'])['shown']
        self.assertEqual(shown, [('5307', ('Анна ' + 'x' * 30)[:16])])
        b.send(presence(True, '\x01\x02'))
        self.assertEqual(self.last(a, check=lambda x: x['shown'][0][1] == '')['shown'], [('5307', '')])

    def test_burst_coalesced(self):
        a = self.link('001010000004821')
        a.send(presence(True))
        self.last(a)
        n = len(a.lists)
        for i in range(10):
            k = self.link('00101000000%04d' % (1000 + i))
            k.send(presence(True, 'p%d' % i))
        last = self.last(a, check=lambda x: len(x['shown']) == 10)
        self.assertEqual([e[0] for e in last['shown']], ['%04d' % (1000 + i) for i in range(10)])
        self.assertLessEqual(len(a.lists) - n, 2)

    def test_capped_and_split(self):
        a = self.link('001010000000001')
        a.send(presence(True))
        for i in range(105):
            k = self.link('00101000000%04d' % (2000 + i))
            k.send(presence(True, 'Ж' * 16))
            if i % 20 == 0:
                self.pump(0.05)
        last = self.last(a, 8, check=lambda x: x['others'] == 105)
        self.assertEqual(len(last['shown']), 100)
        self.assertEqual(last['shown'][0][0], '2000')
        self.assertEqual(last['shown'][-1][0], '2099')

    def test_presence_flood_dropped(self):
        a = self.link('001010000004821')
        for i in range(40):
            a.send(presence(bool(i & 1)))
        self.pump(3, lambda: a.closed)
        self.assertTrue(a.closed)


if __name__ == '__main__':
    unittest.main()
