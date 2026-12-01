"""
Race Dash - Firmware & Software Updater

Handles update operations from the dashboard Settings > Update tab:

1. UPDATE PI SOFTWARE from GitHub (git pull + restart).

2. FLASH TEENSY (DASH_DAQ firmware) over USB:
   - The Teensy 4.1 is wired to the Pi through the onboard USB hub, so it
     enumerates as a USB device on the Pi (HalfKay bootloader when flashing).
   - Flashing uses `teensy_loader_cli --mcu=TEENSY41 -w -v firmware.hex`.
   - Teensy uses .hex (not .bin) and has NO BOOT0/NRST pins — flashing is pure
     USB. The board enters the bootloader either when a Teensyduino sketch is
     told to reboot (teensy_loader_cli's -w waits for that) or via the on-board
     program button.

3. (Optional) BUILD the Teensy firmware with PlatformIO if a project path is
   configured (update.teensy_project) and `pio` is installed; otherwise a
   prebuilt firmware.hex in this directory is used.

DEPENDENCIES (on the Pi):
  sudo apt install -y git
  teensy_loader_cli  (build from PJRC source, or `sudo apt install teensy-loader-cli`
                      on distros that package it)
  pip install platformio   (optional, only to build firmware from source)
"""

import os
import subprocess
import threading
import time

from race_dash_config import config

# Paths / defaults
PROJECT_DIR  = os.path.dirname(os.path.abspath(__file__))
FIRMWARE_HEX = os.path.join(PROJECT_DIR, 'firmware.hex')   # prebuilt fallback
TEENSY_MCU   = 'TEENSY41'
DEFAULT_ENV  = 'teensy41'


class Updater:
    """STM32-free updater: flashes the Teensy DAQ over USB and pulls Pi software.

    All long operations run in background threads. Poll `status` and `busy`
    from the UI.
    """

    def __init__(self):
        self.status = "Ready"
        self.busy = False

    # ── Teensy firmware location / build ──────────────────────────

    def _teensy_project(self):
        return config.get('update', 'teensy_project')   # may be None

    def _teensy_env(self):
        return config.get('update', 'teensy_env') or DEFAULT_ENV

    def _locate_or_build_hex(self):
        """Return path to a firmware.hex to flash, building it if configured."""
        proj = self._teensy_project()
        env  = self._teensy_env()

        if proj and os.path.isdir(proj):
            pio = self._find_pio()
            if pio:
                self.status = "Building Teensy firmware..."
                r = subprocess.run([pio, 'run', '-e', env], cwd=proj,
                                   capture_output=True, text=True, timeout=600)
                if r.returncode != 0:
                    err = (r.stderr or 'build failed').strip().split('\n')[-1][:50]
                    self.status = f"Build FAILED: {err}"
                    return None
            built = os.path.join(proj, '.pio', 'build', env, 'firmware.hex')
            if os.path.isfile(built):
                return built

        if os.path.isfile(FIRMWARE_HEX):
            self.status = "Using prebuilt firmware.hex"
            return FIRMWARE_HEX

        self.status = "ERROR: no firmware.hex (set update.teensy_project)"
        return None

    @staticmethod
    def _find_pio():
        for cmd in ['pio', 'platformio',
                    os.path.expanduser('~/.platformio/penv/bin/pio')]:
            if subprocess.run(['which', cmd], capture_output=True).returncode == 0:
                return cmd
        return None

    # ── Flash Teensy ──────────────────────────────────────────────

    def flash_teensy(self, uart_thread=None):
        """Flash the DASH_DAQ firmware to the Teensy. Background thread."""
        if self.busy:
            return
        self.busy = True
        threading.Thread(target=self._do_flash, daemon=True).start()

    def _do_flash(self):
        try:
            if subprocess.run(['which', 'teensy_loader_cli'],
                              capture_output=True).returncode != 0:
                self.status = "ERROR: teensy_loader_cli not installed"
                return

            hex_path = self._locate_or_build_hex()
            if not hex_path:
                return

            self.status = "Flashing Teensy (press button if it waits)..."
            r = subprocess.run(
                ['teensy_loader_cli', f'--mcu={TEENSY_MCU}', '-w', '-v', hex_path],
                capture_output=True, text=True, timeout=120)

            if r.returncode == 0:
                self.status = "Teensy flashed and running!"
            else:
                err = (r.stderr or r.stdout or 'flash failed').strip()[:60]
                self.status = f"Flash FAILED: {err}"
        except subprocess.TimeoutExpired:
            self.status = "ERROR: flash timed out (Teensy in bootloader?)"
        except Exception as e:
            self.status = f"ERROR: {e}"
        finally:
            self.busy = False

    def reboot_teensy(self):
        """Soft-reboot the Teensy via teensy_loader_cli (no flash)."""
        if self.busy:
            return
        self.busy = True
        try:
            if subprocess.run(['which', 'teensy_loader_cli'],
                              capture_output=True).returncode != 0:
                self.status = "ERROR: teensy_loader_cli not installed"
                return
            self.status = "Rebooting Teensy..."
            subprocess.run(['teensy_loader_cli', f'--mcu={TEENSY_MCU}', '-b', '-s'],
                           capture_output=True, text=True, timeout=15)
            self.status = "Teensy reboot sent"
        except Exception as e:
            self.status = f"ERROR: {e}"
        finally:
            self.busy = False

    # ── Git Remote / Pi Software Update ───────────────────────────

    def _ensure_git_remote(self):
        repo_url = config.get('update', 'git_repo')
        branch = config.get('update', 'git_branch')
        if not repo_url:
            self.status = "ERROR: No git repo configured"
            return False

        result = subprocess.run(['git', 'remote', 'get-url', 'origin'],
                                cwd=PROJECT_DIR, capture_output=True, text=True)
        current_url = result.stdout.strip() if result.returncode == 0 else ''
        if current_url != repo_url:
            sub = ['set-url'] if current_url else ['add']
            subprocess.run(['git', 'remote', *sub, 'origin', repo_url],
                           cwd=PROJECT_DIR, capture_output=True)

        result = subprocess.run(['git', 'rev-parse', '--abbrev-ref', 'HEAD'],
                                cwd=PROJECT_DIR, capture_output=True, text=True)
        current_branch = result.stdout.strip() if result.returncode == 0 else ''
        if current_branch != branch:
            r = subprocess.run(['git', 'checkout', branch],
                               cwd=PROJECT_DIR, capture_output=True, text=True)
            if r.returncode != 0:
                subprocess.run(['git', 'fetch', 'origin', branch],
                               cwd=PROJECT_DIR, capture_output=True)
                r = subprocess.run(['git', 'checkout', branch],
                                   cwd=PROJECT_DIR, capture_output=True, text=True)
                if r.returncode != 0:
                    self.status = f"ERROR: Can't switch to {branch}"
                    return False
        return True

    def update_pi_software(self):
        if self.busy:
            return
        self.busy = True
        threading.Thread(target=self._do_git_pull, daemon=True).start()

    def _do_git_pull(self):
        try:
            if subprocess.run(['which', 'git'], capture_output=True).returncode != 0:
                self.status = "ERROR: git not installed"
                return
            self.status = "Configuring git remote..."
            if not self._ensure_git_remote():
                return
            branch = config.get('update', 'git_branch') or 'main'
            self.status = f"Pulling {branch}..."
            result = subprocess.run(['git', 'pull', 'origin', branch, '--ff-only'],
                                    cwd=PROJECT_DIR, capture_output=True,
                                    text=True, timeout=60)
            if result.returncode == 0:
                out = result.stdout.strip()
                self.status = ("Already up to date" if 'Already up to date' in out
                               else f"Updated! {out.splitlines()[-1][:50]}")
            else:
                self.status = f"Pull FAILED: {result.stderr.strip()[:60]}"
        except subprocess.TimeoutExpired:
            self.status = "ERROR: Git pull timed out"
        except Exception as e:
            self.status = f"ERROR: {e}"
        finally:
            self.busy = False

    # ── Restart / Cleanup ─────────────────────────────────────────

    def restart_app(self):
        self.status = "Restarting..."
        import sys
        os.execv(sys.executable, [sys.executable] + sys.argv)

    def cleanup(self):
        """Kept for app-shutdown compatibility (no GPIO to release anymore)."""
        pass
