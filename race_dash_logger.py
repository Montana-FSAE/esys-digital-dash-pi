"""
Race Dash - Data Logger V2 link (data-aq-v2, SRS section 7)

The STM32G483 data logger streams lines to the Pi's PL011 UART and takes
commands back on the same port:

    $<TYPE>,<fields>*<XOR hex>\\r\\n      XOR of every byte between '$' and '*'

Logger -> Pi (rates from firmware/App/pi_link.c):
    $DATA  20 Hz   tick_ms, 12 decoded CAN signals, GPS speed (see DATA_FIELDS)
    $IMU   25 Hz   accel at the CG, x fwd / y left / z up, in mg
    $IO    10 Hz   dio, aio1-4 (raw ADC), steering pot (raw), encoder count
    $GPS    5 Hz   lat, lon in 1e-7 degrees
    $STAT   1 Hz   logger health (see STAT_FIELDS)
    $ACK,<cmd> / $NAK,<cmd>,<reason>   replies to commands

Pi -> logger:
    $CMD,PING  $CMD,STATUS  $CMD,NEWFILE[,<name>]  $CMD,CLOSE  $CMD,MARK,<text>
    $CMD,TIME,<unix_ms>  $CMD,INFO,<KEY>,<value>  $CMD,BOOT,<key>

An empty field means NO DATA (signal missing or stale), never zero. The
logger sends metric units; this module converts to the imperial units the
dash stores (deg F, mph, psi), see race_dash_config.

Baud: 921600 normally, 115200 when the firmware is built with
BOARD_PI_BAUD_BRINGUP (and always on the NUCLEO-G474RE bench build, whose
Pi link is the ST-LINK virtual COM port).
"""

import threading
import time

# ── Framing ─────────────────────────────────────────────────────────

LINE_MAX = 200          # firmware PI_OUT_MAX
ARG_MAX = 63            # firmware PI_ARG_MAX minus the terminator
INFO_KEY_MAX = 8        # firmware PI_INFO_KEY_MAX
INFO_TEXT_MAX = 60      # firmware PI_INFO_TEXT_MAX ("KEY,value")


def checksum(body):
    """XOR of the bytes between '$' and '*'."""
    x = 0
    for b in body.encode('ascii', 'replace'):
        x ^= b
    return x


def frame(body):
    """Wrap a line body (no '$', no checksum) into a complete line."""
    return f"${body}*{checksum(body):02X}\r\n".encode('ascii', 'replace')


def parse_line(line):
    """Return (type, [fields]) for a valid line, or None.

    Accepts the line with or without its trailing CR/LF. A wrong or missing
    checksum returns None.
    """
    if isinstance(line, bytes):
        line = line.decode('ascii', 'replace')
    line = line.strip()
    if not line.startswith('$'):
        return None
    star = line.rfind('*')
    if star < 2 or len(line) != star + 3:
        return None
    body = line[1:star]
    try:
        want = int(line[star + 1:], 16)
    except ValueError:
        return None
    if checksum(body) != want:
        return None
    parts = body.split(',')
    return parts[0], parts[1:]


def _clean_arg(text):
    """Strip characters that would break framing; the logger rejects control
    characters and '$' / '*' would end or restart a line."""
    return ''.join(c for c in str(text) if 32 <= ord(c) < 127 and c not in '$*')[:ARG_MAX]


def info_key(key):
    """Reduce a key to the logger's rules: A-Z, 0-9, _, at most 8 chars."""
    out = ''.join(c for c in str(key).upper() if c.isascii() and (c.isalnum() or c == '_'))
    return out[:INFO_KEY_MAX]


def command_body(name, arg=None):
    """Body of a $CMD line, e.g. command_body('MARK', 'pit') -> 'CMD,MARK,pit'."""
    body = f"CMD,{name}"
    if arg is not None and str(arg) != '':
        body += ',' + _clean_arg(arg)
    return body


# ── Field layouts (must match firmware/App/pi_link.c) ────────────────

# $DATA: tick, then decode_signal_t order (decode.h), then GPS speed.
DATA_FIELDS = ['tick_ms', 'rpm', 'map_kpa', 'tps_pct', 'oil_kpa', 'fuel_kpa',
               'coolant_c', 'air_c', 'batt_v', 'speed_kmh', 'gear', 'lambda1',
               'pdm_vbatt', 'gps_speed_kmh']

STAT_FIELDS = ['state', 'session', 'next_seq', 'ring_pct', 'ring_dropped',
               'can1_overruns', 'can2_overruns', 'can3_overruns',
               'gps_fix', 'gps_sats', 'time_source', 'sd_errors',
               'batt_raw', 'fault_mask']

IO_FIELDS = ['dio', 'aio1', 'aio2', 'aio3', 'aio4', 'pot_raw', 'encoder']

LOGGER_STATES = {0: 'NO CARD', 1: 'IDLE', 2: 'REC', 3: 'OFFLOAD'}
TIME_SOURCES = {0: 'none', 1: 'GPS', 2: 'set'}   # 2: Pi TIME or uptime only

FAULT_BITS = ['Pi', 'J2', 'DSUB-A', 'DSUB-B', 'AUX12']   # eFuse FLT order (io.c)


def _num(text):
    """Field to float, or None for an empty (NO DATA) field."""
    text = text.strip()
    if text == '':
        return None
    try:
        return float(text)
    except ValueError:
        return None


def kmh_to_mph(v):
    return v / 1.609344


def c_to_f(v):
    return v * 9.0 / 5.0 + 32.0


def kpa_to_psi(v):
    return v * 0.1450377


def decode_data(fields):
    """$DATA fields -> dict of present metric values (missing fields omitted)."""
    out = {}
    for name, text in zip(DATA_FIELDS, fields):
        v = _num(text)
        if v is not None:
            out[name] = v
    return out


def data_to_dash(metric):
    """Map decoded $DATA values onto the dash's signal names and units.

    Only signals that are present are returned, so a missing signal keeps its
    last value on screen instead of dropping to zero. 'speed' uses the ECU
    wheel speed and falls back to GPS speed.
    """
    d = {}
    if 'rpm' in metric:
        d['rpm'] = int(round(metric['rpm']))
    if 'tps_pct' in metric:
        d['throttle'] = int(round(metric['tps_pct']))
    if 'coolant_c' in metric:
        d['coolant_temp'] = int(round(c_to_f(metric['coolant_c'])))
    if 'oil_kpa' in metric:
        d['oil_pressure'] = int(round(kpa_to_psi(metric['oil_kpa'])))
    if 'gear' in metric:
        d['gear'] = int(round(metric['gear']))
    if 'gps_speed_kmh' in metric:
        d['gps_speed'] = round(kmh_to_mph(metric['gps_speed_kmh']), 1)
    if 'speed_kmh' in metric:
        d['speed'] = int(round(kmh_to_mph(metric['speed_kmh'])))
    elif 'gps_speed_kmh' in metric:
        d['speed'] = int(round(kmh_to_mph(metric['gps_speed_kmh'])))
    if 'air_c' in metric:
        d['temp1'] = round(c_to_f(metric['air_c']), 1)
    if 'batt_v' in metric:
        d['batt_v'] = metric['batt_v']
    if 'lambda1' in metric:
        d['lambda1'] = metric['lambda1']
    if 'map_kpa' in metric:
        d['map_kpa'] = metric['map_kpa']
    if 'fuel_kpa' in metric:
        d['fuel_pressure'] = int(round(kpa_to_psi(metric['fuel_kpa'])))
    return d


def gps_to_dash(fields):
    if len(fields) < 2:
        return {}
    lat, lon = _num(fields[0]), _num(fields[1])
    if lat is None or lon is None:
        return {}
    return {'lat': lat / 1e7, 'lon': lon / 1e7}


def imu_to_dash(fields):
    if len(fields) < 3:
        return {}
    vals = [_num(f) for f in fields[:3]]
    if any(v is None for v in vals):
        return {}
    # $IMU is at the CG in the vehicle frame (x forward, y left, z up). The dash keys are
    # accel_x = lateral (+ right turn), accel_y = longitudinal (+ accelerating), accel_z = vertical.
    ax, ay, az = vals
    return {'accel_x': -ay / 1000.0, 'accel_y': ax / 1000.0,
            'accel_z': az / 1000.0}


def decode_stat(fields):
    """$STAT fields -> dict of ints (missing trailing fields omitted)."""
    out = {}
    for name, text in zip(STAT_FIELDS, fields):
        v = _num(text)
        if v is not None:
            out[name] = int(v)
    return out


def decode_io(fields):
    out = {}
    for name, text in zip(IO_FIELDS, fields):
        v = _num(text)
        if v is not None:
            out[name] = int(v)
    return out


def stat_summary(stat):
    """One short line for the settings screen."""
    if not stat:
        return "no status yet"
    state = LOGGER_STATES.get(stat.get('state'), '?')
    parts = [state]
    if stat.get('state') == 2:
        parts.append(f"session {stat.get('session', 0)}")
    parts.append(f"buf {stat.get('ring_pct', 0)}%")
    parts.append(f"GPS {stat.get('gps_fix', 0)}D/{stat.get('gps_sats', 0)} sats")
    parts.append(f"time {TIME_SOURCES.get(stat.get('time_source'), '?')}")
    return '  '.join(parts)


def stat_problems(stat):
    """List of human-readable problems in a $STAT, empty when healthy."""
    p = []
    if not stat:
        return p
    if stat.get('state') == 0:
        p.append('no SD card')
    if stat.get('ring_dropped', 0):
        p.append(f"{stat['ring_dropped']} records dropped")
    for i in (1, 2, 3):
        n = stat.get(f'can{i}_overruns', 0)
        if n:
            p.append(f"CAN{i} overrun x{n}")
    if stat.get('sd_errors', 0):
        p.append(f"{stat['sd_errors']} SD errors")
    mask = stat.get('fault_mask', 0)
    for bit, name in enumerate(FAULT_BITS):
        if mask & (1 << bit):
            p.append(f"{name} eFuse fault")
    return p


# ── Link thread ─────────────────────────────────────────────────────

class LoggerLink(threading.Thread):
    """Reads the logger's stream into a SignalBuffer and sends commands.

    Same start()/stop()/join() shape as race_dash_core.UARTThread, so the app
    can use either. Thread-safe command methods may be called from the UI;
    each runs in the caller's thread and waits up to `timeout` for the reply.

    `config` is the race_dash_config ConfigManager (or None in tests). When
    given, the link keeps the logger's DRIVER and EVENT info in step with
    config['driver'].
    """

    PING_PERIOD_S = 1.0          # keeps the logger's "Pi link" LED (DBG1) on
    LINK_TIMEOUT_S = 2.0         # no valid line for this long -> disconnected
    MIN_SANE_YEAR = 2025         # don't push TIME from an unset Pi clock

    def __init__(self, signal_buffer, port='/dev/serial0', baud=921600,
                 config=None, serial_factory=None):
        super().__init__(daemon=True)
        self.buffer = signal_buffer
        self.port = port
        self.baud = baud
        self.config = config
        self._serial_factory = serial_factory
        self.stop_event = threading.Event()
        self._paused = threading.Event()        # set = port released (flashing)
        self._port_free = threading.Event()     # set by the thread once closed
        self._ser = None
        self._tx_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._reply_cond = threading.Condition(self._state_lock)
        self._replies = []                      # (time, 'ACK'|'NAK', cmd, reason)

        # Public, read under no lock (plain assignments are atomic enough for UI)
        self.stat = {}
        self.io = {}
        self.last_line_time = 0.0
        self.lines_parsed = 0
        self.parse_errors = 0
        self.last_error = ''
        self.last_command = ''
        self._sent_info = {}
        self._time_sent = False
        self._last_ping = 0.0
        self._last_info_check = 0.0

    # ── status ──
    @property
    def connected(self):
        return (time.time() - self.last_line_time) < self.LINK_TIMEOUT_S

    @property
    def simulate(self):
        return False

    # ── lifecycle ──
    def stop(self):
        self.stop_event.set()

    def release_port(self, timeout=3.0):
        """Close the serial port (for stm32flash). Returns True once closed."""
        self._port_free.clear()
        self._paused.set()
        return self._port_free.wait(timeout)

    def reclaim_port(self):
        """Reopen the serial port after release_port()."""
        self._paused.clear()
        self._time_sent = False
        self._sent_info = {}

    def _open(self):
        if self._serial_factory is not None:
            return self._serial_factory()
        import serial
        return serial.Serial(port=self.port, baudrate=self.baud, timeout=0.1)

    def run(self):
        while not self.stop_event.is_set():
            if self._paused.is_set():
                self._port_free.set()
                time.sleep(0.1)
                continue
            try:
                self._ser = self._open()
                self.last_error = ''
                self._serve()
            except ImportError:
                self.last_error = 'pyserial not installed (pip install pyserial)'
                time.sleep(2.0)
            except Exception as e:                      # serial.SerialException, OSError
                self.last_error = str(e)[:80]
                time.sleep(1.0)
            finally:
                self._close()

    def _close(self):
        ser, self._ser = self._ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    def _serve(self):
        pending = b''
        while not self.stop_event.is_set() and not self._paused.is_set():
            chunk = self._ser.read(256)
            if chunk:
                pending += chunk
                while b'\n' in pending:
                    raw, pending = pending.split(b'\n', 1)
                    self.handle_line(raw)
                if len(pending) > LINE_MAX * 2:
                    pending = b''
            self._housekeeping()

    # ── incoming ──
    def handle_line(self, raw):
        """Parse one received line and apply it. Public for tests."""
        parsed = parse_line(raw)
        if parsed is None:
            if raw.strip():
                self.parse_errors += 1
            return False
        typ, fields = parsed
        self.last_line_time = time.time()
        self.lines_parsed += 1
        if typ == 'DATA':
            upd = data_to_dash(decode_data(fields))
            if upd:
                self.buffer.update_multiple(upd)
        elif typ == 'GPS':
            upd = gps_to_dash(fields)
            if upd:
                self.buffer.update_multiple(upd)
        elif typ == 'IMU':
            upd = imu_to_dash(fields)
            if upd:
                self.buffer.update_multiple(upd)
        elif typ == 'IO':
            self.io = decode_io(fields)
        elif typ == 'STAT':
            self.stat = decode_stat(fields)
            if 'gps_sats' in self.stat:
                self.buffer.update('gps_satellites', self.stat['gps_sats'])
        elif typ in ('ACK', 'NAK'):
            cmd = fields[0] if fields else ''
            reason = fields[1] if (typ == 'NAK' and len(fields) > 1) else ''
            with self._reply_cond:
                self._replies.append((time.time(), typ, cmd, reason))
                self._replies = self._replies[-16:]
                self._reply_cond.notify_all()
        return True

    # ── outgoing ──
    def _write(self, data):
        ser = self._ser
        if ser is None:
            return False
        with self._tx_lock:
            try:
                ser.write(data)
                return True
            except Exception as e:
                self.last_error = str(e)[:80]
                return False

    def send_command(self, name, arg=None, timeout=1.0):
        """Send $CMD,<name>[,arg] and wait for its reply.

        Returns ('ACK', '') or ('NAK', reason), or (None, 'timeout'/'no port').
        """
        start = time.time()
        if not self._write(frame(command_body(name, arg))):
            return None, 'no port'
        if timeout <= 0:
            return None, 'sent'
        deadline = start + timeout
        with self._reply_cond:
            while True:
                for t, typ, cmd, reason in self._replies:
                    if t >= start and cmd == name:
                        self._replies.remove((t, typ, cmd, reason))
                        return typ, reason
                left = deadline - time.time()
                if left <= 0:
                    return None, 'timeout'
                self._reply_cond.wait(left)

    def command_async(self, label, fn, *args):
        """Run a command method on a worker thread so the UI never blocks.

        The outcome lands in `last_command` as a short string, e.g.
        'NEWFILE: ACK' or 'CLOSE: NAK STATE'.
        """
        def work():
            typ, reason = fn(*args)
            if typ == 'ACK':
                self.last_command = f"{label}: OK"
            elif typ == 'NAK':
                self.last_command = f"{label}: refused ({reason})"
            else:
                self.last_command = f"{label}: no reply ({reason})"
        self.last_command = f"{label}: sent..."
        threading.Thread(target=work, daemon=True).start()

    def ping(self):
        return self.send_command('PING')

    def new_file(self, name=None):
        return self.send_command('NEWFILE', name)

    def close_file(self):
        return self.send_command('CLOSE')

    def mark(self, text='MARK'):
        return self.send_command('MARK', text)

    def set_info(self, key, value):
        key = info_key(key)
        value = _clean_arg(value)[:max(0, INFO_TEXT_MAX - len(key) - 1)]
        return self.send_command('INFO', f"{key},{value}")

    def set_time(self, unix_ms=None):
        if unix_ms is None:
            unix_ms = int(time.time() * 1000)
        return self.send_command('TIME', str(int(unix_ms)))

    def enter_bootloader(self, key):
        return self.send_command('BOOT', key, timeout=1.5)

    # ── periodic ──
    def _housekeeping(self):
        now = time.time()
        if now - self._last_ping >= self.PING_PERIOD_S:
            self._last_ping = now
            self._write(frame(command_body('PING')))
        if not self.connected:
            return
        if not self._time_sent and time.localtime(now).tm_year >= self.MIN_SANE_YEAR:
            # Fire and forget: NAK,TIME,GPS just means GPS time already won.
            self._write(frame(command_body('TIME', str(int(now * 1000)))))
            self._time_sent = True
        if self.config is not None and now - self._last_info_check >= 1.0:
            self._last_info_check = now
            for key, (section, field) in (('DRIVER', ('driver', 'name')),
                                          ('EVENT', ('driver', 'event'))):
                val = self.config.get(section, field)
                val = '' if val is None else str(val)
                if self._sent_info.get(key) != val:
                    v = _clean_arg(val)[:INFO_TEXT_MAX - len(key) - 1]
                    self._write(frame(command_body('INFO', f"{key},{v}")))
                    self._sent_info[key] = val


def make_data_thread(buffer, config):
    """Pick the data source from config['data']:

    simulate=True             -> race_dash_core.UARTThread simulation
    protocol='csv'            -> old Teensy/Nano CSV reader
    otherwise (default 'daq_v2') -> LoggerLink
    """
    from race_dash_core import UARTThread
    data = config.data.get('data', {}) if hasattr(config, 'data') else {}
    port = data.get('uart_port', '/dev/serial0')
    baud = data.get('uart_baud', 921600)
    if data.get('simulate'):
        return UARTThread(buffer, simulate=True)
    if data.get('protocol', 'daq_v2') == 'csv':
        return UARTThread(buffer, simulate=False, port=port, baud=baud)
    return LoggerLink(buffer, port=port, baud=baud, config=config)
