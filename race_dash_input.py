"""
Race Dash - input actions (dash knob, keyboard, touch, legacy GPIO button)

Every input device is turned into the same small set of actions, delivered as
pygame events of type ACTION_EVENT with an `action` attribute:

    next / prev     knob turn, Down/Up, Tab/Shift+Tab   (move focus, change screen, adjust a value)
    left / right    Left/Right arrows                   (keyboard only: change screen or adjust)
    select          knob push, Enter, Space             (open settings, choose, confirm)
    back            knob hold, Esc, Backspace           (cancel, up a level, back to the dash)
    home            Home                                (first dash screen)
    settings        S                                   (open settings)
    help            H, F1, ?                            (controls overlay)
    goto            1-9                                 (dash screen n; event.index = n - 1)
    quit            Ctrl+Q                              (Esc no longer quits: a stray key in the
                                                          pits must not kill the dash)

The knob is the logger board's J12 push-rotate knob, reaching the Pi on GPIO17 (A),
GPIO18 (B) and GPIO24 (push) once jumpers JP34-JP36 are closed (data-aq-v2 SRS
section 6). It is read with gpiozero, whose callbacks run on their own threads;
pygame.event.post is thread safe in pygame 2, so they post actions directly.
"""

import pygame

ACTION_EVENT = pygame.USEREVENT + 1

KEY_HELP = [
    ('Turn knob / Up Down', 'move, change screen, adjust'),
    ('Push / Enter', 'select, confirm, open settings'),
    ('Hold / Esc', 'back, cancel'),
    ('Left Right', 'change screen, adjust a value'),
    ('1-9   Home   S', 'jump to screen, first screen, settings'),
    ('Touch', 'swipe: screens   hold 1 s: settings'),
    ('H or ?', 'this help'),
    ('Ctrl+Q', 'quit the dash'),
]


def post(action, **extra):
    pygame.event.post(pygame.event.Event(ACTION_EVENT, action=action, **extra))


def key_action(event):
    """Map a KEYDOWN event to (action, extra) or (None, {})."""
    k, mods = event.key, event.mod
    if k == pygame.K_q and (mods & pygame.KMOD_CTRL):
        return 'quit', {}
    if k in (pygame.K_UP,):
        return 'prev', {}
    if k in (pygame.K_DOWN,):
        return 'next', {}
    if k == pygame.K_TAB:
        return ('prev' if (mods & pygame.KMOD_SHIFT) else 'next'), {}
    if k == pygame.K_LEFT:
        return 'left', {}
    if k == pygame.K_RIGHT:
        return 'right', {}
    if k in (pygame.K_RETURN, pygame.K_KP_ENTER, pygame.K_SPACE):
        return 'select', {}
    if k in (pygame.K_ESCAPE, pygame.K_BACKSPACE):
        return 'back', {}
    if k == pygame.K_HOME:
        return 'home', {}
    if k == pygame.K_s and not (mods & pygame.KMOD_CTRL):
        return 'settings', {}
    if k in (pygame.K_h, pygame.K_F1, pygame.K_QUESTION) or (
            k == pygame.K_SLASH and (mods & pygame.KMOD_SHIFT)):
        return 'help', {}
    if pygame.K_1 <= k <= pygame.K_9:
        return 'goto', {'index': k - pygame.K_1}
    return None, {}


class Knob:
    """J12 dash knob on the Pi GPIO via gpiozero. Turn = next/prev, push = select, hold = back."""

    def __init__(self, pin_a=17, pin_b=18, pin_push=24, hold_s=0.7):
        from gpiozero import Button, RotaryEncoder   # Pi only; ImportError on a PC
        self._held = False
        self.encoder = RotaryEncoder(pin_a, pin_b, max_steps=0)
        self.encoder.when_rotated_clockwise = lambda: post('next')
        self.encoder.when_rotated_counter_clockwise = lambda: post('prev')
        self.button = Button(pin_push, pull_up=True, bounce_time=0.02, hold_time=hold_s)
        self.button.when_held = self._on_held
        self.button.when_released = self._on_released

    def _on_held(self):
        self._held = True
        post('back')

    def _on_released(self):
        if not self._held:
            post('select')
        self._held = False

    def close(self):
        for dev in (self.encoder, self.button):
            try:
                dev.close()
            except Exception:
                pass


def open_knob(cfg):
    """Start the knob from config['controls'], or return (None, reason)."""
    c = cfg.get('controls') or {}
    if not c.get('knob_enabled', True):
        return None, 'knob disabled in config'
    try:
        return Knob(c.get('knob_a', 17), c.get('knob_b', 18), c.get('knob_push', 24),
                    c.get('hold_ms', 700) / 1000.0), 'knob on GPIO%d/%d/%d' % (
                        c.get('knob_a', 17), c.get('knob_b', 18), c.get('knob_push', 24))
    except ImportError:
        return None, 'no gpiozero (PC mode): knob disabled'
    except Exception as e:          # pin busy, no GPIO chip, etc.
        return None, f'knob not started: {e}'
