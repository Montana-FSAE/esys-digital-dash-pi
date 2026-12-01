"""Navigation tests for the knob / keyboard model (no display needed).

    python -m pytest -q test_scripts/test_race_dash_ui.py
"""
import os
import sys
import tempfile
import time

os.environ.setdefault('SDL_VIDEODRIVER', 'dummy')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pygame                                   # noqa: E402
import race_dash_pygame as RD                   # noqa: E402
from race_dash_input import key_action          # noqa: E402

pygame.init()
RD.config.config_path = os.path.join(tempfile.mkdtemp(), 'config.json')   # never touch the real file


def key(k, mod=0):
    return key_action(pygame.event.Event(pygame.KEYDOWN, key=k, mod=mod))


class FakeApp:
    can_thread = None

    def __init__(self):
        self.left = False

    def rebuild_screens(self, stay_in_settings=False):
        pass

    def leave_settings(self):
        self.left = True

    def shutdown(self):
        pass


def test_key_map():
    assert key(pygame.K_DOWN)[0] == 'next' and key(pygame.K_UP)[0] == 'prev'
    assert key(pygame.K_TAB)[0] == 'next' and key(pygame.K_TAB, pygame.KMOD_SHIFT)[0] == 'prev'
    assert key(pygame.K_RETURN)[0] == 'select' and key(pygame.K_SPACE)[0] == 'select'
    assert key(pygame.K_ESCAPE)[0] == 'back'            # Esc no longer quits
    assert key(pygame.K_q)[0] is None
    assert key(pygame.K_q, pygame.KMOD_CTRL)[0] == 'quit'
    assert key(pygame.K_3) == ('goto', {'index': 2})
    assert key(pygame.K_h)[0] == 'help'


def test_menu_to_page_and_back():
    ss = RD.SettingsScreen(app=FakeApp())
    ss.reset_view()
    assert ss.page is None and ss.focus == 0
    ss.handle_action('select')                          # open Engine
    assert ss.page == 'Engine' and ss.focus == 1        # focus skips the Back row
    assert ss.handle_action('back') is True and ss.page is None
    assert ss.handle_action('back') is False            # from the menu: leave settings


def test_edit_cancel_restores_and_keep_saves():
    ss = RD.SettingsScreen(app=FakeApp())
    ss.open_page('Engine')
    before = RD.config.get('engine', 'max_rpm')
    ss.handle_action('select')                          # edit Max RPM
    ss.handle_action('next')
    ss.handle_action('next')
    assert RD.config.get('engine', 'max_rpm') != before
    ss.handle_action('back')                            # cancel
    assert RD.config.get('engine', 'max_rpm') == before and ss.editing is None
    ss.handle_action('select')
    ss.handle_action('prev')
    ss.handle_action('select')                          # keep
    assert RD.config.get('engine', 'max_rpm') == before - 500
    RD.config.set('engine', 'max_rpm', before)


def test_risky_action_needs_two_pushes():
    ss = RD.SettingsScreen(app=FakeApp())
    ss.open_page('Update')                              # focus on "Flash logger firmware"
    ran = []
    ss._run = lambda action, data=None: ran.append(action)
    ss.handle_action('select')
    assert ran == [] and ss.armed is not None
    ss.handle_action('select')
    assert ran == ['flash_logger']
    ss.handle_action('select')                          # armed again, moving away disarms
    ss.handle_action('next')
    assert ss.armed is None


def test_confirm_times_out():
    ss = RD.SettingsScreen(app=FakeApp())
    ss.open_page('Update')
    ran = []
    ss._run = lambda action, data=None: ran.append(action)
    ss.handle_action('select')
    ss.armed = (ss.armed[0], time.time() - ss.CONFIRM_S - 1)
    ss.handle_action('select')                          # too late: arms again instead
    assert ran == [] and ss.armed is not None


def test_last_screen_cannot_be_turned_off():
    saved = RD.get_enabled_screen_ids()
    try:
        RD.set_enabled_screen_ids(['gps'])
        ss = RD.SettingsScreen(app=FakeApp())
        ss._toggle_screen('gps')
        assert RD.get_enabled_screen_ids() == ['gps']
    finally:
        RD.set_enabled_screen_ids(saved)


def test_every_page_draws():
    surf = pygame.Surface((RD.CANVAS_W, RD.CANVAS_H))
    fonts = RD.FontManager()
    ss = RD.SettingsScreen(app=FakeApp())
    for page in [None] + ss.page_names:
        ss.open_page(page)
        for _ in range(12):                             # walk focus through every row
            ss.draw(surf, {}, fonts)
            ss.handle_action('next')
