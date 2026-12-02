"""
Race Dash - Connectivity & Log Transfer

Backs the Settings > Connect tab. Two jobs:

  1. WiFi  - connect/disconnect using NetworkManager (nmcli). We activate
             *saved* connections (profiles created once via raspi-config / nmcli),
             so no on-screen password entry is needed.

  2. LOGS  - pull the Teensy DAQ's binary log files to the Pi over SPI, then
             (later) upload them to AWS. For now they just land in ./logs/.

SPI ROLE (from the DAQ schematic): the Pi is SPI MASTER, the Teensy is SLAVE
(Pi CE0 -> Teensy CS_2). The Pi drives every transaction. Logging is paused on
the Teensy for the duration (CMD_BEGIN) since we don't log during download.

WIRE PROTOCOL  (must match the Teensy slave firmware - that side is TODO):
  Pi -> Teensy command, fixed 16 bytes:
     [0]   0xA5 magic
     [1]   command
     [2..] little-endian args
     [15]  CRC-8 over bytes 0..14
  Commands:  PING=1  LIST=2  STAT=3(index)  READ=4(index,u32 off,u16 len)
             DELETE=5(index)  BEGIN=6(stop logging)  END=7(resume logging)
  A DATA_READY GPIO (Teensy -> Pi) signals when the response is staged; if it's
  not wired we fall back to a fixed inter-transaction delay.

All long operations run in background threads; poll `status`, `busy`, `progress`.
"""

import os
import struct
import subprocess
import threading
import time

from race_dash_config import config

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR     = os.path.join(PROJECT_DIR, 'logs')

# --- protocol constants (keep in sync with Teensy) -----------------------
MAGIC      = 0xA5
CMD_PING, CMD_LIST, CMD_STAT, CMD_READ, CMD_DELETE, CMD_BEGIN, CMD_END = range(1, 8)
CMD_LEN    = 16
READ_BLOCK = 4096                       # bytes per READ transaction
SPI_BUS, SPI_DEV = 0, 0                 # /dev/spidev0.0 (CE0)
DATA_READY_GPIO  = 25                   # BCM pin, Teensy->Pi "response ready" (optional)


def _crc8(data):
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
    return crc


class TransferManager:
    def __init__(self):
        self.status = "Ready"
        self.busy = False
        self.progress = 0.0          # 0..1 for the active download
        self._saved_cache = []
        self._saved_ts = 0.0
        os.makedirs(LOG_DIR, exist_ok=True)

    # ===== WiFi (nmcli) ===================================================

    def wifi_status(self):
        """Return (ssid_or_None, ip_or_None)."""
        ssid = None
        try:
            r = subprocess.run(['nmcli', '-t', '-f', 'ACTIVE,SSID', 'dev', 'wifi'],
                               capture_output=True, text=True, timeout=5)
            for line in r.stdout.splitlines():
                if line.startswith('yes:'):
                    ssid = line.split(':', 1)[1] or None
                    break
        except Exception:
            return (None, None)
        ip = None
        try:
            r = subprocess.run(['hostname', '-I'], capture_output=True, text=True, timeout=5)
            ip = (r.stdout.split() or [None])[0]
        except Exception:
            pass
        return (ssid, ip)

    def saved_networks(self, max_age=10.0):
        """Cached list of saved WiFi connection profile names."""
        if time.time() - self._saved_ts < max_age and self._saved_cache:
            return self._saved_cache
        nets = []
        try:
            r = subprocess.run(['nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show'],
                               capture_output=True, text=True, timeout=5)
            for line in r.stdout.splitlines():
                name, _, typ = line.partition(':')
                if 'wireless' in typ:
                    nets.append(name)
        except Exception:
            pass
        self._saved_cache, self._saved_ts = nets, time.time()
        return nets

    def wifi_up(self, name):
        if self.busy:
            return
        self.busy = True
        threading.Thread(target=self._do_wifi_up, args=(name,), daemon=True).start()

    def _do_wifi_up(self, name):
        try:
            self.status = f"Connecting {name}..."
            r = subprocess.run(['nmcli', 'connection', 'up', 'id', name],
                               capture_output=True, text=True, timeout=30)
            self.status = (f"WiFi: {name}" if r.returncode == 0
                           else f"WiFi FAILED: {r.stderr.strip()[:50]}")
        except Exception as e:
            self.status = f"ERROR: {e}"
        finally:
            self.busy = False

    def wifi_down(self):
        try:
            ssid, _ = self.wifi_status()
            if ssid:
                subprocess.run(['nmcli', 'connection', 'down', 'id', ssid],
                               capture_output=True, text=True, timeout=10)
            self.status = "WiFi disconnected"
        except Exception as e:
            self.status = f"ERROR: {e}"

    # ===== SPI log download ==============================================

    def download(self):
        if self.busy:
            return
        self.busy = True
        self.progress = 0.0
        threading.Thread(target=self._do_download, daemon=True).start()

    def _open_spi(self):
        import spidev
        spi = spidev.SpiDev()
        spi.open(SPI_BUS, SPI_DEV)
        spi.max_speed_hz = int(config.get('connectivity', 'spi_speed') or 12_000_000)
        spi.mode = 0
        return spi

    def _command(self, spi, cmd, *args, payload_fmt=''):
        """Send a 16-byte command; return the staged response bytes."""
        buf = bytearray(CMD_LEN)
        buf[0] = MAGIC
        buf[1] = cmd
        if payload_fmt:
            struct.pack_into('<' + payload_fmt, buf, 2, *args)
        buf[CMD_LEN - 1] = _crc8(buf[:CMD_LEN - 1])
        spi.xfer2(list(buf))
        self._wait_ready()
        return buf

    @staticmethod
    def _wait_ready():
        """Wait for the Teensy DATA_READY line, or a short fixed delay."""
        try:
            import RPi.GPIO as GPIO
            t0 = time.time()
            while GPIO.input(DATA_READY_GPIO) == 0:
                if time.time() - t0 > 0.5:
                    break
                time.sleep(0.0002)
        except Exception:
            time.sleep(0.001)        # no GPIO -> conservative fixed wait

    def _do_download(self):
        spi = None
        try:
            try:
                spi = self._open_spi()
            except Exception as e:
                self.status = f"No SPI: {e}"
                return

            # 1) enter download mode (Teensy stops logging)
            self.status = "Teensy: download mode..."
            self._command(spi, CMD_BEGIN)

            # 2) list files
            self.status = "Listing files..."
            resp = spi.readbytes(64)
            n_files = resp[0] if resp else 0
            if n_files == 0:
                self.status = "No files on Teensy"
                self._command(spi, CMD_END)
                return

            # 3) stat + read each file
            for idx in range(n_files):
                self._command(spi, CMD_STAT, idx, payload_fmt='B')
                meta = bytes(spi.readbytes(40))
                name = meta[:24].split(b'\x00', 1)[0].decode('ascii', 'ignore') or f"log{idx}.BIN"
                size = struct.unpack_from('<Q', meta, 24)[0]
                out_path = os.path.join(LOG_DIR, name)

                got = 0
                with open(out_path, 'wb') as fh:
                    while got < size:
                        chunk = min(READ_BLOCK, size - got)
                        self._command(spi, CMD_READ, idx, got, chunk,
                                      payload_fmt='BIH')
                        data = bytes(spi.readbytes(chunk))
                        fh.write(data)
                        got += len(data)
                        self.progress = (idx + got / max(size, 1)) / n_files
                        self.status = f"{name} {got // 1024}/{size // 1024} KB"
                        if len(data) < chunk:
                            break        # short read -> stop this file

            # 4) resume logging
            self._command(spi, CMD_END)
            self.progress = 1.0
            self.status = f"Downloaded {n_files} file(s) -> logs/"
            # TODO: kick off AWS upload here once the bucket/credentials exist.
        except Exception as e:
            self.status = f"ERROR: {e}"
            try:
                if spi:
                    self._command(spi, CMD_END)
            except Exception:
                pass
        finally:
            if spi:
                try:
                    spi.close()
                except Exception:
                    pass
            self.busy = False
