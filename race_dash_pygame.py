"""
Race Dash - PyGame GUI
Config-driven racing dashboard for Pi Zero 2W

SCREENS:
  Drivers can enable/disable screens from the Settings > Screens tab.
  To add a new screen: create a class with NAME and draw(), then add it
  to SCREEN_REGISTRY at the bottom of this section.
"""

import pygame
import pygame.gfxdraw
import sys
import os
import time
import math
from collections import deque

# Import our modules
from race_dash_core import SignalBuffer, CANThread
from race_dash_config import (config, SETTINGS_PAGES, SETTING_CHOICES,
    convert_speed, convert_temp, convert_pressure,
    speed_label, temp_label, pressure_label)
from race_dash_updater import Updater
from race_dash_transfer import TransferManager
from race_dash_logger import make_data_thread, stat_summary, stat_problems
from race_dash_map import TileCache, world_px, TILE
from race_dash_input import ACTION_EVENT, KEY_HELP, key_action, open_knob, post


# Logical layout size. Every screen draws on this canvas; RaceDashApp scales it to the panel.
CANVAS_W, CANVAS_H = 800, 480


# ============================================================
# FONT MANAGER
# ============================================================

class FontManager:
    def __init__(self):
        pygame.font.init()
        self._cache = {}
        font_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fonts')
        self.custom_font_path = None
        self.custom_bold_path = None
        if os.path.exists(font_dir):
            for f in os.listdir(font_dir):
                fl = f.lower()
                if 'bold' in fl and fl.endswith(('.ttf', '.otf')):
                    self.custom_bold_path = os.path.join(font_dir, f)
                elif fl.endswith(('.ttf', '.otf')):
                    self.custom_font_path = os.path.join(font_dir, f)

    def get(self, size, bold=False):
        # Smallest text allowed on the canvas. On a 5" 800x480 panel (about 187 px/inch) a 12 px
        # font is roughly 1.6 mm tall; anything smaller is unreadable at arm's length.
        size = max(size, config.get('screen', 'min_font') or 12)
        key = (size, bold)
        if key not in self._cache:
            if bold and self.custom_bold_path:
                self._cache[key] = pygame.font.Font(self.custom_bold_path, size)
            elif self.custom_font_path:
                self._cache[key] = pygame.font.Font(self.custom_font_path, size)
            else:
                self._cache[key] = pygame.font.SysFont(
                    'consolas,dejavusansmono,liberationmono,mono', size, bold=bold)
        return self._cache[key]


# ============================================================
# DRAWING HELPERS
# ============================================================

def draw_rounded_rect(surface, rect, color, radius=8):
    x, y, w, h = rect
    r = min(radius, h // 2, w // 2)
    pygame.draw.rect(surface, color, (x + r, y, w - 2*r, h))
    pygame.draw.rect(surface, color, (x, y + r, w, h - 2*r))
    pygame.draw.circle(surface, color, (x + r, y + r), r)
    pygame.draw.circle(surface, color, (x + w - r, y + r), r)
    pygame.draw.circle(surface, color, (x + r, y + h - r), r)
    pygame.draw.circle(surface, color, (x + w - r, y + h - r), r)


def draw_text(surface, fonts, text, x, y, size=24, color=None, bold=False, anchor='topleft'):
    if color is None:
        color = config.color('text')
    font = fonts.get(size, bold)
    rendered = font.render(str(text), True, color)
    rect = rendered.get_rect()
    setattr(rect, anchor, (x, y))
    surface.blit(rendered, rect)
    return rect


def rpm_color(rpm):
    c = config.data['colors']
    e = config['engine']
    if rpm < 9000:
        return tuple(c['rpm_green'])
    elif rpm < 11000:
        t = (rpm - 9000) / 2000.0
        return lerp_color(tuple(c['rpm_green']), tuple(c['rpm_yellow']), t)
    elif rpm < e['redline_rpm']:
        t = (rpm - 11000) / 1500.0
        return lerp_color(tuple(c['rpm_yellow']), tuple(c['rpm_red']), t)
    else:
        return tuple(c['rpm_red'])


def lerp_color(c1, c2, t):
    t = max(0, min(1, t))
    return (
        int(c1[0] + (c2[0] - c1[0]) * t),
        int(c1[1] + (c2[1] - c1[1]) * t),
        int(c1[2] + (c2[2] - c1[2]) * t),
    )


def get_gear(data):
    """Get gear from STM32 data. Returns int 0-6 (0 = neutral/unknown)."""
    return data.get('gear', 0)


def get_gear_display(data):
    """Get gear display string. 'N' if clutch in or gear=0, else '1'-'6'."""
    clutch = data.get('clutch', 0)
    gear = data.get('gear', 0)
    if clutch or gear == 0:
        return 'N'
    return str(gear)


# ============================================================
# SHARED WIDGETS
# ============================================================

def draw_shift_lights(surface, x, y, w, h, rpm, flash_state):
    e = config['engine']
    num_lights = 10
    if rpm < e['shift_rpm']:
        lights_on = 0; flash_all = False
    elif rpm >= e['critical_rpm']:
        lights_on = num_lights; flash_all = True
    else:
        ratio = (rpm - e['shift_rpm']) / (e['critical_rpm'] - e['shift_rpm'])
        lights_on = int(ratio * num_lights); flash_all = False

    light_order = [4, 5, 3, 6, 2, 7, 1, 8, 0, 9]
    gap = 3
    light_w = (w - (num_lights + 1) * gap) / num_lights
    light_h = h - 4; ly = y + 2
    for i in range(num_lights):
        lx = x + gap + i * (light_w + gap)
        pos = light_order.index(i)
        is_on = pos < lights_on
        if flash_all and flash_state:
            color = config.color('rpm_red')
        elif is_on:
            color = (config.color('rpm_green') if pos < 4 else
                     config.color('rpm_yellow') if pos < 7 else
                     config.color('rpm_red'))
        else:
            color = config.color('shift_off')
        draw_rounded_rect(surface, (int(lx), int(ly), int(light_w), int(light_h)), color, radius=6)


def draw_rpm_bar(surface, x, y, w, h, rpm):
    e = config['engine']
    draw_rounded_rect(surface, (x, y, w, h), config.color('bar_bg'), radius=6)
    ratio = min(rpm / e['max_rpm'], 1.0)
    fill_w = int((w - 8) * ratio)
    if fill_w > 0:
        seg_w, seg_gap = 6, 2; drawn = 0
        while drawn < fill_w:
            sw = min(seg_w, fill_w - drawn)
            seg_ratio = (drawn + sw/2) / (w - 8)
            color = rpm_color(seg_ratio * e['max_rpm'])
            pygame.draw.rect(surface, color, (x + 4 + drawn, y + 4, sw, h - 8))
            drawn += seg_w + seg_gap
    for m in [3000, 6000, 9000, 12000]:
        mx = x + 4 + int((w - 8) * (m / e['max_rpm']))
        pygame.draw.line(surface, (60, 60, 70), (mx, y + 2), (mx, y + h - 2), 1)


def draw_vertical_bar(surface, x, y, w, h, value, max_val, color, label, fonts):
    draw_rounded_rect(surface, (x, y, w, h), config.color('bar_bg'), radius=4)
    ratio = min(value / max_val, 1.0)
    fill_h = int((h - 4) * ratio)
    if fill_h > 0:
        pygame.draw.rect(surface, color, (x + 2, y + h - 2 - fill_h, w - 4, fill_h))
    draw_text(surface, fonts, label, x + w // 2, y - 16, size=12,
              color=config.color('text_dim'), anchor='midtop')


def draw_gear_indicator(surface, fonts, x, y, gear):
    draw_text(surface, fonts, str(gear), x, y, size=160,
              color=config.color('gear_yellow'), bold=True, anchor='center')


def draw_warning_panel(surface, fonts, x, y, w, h, data):
    warnings = config['warnings']
    active = []
    if data['coolant_temp'] >= warnings['coolant_critical']:
        active.append(('CLT CRITICAL', config.color('warning_red')))
    elif data['coolant_temp'] >= warnings['coolant_high']:
        active.append(('CLT HIGH', config.color('rpm_yellow')))
    if data['oil_pressure'] <= warnings['oil_critical']:
        active.append(('OIL CRITICAL', config.color('warning_red')))
    elif data['oil_pressure'] <= warnings['oil_low']:
        active.append(('OIL LOW', config.color('rpm_yellow')))
    for i, (text, color) in enumerate(active):
        wy = y + i * 28
        draw_rounded_rect(surface, (x, wy, w, 24),
                         (color[0]//4, color[1]//4, color[2]//4), radius=4)
        draw_text(surface, fonts, text, x + w//2, wy + 12,
                  size=14, color=color, bold=True, anchor='center')


def draw_page_dots(surface, cx, cy, total, active):
    if total <= 1:
        return
    spacing = min(22, (surface.get_width() - 40) // max(total, 1))
    start_x = cx - (total - 1) * spacing // 2
    for i in range(total):
        x = start_x + i * spacing
        if i == active:
            pygame.draw.circle(surface, config.color('text'), (x, cy), 6)
        else:
            pygame.draw.circle(surface, config.color('text_dim'), (x, cy), 4)


def draw_clt(surface, fonts, x, y, data, flash_state, size=32):
    """Reusable CLT display"""
    draw_text(surface, fonts, "CLT", x, y, size=14, color=config.color('text_label'))
    temp = data['coolant_temp']
    clt_color = config.color('clt_blue')
    if temp >= config['warnings']['coolant_high']:
        clt_color = config.color('warning_red') if flash_state else config.color('rpm_yellow')
    draw_text(surface, fonts, f"{convert_temp(temp)}{temp_label()}", x, y + 18,
              size=size, color=clt_color, bold=True)


def draw_oil(surface, fonts, x, y, data, flash_state, size=32):
    """Reusable oil pressure display"""
    draw_text(surface, fonts, "OIL", x, y, size=14, color=config.color('text_label'))
    oil_color = config.color('text')
    if data['oil_pressure'] <= config['warnings']['oil_low']:
        oil_color = config.color('warning_red') if flash_state else config.color('rpm_yellow')
    draw_text(surface, fonts, f"{convert_pressure(data['oil_pressure'])} {pressure_label()}",
              x, y + 18, size=size, color=oil_color, bold=True)


# ============================================================
# SCREEN 1: LAP TIMER (endurance primary)
# Layout: thick shift lights top, GIANT gear center,
#         lap times left, speed right, RPM/temps bottom
# ============================================================

class LapTimerScreen:
    NAME = "Lap Timer"
    DESC = "Giant gear + shift lights + lap times"

    def __init__(self):
        self.current_lap_start = time.time()
        self.best_lap = 65.432
        self.last_lap = 67.891
        self.flash_counter = 0

    def format_time(self, seconds):
        mins = int(seconds // 60)
        secs = seconds % 60
        return f"{mins}:{secs:06.3f}"

    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        self.flash_counter += 1
        flash_state = (self.flash_counter // 4) % 2 == 0
        rpm, speed = data['rpm'], data['speed']
        gear = get_gear_display(data)

        surface.fill(config.color('bg'))

        # ── SHIFT LIGHTS - big and bold across the top ──
        draw_shift_lights(surface, 6, 4, W - 12, 54, rpm, flash_state)

        # ── GIANT GEAR - dead center, dominates the screen ──
        gear_cx = W // 2
        gear_cy = H // 2 - 10
        draw_text(surface, fonts, str(gear), gear_cx, gear_cy,
                  size=240, color=config.color('gear_yellow'), bold=True, anchor='center')

        # ── RPM bar underneath gear ──
        bar_y = gear_cy + 120
        draw_rpm_bar(surface, 100, bar_y, W - 200, 30, rpm)
        draw_text(surface, fonts, f"{rpm}", W // 2, bar_y + 36,
                  size=20, color=rpm_color(rpm), bold=True, anchor='midtop')

        # ── Lap times - left side ──
        lx = 16
        draw_text(surface, fonts, "CURRENT", lx, 70, size=12,
                  color=config.color('text_label'))
        elapsed = time.time() - self.current_lap_start
        draw_text(surface, fonts, self.format_time(elapsed), lx, 82,
                  size=32, color=config.color('text'), bold=True)

        if elapsed > 70:
            self.last_lap = elapsed
            if elapsed < self.best_lap:
                self.best_lap = elapsed
            self.current_lap_start = time.time()

        draw_text(surface, fonts, "BEST", lx, 125, size=12,
                  color=config.color('text_label'))
        draw_text(surface, fonts, self.format_time(self.best_lap), lx, 140,
                  size=22, color=config.color('best_green'), bold=True)
        draw_text(surface, fonts, "LAST", lx, 172, size=12,
                  color=config.color('text_label'))
        draw_text(surface, fonts, self.format_time(self.last_lap), lx, 187,
                  size=22, color=config.color('text'))

        # ── Speed - right side ──
        sx = W - 20
        draw_text(surface, fonts, f"{convert_speed(speed)}", sx, 80,
                  size=64, color=config.color('speed_white'), bold=True, anchor='topright')
        draw_text(surface, fonts, speed_label(), sx, 145,
                  size=16, color=config.color('text_dim'), anchor='topright')

        # ── Throttle / Brake bars - far right edge ──
        draw_vertical_bar(surface, W - 42, 170, 16, 200,
                         data['throttle'], 100, config.color('throttle_green'), "T", fonts)
        draw_vertical_bar(surface, W - 20, 170, 16, 200,
                         data['brake'], 100, config.color('brake_red'), "B", fonts)

        # ── Bottom strip: CLT + Oil ──
        draw_clt(surface, fonts, 16, H - 60, data, flash_state, size=26)
        draw_oil(surface, fonts, 180, H - 60, data, flash_state, size=26)

        draw_warning_panel(surface, fonts, W // 2 - 100, H - 40, 200, 36, data)
        draw_page_dots(surface, W // 2, H - 10, page_total, page_idx)


# ============================================================
# SCREEN 2: MAIN DASH (circular gauge)
# Layout: thick shift lights, giant gear inside RPM arc,
#         speed + temps at edges
# ============================================================

class MainDashScreen:
    NAME = "Main Gauge"
    DESC = "Giant gear inside RPM arc gauge"

    def __init__(self):
        self.flash_counter = 0

    def draw_arc_gauge(self, surface, cx, cy, radius, rpm, line_width=28):
        e = config['engine']
        start_angle = math.radians(135)
        end_angle = math.radians(-135)
        steps = 80
        for i in range(steps):
            t = i / steps
            angle = start_angle + t * (end_angle - start_angle)
            x1 = cx + int(math.cos(angle) * (radius - line_width))
            y1 = cy - int(math.sin(angle) * (radius - line_width))
            x2 = cx + int(math.cos(angle) * radius)
            y2 = cy - int(math.sin(angle) * radius)
            pygame.draw.line(surface, config.color('bar_bg'), (x1, y1), (x2, y2), 3)
        ratio = min(rpm / e['max_rpm'], 1.0)
        for i in range(int(steps * ratio)):
            t = i / steps
            angle = start_angle + t * (end_angle - start_angle)
            color = rpm_color(t * e['max_rpm'])
            x1 = cx + int(math.cos(angle) * (radius - line_width))
            y1 = cy - int(math.sin(angle) * (radius - line_width))
            x2 = cx + int(math.cos(angle) * radius)
            y2 = cy - int(math.sin(angle) * radius)
            pygame.draw.line(surface, color, (x1, y1), (x2, y2), 5)

    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        self.flash_counter += 1
        flash_state = (self.flash_counter // 4) % 2 == 0
        rpm, speed = data['rpm'], data['speed']
        gear = get_gear_display(data)

        surface.fill(config.color('bg'))

        # ── SHIFT LIGHTS - thick strip ──
        draw_shift_lights(surface, 6, 4, W - 12, 54, rpm, flash_state)

        # ── RPM arc gauge ──
        gcx, gcy, gr = W // 2, H // 2 + 15, 190
        if rpm >= config['engine']['critical_rpm'] and flash_state:
            pygame.draw.circle(surface, (60, 0, 0), (gcx, gcy), gr + 10)
        self.draw_arc_gauge(surface, gcx, gcy, gr, rpm, line_width=28)

        # ── GIANT GEAR inside the arc ──
        draw_text(surface, fonts, str(gear), gcx, gcy - 15,
                  size=220, color=config.color('gear_yellow'), bold=True, anchor='center')

        # ── RPM number below gear ──
        draw_text(surface, fonts, f"{rpm}", gcx, gcy + 85,
                  size=28, color=rpm_color(rpm), bold=True, anchor='center')

        # ── Speed - right side ──
        draw_text(surface, fonts, f"{convert_speed(speed)}", W - 30, H // 2 - 10,
                  size=52, color=config.color('speed_white'), bold=True, anchor='midright')
        draw_text(surface, fonts, speed_label(), W - 30, H // 2 + 30,
                  size=14, color=config.color('text_dim'), anchor='midright')

        # ── Throttle / Brake - left edge ──
        draw_vertical_bar(surface, 16, 90, 20, 250, data['throttle'], 100,
                         config.color('throttle_green'), "T", fonts)
        draw_vertical_bar(surface, 44, 90, 20, 250, data['brake'], 100,
                         config.color('brake_red'), "B", fonts)

        # ── Bottom: CLT + Oil ──
        draw_clt(surface, fonts, 16, H - 58, data, flash_state, size=24)
        draw_oil(surface, fonts, 170, H - 58, data, flash_state, size=24)

        draw_warning_panel(surface, fonts, W // 2 - 100, H - 35, 200, 30, data)
        draw_page_dots(surface, W // 2, H - 10, page_total, page_idx)


# ============================================================
# SCREEN 3: DRAG / ACCELERATION
# ============================================================

class DragScreen:
    NAME = "Drag"
    DESC = "Giant gear + speed, zero clutter"

    def __init__(self):
        self.flash_counter = 0

    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        self.flash_counter += 1
        flash_state = (self.flash_counter // 4) % 2 == 0
        rpm, speed = data['rpm'], data['speed']
        gear = get_gear_display(data)

        surface.fill(config.color('bg'))

        # ── Thick shift lights ──
        draw_shift_lights(surface, 6, 4, W - 12, 52, rpm, flash_state)

        # ── MASSIVE gear - left of center ──
        draw_text(surface, fonts, str(gear), W // 3, H // 2,
                  size=240, color=config.color('gear_yellow'), bold=True, anchor='center')

        # ── Big speed - right side ──
        draw_text(surface, fonts, f"{convert_speed(speed)}", W * 3 // 4, H // 2 - 20,
                  size=100, color=config.color('speed_white'), bold=True, anchor='center')
        draw_text(surface, fonts, speed_label(), W * 3 // 4, H // 2 + 40,
                  size=20, color=config.color('text_dim'), anchor='center')

        # ── RPM bar at the bottom ──
        draw_rpm_bar(surface, 12, H - 60, W - 24, 32, rpm)
        draw_text(surface, fonts, f"{rpm}", W // 2, H - 22,
                  size=14, color=config.color('text_dim'), anchor='midtop')

        draw_page_dots(surface, W // 2, H - 10, page_total, page_idx)


# ============================================================
# SCREEN 4: DRIVER STRIP (everything at a glance, horizontal)
# ============================================================

class DriverStripScreen:
    NAME = "Strip"
    DESC = "All key info in horizontal strips"

    def __init__(self):
        self.flash_counter = 0

    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        self.flash_counter += 1
        flash_state = (self.flash_counter // 4) % 2 == 0
        rpm, speed = data['rpm'], data['speed']
        gear = get_gear_display(data)

        surface.fill(config.color('bg'))
        draw_shift_lights(surface, 8, 4, W - 16, 32, rpm, flash_state)

        # Row 1: RPM bar full width
        draw_rpm_bar(surface, 12, 44, W - 24, 50, rpm)

        # Row 2: Gear | Speed | RPM number
        row2_y = 108
        # Gear
        draw_text(surface, fonts, str(gear), 60, row2_y + 40,
                  size=80, color=config.color('gear_yellow'), bold=True, anchor='center')
        # Speed
        draw_text(surface, fonts, f"{convert_speed(speed)}", W // 2, row2_y + 10,
                  size=64, color=config.color('speed_white'), bold=True, anchor='midtop')
        draw_text(surface, fonts, speed_label(), W // 2, row2_y + 75,
                  size=14, color=config.color('text_dim'), anchor='midtop')
        # RPM
        draw_text(surface, fonts, f"{rpm}", W - 100, row2_y + 20,
                  size=42, color=rpm_color(rpm), bold=True, anchor='midtop')
        draw_text(surface, fonts, "RPM", W - 100, row2_y + 65,
                  size=14, color=config.color('text_dim'), anchor='midtop')

        # Row 3: Throttle bar | Brake bar (horizontal)
        row3_y = 210
        # Throttle
        draw_text(surface, fonts, f"THR {data['throttle']}%", 20, row3_y,
                  size=14, color=config.color('text_label'))
        bar_x, bar_w = 120, W - 160
        draw_rounded_rect(surface, (bar_x, row3_y, bar_w, 22), config.color('bar_bg'), radius=4)
        tw = int(bar_w * data['throttle'] / 100)
        if tw > 0:
            draw_rounded_rect(surface, (bar_x, row3_y, tw, 22),
                             config.color('throttle_green'), radius=4)
        # Brake
        row3b_y = row3_y + 32
        draw_text(surface, fonts, f"BRK {data['brake']}%", 20, row3b_y,
                  size=14, color=config.color('text_label'))
        draw_rounded_rect(surface, (bar_x, row3b_y, bar_w, 22), config.color('bar_bg'), radius=4)
        bw = int(bar_w * data['brake'] / 100)
        if bw > 0:
            draw_rounded_rect(surface, (bar_x, row3b_y, bw, 22),
                             config.color('brake_red'), radius=4)

        # Row 4: Temps
        row4_y = 290
        pygame.draw.line(surface, config.color('panel_border'), (20, row4_y), (W - 20, row4_y), 1)
        draw_clt(surface, fonts, 30, row4_y + 8, data, flash_state, size=36)
        draw_oil(surface, fonts, 260, row4_y + 8, data, flash_state, size=36)

        # GPS sats
        sats = data.get('gps_satellites', 0)
        sat_color = config.color('best_green') if sats >= 6 else config.color('rpm_yellow') if sats >= 3 else config.color('warning_red')
        draw_text(surface, fonts, f"GPS: {sats} sats", W - 140, row4_y + 12,
                  size=16, color=sat_color)

        draw_warning_panel(surface, fonts, W // 2 - 100, H - 40, 200, 30, data)
        draw_page_dots(surface, W // 2, H - 10, page_total, page_idx)


# ============================================================
# SCREEN 5: GPS / MAP INFO
# ============================================================

class GPSScreen:
    NAME = "GPS"
    DESC = "GPS coordinates, satellites, track map"

    def __init__(self):
        self.trail = deque(maxlen=2000)   # GPS position history (~80s at 25Hz)
        self.start_pos = None             # First valid GPS position (never overwritten)
        self.flash_counter = 0
        self.last_lat = 0.0
        self.last_lon = 0.0
        self.tiles = None                 # TileCache, made on first draw (needs config)
        self._shade = None
        self._base_buf = None             # north-up tiles around the cache anchor
        self._map_cache = None            # turned/scaled map image and what it was built for
        self.map_rebuilds = 0
        self._zoom = None                 # shown zoom (eases toward _zoom_target)
        self._zoom_target = None
        self._angle = 0.0                 # shown map rotation, degrees CCW
        self._view_t = 0.0
        self.heading = None               # course over ground, degrees from north
        self._hdg_anchor = None

    HEADING_STEP_M = 3.0      # recompute heading after moving this far (GPS noise at a standstill)

    def update(self, data):
        """Record GPS trail and track heading. Called every frame regardless of active screen."""
        lat = data.get('lat', 0.0)
        lon = data.get('lon', 0.0)
        if lat != 0.0 and lon != 0.0:
            if self.start_pos is None:
                self.start_pos = (lat, lon)
            if lat != self.last_lat or lon != self.last_lon:
                self.trail.append((lat, lon))
                self.last_lat = lat
                self.last_lon = lon
                self._update_heading(lat, lon)

    def _update_heading(self, lat, lon):
        """Course over ground from successive fixes (the logger sends no heading), smoothed."""
        if self._hdg_anchor is None:
            self._hdg_anchor = (lat, lon)
            return
        a_lat, a_lon = self._hdg_anchor
        north_m = (lat - a_lat) * 111320.0
        east_m = (lon - a_lon) * 111320.0 * math.cos(math.radians(lat))
        if math.hypot(north_m, east_m) < self.HEADING_STEP_M:
            return
        self._hdg_anchor = (lat, lon)
        new = math.degrees(math.atan2(east_m, north_m)) % 360.0
        if self.heading is None:
            self.heading = new
        else:
            diff = (new - self.heading + 540.0) % 360.0 - 180.0   # shortest way round
            self.heading = (self.heading + 0.5 * diff) % 360.0

    def _tile_cache(self):
        """The map tile cache per config['map'], or None with the map turned off."""
        mc = config.get('map')
        if not mc.get('enabled', True):
            return None
        imagery = mc.get('imagery', 'usgs')
        online = bool(mc.get('online', True))
        if self.tiles is None:
            root = mc.get('cache_dir') or 'map_tiles'
            if not os.path.isabs(root):
                root = os.path.join(os.path.dirname(os.path.abspath(__file__)), root)
            self.tiles = TileCache(root, imagery, online)
        else:
            self.tiles.configure(imagery, online)
        return self.tiles

    MAP_MARGIN = 70           # px of slack around the panel in the cached map image
    ZOOM_STEP = 0.25          # target zoom moves in these steps (hysteresis), then eases there
    ZOOM_EASE = 2.5           # 1/s: how fast the shown zoom closes on the target
    TURN_STEP = 3.0           # degrees the heading must change before the map image is turned again

    def _build_base(self, tiles, z, anchor, side):
        """North-up tiles + shade at whole zoom z, anchor (world px at z) at the centre.
        Returns (surface, tiles_missing)."""
        buf = self._base_buf
        if buf is None or buf.get_width() != side:
            buf = self._base_buf = pygame.Surface((side, side))
        buf.fill(config.color('panel'))
        org_x = anchor[0] - side / 2
        org_y = anchor[1] - side / 2
        drawn = missing = 0
        for ty in range(int(math.floor(org_y / TILE)), int(math.floor((org_y + side) / TILE)) + 1):
            for tx in range(int(math.floor(org_x / TILE)), int(math.floor((org_x + side) / TILE)) + 1):
                img = tiles.get(z, tx, ty)
                if img is None:
                    missing += 1
                    continue
                buf.blit(img, (int(round(tx * TILE - org_x)), int(round(ty * TILE - org_y))))
                drawn += 1
        if drawn:
            if self._shade is None or self._shade.get_width() != side:
                self._shade = pygame.Surface((side, side), pygame.SRCALPHA)
                self._shade.fill((0, 0, 0, 80))
            buf.blit(self._shade, (0, 0))
        return (buf if drawn else None), missing

    def _view(self, lat, lon, trail_list, heading_up, max_zoom, inner, fixed_zoom=None):
        """Shown zoom (eased, fractional) and map angle (stepped) for this frame.
        fixed_zoom: a constant level from Settings > Map > Map Zoom, or None to fit the trail."""
        now = time.monotonic()
        dt = min(0.25, now - self._view_t) if self._view_t else 0.0
        self._view_t = now

        if fixed_zoom is not None:
            # Constant zoom: ease to it (only moves when the setting is changed)
            self._zoom_target = max(2.0, min(float(fixed_zoom), 19.0))   # max_zoom is for auto only
        else:
            # Auto: fit the farthest trail point from the car inside the panel
            c_x0, c_y0 = world_px(lat, lon, 0)
            pts = trail_list + ([self.start_pos] if self.start_pos is not None else [])
            reach = 0.0
            for la, lo in pts:
                wx, wy = world_px(la, lo, 0)
                dx, dy = abs(wx - c_x0), abs(wy - c_y0)
                # rotating map: any direction can face any edge, so use the true distance
                reach = max(reach, math.hypot(dx, dy) if heading_up else max(dx * inner.h / inner.w, dy))
            half = inner.h / 2 - 24
            want = math.log2(half / reach) if reach > 1e-12 else 17.0
            want = max(2.0, min(want, float(max_zoom)))
            if self._zoom_target is None or abs(want - self._zoom_target) > self.ZOOM_STEP:
                self._zoom_target = min(float(max_zoom), round(want / self.ZOOM_STEP) * self.ZOOM_STEP)
        if self._zoom is None:
            self._zoom = self._zoom_target
        else:
            self._zoom += (self._zoom_target - self._zoom) * min(1.0, dt * self.ZOOM_EASE)
            if abs(self._zoom_target - self._zoom) < 0.005:
                self._zoom = self._zoom_target

        target_angle = (self.heading or 0.0) if heading_up else 0.0
        diff = (target_angle - self._angle + 540.0) % 360.0 - 180.0
        if abs(diff) >= self.TURN_STEP or (not heading_up and self._angle != 0.0):
            self._angle = target_angle % 360.0
        return self._zoom, self._angle

    def _draw_map(self, surface, fonts, lat, lon, rect):
        """Map panel centred on the car: hybrid satellite/streets tiles (when on), GPS trail,
        start marker and a car arrow. Orientation per config map.orientation: 'north' keeps
        north up, 'heading' turns the map so the direction of travel is up.

        The tiles are drawn once, north-up at a whole zoom, around an anchor point; the turned
        and scaled copy of that is cached and only rebuilt when the map turns TURN_STEP degrees,
        the zoom moves, the car nears the edge of the image, or new tiles come in. Each frame
        just shifts the cached image and draws the trail lines on top."""
        map_x, map_y, map_w, map_h = rect
        tiles = self._tile_cache()
        mc = config.get('map')
        max_zoom = int(mc.get('max_zoom') or 18)
        heading_up = mc.get('orientation', 'north') == 'heading'
        has_fix = lat != 0.0 and lon != 0.0
        trail_list = list(self.trail)
        if not has_fix and trail_list:
            lat, lon = trail_list[-1]
        if not has_fix and not trail_list:
            draw_text(surface, fonts, "WAITING FOR GPS...", map_x + map_w // 2, map_y + map_h // 2,
                      size=16, color=config.color('text_dim'), anchor='center')
            return

        inner = pygame.Rect(map_x + 1, map_y + 1, map_w - 2, map_h - 2)
        zoom_cfg = mc.get('zoom', 'auto')
        fixed = None if str(zoom_cfg).lower() == 'auto' else zoom_cfg
        try:
            fixed = None if fixed is None else float(fixed)
        except (TypeError, ValueError):
            fixed = None
        zoom, angle = self._view(lat, lon, trail_list, heading_up, max_zoom, inner, fixed)
        z = int(math.floor(zoom + 1e-9))
        s = 2.0 ** (zoom - z)                       # 1 <= s < 2: scale of z tiles on screen
        car = world_px(lat, lon, z)
        cx, cy = inner.center

        old_clip = surface.get_clip()
        surface.set_clip(inner)
        on_map = False
        missing = 0
        c = None
        if tiles is not None:
            tiles.poll()
            need_px = math.hypot(inner.w, inner.h) + 2 * self.MAP_MARGIN   # covers any rotation
            c = self._map_cache

            def off_px():
                return math.hypot((c['anchor'][0] - car[0]) * s, (c['anchor'][1] - car[1]) * s)

            if (c is None or c['z'] != z or c['imagery'] != tiles.imagery
                    or c['side'] * s < need_px - 2 * self.MAP_MARGIN * 0.2
                    or off_px() > self.MAP_MARGIN * 0.8
                    or (c['missing'] and tiles.version != c['version']
                        and time.monotonic() - c['t'] > 0.25)):
                # 1. north-up tiles at whole zoom z, only as big as the screen needs at this scale
                side = int(math.ceil(need_px / s)) + 2
                base, n_missing = self._build_base(tiles, z, car, side)
                c = self._map_cache = {'z': z, 'imagery': tiles.imagery, 'version': tiles.version,
                                       'missing': n_missing, 't': time.monotonic(), 'anchor': car,
                                       'side': side, 'base': base, 's': None, 'scaled': None,
                                       'angle': None, 'img': None}
            if c['s'] is None or abs(s / c['s'] - 1.0) > 0.02:
                # 2. smooth-scale once per 2 % of zoom (the shown zoom snaps to c['s'])
                b = c['base']
                if b is None or s == 1.0:
                    c['scaled'] = b
                else:
                    c['scaled'] = pygame.transform.smoothscale(
                        b, (int(round(c['side'] * s)), int(round(c['side'] * s))))
                c['s'] = s
                c['angle'] = None
            if c['angle'] != angle:
                # 3. turn (cheap nearest-pixel rotate of the already-scaled image)
                sc = c['scaled']
                c['img'] = sc if (sc is None or angle == 0.0) else pygame.transform.rotate(sc, angle)
                c['angle'] = angle
                self.map_rebuilds += 1
            s = c['s']
            missing = c['missing']

        ca, sa = math.cos(math.radians(angle)), math.sin(math.radians(angle))

        def to_screen(wx, wy):
            """World px at zoom z -> screen, around the car (pygame rotate is CCW, y down)."""
            dx, dy = (wx - car[0]) * s, (wy - car[1]) * s
            return cx + dx * ca + dy * sa, cy - dx * sa + dy * ca

        if c is not None and c['img'] is not None:
            ax, ay = to_screen(*c['anchor'])
            surface.blit(c['img'], c['img'].get_rect(center=(int(round(ax)), int(round(ay)))))
            on_map = True

        # Trail, dim to bright; dark under-stroke when it sits on imagery
        n = len(trail_list)
        pts_px = [to_screen(*world_px(la, lo, z)) for la, lo in trail_list]
        for i in range(1, n):
            t = i / n
            thickness = 1 if t < 0.5 else 2
            if on_map:
                pygame.draw.line(surface, (0, 0, 0), pts_px[i - 1], pts_px[i], thickness + 2)
                color = (int(80 + 100 * t), int(160 + 70 * t), 255)
            else:
                color = (int(20 + 40 * t), int(40 + 120 * t), int(80 + 175 * t))
            pygame.draw.line(surface, color, pts_px[i - 1], pts_px[i], thickness)

        if self.start_pos is not None:
            sx, sy = to_screen(*world_px(self.start_pos[0], self.start_pos[1], z))
            if on_map:
                pygame.draw.circle(surface, (0, 0, 0), (int(sx), int(sy)), 6)
            pygame.draw.circle(surface, config.color('best_green'), (int(sx), int(sy)), 4)

        # Car: arrow along the direction of travel (dot until there is a heading)
        if self.heading is None:
            pygame.draw.circle(surface, (0, 60, 130), (cx, cy), 10)
            pygame.draw.circle(surface, (0, 150, 255), (cx, cy), 6)
            pygame.draw.circle(surface, (200, 230, 255), (cx, cy), 3)
        else:
            a = math.radians(self.heading - angle)       # screen angle, clockwise from up
            def pt(r, da):
                return (cx + r * math.sin(a + da), cy - r * math.cos(a + da))
            arrow = [pt(13, 0.0), pt(10, math.radians(140)), pt(4, math.pi), pt(10, math.radians(-140))]
            pygame.draw.polygon(surface, (0, 40, 90), [pt(16, 0.0), pt(13, math.radians(140)),
                                                       pt(6, math.pi), pt(13, math.radians(-140))])
            pygame.draw.polygon(surface, (0, 150, 255), arrow)
            pygame.draw.polygon(surface, (200, 230, 255), arrow, 1)

        surface.set_clip(old_clip)
        pygame.draw.rect(surface, config.color('panel_border'),
                         (map_x, map_y, map_w, map_h), 1, border_radius=8)

        # Compass: N arrow in the top-right corner, turned with the map
        nx, ny = map_x + map_w - 30, map_y + 30
        label = config.color('text') if on_map else config.color('text_dim')
        b = math.radians(-angle)
        tip = (nx + 11 * math.sin(b), ny - 11 * math.cos(b))
        tail = (nx - 7 * math.sin(b), ny + 7 * math.cos(b))
        pygame.draw.line(surface, label, tail, tip, 2)
        draw_text(surface, fonts, "N", int(nx + 19 * math.sin(b)), int(ny - 19 * math.cos(b)),
                  size=11, color=label, bold=True, anchor='center')

        if tiles is not None:
            if on_map:
                draw_text(surface, fonts, tiles.credit, map_x + 8, map_y + map_h - 16,
                          size=11, color=config.color('text'))
            if missing:
                state = "MAP OFFLINE" if (tiles.offline() or not tiles.online) else "MAP LOADING"
                draw_text(surface, fonts, state, map_x + 8, map_y + 8,
                          size=11, color=config.color('text_dim'))
        if n < 2:
            draw_text(surface, fonts, "BUILDING TRAIL...", map_x + map_w // 2, map_y + 16,
                      size=12, color=config.color('text'), anchor='center')

    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        self.flash_counter += 1
        flash_state = (self.flash_counter // 4) % 2 == 0

        surface.fill(config.color('bg'))
        draw_shift_lights(surface, 8, 4, W - 16, 28, data['rpm'], flash_state)

        lat = data.get('lat', 0.0)
        lon = data.get('lon', 0.0)

        # ── Left column: text info ──
        info_w = 240
        y = 42
        draw_text(surface, fonts, "LAT", 20, y, size=11, color=config.color('text_label'))
        draw_text(surface, fonts, f"{lat:.6f}", 20, y + 14, size=22,
                  color=config.color('text'), bold=True)
        y += 48
        draw_text(surface, fonts, "LON", 20, y, size=11, color=config.color('text_label'))
        draw_text(surface, fonts, f"{lon:.6f}", 20, y + 14, size=22,
                  color=config.color('text'), bold=True)

        y += 52
        sats = data.get('gps_satellites', 0)
        fix = sats >= 3
        sat_color = config.color('best_green') if sats >= 6 else (
            config.color('rpm_yellow') if fix else config.color('warning_red'))
        draw_text(surface, fonts, "SATS", 20, y, size=11, color=config.color('text_label'))
        draw_text(surface, fonts, str(sats), 20, y + 14, size=36,
                  color=sat_color, bold=True)
        draw_text(surface, fonts, "FIX" if fix else "NO FIX", 80, y + 20,
                  size=14, color=sat_color, bold=True)

        y += 60
        gps_spd = data.get('gps_speed', 0)
        draw_text(surface, fonts, "GPS SPD", 20, y, size=11, color=config.color('text_label'))
        draw_text(surface, fonts, f"{convert_speed(int(gps_spd))} {speed_label()}", 20, y + 14,
                  size=22, color=config.color('accent'), bold=True)

        y += 44
        draw_text(surface, fonts, "WHEEL SPD", 20, y, size=11, color=config.color('text_label'))
        draw_text(surface, fonts, f"{convert_speed(data['speed'])} {speed_label()}", 20, y + 14,
                  size=22, color=config.color('speed_white'), bold=True)

        y += 44
        gear = get_gear_display(data)
        draw_text(surface, fonts, "GEAR", 20, y, size=11, color=config.color('text_label'))
        draw_text(surface, fonts, gear, 20, y + 14, size=36,
                  color=config.color('gear_yellow'), bold=True)

        y += 52
        trail_len = len(self.trail)
        draw_text(surface, fonts, f"TRAIL: {trail_len} pts", 20, y,
                  size=11, color=config.color('text_dim'))

        # ── Right side: Mini Map ──
        map_x = info_w + 10
        map_y = 38
        map_w = W - map_x - 12
        map_h = H - map_y - 20

        # Map background
        draw_rounded_rect(surface, (map_x, map_y, map_w, map_h),
                         config.color('panel'), radius=8)
        pygame.draw.rect(surface, config.color('panel_border'),
                        (map_x, map_y, map_w, map_h), 1, border_radius=8)

        self._draw_map(surface, fonts, lat, lon, (map_x, map_y, map_w, map_h))

        draw_page_dots(surface, W // 2, H - 10, page_total, page_idx)


# ============================================================
# SCREEN 6: DIAGNOSTICS
# ============================================================

class DiagnosticScreen:
    NAME = "Diagnostics"
    DESC = "All sensor values in a grid"

    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        surface.fill(config.color('bg'))

        draw_text(surface, fonts, "DIAGNOSTICS", W // 2, 20,
                  size=20, color=config.color('text_dim'), bold=True, anchor='midtop')
        pygame.draw.line(surface, config.color('panel_border'), (40, 50), (W - 40, 50), 1)

        signals = [
            ("RPM",       f"{data['rpm']}",               rpm_color(data['rpm'])),
            ("SPEED",     f"{convert_speed(data['speed'])} {speed_label()}", config.color('speed_white')),
            ("THROTTLE",  f"{data['throttle']}%",          config.color('throttle_green')),
            ("BRAKE",     f"{data['brake']}%",             config.color('brake_red')),
            ("COOLANT",   f"{convert_temp(data['coolant_temp'])}{temp_label()}", config.color('clt_blue')),
            ("OIL PRESS", f"{convert_pressure(data['oil_pressure'])} {pressure_label()}", config.color('text')),
            ("GPS SATS",  f"{data.get('gps_satellites', 0)}", config.color('accent')),
            ("LAT",       f"{data.get('lat', 0):.4f}",    config.color('text')),
            ("LON",       f"{data.get('lon', 0):.4f}",    config.color('text')),
        ]

        col_w = W // 3
        for i, (label, value, color) in enumerate(signals):
            col, row = i % 3, i // 3
            x, y = 40 + col * col_w, 70 + row * 85
            draw_rounded_rect(surface, (x, y, col_w - 20, 65), config.color('panel'), radius=6)
            pygame.draw.rect(surface, config.color('panel_border'),
                           (x, y, col_w - 20, 65), 1, border_radius=6)
            draw_text(surface, fonts, label, x + 12, y + 8, size=12, color=config.color('text_label'))
            draw_text(surface, fonts, value, x + 12, y + 28, size=28, color=color, bold=True)

        y_info = 340
        pygame.draw.line(surface, config.color('panel_border'), (40, y_info), (W - 40, y_info), 1)
        draw_text(surface, fonts, f"Driver: {config.get('driver','name')}  |  "
                  f"Event: {config.get('driver','event')}",
                  40, y_info + 10, size=16, color=config.color('text'))

        ts = data.get('timestamp', 0)
        if ts > 0:
            age_ms = int((time.time() - ts) * 1000)
            draw_text(surface, fonts, f"Data age: {age_ms}ms", 40, y_info + 32,
                      size=14, color=config.color('text_dim'))

        draw_page_dots(surface, W // 2, H - 10, page_total, page_idx)


# ============================================================
# SCREEN 7: WARNINGS ONLY (big text, high visibility)
# ============================================================

class WarningScreen:
    NAME = "Warnings"
    DESC = "Big full-screen warning display"

    def __init__(self):
        self.flash_counter = 0

    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        self.flash_counter += 1
        flash_state = (self.flash_counter // 4) % 2 == 0

        surface.fill(config.color('bg'))
        draw_shift_lights(surface, 8, 4, W - 16, 28, data['rpm'], flash_state)

        warnings_cfg = config['warnings']
        alerts = []

        temp = data['coolant_temp']
        oil = data['oil_pressure']

        if temp >= warnings_cfg['coolant_critical']:
            alerts.append(('CLT CRITICAL', f"{convert_temp(temp)}{temp_label()}",
                          config.color('warning_red'), True))
        elif temp >= warnings_cfg['coolant_high']:
            alerts.append(('CLT HIGH', f"{convert_temp(temp)}{temp_label()}",
                          config.color('rpm_yellow'), False))

        if oil <= warnings_cfg['oil_critical']:
            alerts.append(('OIL CRITICAL', f"{convert_pressure(oil)} {pressure_label()}",
                          config.color('warning_red'), True))
        elif oil <= warnings_cfg['oil_low']:
            alerts.append(('OIL LOW', f"{convert_pressure(oil)} {pressure_label()}",
                          config.color('rpm_yellow'), False))

        if not alerts:
            # All good
            draw_text(surface, fonts, "ALL SYSTEMS OK", W // 2, H // 2 - 30,
                      size=48, color=config.color('best_green'), bold=True, anchor='center')
            draw_text(surface, fonts, f"CLT: {convert_temp(temp)}{temp_label()}   "
                      f"OIL: {convert_pressure(oil)} {pressure_label()}",
                      W // 2, H // 2 + 30, size=24, color=config.color('text'), anchor='center')
        else:
            # Show warnings big
            y_start = 60
            h_per = min(160, (H - 80) // len(alerts))
            for i, (title, value, color, critical) in enumerate(alerts):
                y = y_start + i * h_per
                bg_color = (color[0]//4, color[1]//4, color[2]//4)
                if critical and flash_state:
                    bg_color = (color[0]//2, color[1]//2, color[2]//2)
                draw_rounded_rect(surface, (20, y, W - 40, h_per - 10), bg_color, radius=10)
                draw_text(surface, fonts, title, W // 2, y + 20,
                          size=36, color=color, bold=True, anchor='midtop')
                draw_text(surface, fonts, value, W // 2, y + 65,
                          size=48, color=color, bold=True, anchor='midtop')

        draw_page_dots(surface, W // 2, H - 10, page_total, page_idx)


# ============================================================
# SCREEN 8: C4 CORVETTE DIGITAL DASH
# Inspired by the 1984-89 C4 Corvette LCD instrument cluster.
# Speedo: convex upward-sloping bar graph (left panel)
# Tach: parabolic curve opening right, cut off (right panel)
# Center: amber digital readouts for temps/info
# ============================================================

class C4CorvetteScreen:
    NAME = "C4 Corvette"
    DESC = "80s digital dash tribute"

    C4_GREEN     = (0, 200, 60)
    C4_GREEN_DIM = (0, 40, 12)
    C4_YELLOW    = (200, 200, 0)
    C4_YELLOW_DIM = (50, 50, 0)
    C4_RED       = (200, 0, 0)
    C4_RED_DIM   = (50, 0, 0)
    C4_AMBER     = (255, 140, 0)    # neon orange
    C4_AMBER_DIM = (70, 35, 0)
    C4_BG        = (0, 0, 0)
    C4_CENTER_BG = (48, 48, 48)   # lighter gray for center panel
    C4_CENTER_BD = (65, 65, 65)

    def __init__(self):
        self.flash_counter = 0

    def _speedo_curve(self, t, ox, oy, w, h):
        """Speedometer: convex upward-sloping sweep (no curve-back).
        Starts bottom-left, sweeps up-right with a leftward bulge."""
        y = oy + h * (1.0 - t)
        x = ox + w * (t ** 1.6)
        bulge = math.sin(t * math.pi) * w * 0.35
        x -= bulge
        return int(x), int(y)

    def _tach_curve(self, t, ox, oy, w, h):
        """Tachometer: MIRRORED — sweeps up from bottom-LEFT, up-right,
        then curves BACK DOWN to the right at the top.
        Like the speedo mirror: starts left, goes right, arcs back down."""
        # X moves rightward as t increases (mirror of speedo)
        x = ox + w * (t ** 1.6)
        bulge = math.sin(t * math.pi) * w * 0.30
        x += bulge  # bulge rightward (opposite of speedo)
        # Y: inverted parabola — goes up then comes back down
        peak = 0.55
        if t <= peak:
            frac = t / peak
            y_norm = frac
        else:
            frac = (t - peak) / (1.0 - peak)
            y_norm = 1.0 - frac * 0.6
        y = oy + h * (1.0 - y_norm)
        return int(x), int(y)

    def _draw_c4_bar_gauge(self, surface, fonts, curve_func,
                           ox, oy, w, h, value, max_val,
                           segments=55, bar_len=22, labels=None,
                           label_side='left'):
        """Draw C4-style segmented bar gauge along a curve path."""
        for i in range(segments):
            t = i / segments
            seg_frac = (i + 0.5) / segments
            cx, cy = curve_func(t, ox, oy, w, h)

            t2 = min(1.0, (i + 1) / segments)
            cx2, cy2 = curve_func(t2, ox, oy, w, h)
            dx, dy = cx2 - cx, cy2 - cy
            length = max(1, math.sqrt(dx*dx + dy*dy))
            nx, ny = -dy / length, dx / length

            if seg_frac < 0.70:
                lit = self.C4_GREEN; dim = self.C4_GREEN_DIM
            elif seg_frac < 0.88:
                lit = self.C4_YELLOW; dim = self.C4_YELLOW_DIM
            else:
                lit = self.C4_RED; dim = self.C4_RED_DIM

            is_lit = (value / max(max_val, 1)) >= t
            color = lit if is_lit else dim

            half = bar_len // 2
            x1 = int(cx - nx * half)
            y1 = int(cy - ny * half)
            x2 = int(cx + nx * half)
            y2 = int(cy + ny * half)
            pygame.draw.line(surface, color, (x1, y1), (x2, y2), 3)

        if labels:
            for val, text in labels:
                t = val / max(max_val, 1)
                if t > 1:
                    continue
                cx, cy = curve_func(t, ox, oy, w, h)
                t2 = min(1.0, t + 0.02)
                t0 = max(0.0, t - 0.02)
                cx2, cy2 = curve_func(t2, ox, oy, w, h)
                cx0, cy0 = curve_func(t0, ox, oy, w, h)
                ddx, ddy = cx2 - cx0, cy2 - cy0
                ln = max(1, math.sqrt(ddx*ddx + ddy*ddy))
                nnx, nny = -ddy / ln, ddx / ln
                offset = 20 if label_side == 'left' else -20
                lx = int(cx + nnx * offset)
                ly = int(cy + nny * offset)
                font = fonts.get(12)
                rendered = font.render(str(text), True, self.C4_AMBER)
                rect = rendered.get_rect(center=(lx, ly))
                surface.blit(rendered, rect)

    def _draw_turn_signal(self, surface, cx, cy, direction, lit=False):
        """Draw a C4-style turn signal arrow. direction: 'left' or 'right'."""
        color = self.C4_GREEN if lit else self.C4_GREEN_DIM
        if direction == 'left':
            pts = [(cx + 20, cy - 12), (cx - 12, cy), (cx + 20, cy + 12)]
        else:
            pts = [(cx - 20, cy - 12), (cx + 12, cy), (cx - 20, cy + 12)]
        pygame.draw.polygon(surface, color, pts)

    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        self.flash_counter += 1
        flash_state = (self.flash_counter // 4) % 2 == 0
        rpm, speed = data['rpm'], data['speed']
        gear = get_gear_display(data)
        temp = data['coolant_temp']
        oil = data['oil_pressure']
        e = config['engine']

        surface.fill(self.C4_BG)

        # ── LEFT PANEL: SPEEDOMETER ──
        panel_w = 245
        pygame.draw.rect(surface, (10, 10, 10), (4, 4, panel_w, H - 8), border_radius=6)
        pygame.draw.rect(surface, (28, 28, 28), (4, 4, panel_w, H - 8), 1, border_radius=6)

        max_spd = 120
        spd_labels = [(v, str(v)) for v in range(0, max_spd + 1, 20)]
        self._draw_c4_bar_gauge(surface, fonts, self._speedo_curve,
                                14, 20, 155, H - 105,
                                min(speed, max_spd), max_spd,
                                segments=80, bar_len=24,
                                labels=spd_labels, label_side='left')

        # Digital speed at bottom
        disp_speed = convert_speed(speed)
        draw_text(surface, fonts, f"{disp_speed}", panel_w // 2 + 10, H - 58,
                  size=52, color=self.C4_AMBER, bold=True, anchor='center')
        draw_text(surface, fonts, speed_label(), panel_w // 2 + 10, H - 28,
                  size=14, color=self.C4_AMBER_DIM, anchor='center')

        # ── RIGHT PANEL: TACHOMETER (mirrored, curves back down at top) ──
        right_x = W - panel_w - 4
        pygame.draw.rect(surface, (10, 10, 10), (right_x, 4, panel_w, H - 8), border_radius=6)
        pygame.draw.rect(surface, (28, 28, 28), (right_x, 4, panel_w, H - 8), 1, border_radius=6)

        rpm_max_disp = e['max_rpm']
        rpm_labels = [(v, str(v // 100)) for v in range(0, rpm_max_disp + 1, 1000)]
        self._draw_c4_bar_gauge(surface, fonts, self._tach_curve,
                                right_x + 20, 20, 190, H - 105,
                                min(rpm, rpm_max_disp), rpm_max_disp,
                                segments=80, bar_len=26,
                                labels=rpm_labels, label_side='left')

        # Upshift arrow — upper LEFT corner of tach panel
        if rpm >= e['shift_rpm']:
            arrow_color = self.C4_RED if flash_state else self.C4_YELLOW
            ay = 22
            ac = right_x + 22
            pygame.draw.polygon(surface, arrow_color, [
                (ac, ay - 12), (ac - 9, ay + 2), (ac + 9, ay + 2)])
            pygame.draw.rect(surface, arrow_color, (ac - 3, ay + 2, 6, 8))

        # Digital RPM (hundreds like real C4)
        rpm_color = self.C4_RED if rpm >= e['redline_rpm'] else self.C4_AMBER
        draw_text(surface, fonts, f"{rpm // 100}", right_x + panel_w // 2, H - 58,
                  size=42, color=rpm_color, bold=True, anchor='center')
        draw_text(surface, fonts, "RPM/100", right_x + panel_w // 2, H - 28,
                  size=12, color=self.C4_AMBER_DIM, anchor='center')

        # ── CENTER PANEL (lighter gray like real C4) ──
        cx = W // 2
        center_l = panel_w + 10
        center_r = right_x - 6
        center_w = center_r - center_l
        # Lighter gray fill
        pygame.draw.rect(surface, self.C4_CENTER_BG,
                        (center_l, 4, center_w, H - 8), border_radius=4)
        pygame.draw.rect(surface, self.C4_CENTER_BD,
                        (center_l, 4, center_w, H - 8), 1, border_radius=4)

        # ── Info packed tighter at the top ──
        # Orange box around oil + coolant data
        row1_y = 18
        half_cw = center_w // 2
        oil_cx = center_l + half_cw // 2 + 4
        clt_cx = center_l + half_cw + half_cw // 2 - 4

        # Orange border box around the top readouts
        box_pad = 6
        box_top = row1_y - box_pad
        box_bot = row1_y + 56
        pygame.draw.rect(surface, self.C4_AMBER,
                        (center_l + 6, box_top, center_w - 12, box_bot - box_top), 1, border_radius=3)

        draw_text(surface, fonts, "OIL PRESS", oil_cx, row1_y, size=10,
                  color=self.C4_AMBER_DIM, anchor='center')
        oil_color = self.C4_RED if oil <= config['warnings']['oil_critical'] and flash_state else self.C4_AMBER
        draw_text(surface, fonts, f"{convert_pressure(oil)}", oil_cx, row1_y + 18,
                  size=28, color=oil_color, bold=True, anchor='center')
        draw_text(surface, fonts, pressure_label().upper(), oil_cx, row1_y + 44,
                  size=9, color=self.C4_AMBER_DIM, anchor='center')

        draw_text(surface, fonts, "COOLANT TEMP", clt_cx, row1_y, size=10,
                  color=self.C4_AMBER_DIM, anchor='center')
        clt_color = self.C4_RED if temp >= config['warnings']['coolant_high'] and flash_state else self.C4_AMBER
        draw_text(surface, fonts, f"{convert_temp(temp)}", clt_cx, row1_y + 18,
                  size=28, color=clt_color, bold=True, anchor='center')
        draw_text(surface, fonts, temp_label().upper(), clt_cx, row1_y + 44,
                  size=9, color=self.C4_AMBER_DIM, anchor='center')

        # Divider line
        div_y = row1_y + 60
        pygame.draw.line(surface, self.C4_CENTER_BD,
                        (center_l + 8, div_y), (center_r - 8, div_y), 1)

        # Row 2: Gear, Throttle, Brake packed in a row
        row2_y = div_y + 8
        draw_text(surface, fonts, "GEAR", cx, row2_y, size=9,
                  color=self.C4_AMBER_DIM, anchor='center')
        draw_text(surface, fonts, str(gear), cx, row2_y + 16,
                  size=40, color=self.C4_AMBER, bold=True, anchor='center')

        thr_x = center_l + 20
        brk_x = center_r - 20
        draw_text(surface, fonts, "THR", thr_x, row2_y + 6, size=9,
                  color=self.C4_AMBER_DIM, anchor='center')
        draw_text(surface, fonts, f"{data['throttle']}%", thr_x, row2_y + 22,
                  size=18, color=self.C4_GREEN, bold=True, anchor='center')
        draw_text(surface, fonts, "BRK", brk_x, row2_y + 6, size=9,
                  color=self.C4_AMBER_DIM, anchor='center')
        draw_text(surface, fonts, f"{data['brake']}%", brk_x, row2_y + 22,
                  size=18, color=self.C4_RED, bold=True, anchor='center')

        # Divider line
        div2_y = row2_y + 52
        pygame.draw.line(surface, self.C4_CENTER_BD,
                        (center_l + 8, div2_y), (center_r - 8, div2_y), 1)

        # Turn signals — pushed down near bottom, doubled in size
        turn_y = H - 130
        self._draw_turn_signal(surface, center_l + 32, turn_y, 'left')
        self._draw_turn_signal(surface, center_r - 32, turn_y, 'right')
        # High beam indicator (bigger)
        pygame.draw.rect(surface, (0, 40, 100), (cx - 12, turn_y - 8, 24, 16), border_radius=3)
        draw_text(surface, fonts, "HI", cx, turn_y, size=10,
                  color=(60, 120, 200), anchor='center')

        # Bottom area: GPS and fake trip/fuel display
        bot_y = H - 90
        pygame.draw.line(surface, self.C4_CENTER_BD,
                        (center_l + 8, bot_y), (center_r - 8, bot_y), 1)

        draw_text(surface, fonts, "RANGE", center_l + 18, bot_y + 8, size=8,
                  color=self.C4_AMBER_DIM)
        draw_text(surface, fonts, "TRIP", cx - 10, bot_y + 8, size=8,
                  color=self.C4_AMBER, bold=True)

        draw_text(surface, fonts, "MILES", center_l + 18, bot_y + 30, size=8,
                  color=self.C4_AMBER_DIM)
        draw_text(surface, fonts, "---", center_l + 50, bot_y + 30, size=12,
                  color=self.C4_AMBER, bold=True)

        # Fuel icon area
        draw_text(surface, fonts, "UNLEADED", cx, bot_y + 22, size=7,
                  color=self.C4_AMBER_DIM, anchor='center')
        draw_text(surface, fonts, "FUEL ONLY", cx, bot_y + 32, size=7,
                  color=self.C4_AMBER_DIM, anchor='center')
        # Small fuel pump icon (just a rectangle placeholder)
        pygame.draw.rect(surface, self.C4_AMBER_DIM, (cx - 4, bot_y + 42, 8, 10), 1)

        draw_text(surface, fonts, "AVERAGE", center_r - 22, bot_y + 8, size=8,
                  color=self.C4_AMBER_DIM, anchor='topright')
        draw_text(surface, fonts, "INSTANT", center_r - 22, bot_y + 18, size=8,
                  color=self.C4_AMBER, anchor='topright')
        draw_text(surface, fonts, "MPG", center_r - 22, bot_y + 38, size=8,
                  color=self.C4_AMBER_DIM, anchor='topright')

        # GPS sats
        sats = data.get('gps_satellites', 0)
        draw_text(surface, fonts, f"GPS:{sats}", cx, H - 22,
                  size=10, color=self.C4_AMBER_DIM, anchor='center')

        draw_page_dots(surface, W // 2, H - 8, page_total, page_idx)


# ============================================================
# SCREEN 9: CLASSIC ANALOG DASH
# Traditional round gauges with needles. No shift lights,
# no gear indicator — just pure analog gauges like a street car.
# Big tach + speedo, smaller CLT + oil gauges with needles.
# ============================================================

class ClassicAnalogScreen:
    NAME = "Classic"
    DESC = "Traditional round gauge needles"

    CL_FACE    = (18, 18, 22)
    CL_RING    = (50, 50, 55)
    CL_TICK    = (180, 180, 180)
    CL_NEEDLE  = (220, 30, 30)
    CL_HUB     = (80, 80, 80)
    CL_TEXT    = (200, 200, 200)
    CL_DIM     = (90, 90, 100)
    CL_RED_ZONE = (60, 10, 10)

    def __init__(self):
        self.flash_counter = 0
        self.needle_rpm = 0
        self.needle_speed = 0
        self.needle_clt = 180
        self.needle_oil = 40

    def _draw_round_gauge(self, surface, fonts, cx, cy, radius,
                          value, max_val, label, unit_label,
                          major_step=None, start_deg=225, end_deg=-45,
                          red_zone_start=None, show_digital=True,
                          digital_size=28, warn_high=None, warn_low=None,
                          flash_state=False):
        """Draw a classic round analog gauge with needle"""
        total_sweep = end_deg - start_deg

        # Gauge face
        pygame.draw.circle(surface, self.CL_FACE, (cx, cy), radius)
        pygame.draw.circle(surface, self.CL_RING, (cx, cy), radius, 2)

        # Red zone arc (for high-warning gauges like RPM, CLT)
        if red_zone_start is not None and red_zone_start < max_val:
            rz_t_start = red_zone_start / max_val
            for i in range(int(rz_t_start * 60), 60):
                t = i / 60
                angle = math.radians(start_deg + total_sweep * t)
                x1 = cx + int(math.cos(angle) * (radius - 14))
                y1 = cy - int(math.sin(angle) * (radius - 14))
                x2 = cx + int(math.cos(angle) * (radius - 2))
                y2 = cy - int(math.sin(angle) * (radius - 2))
                pygame.draw.line(surface, self.CL_RED_ZONE, (x1, y1), (x2, y2), 4)

        # Low-warning zone (for oil pressure — red at the low end)
        if warn_low is not None:
            rz_t_end = warn_low / max_val
            for i in range(0, int(rz_t_end * 60)):
                t = i / 60
                angle = math.radians(start_deg + total_sweep * t)
                x1 = cx + int(math.cos(angle) * (radius - 14))
                y1 = cy - int(math.sin(angle) * (radius - 14))
                x2 = cx + int(math.cos(angle) * (radius - 2))
                y2 = cy - int(math.sin(angle) * (radius - 2))
                pygame.draw.line(surface, self.CL_RED_ZONE, (x1, y1), (x2, y2), 4)

        # Tick marks
        if major_step:
            num_major = int(max_val / major_step) + 1
            for i in range(num_major):
                val = i * major_step
                t = val / max_val
                angle = math.radians(start_deg + total_sweep * t)

                x1 = cx + int(math.cos(angle) * (radius - 18))
                y1 = cy - int(math.sin(angle) * (radius - 18))
                x2 = cx + int(math.cos(angle) * (radius - 4))
                y2 = cy - int(math.sin(angle) * (radius - 4))
                pygame.draw.line(surface, self.CL_TICK, (x1, y1), (x2, y2), 2)

                lx = cx + int(math.cos(angle) * (radius - 28))
                ly = cy - int(math.sin(angle) * (radius - 28))
                lbl = str(int(val))
                if max_val > 1000:
                    lbl = str(int(val / 1000))
                font = fonts.get(max(9, min(12, radius // 12)))
                rendered = font.render(lbl, True, self.CL_DIM)
                rect = rendered.get_rect(center=(lx, ly))
                surface.blit(rendered, rect)

            # Minor ticks
            minor_step = major_step / 2
            num_minor = int(max_val / minor_step) + 1
            for i in range(num_minor):
                val = i * minor_step
                if val % major_step == 0:
                    continue
                t = val / max_val
                angle = math.radians(start_deg + total_sweep * t)
                x1 = cx + int(math.cos(angle) * (radius - 10))
                y1 = cy - int(math.sin(angle) * (radius - 10))
                x2 = cx + int(math.cos(angle) * (radius - 4))
                y2 = cy - int(math.sin(angle) * (radius - 4))
                pygame.draw.line(surface, (60, 60, 65), (x1, y1), (x2, y2), 1)

        # Needle
        clamped = max(0, min(value, max_val))
        t = clamped / max_val
        angle = math.radians(start_deg + total_sweep * t)
        needle_len = radius - 22
        nx = cx + int(math.cos(angle) * needle_len)
        ny = cy - int(math.sin(angle) * needle_len)
        tail_len = 15
        tx = cx - int(math.cos(angle) * tail_len)
        ty = cy + int(math.sin(angle) * tail_len)
        pygame.draw.line(surface, self.CL_NEEDLE, (tx, ty), (nx, ny), 3)
        pygame.draw.circle(surface, self.CL_HUB, (cx, cy), 8)
        pygame.draw.circle(surface, self.CL_NEEDLE, (cx, cy), 4)

        # Label
        draw_text(surface, fonts, label, cx, cy + radius * 0.35,
                  size=max(10, radius // 10), color=self.CL_DIM, anchor='center')

        # Digital readout
        if show_digital:
            # Determine color for warning state
            digit_color = self.CL_TEXT
            if warn_high is not None and clamped >= warn_high:
                digit_color = (255, 40, 40) if flash_state else (255, 200, 0)
            if warn_low is not None and clamped <= warn_low:
                digit_color = (255, 40, 40) if flash_state else (255, 200, 0)

            draw_text(surface, fonts, f"{int(clamped)}", cx, cy + radius * 0.55,
                      size=digital_size, color=digit_color, bold=True, anchor='center')
            draw_text(surface, fonts, unit_label, cx, cy + radius * 0.55 + digital_size * 0.8,
                      size=max(8, radius // 14), color=self.CL_DIM, anchor='center')

    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        self.flash_counter += 1
        flash_state = (self.flash_counter // 4) % 2 == 0
        rpm, speed = data['rpm'], data['speed']
        temp = data['coolant_temp']
        oil = data['oil_pressure']
        e = config['engine']

        # Smooth needle movement
        self.needle_rpm += (rpm - self.needle_rpm) * 0.25
        self.needle_speed += (speed - self.needle_speed) * 0.25
        self.needle_clt += (temp - self.needle_clt) * 0.15
        self.needle_oil += (oil - self.needle_oil) * 0.15

        surface.fill((5, 5, 8))

        # No shift lights, no gear — pure analog instrument cluster

        # ── TACHOMETER (center-right, largest gauge) ──
        tach_r = 170
        tach_cx = W - 190
        tach_cy = 185
        self._draw_round_gauge(surface, fonts, tach_cx, tach_cy, tach_r,
                               self.needle_rpm, e['max_rpm'],
                               "RPM x1000", "RPM",
                               major_step=1000,
                               red_zone_start=e['redline_rpm'],
                               digital_size=24, flash_state=flash_state)

        # ── SPEEDOMETER (center-left, second largest) ──
        spd_r = 140
        spd_cx = 165
        spd_cy = 170
        max_spd_gauge = 160
        self._draw_round_gauge(surface, fonts, spd_cx, spd_cy, spd_r,
                               self.needle_speed, max_spd_gauge,
                               speed_label(), speed_label(),
                               major_step=20,
                               digital_size=30, flash_state=flash_state)

        # ── COOLANT TEMP gauge (bottom-left, proper analog needle) ──
        clt_r = 80
        clt_cx = 85
        clt_cy = H - 85
        disp_clt = convert_temp(int(self.needle_clt))
        if config.get('units', 'temp') == 'C':
            clt_max = 130; clt_step = 20
            clt_rz = convert_temp(config['warnings']['coolant_critical'])
        else:
            clt_max = 280; clt_step = 40
            clt_rz = config['warnings']['coolant_critical']
        clt_warn = convert_temp(config['warnings']['coolant_high']) if config.get('units', 'temp') == 'C' else config['warnings']['coolant_high']
        self._draw_round_gauge(surface, fonts, clt_cx, clt_cy, clt_r,
                               disp_clt, clt_max,
                               "COOLANT", temp_label(),
                               major_step=clt_step,
                               red_zone_start=clt_rz,
                               digital_size=20,
                               warn_high=clt_warn,
                               flash_state=flash_state)

        # ── OIL PRESSURE gauge (bottom-center-left, proper analog needle) ──
        oil_r = 80
        oil_cx = 265
        oil_cy = H - 85
        disp_oil = convert_pressure(int(self.needle_oil))
        if config.get('units', 'pressure') == 'bar':
            oil_max = 6; oil_step = 1
            oil_wl = convert_pressure(config['warnings']['oil_low'])
        else:
            oil_max = 100; oil_step = 20
            oil_wl = config['warnings']['oil_low']
        self._draw_round_gauge(surface, fonts, oil_cx, oil_cy, oil_r,
                               disp_oil, oil_max,
                               "OIL", pressure_label(),
                               major_step=oil_step,
                               warn_low=oil_wl,
                               digital_size=20,
                               flash_state=flash_state)

        # ── Throttle/Brake horizontal bars at very bottom ──
        bar_y = H - 14
        bar_w = W - 40
        bar_h = 8
        draw_rounded_rect(surface, (20, bar_y, bar_w // 2 - 5, bar_h),
                         (20, 20, 25), radius=3)
        tw = int((bar_w // 2 - 5) * data['throttle'] / 100)
        if tw > 0:
            draw_rounded_rect(surface, (20, bar_y, tw, bar_h),
                             config.color('throttle_green'), radius=3)
        draw_text(surface, fonts, f"THR {data['throttle']}%", 20, bar_y - 11,
                  size=9, color=self.CL_DIM)
        bx = 20 + bar_w // 2 + 5
        draw_rounded_rect(surface, (bx, bar_y, bar_w // 2 - 5, bar_h),
                         (20, 20, 25), radius=3)
        bw = int((bar_w // 2 - 5) * data['brake'] / 100)
        if bw > 0:
            draw_rounded_rect(surface, (bx, bar_y, bw, bar_h),
                             config.color('brake_red'), radius=3)
        draw_text(surface, fonts, f"BRK {data['brake']}%", bx, bar_y - 11,
                  size=9, color=self.CL_DIM)

        draw_warning_panel(surface, fonts, W // 2 - 100, 10, 200, 30, data)
        draw_page_dots(surface, W // 2, H - 4, page_total, page_idx)


# ============================================================
# SCREEN 10: G-FORCE
# Real-time g-force circle (lateral vs longitudinal) with
# trace history, plus digital readouts for all 3 axes.
# ============================================================

class GForceScreen:
    NAME = "G-Force"
    DESC = "Accelerometer g-force display"

    def __init__(self):
        self.trace = []       # History of (x, y) g-force points
        self.max_trace = 200  # ~8 seconds at 25Hz
        self.peak_lat = 0.0
        self.peak_lon_accel = 0.0
        self.peak_lon_brake = 0.0

    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        surface.fill(config.color('bg'))

        ax = data.get('accel_x', 0.0)  # lateral
        ay = data.get('accel_y', 0.0)  # longitudinal
        az = data.get('accel_z', 0.0)  # vertical

        # Track peaks
        self.peak_lat = max(self.peak_lat, abs(ax))
        if ay > 0:
            self.peak_lon_accel = max(self.peak_lon_accel, ay)
        else:
            self.peak_lon_brake = max(self.peak_lon_brake, abs(ay))

        # Add to trace
        self.trace.append((ax, ay))
        if len(self.trace) > self.max_trace:
            self.trace.pop(0)

        # ── G-FORCE CIRCLE (full screen) ──
        circle_r = min(W, H) // 2 - 20
        circle_cx = W // 2
        circle_cy = H // 2
        g_scale = 2.0  # max g displayed (radius = this many g)

        WHITE = (255, 255, 255)
        RING_WIDTH = 2

        # Background rings — pure white, thick
        for ring_g in [0.5, 1.0, 1.5, 2.0]:
            ring_r = int(circle_r * ring_g / g_scale)
            if ring_r > 0 and ring_r <= circle_r:
                pygame.draw.circle(surface, WHITE, (circle_cx, circle_cy), ring_r, RING_WIDTH)

        # Crosshair — white, thick
        pygame.draw.line(surface, WHITE,
                        (circle_cx - circle_r, circle_cy),
                        (circle_cx + circle_r, circle_cy), RING_WIDTH)
        pygame.draw.line(surface, WHITE,
                        (circle_cx, circle_cy - circle_r),
                        (circle_cx, circle_cy + circle_r), RING_WIDTH)

        # Ring labels
        for ring_g in [0.5, 1.0, 1.5, 2.0]:
            ring_r = int(circle_r * ring_g / g_scale)
            if ring_r > 0 and ring_r <= circle_r:
                draw_text(surface, fonts, f"{ring_g:.1f}",
                         circle_cx + ring_r + 4, circle_cy - 10,
                         size=12, color=(150, 150, 150))

        # Axis labels
        draw_text(surface, fonts, "BRAKE", circle_cx, circle_cy + circle_r + 8,
                  size=14, color=(150, 150, 150), anchor='center')
        draw_text(surface, fonts, "ACCEL", circle_cx, circle_cy - circle_r - 4,
                  size=14, color=(150, 150, 150), anchor='midbottom')
        draw_text(surface, fonts, "L", circle_cx - circle_r - 14, circle_cy,
                  size=14, color=(150, 150, 150), anchor='center')
        draw_text(surface, fonts, "R", circle_cx + circle_r + 14, circle_cy,
                  size=14, color=(150, 150, 150), anchor='center')

        # Outer circle border — white, thick
        pygame.draw.circle(surface, WHITE, (circle_cx, circle_cy), circle_r, 3)

        # Draw trace (fading dots)
        for i, (tx, ty) in enumerate(self.trace):
            alpha = int(40 + 160 * i / max(len(self.trace), 1))
            px = circle_cx + int(tx / g_scale * circle_r)
            py = circle_cy - int(ty / g_scale * circle_r)
            dx, dy = px - circle_cx, py - circle_cy
            dist = math.sqrt(dx*dx + dy*dy)
            if dist > circle_r:
                px = circle_cx + int(dx / dist * circle_r)
                py = circle_cy + int(dy / dist * circle_r)
            color = (0, alpha // 2, alpha)
            pygame.draw.circle(surface, color, (px, py), 3)

        # Current position (big dot)
        cur_px = circle_cx + int(ax / g_scale * circle_r)
        cur_py = circle_cy - int(ay / g_scale * circle_r)
        dx, dy = cur_px - circle_cx, cur_py - circle_cy
        dist = math.sqrt(dx*dx + dy*dy)
        if dist > circle_r:
            cur_px = circle_cx + int(dx / dist * circle_r)
            cur_py = circle_cy + int(dy / dist * circle_r)

        # Glow effect
        pygame.draw.circle(surface, (0, 60, 120), (cur_px, cur_py), 12)
        pygame.draw.circle(surface, (0, 150, 255), (cur_px, cur_py), 8)
        pygame.draw.circle(surface, (200, 230, 255), (cur_px, cur_py), 4)

        # ── DIGITAL READOUTS (corners, overlaid) ──
        # Top-left: lateral
        draw_text(surface, fonts, "LAT", 12, 8, size=11,
                  color=config.color('text_dim'))
        lat_color = config.color('brake_red') if abs(ax) > 1.2 else WHITE
        draw_text(surface, fonts, f"{ax:+.2f}g", 12, 22,
                  size=28, color=lat_color, bold=True)

        # Top-right: longitudinal
        draw_text(surface, fonts, "LON", W - 12, 8, size=11,
                  color=config.color('text_dim'), anchor='topright')
        lon_color = config.color('throttle_green') if ay > 0.5 else (config.color('brake_red') if ay < -0.5 else WHITE)
        draw_text(surface, fonts, f"{ay:+.2f}g", W - 12, 22,
                  size=28, color=lon_color, bold=True, anchor='topright')

        # Bottom-left: combined
        combined = math.sqrt(ax*ax + ay*ay)
        comb_color = config.color('gear_yellow') if combined > 1.0 else WHITE
        draw_text(surface, fonts, f"{combined:.2f}g", 12, H - 30,
                  size=24, color=comb_color, bold=True)

        # Bottom-right: peaks
        draw_text(surface, fonts, f"Pk L:{self.peak_lat:.1f} A:{self.peak_lon_accel:.1f} B:{self.peak_lon_brake:.1f}",
                  W - 12, H - 28, size=12, color=config.color('text_dim'), anchor='topright')

        draw_page_dots(surface, W // 2, H - 10, page_total, page_idx)


# ============================================================
# SCREEN REGISTRY
# To add a new screen:
#   1. Create a class with NAME, DESC, and draw(surface, data, fonts, page_idx, page_total)
#   2. Add it to this list
#   3. That's it — it will appear in Settings > Screens
# ============================================================

SCREEN_REGISTRY = [
    ('lap_timer',    LapTimerScreen),
    ('main_gauge',   MainDashScreen),
    ('drag',         DragScreen),
    ('strip',        DriverStripScreen),
    ('gps',          GPSScreen),
    ('diagnostics',  DiagnosticScreen),
    ('warnings',     WarningScreen),
    ('c4_corvette',  C4CorvetteScreen),
    ('classic',      ClassicAnalogScreen),
    ('gforce',       GForceScreen),
]

# Screen IDs for config storage
ALL_SCREEN_IDS = [sid for sid, _ in SCREEN_REGISTRY]
DEFAULT_ENABLED = ['lap_timer', 'main_gauge', 'diagnostics']


def get_enabled_screen_ids():
    """Get list of enabled screen IDs from config"""
    enabled = config.get('screens', 'enabled')
    if enabled is None:
        return list(DEFAULT_ENABLED)
    # Filter to only valid IDs
    return [sid for sid in enabled if sid in ALL_SCREEN_IDS]


def set_enabled_screen_ids(ids):
    """Save enabled screen list to config"""
    config.set('screens', 'enabled', ids)


# ============================================================
# SCREEN: SETTINGS (always available, not toggleable)
# ============================================================

class SettingsScreen:
    """Settings, built for a push-rotate knob first, then touch and keyboard.

    Two levels: a menu of pages, then the rows of one page. Turn/Up/Down moves the focus;
    push/Enter selects. A number or choice row opens edit mode: turning changes the value,
    push keeps it, hold/Esc puts the old value back. Risky actions (flash, reset, restart,
    close log) need a second push within CONFIRM_S. Every change is saved at once, so there is
    no Save button to forget. Hold/Esc goes up a level, and from the menu back to the dash.
    """
    NAME = "Settings"
    DESC = "Configuration"

    CONFIRM_S = 4.0
    HEADER_H = 54
    FOOTER_H = 34
    ROW_H = 56
    ROW_GAP = 6

    UPDATE_BUTTONS = [
        ('flash_logger', 'Flash logger firmware', 'stm32flash over the Pi UART', True),
        ('git_pull', 'Update Pi software', 'git pull from GitHub', False),
        ('restart_app', 'Restart dash app', 'apply an update', True),
    ]
    LOGGER_ACTIONS = ('log_new', 'log_close', 'log_mark')

    def __init__(self, app=None):
        self.app = app
        self.page_names = list(SETTINGS_PAGES.keys()) + ['Screens', 'Logger & WiFi', 'Update']
        self.page = None            # None = menu, else a page name
        self.focus = 0
        self.scroll = 0
        self.editing = None         # (section, key, value before edit) while a value is open
        self.armed = None           # (row id, time) for a confirm-twice action
        self.touch_regions = []
        self.touch_scroll = None    # (start y, start scroll) while dragging the list
        self.flash = ''             # one-line feedback for the footer
        self.flash_time = 0.0
        self.updater = Updater()
        self.transfer = TransferManager()

    # ── rows ─────────────────────────────────────────────────────────
    def _rows(self):
        if self.page is None:
            rows = [{'id': ('page', p), 'kind': 'page', 'label': p, 'sub': self._page_hint(p)}
                    for p in self.page_names]
            rows.append({'id': ('reset',), 'kind': 'action', 'action': 'reset', 'confirm': True,
                         'label': 'Reset all settings', 'sub': 'back to the defaults'})
            rows.append({'id': ('exit',), 'kind': 'action', 'action': 'exit',
                         'label': 'Back to dash', 'sub': ''})
            return rows
        rows = [{'id': ('up',), 'kind': 'action', 'action': 'up', 'label': '‹  Back', 'sub': ''}]
        if self.page in SETTINGS_PAGES:
            for section, key, name, typ, vmin, vmax, step in SETTINGS_PAGES[self.page]:
                rows.append({'id': ('value', section, key), 'kind': 'value', 'label': name,
                             'section': section, 'key': key, 'type': typ,
                             'min': vmin, 'max': vmax, 'step': step})
        elif self.page == 'Screens':
            enabled = get_enabled_screen_ids()
            for sid, cls in SCREEN_REGISTRY:
                rows.append({'id': ('screen', sid), 'kind': 'toggle', 'label': cls.NAME,
                             'sub': cls.DESC, 'on': sid in enabled, 'screen': sid})
        elif self.page == 'Update':
            for action, label, sub, confirm in self.UPDATE_BUTTONS:
                rows.append({'id': ('do', action), 'kind': 'action', 'action': action,
                             'confirm': confirm, 'label': label, 'sub': sub})
        elif self.page == 'Logger & WiFi':
            rows += [
                {'id': ('do', 'log_new'), 'kind': 'action', 'action': 'log_new', 'confirm': False,
                 'label': 'New log file', 'sub': 'close this log, start the next'},
                {'id': ('do', 'log_mark'), 'kind': 'action', 'action': 'log_mark', 'confirm': False,
                 'label': 'Mark event', 'sub': 'drop a marker into the log'},
                {'id': ('do', 'log_close'), 'kind': 'action', 'action': 'log_close', 'confirm': True,
                 'label': 'Close log', 'sub': 'stop logging (offload: USB-C or RS-422)'},
            ]
            for name in self.transfer.saved_networks():
                rows.append({'id': ('wifi', name), 'kind': 'action', 'action': 'wifi_up',
                             'data': name, 'confirm': False, 'label': f'WiFi: {name}',
                             'sub': 'connect'})
            rows.append({'id': ('do', 'wifi_down'), 'kind': 'action', 'action': 'wifi_down',
                         'confirm': False, 'label': 'WiFi off', 'sub': ''})
        return rows

    @staticmethod
    def _page_hint(p):
        return {'Engine': 'RPM limits and shift lights', 'Warnings': 'coolant and oil limits',
                'Display': 'brightness, touch, units', 'Data': 'data source and serial port',
                'Driver': 'driver and event (sent to the logger)', 'Screens': 'which dash screens show',
                'Logger & WiFi': 'log files, markers, WiFi', 'Update': 'flash logger, update, restart',
                }.get(p, '')

    @staticmethod
    def _selectable(row):
        return row['kind'] != 'info'

    # ── compatibility with the app and older callers ─────────────────
    @property
    def current_page(self):
        return self.page_names.index(self.page) if self.page in self.page_names else -1

    @current_page.setter
    def current_page(self, idx):
        self.open_page(self.page_names[idx] if 0 <= idx < len(self.page_names) else None)

    @property
    def selected_row(self):
        return self.focus

    @selected_row.setter
    def selected_row(self, i):
        self.focus = i

    def open_page(self, name):
        self.page = name
        self.editing = None
        self.armed = None
        self.scroll = 0
        self.focus = 1 if name is not None else 0     # skip "Back" when entering a page

    def reset_view(self):
        """Called when the app opens settings: start at the menu."""
        self.open_page(None)

    # ── actions ──────────────────────────────────────────────────────
    def handle_action(self, action, extra=None):
        """Returns False when the action should go to the app (leave settings)."""
        rows = self._rows()
        if not rows:
            return True
        self.focus = max(0, min(self.focus, len(rows) - 1))
        row = rows[self.focus]

        if self.editing is not None:
            if action in ('next', 'right'):
                self._adjust(row, +1)
            elif action in ('prev', 'left'):
                self._adjust(row, -1)
            elif action == 'select':
                self._finish_edit(keep=True)
            elif action == 'back':
                self._finish_edit(keep=False)
            return True

        if action in ('next', 'prev'):
            step = 1 if action == 'next' else -1
            self.focus = (self.focus + step) % len(rows)
            self.armed = None
            return True
        if action in ('left', 'right'):
            if row['kind'] == 'value':                 # keyboard shortcut: adjust without edit mode
                self._adjust(row, +1 if action == 'right' else -1)
                config.save()
            return True
        if action == 'select':
            self._activate(row)
            return True
        if action == 'back':
            if self.page is not None:
                self.open_page(None)
                return True
            return False                                # leave settings
        return action not in ('home', 'goto', 'quit', 'settings')

    def _activate(self, row):
        kind = row['kind']
        if kind == 'page':
            self.open_page(row['id'][1])
        elif kind == 'toggle':
            self._toggle_screen(row['screen'])
        elif kind == 'value':
            if row['type'] == 'bool':
                config.set(row['section'], row['key'], not config.get(row['section'], row['key']))
                config.save()
                self._note(f"{row['label']}: {'on' if config.get(row['section'], row['key']) else 'off'}")
            else:
                self.editing = (row['section'], row['key'], config.get(row['section'], row['key']))
        elif kind == 'action':
            if row.get('confirm'):
                now = time.time()
                if not (self.armed and self.armed[0] == row['id'] and now - self.armed[1] < self.CONFIRM_S):
                    self.armed = (row['id'], now)
                    return
            self.armed = None
            self._run(row['action'], row.get('data'))

    def _run(self, action, data=None):
        if action == 'up':
            self.open_page(None)
        elif action == 'exit':
            if self.app:
                self.app.leave_settings()
        elif action == 'reset':
            config.reset()
            config.save()
            if self.app:
                self.app.rebuild_screens()
            self._note('Settings reset to defaults')
        elif action == 'flash_logger':
            self.updater.flash_logger(self._link())
        elif action in self.LOGGER_ACTIONS:
            self._logger_action(action)
        elif action == 'git_pull':
            self.updater.update_pi_software()
        elif action == 'restart_app':
            if self.app:
                self.app.shutdown()
            self.updater.restart_app()
        elif action == 'wifi_up':
            self.transfer.wifi_up(data)
        elif action == 'wifi_down':
            self.transfer.wifi_down()

    def _finish_edit(self, keep):
        section, key, old = self.editing
        if not keep:
            config.set(section, key, old)
        config.save()
        self.editing = None

    def _adjust(self, row, direction):
        section, key, typ = row['section'], row['key'], row['type']
        current = config.get(section, key)
        if typ == 'int':
            config.set(section, key, max(row['min'], min(row['max'], current + row['step'] * direction)))
        elif typ == 'float':
            config.set(section, key, max(row['min'], min(row['max'],
                                                         round(current + row['step'] * direction, 2))))
        elif typ == 'bool':
            config.set(section, key, not current)
        elif typ == 'choice':
            choices = SETTING_CHOICES.get((section, key), [])
            if choices:
                idx = choices.index(current) if current in choices else 0
                config.set(section, key, choices[(idx + direction) % len(choices)])

    def _toggle_screen(self, screen_id):
        enabled = get_enabled_screen_ids()
        if screen_id in enabled:
            if len(enabled) > 1:            # keep at least one dash screen
                enabled.remove(screen_id)
            else:
                self._note('At least one screen has to stay on')
        else:
            enabled.append(screen_id)
        set_enabled_screen_ids(enabled)
        config.save()
        if self.app:
            self.app.rebuild_screens(stay_in_settings=True)

    def _link(self):
        """The running LoggerLink, or None (simulation / CSV mode)."""
        t = getattr(self.app, 'can_thread', None) if self.app else None
        return t if hasattr(t, 'send_command') else None

    def _logger_action(self, action):
        link = self._link()
        if link is None:
            self._note('Logger link off (simulate on, or protocol csv)')
            return
        if action == 'log_new':
            link.command_async('New file', link.new_file)
        elif action == 'log_close':
            link.command_async('Close log', link.close_file)
        elif action == 'log_mark':
            link.command_async('Mark', link.mark, 'DASH')

    def _note(self, text):
        self.flash, self.flash_time = text, time.time()

    # ── touch ────────────────────────────────────────────────────────
    def handle_touch(self, kind, pos):
        """kind: 'down', 'up' (a tap), 'drag'. pos is in canvas coordinates."""
        if kind == 'down':
            self.touch_scroll = (pos[1], self.scroll)
            return
        if kind == 'drag' and self.touch_scroll is not None:
            y0, s0 = self.touch_scroll
            self.scroll = max(0, s0 - int((pos[1] - y0) / (self.ROW_H + self.ROW_GAP)))
            return
        if kind == 'up':
            moved = self.touch_scroll is not None and abs(pos[1] - self.touch_scroll[0]) > 20
            self.touch_scroll = None
            if moved:
                return
            for region in self.touch_regions:
                if region['rect'].collidepoint(pos):
                    self._touch_region(region)
                    return

    def _touch_region(self, region):
        what = region['what']
        if what == 'back':
            if self.editing is not None:
                self._finish_edit(keep=True)
            elif not self.handle_action('back') and self.app:
                self.app.leave_settings()
        elif what == 'row':
            if self.editing is not None and region['index'] != self.focus:
                self._finish_edit(keep=True)
            if self.focus != region['index']:
                self.armed = None
            self.focus = region['index']
            self.handle_action('select')
        elif what in ('dec', 'inc'):
            self.handle_action('prev' if what == 'dec' else 'next')
        elif what == 'ok':
            self.handle_action('select')

    # ── drawing ──────────────────────────────────────────────────────
    def draw(self, surface, data, fonts, page_idx=0, page_total=1):
        W, H = surface.get_size()
        surface.fill(config.color('bg'))
        self.touch_regions = []
        rows = self._rows()
        self.focus = max(0, min(self.focus, len(rows) - 1))
        if self.armed and time.time() - self.armed[1] >= self.CONFIRM_S:
            self.armed = None

        self._draw_header(surface, fonts, W)
        top = self.HEADER_H + 8
        bottom = H - self.FOOTER_H - 4
        status = self._page_status()
        if status:
            text, color = status
            draw_rounded_rect(surface, (10, top, W - 20, 34), config.color('panel'), radius=6)
            draw_text(surface, fonts, text[:62], 22, top + 17, size=16, color=color, bold=True,
                      anchor='midleft')
            top += 42

        visible = max(1, (bottom - top + self.ROW_GAP) // (self.ROW_H + self.ROW_GAP))
        if self.focus < self.scroll:
            self.scroll = self.focus
        elif self.focus >= self.scroll + visible:
            self.scroll = self.focus - visible + 1
        self.scroll = max(0, min(self.scroll, max(0, len(rows) - visible)))

        y = top
        for i in range(self.scroll, min(len(rows), self.scroll + visible)):
            self._draw_row(surface, fonts, W, y, i, rows[i])
            y += self.ROW_H + self.ROW_GAP
        self._draw_scrollbar(surface, W, top, bottom, len(rows), visible)
        self._draw_footer(surface, fonts, W, H)

    def _draw_header(self, surface, fonts, W):
        draw_rounded_rect(surface, (0, 0, W, self.HEADER_H), config.color('panel'), radius=0)
        # Touch back button (big enough for a gloved finger on a 5" panel)
        draw_rounded_rect(surface, (6, 6, 96, self.HEADER_H - 12), config.color('bar_bg'), radius=8)
        draw_text(surface, fonts, '‹ BACK', 54, self.HEADER_H // 2, size=18,
                  color=config.color('text'), bold=True, anchor='center')
        self.touch_regions.append({'rect': pygame.Rect(0, 0, 110, self.HEADER_H), 'what': 'back'})
        title = 'SETTINGS' if self.page is None else f'SETTINGS  ›  {self.page.upper()}'
        draw_text(surface, fonts, title, 120, self.HEADER_H // 2, size=22,
                  color=config.color('text'), bold=True, anchor='midleft')

    def _page_status(self):
        """(text, color) shown above the rows on pages that report something live."""
        if self.page == 'Logger & WiFi':
            link = self._link()
            if link is None:
                return 'Logger: link off (simulate on or protocol csv)', config.color('text_dim')
            if not link.connected:
                return f'Logger: not connected ({link.port})', config.color('warning_red')
            problems = stat_problems(link.stat)
            if problems:
                return 'Logger: ' + ', '.join(problems), config.color('rpm_yellow')
            return 'Logger: ' + stat_summary(link.stat), config.color('best_green')
        if self.page == 'Update':
            s = self.updater.status
            bad = 'ERROR' in s or 'FAILED' in s or 'refused' in s
            return s, (config.color('warning_red') if bad else config.color('text'))
        return None

    def _value_text(self, row):
        current = config.get(row['section'], row['key'])
        if row['type'] == 'bool':
            return ('ON' if current else 'OFF'), (config.color('best_green') if current
                                                 else config.color('text_dim'))
        return str(current), config.color('accent')

    def _draw_row(self, surface, fonts, W, y, i, row):
        x, w, h = 10, W - 30, self.ROW_H
        focused = (i == self.focus)
        editing = focused and self.editing is not None
        armed = focused and self.armed is not None and self.armed[0] == row['id']
        bg = config.color('panel_border') if focused else config.color('panel')
        if armed:
            bg = config.color('warning_bg')
        draw_rounded_rect(surface, (x, y, w, h), bg, radius=8)
        if focused:                                    # focus ring + bar, visible at a glance
            ring = config.color('warning_red') if armed else config.color('accent')
            pygame.draw.rect(surface, ring, (x, y, w, h), width=2, border_radius=8)
            draw_rounded_rect(surface, (x, y + 6, 6, h - 12), ring, radius=3)
        self.touch_regions.append({'rect': pygame.Rect(x, y, w, h), 'what': 'row', 'index': i})

        label_color = config.color('text')
        has_sub = bool(row.get('sub'))
        ly = y + (18 if has_sub else h // 2)
        draw_text(surface, fonts, row['label'], x + 20, ly, size=20, color=label_color,
                  bold=focused, anchor='midleft')
        if has_sub:
            draw_text(surface, fonts, row['sub'], x + 20, y + 41, size=14,
                      color=config.color('text_dim'), anchor='midleft')

        right = x + w - 16
        kind = row['kind']
        if kind == 'page':
            draw_text(surface, fonts, '›', right, y + h // 2, size=28,
                      color=config.color('text_dim'), bold=True, anchor='midright')
        elif kind == 'toggle':
            self._draw_switch(surface, right - 60, y + h // 2, row['on'])
        elif kind == 'value':
            text, color = self._value_text(row)
            if editing:
                # Big touch targets while editing: [-] value [+] [OK]
                bw = 58
                ok_x = right - bw
                inc_x = ok_x - bw - 8
                val_r = inc_x - 12
                dec_x = val_r - 150 - bw
                for bx, label, what in ((dec_x, '−', 'dec'), (inc_x, '+', 'inc'), (ok_x, 'OK', 'ok')):
                    draw_rounded_rect(surface, (bx, y + 6, bw, h - 12),
                                      config.color('accent') if what == 'ok' else config.color('bar_bg'),
                                      radius=8)
                    draw_text(surface, fonts, label, bx + bw // 2, y + h // 2, size=24 if what != 'ok' else 18,
                              color=(255, 255, 255), bold=True, anchor='center')
                    self.touch_regions.insert(0, {'rect': pygame.Rect(bx, y + 6, bw, h - 12), 'what': what})
                draw_text(surface, fonts, text, val_r, y + h // 2, size=26, color=color, bold=True,
                          anchor='midright')
            else:
                draw_text(surface, fonts, text, right, y + h // 2, size=24, color=color, bold=True,
                          anchor='midright')
        elif kind == 'action':
            if armed:
                draw_text(surface, fonts, 'PUSH AGAIN TO CONFIRM', right, y + h // 2, size=16,
                          color=config.color('warning_red'), bold=True, anchor='midright')
            elif row['action'] not in ('up', 'exit'):
                busy = (self.updater.busy if row['action'] in ('flash_logger', 'git_pull')
                        else self.transfer.busy if row['action'] in ('wifi_up', 'wifi_down') else False)
                draw_text(surface, fonts, 'WORKING...' if busy else 'PUSH', right, y + h // 2, size=16,
                          color=config.color('text_dim'), bold=True, anchor='midright')

    @staticmethod
    def _draw_switch(surface, x, cy, on):
        w, h = 56, 30
        color = config.color('best_green') if on else config.color('bar_bg')
        draw_rounded_rect(surface, (x, cy - h // 2, w, h), color, radius=h // 2)
        knob_x = x + w - h // 2 if on else x + h // 2
        pygame.draw.circle(surface, (255, 255, 255) if on else config.color('text_dim'),
                           (knob_x, cy), h // 2 - 3)

    def _draw_scrollbar(self, surface, W, top, bottom, total, visible):
        if total <= visible:
            return
        track = bottom - top
        bar_h = max(30, track * visible // total)
        bar_y = top + (track - bar_h) * self.scroll // max(1, total - visible)
        pygame.draw.rect(surface, config.color('bar_bg'), (W - 14, top, 6, track), border_radius=3)
        pygame.draw.rect(surface, config.color('text_dim'), (W - 14, bar_y, 6, bar_h), border_radius=3)

    def _draw_footer(self, surface, fonts, W, H):
        y = H - self.FOOTER_H
        draw_rounded_rect(surface, (0, y, W, self.FOOTER_H), config.color('panel'), radius=0)
        msg, color = '', config.color('text_dim')
        link = self._link()
        if self.flash and time.time() - self.flash_time < 4.0:
            msg, color = self.flash, config.color('text')
        elif self.page == 'Logger & WiFi' and link is not None and link.last_command:
            msg = link.last_command
            bad = 'refused' in msg or 'no reply' in msg
            color = config.color('warning_red') if bad else config.color('text')
        elif self.page == 'Logger & WiFi' and self.transfer.status not in ('', 'Ready'):
            msg, color = self.transfer.status, config.color('text')
        if msg:
            draw_text(surface, fonts, msg[:70], 14, y + self.FOOTER_H // 2, size=15, color=color,
                      anchor='midleft')
        else:
            if self.editing is not None:
                hint = 'Turn: change    Push: keep    Hold / Esc: cancel'
            else:
                hint = 'Turn: move    Push: select    Hold / Esc: back    H: help'
            draw_text(surface, fonts, hint, W // 2, y + self.FOOTER_H // 2, size=14,
                      color=config.color('text_dim'), anchor='center')


# ============================================================
# MAIN APPLICATION
# ============================================================

class RaceDashApp:
    def __init__(self):
        sc = config['screen']
        flags = 0

        if sc['fullscreen'] and os.environ.get('DISPLAY') is None:
            # No X server — try video drivers in order of preference
            # kmsdrm is fastest but needs EGL; fbcon is the fallback
            flags = pygame.FULLSCREEN
            for driver in ['kmsdrm', 'fbcon', 'directfb', 'svgalib']:
                os.environ['SDL_VIDEODRIVER'] = driver
                try:
                    pygame.display.init()
                    print(f"# Video driver: {driver}")
                    break
                except pygame.error:
                    pygame.display.quit()
                    continue
            else:
                # All failed, let SDL pick
                os.environ.pop('SDL_VIDEODRIVER', None)
                pygame.display.init()
                print("# Video driver: SDL default")
            # Init remaining pygame subsystems (audio, events, etc.)
            pygame.init()
        else:
            if sc['fullscreen']:
                flags = pygame.FULLSCREEN
            pygame.init()

        # Every screen is laid out on a fixed CANVAS_W x CANVAS_H canvas. The panel can be any size:
        # the canvas is scaled to fit it (aspect kept, letterboxed) and touch positions are mapped
        # back. At 800x480 nothing is scaled. Fullscreen uses the panel's native resolution.
        size = (0, 0) if (flags & pygame.FULLSCREEN) else (sc['width'], sc['height'])
        self.screen = pygame.display.set_mode(size, flags)
        pygame.display.set_caption(sc['title'])
        pygame.mouse.set_visible(not sc['fullscreen'])
        self._setup_canvas()

        self.clock = pygame.time.Clock()
        self.fonts = FontManager()
        self.running = True

        # Data acquisition
        self.buffer = SignalBuffer()
        # Data Logger V2 link by default; simulation or the old CSV reader per config['data']
        self.can_thread = make_data_thread(self.buffer, config)
        self.can_thread.start()

        # Ensure screens config section exists
        if 'screens' not in config.data:
            config.data['screens'] = {'enabled': list(DEFAULT_ENABLED)}

        # Screen instances (created once, reused)
        self.screen_instances = {}
        for sid, cls in SCREEN_REGISTRY:
            self.screen_instances[sid] = cls()

        # Settings screen (opened with push / Enter / S / a 1 s touch hold, not part of the rotation)
        self.settings_screen = SettingsScreen(app=self)
        self.in_settings = False
        self.show_help = False

        # Build active screen list from config
        self.active_screens = []
        self.current_screen = 0
        self.rebuild_screens()

        self.touch_start = None          # (x, y, time) in canvas coordinates
        self.touch_hold_fired = False
        self.swipe_threshold = 80
        self.hold_s = (config.get('controls', 'hold_ms') or 700) / 1000.0 + 0.3

        # Dash knob on GPIO (J12 via JP34-JP36); posts the same actions as the keyboard
        self.knob, why = open_knob(config.data)
        print(f"# {why}")

        # ── Physical button on GPIO (cycle screens with gloves on) ──
        # GPIO16 (pin 36) — momentary push button to GND, internal pull-up
        # Falls back gracefully on PC (no RPi.GPIO available)
        self.btn_pin = 16
        self.btn_available = False
        self.btn_last_state = True   # True = released (pulled high)
        self.btn_last_press = 0      # millis of last press (debounce)
        self.btn_debounce_ms = 150   # reject presses faster than this
        try:
            import RPi.GPIO as GPIO
            self.GPIO = GPIO
            GPIO.setmode(GPIO.BCM)
            GPIO.setup(self.btn_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
            self.btn_available = True
            print(f"# Button on GPIO{self.btn_pin} ready")
        except (ImportError, RuntimeError):
            self.GPIO = None
            print("# No GPIO available (PC mode) — button disabled")

    # ── display canvas ──────────────────────────────────────────────
    def _setup_canvas(self):
        dw, dh = self.screen.get_size()
        if (dw, dh) == (CANVAS_W, CANVAS_H):
            self.canvas = self.screen
            self.scale, self.offset = 1.0, (0, 0)
            return
        self.canvas = pygame.Surface((CANVAS_W, CANVAS_H))
        self.scale = min(dw / CANVAS_W, dh / CANVAS_H)
        sw, sh = int(CANVAS_W * self.scale), int(CANVAS_H * self.scale)
        self.offset = ((dw - sw) // 2, (dh - sh) // 2)
        print(f"# Display {dw}x{dh}: canvas {CANVAS_W}x{CANVAS_H} scaled x{self.scale:.2f}")

    def _present(self):
        if self.canvas is not self.screen:
            sw, sh = int(CANVAS_W * self.scale), int(CANVAS_H * self.scale)
            self.screen.fill((0, 0, 0))
            self.screen.blit(pygame.transform.smoothscale(self.canvas, (sw, sh)), self.offset)
        pygame.display.flip()

    def _to_canvas(self, pos):
        return (int((pos[0] - self.offset[0]) / self.scale), int((pos[1] - self.offset[1]) / self.scale))

    # ── screens ─────────────────────────────────────────────────────
    def rebuild_screens(self, stay_in_settings=False):
        """Rebuild the dash rotation from config (settings is not part of it)."""
        enabled = get_enabled_screen_ids()
        self.active_screens = [self.screen_instances[sid] for sid in enabled
                               if sid in self.screen_instances]
        if not self.active_screens:
            self.active_screens = [self.screen_instances[DEFAULT_ENABLED[0]]]
        self.current_screen = min(self.current_screen, len(self.active_screens) - 1)
        self.in_settings = self.in_settings if stay_in_settings else False

    def open_settings(self):
        self.settings_screen.reset_view()
        self.in_settings = True

    def leave_settings(self):
        self.in_settings = False

    def _step_screen(self, step):
        self.current_screen = (self.current_screen + step) % len(self.active_screens)

    # ── input ───────────────────────────────────────────────────────
    def _on_action(self, action, extra):
        if action == 'quit':
            self.running = False
            return
        if self.show_help:                       # any action closes the help overlay
            self.show_help = False
            if action in ('help', 'back', 'select'):
                return
        if action == 'help':
            self.show_help = True
            return
        if self.in_settings and self.settings_screen.handle_action(action, extra):
            return
        if self.in_settings and action == 'back':
            self.leave_settings()
            return
        if action in ('next', 'right'):
            self._step_screen(+1)
        elif action in ('prev', 'left'):
            self._step_screen(-1)
        elif action in ('select', 'settings'):
            self.open_settings()
        elif action == 'home':
            self.leave_settings()
            self.current_screen = 0
        elif action == 'back':
            self.current_screen = 0              # back on the dash = first screen
        elif action == 'goto':
            if extra.get('index', 0) < len(self.active_screens):
                self.leave_settings()
                self.current_screen = extra['index']

    def handle_events(self):
        # Legacy single button on GPIO16 (optional): cycle screens
        if self.btn_available:
            state = self.GPIO.input(self.btn_pin)  # LOW = pressed
            now_ms = int(time.time() * 1000)
            if state == False and self.btn_last_state == True:
                if now_ms - self.btn_last_press > self.btn_debounce_ms:
                    self.btn_last_press = now_ms
                    post('next')
            self.btn_last_state = state

        touch_on = config.get('screen', 'touch_enabled')

        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                self.running = False
            elif event.type == ACTION_EVENT:
                self._on_action(event.action, {'index': getattr(event, 'index', 0)})
            elif event.type == pygame.KEYDOWN:
                action, extra = key_action(event)
                if action:
                    self._on_action(action, extra)
            elif event.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP,
                                pygame.MOUSEMOTION, pygame.MOUSEWHEEL):
                if touch_on:
                    self._on_touch(event)

        # Touch hold on a dash screen opens settings (touch-only drivers need a way in)
        if (self.touch_start is not None and not self.in_settings and not self.touch_hold_fired
                and time.time() - self.touch_start[2] >= self.hold_s):
            self.touch_hold_fired = True
            self.open_settings()

    def _on_touch(self, event):
        if event.type == pygame.MOUSEWHEEL:
            if self.in_settings:
                self.settings_screen.handle_action('prev' if event.y > 0 else 'next')
            return
        if event.type == pygame.MOUSEBUTTONDOWN and event.button != 1:
            return
        pos = self._to_canvas(event.pos)
        if event.type == pygame.MOUSEBUTTONDOWN:
            self.show_help = False
            self.touch_start = (pos[0], pos[1], time.time())
            self.touch_hold_fired = False
            if self.in_settings:
                self.settings_screen.handle_touch('down', pos)
        elif event.type == pygame.MOUSEMOTION:
            if self.touch_start is not None:
                if abs(pos[0] - self.touch_start[0]) > 15 or abs(pos[1] - self.touch_start[1]) > 15:
                    self.touch_start = (self.touch_start[0], self.touch_start[1], float('inf'))
                if self.in_settings and event.buttons and event.buttons[0]:
                    self.settings_screen.handle_touch('drag', pos)
        elif event.type == pygame.MOUSEBUTTONUP and self.touch_start is not None:
            x0, y0, _ = self.touch_start
            self.touch_start = None
            if self.touch_hold_fired:
                return
            if self.in_settings:
                self.settings_screen.handle_touch('up', pos)
                return
            dx, dy = pos[0] - x0, abs(pos[1] - y0)
            if abs(dx) > self.swipe_threshold and dy < 100:
                self._step_screen(+1 if dx < 0 else -1)

    # ── main loop ───────────────────────────────────────────────────
    def _draw_help(self, surface):
        W, H = surface.get_size()
        shade = pygame.Surface((W, H), pygame.SRCALPHA)
        shade.fill((0, 0, 0, 200))
        surface.blit(shade, (0, 0))
        bw, bh = 640, 62 + 38 * len(KEY_HELP)
        bx, by = (W - bw) // 2, (H - bh) // 2
        draw_rounded_rect(surface, (bx, by, bw, bh), config.color('panel'), radius=12)
        draw_text(surface, self.fonts, 'CONTROLS', bx + 24, by + 16, size=22, bold=True,
                  color=config.color('text'))
        for i, (keys, what) in enumerate(KEY_HELP):
            y = by + 58 + i * 38
            draw_text(surface, self.fonts, keys, bx + 24, y, size=17, bold=True,
                      color=config.color('accent'))
            draw_text(surface, self.fonts, what, bx + 270, y, size=17, color=config.color('text'))

    def run(self):
        while self.running:
            self.handle_events()
            data = self.buffer.get_all()

            # Update all screens that need continuous data (not just the visible one)
            for screen in self.screen_instances.values():
                if hasattr(screen, 'update'):
                    screen.update(data)

            total = len(self.active_screens)
            if self.in_settings:
                self.settings_screen.draw(self.canvas, data, self.fonts, page_idx=0, page_total=1)
            else:
                self.active_screens[self.current_screen].draw(
                    self.canvas, data, self.fonts,
                    page_idx=self.current_screen, page_total=total)
            if self.show_help:
                self._draw_help(self.canvas)

            self._present()
            self.clock.tick(config.get('screen', 'fps'))
        self.shutdown()

    def shutdown(self):
        print("Shutting down...")
        self.can_thread.stop()
        self.can_thread.join(timeout=0.5)
        if self.knob is not None:
            self.knob.close()
        self.settings_screen.updater.cleanup()
        if self.btn_available:
            self.GPIO.cleanup()
        pygame.quit()
        print("Shutdown complete")


if __name__ == '__main__':
    app = RaceDashApp()
    app.run()