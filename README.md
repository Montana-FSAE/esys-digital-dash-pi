# Montana FSAE Race Dash

A driver dashboard for the Montana FSAE car. A **Raspberry Pi** runs a pygame UI on an HDMI display, and an **Arduino Nano** gathers the data. The Nano polls the Speeduino ECU over its secondary serial port and sends CSV lines to the Pi over UART.

```
Speeduino ECU ──serial──▶ Arduino Nano ──UART (CSV)──▶ Raspberry Pi ──HDMI──▶ Display
                            ▲
              IMU / GPS / thermocouples / VSS (optional)
```

## Features

- Multiple dash screens: main gauge, classic, strip, drag, lap timer, g-force, GPS, diagnostics, warnings, C4 Corvette
- Shift lights plus coolant and oil pressure warnings, with thresholds set in config
- On-screen settings menu that works by touch or keyboard and saves to `config.json`
- Simulation mode for working on the UI without the car
- Updates from GitHub in the settings screen (`git pull`, with an optional firmware build)
- Starts automatically at boot through systemd and restarts after a crash

## Repository Layout

| Path | Description |
|------|-------------|
| `race_dash_pygame.py` | Main dashboard app (entry point) |
| `race_dash_core.py` | Thread-safe signal buffer, UART reader, simulated data |
| `race_dash_config.py` | Config loading/saving, settings pages, unit conversion |
| `race_dash_updater.py` | Git pull and firmware build/flash from the settings screen |
| `config.json` | Screen, engine, warning, unit, data-source, and color settings |
| `start_dash.sh` / `racedash.service` | Pi startup script and systemd unit |
| `dash_nano/dash_nano.ino` | Minimal Nano firmware (Arduino IDE), reads Speeduino and sends CSV |
| `RaceDashECU/RaceDashECU.ino` | Copy of the minimal firmware in its own sketch folder |
| `src/main.cpp` + `platformio.ini` | Full Nano firmware for PlatformIO (GPS, IMU, SD, thermocouples, VSS) |
| `test_scripts/`, `test files/` | Display driver and Nano UART test utilities |
| `legacy/` | Old GUI from the STM32 version of the dash |
| `HARDWARE_SETUP.md` | Full build guide: parts list, wiring, Pi and Nano setup |

## Required Software

**Development machine (Windows/macOS/Linux)**
- Python 3.9+
- `pygame` and `pyserial`
- Git
- For firmware, either:
  - [Arduino IDE](https://www.arduino.cc/en/software) (for the `.ino` sketches), or
  - [PlatformIO](https://platformio.org/) (VS Code extension or CLI, for `src/main.cpp`)
- CH340 USB driver if you use a clone Nano

**Raspberry Pi**
- Raspberry Pi OS (Lite works)
- `python3-pygame`, `python3-serial`, `git`
- Hardware UART turned on and serial console turned off

**Hardware**
- Raspberry Pi (Zero 2W / 3B / 3B+ / 4B), Arduino Nano (ATmega328P), HDMI display (800×480 by default)
- 10 kΩ + 20 kΩ voltage divider from the Nano TX to the Pi RX (5 V → 3.3 V)
- See [HARDWARE_SETUP.md](HARDWARE_SETUP.md) for the full parts list and wiring

## Setup

### 1. Run the dash on your computer (simulation mode)

```bash
git clone https://github.com/mattfredricks50/MONTANA_FSAE_DASH_V2.git
cd MONTANA_FSAE_DASH_V2
pip install pygame pyserial
python race_dash_pygame.py
```

`config.json` ships with `"simulate": true`, so the dash runs on fake data.

**Keyboard controls**

| Key | Action |
|-----|--------|
| `←` / `→` or `Space` | Previous / next screen |
| `S` | Jump to settings |
| `Esc` | Quit |
| *In settings:* `↑` / `↓` | Select row |
| *In settings:* `←` / `→` | Adjust value |
| *In settings:* `Tab` / `Shift+←→` | Switch settings tab |
| *In settings:* `Ctrl+S` | Save config |
| *In settings:* `Q` | Back to dash |

### 2. Flash the Nano

**Arduino IDE (minimal firmware):** open `dash_nano/dash_nano.ino`. Set Board to **Arduino Nano** and Processor to **ATmega328P**, then choose the port and upload. If upload fails with `stk500_recv`, switch the processor to "Old Bootloader".

**PlatformIO (full firmware):**

```bash
pio run -t upload
pio device monitor
```

> ⚠ Disconnect Speeduino from Nano D0 before you upload, because the bootloader uses the same UART.

### 3. Set up the Raspberry Pi

```bash
sudo apt update && sudo apt install -y python3-pygame python3-serial git
sudo raspi-config   # Interface Options → Serial Port: login shell NO, hardware serial YES
git clone https://github.com/mattfredricks50/MONTANA_FSAE_DASH_V2.git /home/pi/dash
```

In `/home/pi/dash/config.json`, set `"simulate": false` and check `uart_port` (default `/dev/ttyAMA0`) and `uart_baud` (default `115200`).

Enable auto-start:

```bash
chmod +x /home/pi/dash/start_dash.sh
sudo cp /home/pi/dash/racedash.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now racedash
```

Logs are written to `/home/pi/dash/dash.log`. For display rotation, boot-time tuning, and wiring checks, see [HARDWARE_SETUP.md](HARDWARE_SETUP.md).

## Configuration

Settings live in `config.json` and can also be changed from the on-screen settings menu:

- **screen**: resolution, FPS, fullscreen, touch
- **engine**: max/shift/redline RPM, gear count, gear speed thresholds
- **warnings**: coolant and oil pressure limits
- **units**: mph/kph, °F/°C, psi/bar
- **data**: simulate toggle, UART port and baud
- **screens**: which dash screens are enabled, and their order
- **colors**: full UI color palette
