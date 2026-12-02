"""Tests for race_dash_logger (Data Logger V2 link).

Run from the project folder:  python -m pytest -q test_scripts/test_race_dash_logger.py

The GOLDEN_* strings were produced by the logger firmware's own encoder and
parser (data-aq-v2/firmware/App/pi_proto.c built for the PC), so these tests
check the Python side against the real C implementation, not against itself.
"""

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import race_dash_logger as L                       # noqa: E402
from race_dash_core import SignalBuffer             # noqa: E402

# Lines emitted by pi_out_* in the firmware.
GOLDEN_FROM_LOGGER = {
    'data': "$DATA,123456,9000,101.3,45.6,,300.0,90.0,25.5,13.80,88.0,3,0.985,13.75,87.5*15",
    'gps': "$GPS,459111111,-1110444444*50",
    'imu': "$IMU,-250,1200,1003*66",
    'stat': "$STAT,2,7,42,12,0,0,3,0,3,11,1,0,2900,5*1D",
    'ack': "$ACK,PING*75",
    'nak': "$NAK,CLOSE,STATE*45",
    'data_empty': "$DATA,5,,,,,,,,,,,,,*25",
    'data_negative': "$DATA,6,-40.0,-0.005,,,,,,,,,,,*17",
}

# Lines built by this module that pi_rx_feed() accepted, with the command
# argument the firmware extracted.
GOLDEN_TO_LOGGER = [
    (('PING', None), "$CMD,PING*76"),
    (('NEWFILE', 'run_01'), "$CMD,NEWFILE,run_01*27"),
    (('CLOSE', None), "$CMD,CLOSE*30"),
    (('MARK', 'pit in'), "$CMD,MARK,pit in*15"),
    (('TIME', '1764600000123'), "$CMD,TIME,1764600000123*6D"),
    (('INFO', 'DRIVER,Sam Smith'), "$CMD,INFO,DRIVER,Sam Smith*42"),
    (('BOOT', 'FSAE-DAQ'), "$CMD,BOOT,FSAE-DAQ*34"),
    (('STATUS', None), "$CMD,STATUS*72"),
]


# ── framing ─────────────────────────────────────────────────────────

def test_firmware_lines_parse():
    for line in GOLDEN_FROM_LOGGER.values():
        assert L.parse_line(line) is not None, line
        assert L.parse_line(line + "\r\n") is not None


def test_commands_match_firmware():
    for (name, arg), want in GOLDEN_TO_LOGGER:
        assert L.frame(L.command_body(name, arg)) == (want + "\r\n").encode()


def test_firmware_dump_checksum_example():
    # From firmware/tests/test_pure.c: "$STOP*18" is valid, "*19" is not.
    assert L.parse_line("$STOP*18") == ('STOP', [])
    assert L.parse_line("$STOP*19") is None


def test_bad_lines_rejected():
    good = GOLDEN_FROM_LOGGER['ack']
    assert L.parse_line(good.replace('PING', 'PONG')) is None     # checksum mismatch
    assert L.parse_line(good[:-1]) is None                         # short checksum
    assert L.parse_line(good[1:]) is None                          # no '$'
    assert L.parse_line("$ACK,PING") is None                       # no checksum
    assert L.parse_line("") is None
    assert L.parse_line(b"\xff\xfe garbage") is None


def test_args_cannot_break_framing():
    body = L.command_body('MARK', 'a*b$c\r\nd\x00e')
    assert body == 'CMD,MARK,abcde'
    assert len(L.command_body('MARK', 'x' * 500)) == len('CMD,MARK,') + L.ARG_MAX


def test_info_key_rules():
    assert L.info_key('driver') == 'DRIVER'
    assert L.info_key('car setup!') == 'CARSETUP'
    assert L.info_key('a_very_long_key') == 'A_VERY_L'


# ── decoding ────────────────────────────────────────────────────────

def test_data_decode_and_units():
    typ, fields = L.parse_line(GOLDEN_FROM_LOGGER['data'])
    assert typ == 'DATA'
    m = L.decode_data(fields)
    assert m['tick_ms'] == 123456
    assert m['rpm'] == 9000
    assert 'oil_kpa' not in m                       # empty field = NO DATA
    assert m['lambda1'] == 0.985
    d = L.data_to_dash(m)
    assert d['rpm'] == 9000
    assert d['throttle'] == 46
    assert d['coolant_temp'] == 194                 # 90.0 C
    assert d['speed'] == 55                         # 88.0 km/h wheel speed
    assert d['gps_speed'] == 54.4                   # 87.5 km/h
    assert d['gear'] == 3
    assert d['fuel_pressure'] == 44                 # 300 kPa
    assert 'oil_pressure' not in d                  # missing stays missing


def test_speed_falls_back_to_gps():
    m = {'gps_speed_kmh': 100.0}
    assert L.data_to_dash(m)['speed'] == 62


def test_all_empty_data_gives_nothing():
    _, fields = L.parse_line(GOLDEN_FROM_LOGGER['data_empty'])
    assert L.data_to_dash(L.decode_data(fields)) == {}


def test_negative_values():
    _, fields = L.parse_line(GOLDEN_FROM_LOGGER['data_negative'])
    m = L.decode_data(fields)
    assert m['rpm'] == -40.0 and m['map_kpa'] == -0.005


def test_gps_imu_stat():
    _, f = L.parse_line(GOLDEN_FROM_LOGGER['gps'])
    g = L.gps_to_dash(f)
    assert abs(g['lat'] - 45.9111111) < 1e-9 and abs(g['lon'] + 111.0444444) < 1e-9
    _, f = L.parse_line(GOLDEN_FROM_LOGGER['imu'])
    assert L.imu_to_dash(f) == {'accel_x': -1.2, 'accel_y': -0.25, 'accel_z': 1.003}  # x fwd, y left -> lat, lon
    _, f = L.parse_line(GOLDEN_FROM_LOGGER['stat'])
    s = L.decode_stat(f)
    assert s['state'] == 2 and s['session'] == 7 and s['gps_sats'] == 11
    assert 'REC' in L.stat_summary(s)
    probs = L.stat_problems(s)
    assert 'CAN2 overrun x3' in probs
    assert 'Pi eFuse fault' in probs and 'DSUB-A eFuse fault' in probs
    assert L.gps_to_dash(['', '']) == {}
    assert L.imu_to_dash(['', '', '']) == {}


# ── link with a fake serial port ────────────────────────────────────

class FakeLogger:
    """Serial stand-in: replies like the firmware and streams one DATA line."""

    def __init__(self, replies=None):
        self.written = []
        self.rx = bytearray()
        self.lock = threading.Lock()
        self.replies = replies or {}
        self.closed = False
        self.feed((GOLDEN_FROM_LOGGER['data'] + "\r\n").encode())
        self.feed((GOLDEN_FROM_LOGGER['stat'] + "\r\n").encode())

    def feed(self, data):
        with self.lock:
            self.rx += data

    def read(self, n):
        time.sleep(0.005)
        with self.lock:
            out, self.rx[:] = bytes(self.rx[:n]), self.rx[n:]
        return out

    def write(self, data):
        self.written.append(data)
        parsed = L.parse_line(data)
        if parsed and parsed[0] == 'CMD':
            name = parsed[1][0]
            reply = self.replies.get(name, f"ACK,{name}")
            if reply:
                self.feed(L.frame(reply))
        return len(data)

    def close(self):
        self.closed = True


class FakeConfig:
    def __init__(self):
        self.values = {('driver', 'name'): 'Sam', ('driver', 'event'): 'Endurance'}

    def get(self, section, key=None):
        return self.values.get((section, key))


def start_link(fake, config=None):
    buf = SignalBuffer()
    link = L.LoggerLink(buf, config=config, serial_factory=lambda: fake)
    link.start()
    deadline = time.time() + 2
    while not link.connected and time.time() < deadline:
        time.sleep(0.01)
    return link, buf


def written_bodies(fake):
    return [L.parse_line(w)[1] for w in fake.written if L.parse_line(w)]


def test_link_streams_into_buffer():
    fake = FakeLogger()
    link, buf = start_link(fake)
    try:
        assert link.connected
        assert buf.get('rpm') == 9000
        assert buf.get('gps_satellites') == 11
        assert link.stat['session'] == 7
    finally:
        link.stop()
        link.join(1)


def test_link_command_replies():
    fake = FakeLogger(replies={'CLOSE': 'NAK,CLOSE,STATE', 'MARK': None})
    link, _ = start_link(fake)
    try:
        assert link.new_file('run_01') == ('ACK', '')
        assert link.close_file() == ('NAK', 'STATE')
        link_timeout = link.send_command('MARK', 'x', timeout=0.2)
        assert link_timeout == (None, 'timeout')
    finally:
        link.stop()
        link.join(1)


def test_link_sends_time_ping_and_info():
    fake = FakeLogger()
    cfg = FakeConfig()
    link, _ = start_link(fake, config=cfg)
    try:
        time.sleep(1.3)
        bodies = written_bodies(fake)
        names = [b[0] for b in bodies]
        assert 'PING' in names
        assert 'TIME' in names
        assert ['INFO', 'DRIVER', 'Sam'] in bodies
        assert ['INFO', 'EVENT', 'Endurance'] in bodies
        # A driver change is pushed again, once.
        cfg.values[('driver', 'name')] = 'Alex'
        time.sleep(1.3)
        bodies = written_bodies(fake)
        assert bodies.count(['INFO', 'DRIVER', 'Alex']) == 1
    finally:
        link.stop()
        link.join(1)


def test_link_release_and_reclaim_port():
    fake = FakeLogger()
    link, _ = start_link(fake)
    try:
        assert link.release_port()
        assert fake.closed
        fake.closed = False
        link.reclaim_port()
        deadline = time.time() + 2
        fake.feed((GOLDEN_FROM_LOGGER['ack'] + "\r\n").encode())
        while link._ser is None and time.time() < deadline:
            time.sleep(0.01)
        assert link._ser is fake
    finally:
        link.stop()
        link.join(1)


def test_command_async_reports_outcome():
    fake = FakeLogger(replies={'CLOSE': 'NAK,CLOSE,STATE'})
    link, _ = start_link(fake)
    try:
        link.command_async('Close log', link.close_file)
        deadline = time.time() + 2
        while 'sent' in link.last_command and time.time() < deadline:
            time.sleep(0.01)
        assert link.last_command == 'Close log: refused (STATE)'
    finally:
        link.stop()
        link.join(1)
