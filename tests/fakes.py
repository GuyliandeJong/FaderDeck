"""Stand-ins that let the tests build FaderDeck's widgets without VoiceMeeter,
Windows audio sessions or the registry.

Import this module before `main`: it selects Qt's offscreen platform and
creates the one QApplication the tests share.
"""

import logging
import os
import re
import sys
import tempfile
import time
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Keep the application log out of the real %LOCALAPPDATA%.
os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="faderdeck-tests-")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shiboken6
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication

import main

app = QApplication.instance() or QApplication([])
# The application logs expected failures (a refused hotkey, a lost mixer);
# keep them out of the test output.
logging.getLogger("faderdeck").addHandler(logging.NullHandler())


def pump(seconds=0.05):
    """Let queued signals and timers run for a moment."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def project_modules():
    """main and the modules next to it."""
    found = []
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None) or ""
        # PySide6 names one of its own modules by a bare file name.
        if os.path.isfile(path) and os.path.dirname(os.path.abspath(path)) == ROOT:
            found.append(module)
    return found


class FakeSettings:
    """In-memory QSettings. Every instance shares one store, like the real
    one."""

    store = {}

    def __init__(self, organization=None, application=None):
        pass

    @property
    def _data(self):
        return FakeSettings.store

    def value(self, key, default=None):
        return self._data.get(key, default)

    def setValue(self, key, value):
        self._data[key] = value

    def remove(self, key):
        self._data.pop(key, None)

    def allKeys(self):
        return list(self._data)

    def sync(self):
        pass


class FakeBlock:
    """A processing block (compressor, gate or denoiser).

    Like the real mixer, changing Amount (`knob`) replaces the advanced
    values with a preset.
    """

    def __init__(self, values, preset=None):
        self.__dict__["_preset"] = dict(preset or {})
        self.__dict__["_knob"] = values.pop("knob")
        self.__dict__.update(values)

    @property
    def knob(self):
        return self._knob

    @knob.setter
    def knob(self, value):
        self.__dict__["_knob"] = value
        self.__dict__["knob_writes"] = self.__dict__.get("knob_writes", 0) + 1
        self.__dict__.update(self._preset)


COMPRESSOR = dict(
    knob=3.1, gainin=0.0, ratio=3.0, threshold=-18.0, attack=15.0,
    release=150.0, knee=0.5, gainout=0.0, makeup=True,
)
COMPRESSOR_PRESET = dict(ratio=1.9, threshold=-40.0, attack=10.0, release=50.0)
GATE = dict(
    knob=2.0, threshold=-38.0, damping=-60.0, bpsidechain=500.0,
    attack=8.0, hold=120.0, release=300.0,
)
GATE_PRESET = dict(threshold=-50.0, attack=0.0, hold=500.0, release=1000.0)


class FakeLevels:
    def __init__(self, channels):
        self.prefader = tuple([-200.0] * channels)
        self.postfader = self.prefader


class FakeDevice:
    name = ""
    sr = 48000


class FakeLayer:
    def __init__(self):
        self.gain = 0.0


class FakeStrip:
    """Like VoiceMeeter, setting the strip's gain sets every gain layer."""

    @property
    def gain(self):
        return self._gain

    @gain.setter
    def gain(self, value):
        self._gain = value
        for layer in self.gainlayer:
            layer.gain = value

    def __init__(self, index):
        self.gainlayer = [FakeLayer() for _ in range(8)]
        self.gain = 0.0
        self.mute = False
        self.solo = False
        self.mono = False
        self.bass = self.mid = self.treble = 0.0
        self.limit = 12
        self.A1 = True
        self.A2 = False
        self.A3 = False
        self.A4 = False
        self.A5 = False
        self.B1 = index == 0
        self.B2 = False
        self.B3 = False
        self.label = ""
        self.device = FakeDevice()
        self.levels = FakeLevels(2 if index < 5 else 8)
        self.comp = FakeBlock(dict(COMPRESSOR), COMPRESSOR_PRESET)
        self.gate = FakeBlock(dict(GATE), GATE_PRESET)
        self.denoiser = FakeBlock(dict(knob=2.0))


class FakeBus:
    def __init__(self, device=""):
        self.levels = FakeLevels(8)
        self.levels.all = self.levels.prefader
        self.label = ""
        self.mute = False
        self.device = FakeDevice()
        self.device.name = device


class FakeObserver:
    def __init__(self):
        self.observers = []

    def add(self, observer):
        self.observers.append(observer)

    def remove(self, observer):
        self.observers.remove(observer)


class FakeVM:
    """The parts of voicemeeterlib's API object that FaderDeck uses."""

    def __init__(self):
        self.strip = [FakeStrip(index) for index in range(8)]
        # A1-A3 have a device, A4 and A5 none, like a typical mixer.
        self.bus = [FakeBus(name) for name in ("Speakers", "Headset", "HDMI", "", "", "", "", "")]
        self.observer = FakeObserver()
        self.sent = []
        self.logged_in = False
        self.thread_running = False
        self.logins = 0
        self.fail_login = False
        self.fail_after_login = False
        self.params = {}  # what get() reads, such as "Patch.OutA2[0]"

    def get(self, param):
        return self.params.get(param, 0.0)

    def login(self):
        if self.fail_login:
            raise RuntimeError("VoiceMeeter is not running")
        self.logged_in = True
        self.logins += 1
        if self.fail_after_login:  # logged in, then timed out
            raise RuntimeError("Timeout logging into the api")

    def logout(self):
        self.logged_in = False

    def init_thread(self):
        self.thread_running = True

    def end_thread(self):
        self.thread_running = False

    def stopped(self):
        return not self.thread_running

    def sendtext(self, text):
        """Apply "Strip[0].Comp.Release=150.000000" like VoiceMeeter does."""
        self.sent.append(text)
        match = re.fullmatch(r"Strip\[(\d+)\]\.(\w+)\.(\w+)=([-\d.]+)", text)
        block = {"Comp": "comp", "Gate": "gate"}[match.group(2)]
        target = getattr(self.strip[int(match.group(1))], block)
        setattr(target, match.group(3).lower(), float(match.group(4)))


class Sandbox:
    """Swap main's outside world for the fakes, and put it back afterwards."""

    def __init__(self):
        self.vm = FakeVM()
        self.running = True
        self._saved = {}

    def __enter__(self):
        FakeSettings.store = {}
        self._patch("WELCOME", False)  # no dialog may wait for a click in a test
        self._patch("QSettings", FakeSettings)
        self._patch("PYCAW_AVAILABLE", False)
        self._patch("voicemeeter_is_running", lambda: self.running)
        self.mute_sounds = []  # played instead of heard
        self._patch("firewall_allows", lambda program, port: False)
        self._patch("recording_devices", lambda: ["Voicemeeter Out B1 (VB-Audio Vo", "Microphone (USB)"])
        self._patch(
            "play_mute_sound",
            lambda muted, device="", vm=None, outputs=(): self.mute_sounds.append((muted, device)),
        )
        self.install_state = "potato"
        self._patch("voicemeeter_install_state", lambda: self.install_state)
        self._patch("voicemeeterlib", types.SimpleNamespace(
            api=lambda *args, **kwargs: self.vm))
        self._saved_strips = dict(main.STRIPS)
        main.STRIPS["Mic"] = 0
        return self

    def _patch(self, name, value):
        """Replace name in every FaderDeck module that has it: a module that
        imported it holds its own reference."""
        for module in project_modules():
            if hasattr(module, name):
                self._saved[(module, name)] = getattr(module, name)
                setattr(module, name, value)

    def __exit__(self, *exc):
        for (module, name), value in self._saved.items():
            setattr(module, name, value)
        main.STRIPS.clear()
        main.STRIPS.update(self._saved_strips)

    def window(self):
        """A MainWindow connected to the fake mixer, with its timers stopped
        so the test decides when things happen."""
        window = main.MainWindow()
        window.connection_timer.stop()
        return window

    @staticmethod
    def close(window):
        if not shiboken6.isValid(window):
            return  # the test closed it already
        window._quitting = True
        window.close()
        # Gone, not just hidden: later tests then restyle fewer widgets.
        window.deleteLater()
        pump()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
