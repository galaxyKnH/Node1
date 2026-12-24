import os
import sys
import copy
import json
import math
import queue
import tempfile
import threading
import subprocess
import urllib.request
from pathlib import Path

import numpy as np
import sounddevice as sd
import soundfile as sf

MIDI_IMPORT_ERROR = None
try:
    import pygame.midi as pg_midi
    MIDI_AVAILABLE = True
except Exception as import_err:
    pg_midi = None
    MIDI_AVAILABLE = False
    MIDI_IMPORT_ERROR = repr(import_err)

from PySide6.QtCore import Qt, QTimer, QEvent
from PySide6.QtGui import QColor, QFont, QFontDatabase, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout,
    QHBoxLayout, QGridLayout, QPushButton, QLabel,
    QFileDialog, QColorDialog, QInputDialog, QMessageBox,
    QFrame, QScrollArea, QSlider, QComboBox, QMenu,
    QListWidget
)


APP_NAME = "Node 1"
APP_VERSION = "0.8.0"
GITHUB_REPO = "galaxyKnH/Node1"
UPDATE_LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
UPDATE_CHECK_TIMEOUT = 1.5   # seconds; offline / slow / no release -> silently ignored
COLUMNS = 3
SAMPLE_RATE = 44100
AUDIO_CHANNELS = 2

BG = "#111318"
PANEL = "#191c23"
ACCENT = "#d7ff64"
TEXT = "#f0f0f0"
MUTED = "#858b99"

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

# gain = (vel/127) ** exponent. "Normal" is the General MIDI 2 style curve.
CURVE_EXPONENTS = {"Soft": 1.0, "Normal": 2.0, "Hard": 3.0}
VELOCITY_CURVES = list(CURVE_EXPONENTS.keys())
LEGACY_CURVES = {"Linear": "Soft"}  # old profile names -> new names

# Sound settings that belong to EACH bank separately.
BANK_SETTING_KEYS = (
    "volume", "pitch", "pan", "mode",
    "velocity_curve", "vel_sensitivity", "brightness",
)
BANK_SETTING_DEFAULTS = {
    "volume": 100,
    "pitch": 0,
    "pan": 0,
    "mode": "One-shot",
    "velocity_curve": "Normal",
    "vel_sensitivity": 100,
    "brightness": 60,
}
MAX_VOLUME = 150            # the volume slider ALWAYS goes up to 150%
SHIFT_VOLUME_MAX = 150      # engine/loader clamp for the 150% volume range
SHIFT_VOLUME_STEP = 5       # while the keyboard SHIFT key is held, volume snaps to the nearest 5%


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def midi_note_to_name(note):
    if note is None or not (0 <= int(note) <= 127):
        return "Unassigned"
    note_int = int(note)
    octave = (note_int // 12) - 1
    name = NOTE_NAMES[note_int % 12]
    return f"{note_int} ({name}{octave})"


def clamp_int(value, lo, hi, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def parse_version(text):
    """'v0.8.0' -> (0, 8, 0). Unparsable text -> ()."""
    text = str(text or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    parts = []
    for chunk in text.replace("-", ".").replace("_", ".").split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        if digits:
            parts.append(int(digits))
    return tuple(parts)


def is_newer_version(candidate, current):
    """True if version 'candidate' is newer than 'current'."""
    new = parse_version(candidate)
    old = parse_version(current)
    if not new:
        return False
    size = max(len(new), len(old))
    new = new + (0,) * (size - len(new))
    old = old + (0,) * (size - len(old))
    return new > old


def download_update_asset(url, destination, timeout=60):
    """Download the release exe to 'destination'. Returns True on success."""
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": f"Node1/{APP_VERSION}"}
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            with open(destination, "wb") as out_file:
                while True:
                    chunk = response.read(1 << 16)
                    if not chunk:
                        break
                    out_file.write(chunk)
        return os.path.getsize(destination) > 10_000
    except Exception:
        return False


def apply_update_and_restart(new_exe_path, target_exe_path):
    """Queue a tiny detached batch script that waits for this process to exit,
    replaces the exe with the downloaded one and launches it again."""
    if not sys.platform.startswith("win"):
        return False
    try:
        script_path = os.path.join(
            os.path.dirname(new_exe_path), "node1_apply_update.bat"
        )
        lines = [
            "@echo off",
            "ping 127.0.0.1 -n 4 >nul",          # give the old process ~3 s to exit
            f'copy /Y "{new_exe_path}" "{target_exe_path}" >nul',
            "if errorlevel 1 (",
            "  ping 127.0.0.1 -n 3 >nul",
            f'  copy /Y "{new_exe_path}" "{target_exe_path}" >nul',
            ")",
            f'start "" "{target_exe_path}"',
            f'del "{new_exe_path}" >nul 2>nul',
            'del "%~f0"',
        ]
        with open(script_path, "w", encoding="ascii", errors="ignore") as script:
            script.write("\r\n".join(lines) + "\r\n")
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        subprocess.Popen(
            ["cmd.exe", "/c", script_path],
            creationflags=flags,
            close_fds=True,
        )
        return True
    except Exception:
        return False


def velocity_to_gain(velocity, curve="Normal", sensitivity=1.0):
    """Velocity -> linear gain.

    sensitivity 0.0 = velocity is ignored (always full volume),
    sensitivity 1.0 = full curve effect.
    """
    norm = max(1, min(127, int(velocity))) / 127.0
    shaped = norm ** CURVE_EXPONENTS.get(curve, 2.0)
    s = max(0.0, min(1.0, sensitivity))
    return (1.0 - s) + s * shaped


def velocity_to_brightness(velocity, depth):
    """Returns the 'bright' blend (0 = fully dark copy, 1 = original sample).

    depth 0.0 = brightness never changes, 1.0 = softest hits are fully dark.
    """
    vel = max(1, min(127, int(velocity)))
    norm = (vel - 1) / 126.0
    return 1.0 - depth * (1.0 - norm ** 0.7)


def make_dark(audio, taps=10):
    """Cheap low-passed copy of the sample (box filter), made at load time."""
    kernel = np.ones(taps, dtype=np.float32) / taps
    channels = [
        np.convolve(audio[:, c], kernel, mode="same")
        for c in range(audio.shape[1])
    ]
    return np.ascontiguousarray(
        np.stack(channels, axis=1).astype(np.float32)
    )


def bank_label(bank):
    """Display label for a bank: internal 'A' -> '1', 'B' -> '2'."""
    return "2" if bank == "B" else "1"


def bank_has_sound(pad, bank):
    """True if the bank itself has a sample or layers assigned (no fallback)."""
    data = (pad.get("shift_b") or {}) if bank == "B" else pad
    return bool(data.get("wav") or (data.get("layers") or []))


def get_bank_settings(pad, bank="A"):
    """Sound settings for one bank.

    Bank 1's settings live on the pad itself, Bank 2's inside 'shift_b'.
    For old profiles without Bank 2 settings, Bank 1's values are used as fallback.
    """
    if bank == "B":
        data = pad.get("shift_b") or {}
        return {
            key: data.get(key, pad.get(key, BANK_SETTING_DEFAULTS[key]))
            for key in BANK_SETTING_KEYS
        }
    return {
        key: pad.get(key, BANK_SETTING_DEFAULTS[key])
        for key in BANK_SETTING_KEYS
    }


def ensure_bank_settings(pad):
    """Make sure 'shift_b' carries its own full set of settings keys."""
    data = pad.setdefault("shift_b", {"wav": "", "layers": []})
    for key in BANK_SETTING_KEYS:
        if key not in data:
            data[key] = pad.get(key, BANK_SETTING_DEFAULTS[key])
    return data


def normalize_bank_settings(raw, fallback):
    """Validate Bank 2 settings from profile data, inheriting 'fallback' for missing keys."""
    raw = raw if isinstance(raw, dict) else {}
    result = {}
    result["volume"] = clamp_int(
        raw.get("volume"), 0, SHIFT_VOLUME_MAX,
        clamp_int(fallback.get("volume", 100), 0, SHIFT_VOLUME_MAX, 100),
    )
    result["pitch"] = clamp_int(
        raw.get("pitch"), -24, 24,
        clamp_int(fallback.get("pitch", 0), -24, 24, 0),
    )
    result["pan"] = clamp_int(
        raw.get("pan"), -100, 100,
        clamp_int(fallback.get("pan", 0), -100, 100, 0),
    )
    mode = raw.get("mode", fallback.get("mode", "One-shot"))
    result["mode"] = "Hold" if mode == "Hold" else "One-shot"
    curve = raw.get("velocity_curve", fallback.get("velocity_curve", "Normal"))
    curve = LEGACY_CURVES.get(curve, curve)
    result["velocity_curve"] = curve if curve in VELOCITY_CURVES else "Normal"
    result["vel_sensitivity"] = clamp_int(
        raw.get("vel_sensitivity"), 0, 100,
        clamp_int(fallback.get("vel_sensitivity", 100), 0, 100, 100),
    )
    result["brightness"] = clamp_int(
        raw.get("brightness"), 0, 100,
        clamp_int(fallback.get("brightness", 60), 0, 100, 60),
    )
    return result


def get_pad_layers(pad, bank="A"):
    """Return velocity layers for Bank 1 (legacy fields) or Bank 2.

    If Bank 2 has no sample of its own, Bank 1's sound is used for both banks.
    """
    if bank == "B":
        bank_data = pad.get("shift_b") or {}
        layers = bank_data.get("layers") or []
        wav = bank_data.get("wav", "")
        if not layers and not wav:
            layers = pad.get("layers") or []
            wav = pad.get("wav", "")
    else:
        layers = pad.get("layers") or []
        wav = pad.get("wav", "")

    if layers:
        return layers
    if wav:
        return [{"wav": wav, "vel_min": 1, "vel_max": 127}]
    return []


def pad_wav_paths(pad):
    paths = []
    for bank in ("A", "B"):
        for layer in get_pad_layers(pad, bank):
            wav_path = str(layer["wav"])
            if wav_path not in paths:
                paths.append(wav_path)
    return paths


def pick_layer(layers, velocity):
    """Returns (index, layer) whose range contains the velocity.

    If the ranges have a gap, the nearest layer is used.
    """
    vel = max(1, min(127, int(velocity)))
    best_index = 0
    best_distance = None

    for index, layer in enumerate(layers):
        low, high = layer["vel_min"], layer["vel_max"]
        if low <= vel <= high:
            return index, layer

        distance = (low - vel) if vel < low else (vel - high)
        if best_distance is None or distance < best_distance:
            best_index = index
            best_distance = distance

    return best_index, layers[best_index]


def redistribute_layers(layers):
    """Splits 1-127 evenly across the layers (first layer = softest)."""
    count = len(layers)
    if count == 0:
        return

    edges = [round(1 + i * 127 / count) for i in range(count + 1)]
    for i, layer in enumerate(layers):
        layer["vel_min"] = edges[i]
        layer["vel_max"] = 127 if i == count - 1 else edges[i + 1] - 1


def get_font(size=10, bold=False):
    families = QFontDatabase.families()

    font = QFont(
        "JetBrains Mono"
        if "JetBrains Mono" in families
        else "Consolas"
    )

    font.setPointSize(size)
    font.setBold(bold)
    return font


def default_pad(pad_id):
    return {
        "id": pad_id,
        "name": f"Pad {pad_id}",
        "color": "#343a46",
        "wav": "",
        "layers": [],
        "volume": 100,
        "pitch": 0,
        "pan": 0,
        "mode": "One-shot",
        "midi_note": None,
        "velocity_curve": "Normal",
        "vel_sensitivity": 100,
        "brightness": 60,
        "shift_b": {"wav": "", "layers": [], **BANK_SETTING_DEFAULTS},
    }


# ----------------------------------------------------------------------
# Audio engine
# ----------------------------------------------------------------------
class AudioEngine:
    def __init__(self):
        self.lock = threading.Lock()
        self.samples = {}
        self.voices = {}
        self.next_voice_id = 1
        self.master_volume = 1.0
        self.stream = None
        self.running = False
        self.last_error = None
        self.active_blocksize = None
        self.active_latency = None
        self.active_api = None

        self._open_stream()

    def _build_attempt_configs(self):
        configs = []

        if sys.platform.startswith("win"):
            try:
                hostapis = sd.query_hostapis()
                for api in hostapis:
                    if "wasapi" in api.get("name", "").lower():
                        device_id = api.get("default_output_device", -1)
                        if device_id is not None and device_id >= 0:
                            wasapi_low = sd.WasapiSettings(auto_convert=True)
                            for bs in (64, 128, 256):
                                configs.append((
                                    f"WASAPI-{bs}-0.008",
                                    {
                                        "device": device_id,
                                        "blocksize": bs,
                                        "latency": 0.008,
                                        "extra_settings": wasapi_low,
                                    }
                                ))
                            for bs in (128, 256):
                                configs.append((
                                    f"WASAPI-{bs}-low",
                                    {
                                        "device": device_id,
                                        "blocksize": bs,
                                        "latency": "low",
                                        "extra_settings": wasapi_low,
                                    }
                                ))
                        break
            except Exception:
                pass

        for bs, lat in [
            (64, 0.008),
            (128, 0.010),
            (64, "low"),
            (128, "low"),
            (256, "low"),
            (512, "low"),
            (128, None),
            (256, None),
            (512, None),
        ]:
            configs.append((
                f"Default-{bs}-{lat}",
                {
                    "blocksize": bs,
                    **({"latency": lat} if lat is not None else {}),
                }
            ))

        return configs

    def _open_stream(self):
        last_error = None

        for label, extra_kwargs in self._build_attempt_configs():
            stream = None
            try:
                kwargs = {
                    "samplerate": SAMPLE_RATE,
                    "channels": AUDIO_CHANNELS,
                    "dtype": "float32",
                    "callback": self.audio_callback,
                }
                kwargs.update(extra_kwargs)

                stream = sd.OutputStream(**kwargs)
                stream.start()

                self.stream = stream
                self.running = True
                self.last_error = None
                self.active_blocksize = kwargs.get("blocksize")
                self.active_latency = kwargs.get("latency", "default")
                self.active_api = label
                return
            except Exception as error:
                last_error = str(error)
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

        self.stream = None
        self.running = False
        self.last_error = last_error or "Failed to open audio stream."

    def load_sample(self, file_path):
        file_path = str(file_path)

        if not file_path:
            raise ValueError("No WAV file selected.")

        with self.lock:
            cached = self.samples.get(file_path)
            if cached is not None:
                return cached

        if not Path(file_path).is_file():
            raise FileNotFoundError(f"WAV file not found: {file_path}")

        audio, sample_rate = sf.read(
            file_path,
            dtype="float32",
            always_2d=True
        )

        if audio.shape[1] == 1:
            audio = np.repeat(audio, 2, axis=1)
        elif audio.shape[1] > 2:
            audio = audio[:, :2]

        audio = np.ascontiguousarray(audio)

        sample = {
            "audio": audio,
            "dark": make_dark(audio),  # used for velocity brightness
            "sample_rate": sample_rate
        }

        with self.lock:
            self.samples[file_path] = sample

        return sample

    def play(self, pad, velocity=127):
        """Starts a voice. Returns (voice_id, layer_index)."""
        if not self.running:
            raise RuntimeError(
                self.last_error or "Audio engine is not running."
            )

        layers = get_pad_layers(pad)
        if not layers:
            raise FileNotFoundError("This pad has no valid WAV sample.")

        layer_index, layer = pick_layer(layers, velocity)
        file_path = str(layer["wav"])

        with self.lock:
            sample = self.samples.get(file_path)

        if sample is None:
            sample = self.load_sample(file_path)

        # Volume: pad volume * velocity curve (up to 150% for the shift bank)
        pad_vol = max(0, min(SHIFT_VOLUME_MAX, pad.get("volume", 100))) / 100.0
        sensitivity = max(0, min(100, pad.get("vel_sensitivity", 100))) / 100.0
        vel_gain = velocity_to_gain(
            velocity,
            pad.get("velocity_curve", "Normal"),
            sensitivity
        )
        effective_vol = pad_vol * vel_gain

        # Brightness: soft hits blend towards the low-passed copy
        depth = max(0, min(100, pad.get("brightness", 0))) / 100.0
        if depth > 0:
            dark = sample["dark"]
            bright = velocity_to_brightness(velocity, depth)
        else:
            dark = None
            bright = 1.0

        pitch = pad.get("pitch", 0)
        pan = max(-100, min(100, pad.get("pan", 0))) / 100.0

        rate = (sample["sample_rate"] / SAMPLE_RATE) * (2.0 ** (pitch / 12.0))
        angle = (pan + 1.0) * (math.pi / 4.0)
        left_gain = float(math.cos(angle) * effective_vol)
        right_gain = float(math.sin(angle) * effective_vol)

        with self.lock:
            voice_id = self.next_voice_id
            self.next_voice_id += 1

            self.voices[voice_id] = {
                "audio": sample["audio"],
                "dark": dark,
                "bright": bright,
                "length": len(sample["audio"]),
                "position": 0.0,
                "rate": rate,
                "left_gain": left_gain,
                "right_gain": right_gain,
            }

        return voice_id, layer_index

    def stop_voice(self, voice_id):
        if voice_id is None:
            return
        with self.lock:
            self.voices.pop(voice_id, None)

    def stop_all(self):
        with self.lock:
            self.voices.clear()

    def set_master_volume(self, value):
        with self.lock:
            self.master_volume = max(0, min(100, value)) / 100.0

    def audio_callback(self, outdata, frames, time_info, status):
        with self.lock:
            if not self.voices:
                outdata.fill(0.0)
                return

            output = np.zeros((frames, AUDIO_CHANNELS), dtype=np.float32)
            offsets = np.arange(frames, dtype=np.float64)
            master_vol = self.master_volume
            finished = []

            for voice_id, voice in self.voices.items():
                audio = voice["audio"]
                audio_len = voice["length"]
                pos = voice["position"]
                rate = voice["rate"]

                if audio_len == 0 or pos >= audio_len:
                    finished.append(voice_id)
                    continue

                indexes = pos + offsets * rate
                valid = indexes < audio_len
                valid_count = int(np.count_nonzero(valid))

                if valid_count == 0:
                    finished.append(voice_id)
                    continue

                idx = indexes[:valid_count]
                left_idx = idx.astype(np.int64)
                right_idx = np.minimum(left_idx + 1, audio_len - 1)
                frac = (idx - left_idx)[:, None].astype(np.float32)
                inv = 1.0 - frac

                chunk = audio[left_idx] * inv + audio[right_idx] * frac

                # Velocity brightness: blend dark (low-passed) -> original
                dark = voice["dark"]
                bright = voice["bright"]
                if dark is not None and bright < 0.999:
                    dark_chunk = dark[left_idx] * inv + dark[right_idx] * frac
                    chunk = dark_chunk + (chunk - dark_chunk) * bright

                chunk[:, 0] *= voice["left_gain"]
                chunk[:, 1] *= voice["right_gain"]

                output[:valid_count] += chunk

                new_pos = pos + valid_count * rate
                if new_pos >= audio_len:
                    finished.append(voice_id)
                else:
                    voice["position"] = new_pos

            for voice_id in finished:
                self.voices.pop(voice_id, None)

        if master_vol != 1.0:
            output *= master_vol

        np.clip(output, -1.0, 1.0, out=output)
        outdata[:] = output

    def close(self):
        self.stop_all()

        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass

        self.stream = None
        self.running = False


# ----------------------------------------------------------------------
# MIDI engine
# ----------------------------------------------------------------------
class MidiEngine:
    def __init__(self, event_queue):
        self.event_queue = event_queue
        self.input_device = None
        self.connected_port = None
        self.last_error = None
        self._initialized = False
        self._port_map = {}  # display_name -> device_id

    def available(self):
        return MIDI_AVAILABLE

    def _ensure_init(self):
        if not MIDI_AVAILABLE:
            return False
        if not self._initialized:
            try:
                pg_midi.init()
                self._initialized = True
            except Exception as error:
                self.last_error = str(error)
                return False
        return True

    def list_inputs(self):
        if not self._ensure_init():
            return []
        try:
            self._port_map.clear()
            names = []
            count = pg_midi.get_count()
            for dev_id in range(count):
                info = pg_midi.get_device_info(dev_id)
                # info: (interf, name, is_input, is_output, opened)
                if info and len(info) >= 3 and info[2]:
                    raw_name = info[1]
                    if isinstance(raw_name, bytes):
                        raw_name = raw_name.decode("utf-8", errors="replace")
                    label = str(raw_name).strip() or f"MIDI Input {dev_id}"
                    display = label if label not in self._port_map else f"{label} [{dev_id}]"
                    self._port_map[display] = dev_id
                    names.append(display)
            return names
        except Exception as error:
            self.last_error = str(error)
            return []

    def connect(self, port_name):
        self.disconnect()

        if not MIDI_AVAILABLE:
            self.last_error = "pygame / pygame-ce is not installed."
            return False, self.last_error

        if not self._ensure_init():
            return False, f"MIDI INIT ERROR: {self.last_error}"

        if not port_name:
            self.last_error = "No MIDI input device selected."
            return False, self.last_error

        if port_name not in self._port_map:
            self.list_inputs()

        dev_id = self._port_map.get(port_name)
        if dev_id is None:
            self.last_error = f"MIDI input not found: {port_name}"
            return False, f"MIDI ERROR: {self.last_error}"

        try:
            self.input_device = pg_midi.Input(dev_id)
            self.connected_port = port_name
            self.last_error = None
            return True, f"MIDI CONNECTED: {port_name}"
        except Exception as error:
            self.input_device = None
            self.connected_port = None
            self.last_error = str(error)
            return False, f"MIDI ERROR: {error}"

    def poll(self):
        if not self.is_connected():
            return
        try:
            if not self.input_device.poll():
                return
            events = self.input_device.read(128)
            for event in events:
                if not event or len(event) < 1:
                    continue
                data = event[0]
                if not data or len(data) < 2:
                    continue
                status_byte = int(data[0]) & 0xF0
                note = int(data[1]) & 0x7F
                vel = int(data[2]) & 0x7F if len(data) >= 3 else 0

                if status_byte == 0x90:  # Note On
                    if vel > 0:
                        self.event_queue.put(("note_on", note, vel))
                    else:
                        self.event_queue.put(("note_off", note, 0))
                elif status_byte == 0x80:  # Note Off
                    self.event_queue.put(("note_off", note, 0))
        except Exception as error:
            self.last_error = str(error)

    def disconnect(self):
        dev = self.input_device
        self.input_device = None
        self.connected_port = None
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass

    def is_connected(self):
        return self.input_device is not None and self.connected_port is not None

    def close(self):
        self.disconnect()
        if self._initialized and pg_midi is not None:
            try:
                pg_midi.quit()
            except Exception:
                pass
            self._initialized = False


# ----------------------------------------------------------------------
# Pad button
# ----------------------------------------------------------------------
class PadButton(QPushButton):
    def __init__(self, pad, on_shift_select=None, velocity_enabled=None, active_bank="A"):
        super().__init__()

        self.pad = pad
        self.on_shift_select = on_shift_select
        self.velocity_enabled = velocity_enabled
        self.active_bank = active_bank
        self.click_velocity = 127
        self._shift_press_active = False
        self._flash_on = False
        self._flash_timer = None

        self.setMinimumSize(140, 105)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self.update_style()

    def flash(self, duration_ms=140):
        """Briefly highlight the tile when the pad is triggered."""
        if self._flash_timer is None:
            self._flash_timer = QTimer(self)
            self._flash_timer.setSingleShot(True)
            self._flash_timer.timeout.connect(self._end_flash)
        self._flash_on = True
        self.update_style()
        self._flash_timer.start(duration_ms)

    def _end_flash(self):
        self._flash_on = False
        self.update_style()

    def _is_shift_held(self, event=None):
        modifiers = QApplication.keyboardModifiers()
        if event is not None and hasattr(event, "modifiers"):
            modifiers = modifiers | event.modifiers()
        return bool(modifiers & Qt.KeyboardModifier.ShiftModifier)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._is_shift_held(event):
            self._shift_press_active = True
            event.accept()
            if callable(self.on_shift_select):
                self.on_shift_select(self.pad)
            return

        self._shift_press_active = False

        # Optional mouse velocity: top of pad = soft, bottom = hard
        if (
            event.button() == Qt.MouseButton.LeftButton
            and callable(self.velocity_enabled)
            and self.velocity_enabled()
        ):
            ratio = event.position().y() / max(1, self.height())
            ratio = max(0.0, min(1.0, ratio))
            self.click_velocity = int(round(16 + ratio * 111))
        else:
            self.click_velocity = 127

        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._shift_press_active:
            self._shift_press_active = False
            event.accept()
            return

        super().mouseReleaseEvent(event)
        self.click_velocity = 127

    def update_style(self):
        color = self.pad.get("color", "#343a46")

        layers = get_pad_layers(self.pad, self.active_bank)
        if len(layers) > 1:
            wav_name = f"{len(layers)} LAYERS"
        elif layers:
            wav_name = Path(layers[0]["wav"]).name
        else:
            wav_name = "NO SAMPLE"

        midi_note = self.pad.get("midi_note")
        midi_tag = (
            f"MIDI: {midi_note_to_name(midi_note)}"
            if midi_note is not None
            else "MIDI: ---"
        )

        self.setText(
            f"{self.pad['name']}\n"
            f"{midi_tag}\n"
            f"BANK {bank_label(self.active_bank)}  •  {wav_name}"
        )

        self.setFont(get_font(9, True))

        if self._flash_on:
            base = QColor(color)
            if not base.isValid():
                base = QColor("#343a46")
            flash_color = base.lighter(170).name()
            self.setStyleSheet(f"""
                QPushButton {{
                    background-color: {flash_color};
                    color: {TEXT};
                    border: 2px solid {ACCENT};
                    border-radius: 8px;
                    padding: 9px;
                    text-align: left;
                }}
                QPushButton:hover {{
                    border: 2px solid {ACCENT};
                }}
                QPushButton:pressed {{
                    border: 2px solid {ACCENT};
                }}
            """)
            return

        self.setStyleSheet(f"""
            QPushButton {{
                background-color: {color};
                color: {TEXT};
                border: 1px solid #454b58;
                border-radius: 8px;
                padding: 10px;
                text-align: left;
            }}
            QPushButton:hover {{
                border: 2px solid {ACCENT};
            }}
            QPushButton:pressed {{
                border: 2px solid {ACCENT};
            }}
        """)


# ----------------------------------------------------------------------
# Main window
# ----------------------------------------------------------------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()

        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self.setMinimumSize(900, 650)

        self.pads = []
        self.next_id = 1
        self.buttons = {}
        self.selected_pad = None
        self.holding_voices = {}
        self.midi_holding_voices = {}
        self.learning_pad_id = None
        self.active_bank = "A"
        self.edit_bank = "A"
        self.shift_key = None
        self.shift_midi_note = None
        self.shift_midi_learning = False
        self.shift_key_capture = False
        self.shift_pressed = False
        self.shift_modifier_down = False   # physical keyboard SHIFT key held down

        self.undo_stack = []
        self.redo_stack = []
        self.pad_clipboard = None
        self.current_profile_path = None
        self._drag_snapshot = None
        self._clean_state = self._state_core()

        self.midi_queue = queue.Queue()
        self.engine = AudioEngine()
        self.midi = MidiEngine(self.midi_queue)

        self.title_text = APP_NAME
        self.title_index = 0
        self.title_deleting = False
        self.cursor_visible = True

        self.setup_ui()
        QApplication.instance().installEventFilter(self)
        self.start_title_animation()
        self.start_midi_poller()
        self.refresh_midi_ports(auto_select_first=True)
        self.select_pad(None)
        self.refresh_grid()

        self.undo_shortcut = QShortcut(QKeySequence.StandardKey.Undo, self)
        self.undo_shortcut.activated.connect(self.undo)
        self.redo_shortcut = QShortcut(QKeySequence("Ctrl+Y"), self)
        self.redo_shortcut.activated.connect(self.redo)
        self.redo_alt_shortcut = QShortcut(QKeySequence("Ctrl+Shift+Z"), self)
        self.redo_alt_shortcut.activated.connect(self.redo)

        self._update_undo_buttons()
        self._update_title()
        self._start_update_check()

        if not MIDI_AVAILABLE:
            self.status_label.setText(f"MIDI UNAVAILABLE: {MIDI_IMPORT_ERROR}")

        if not self.engine.running:
            self.status_label.setText("AUDIO ENGINE ERROR")

    def setup_ui(self):
        central = QWidget()
        central.setStyleSheet(f"background-color: {BG};")
        self.setCentralWidget(central)

        main = QVBoxLayout(central)
        main.setContentsMargins(22, 18, 22, 18)
        main.setSpacing(12)

        # Header
        header = QVBoxLayout()

        self.title_label = QLabel("_")
        self.title_label.setFont(get_font(24, True))
        self.title_label.setStyleSheet(f"color: {ACCENT};")

        subtitle = QLabel("MIDI SAMPLE CONTROL SYSTEM")
        subtitle.setFont(get_font(9, True))
        subtitle.setStyleSheet(f"color: {MUTED};")

        header.addWidget(self.title_label)
        header.addWidget(subtitle)
        main.addLayout(header)

        # Toolbar
        toolbar = QHBoxLayout()

        self.add_button = self.make_button("+ ADD PAD")
        self.add_button.clicked.connect(self.add_pad)

        self.undo_button = self.make_button("UNDO")
        self.undo_button.setToolTip("Undo (Ctrl+Z)")
        self.undo_button.clicked.connect(self.undo)

        self.redo_button = self.make_button("REDO")
        self.redo_button.setToolTip("Redo (Ctrl+Y)")
        self.redo_button.clicked.connect(self.redo)

        self.save_button = self.make_button("SAVE PROFILE")
        self.save_button.clicked.connect(self.save_profile)

        self.load_button = self.make_button("LOAD PROFILE")
        self.load_button.clicked.connect(self.load_profile)

        self.stop_button = self.make_button("STOP ALL")
        self.stop_button.clicked.connect(self.stop_all)

        self.shift_button = self.make_button("SHIFT: 1")
        self.shift_button.setToolTip("Configure momentary Shift to switch between sample banks.")
        self.shift_button.clicked.connect(self.show_shift_menu)

        self.mouse_vel_button = self.make_button("MOUSE VELOCITY: OFF")
        self.mouse_vel_button.setCheckable(True)
        self.mouse_vel_button.setToolTip(
            "When on, clicking near the top of a pad plays softly and "
            "near the bottom plays hard."
        )
        self.mouse_vel_button.setStyleSheet(
            self.mouse_vel_button.styleSheet() + f"""
            QPushButton:checked {{
                border: 1px solid {ACCENT};
                color: {ACCENT};
            }}
            """
        )
        self.mouse_vel_button.toggled.connect(self.on_mouse_velocity_toggled)

        toolbar.addWidget(self.add_button)
        toolbar.addWidget(self.undo_button)
        toolbar.addWidget(self.redo_button)
        toolbar.addWidget(self.mouse_vel_button)
        toolbar.addWidget(self.shift_button)
        toolbar.addStretch()
        toolbar.addWidget(self.stop_button)
        toolbar.addWidget(self.save_button)
        toolbar.addWidget(self.load_button)

        main.addLayout(toolbar)

        # MIDI Device Bar
        midi_bar = QHBoxLayout()
        midi_bar.setSpacing(8)

        midi_lbl = QLabel("MIDI IN:")
        midi_lbl.setFont(get_font(9, True))
        midi_lbl.setStyleSheet(f"color: {ACCENT};")

        self.midi_combo = QComboBox()
        self.midi_combo.setMinimumWidth(200)
        self.midi_combo.setFont(get_font(9))
        self.midi_combo.setStyleSheet(f"""
            QComboBox {{
                background-color: {PANEL};
                color: {TEXT};
                border: 1px solid #373c48;
                border-radius: 5px;
                padding: 6px 10px;
            }}
        """)

        self.midi_refresh_btn = self.make_button("REFRESH")
        self.midi_refresh_btn.clicked.connect(lambda: self.refresh_midi_ports(auto_select_first=False))

        self.midi_connect_btn = self.make_button("CONNECT MIDI")
        self.midi_connect_btn.clicked.connect(self.toggle_midi_connection)

        self.midi_status_label = QLabel("DISCONNECTED")
        self.midi_status_label.setFont(get_font(8, True))
        self.midi_status_label.setStyleSheet(f"color: {MUTED};")

        midi_bar.addWidget(midi_lbl)
        midi_bar.addWidget(self.midi_combo)
        midi_bar.addWidget(self.midi_refresh_btn)
        midi_bar.addWidget(self.midi_connect_btn)
        midi_bar.addWidget(self.midi_status_label)
        midi_bar.addStretch()

        main.addLayout(midi_bar)

        # Main content: grid and settings
        content = QHBoxLayout()
        content.setSpacing(15)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)

        self.pad_container = QWidget()
        self.pad_container.setStyleSheet("background: transparent;")

        self.grid = QGridLayout(self.pad_container)
        self.grid.setContentsMargins(4, 4, 4, 4)
        self.grid.setSpacing(12)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.scroll.setWidget(self.pad_container)
        content.addWidget(self.scroll, 3)

        # Settings panel lives in its own scroll area (it's taller now)
        self.settings_panel = self.create_settings_panel()

        self.settings_scroll = QScrollArea()
        self.settings_scroll.setWidgetResizable(True)
        self.settings_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.settings_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.settings_scroll.setMinimumWidth(275)
        self.settings_scroll.setMaximumWidth(350)
        self.settings_scroll.setWidget(self.settings_panel)
        content.addWidget(self.settings_scroll, 2)

        main.addLayout(content, 1)

        # Footer
        footer = QHBoxLayout()

        self.status_label = QLabel("SYSTEM READY")
        self.status_label.setFont(get_font(9))
        self.status_label.setStyleSheet(f"color: {MUTED};")

        self.pad_count_label = QLabel("0 PADS")
        self.pad_count_label.setFont(get_font(9, True))
        self.pad_count_label.setStyleSheet(f"color: {ACCENT};")

        footer.addWidget(self.status_label)
        footer.addStretch()
        footer.addWidget(self.pad_count_label)

        main.addLayout(footer)

    def make_button(self, text, compact=False):
        button = QPushButton(text)
        button.setFont(get_font(9, True))
        button.setCursor(Qt.CursorShape.PointingHandCursor)

        padding = "6px 6px" if compact else "8px 11px"

        button.setStyleSheet(f"""
            QPushButton {{
                background-color: {PANEL};
                color: {TEXT};
                border: 1px solid #373c48;
                border-radius: 5px;
                padding: {padding};
            }}
            QPushButton:hover {{
                border: 1px solid {ACCENT};
                color: {ACCENT};
            }}
            QPushButton:disabled {{
                color: {MUTED};
                border: 1px solid #262a33;
                background-color: #14171d;
            }}
        """)

        return button

    def create_settings_panel(self):
        panel = QFrame()
        panel.setMinimumWidth(250)
        panel.setStyleSheet(f"""
            QFrame {{
                background-color: {PANEL};
                border: 1px solid #303541;
                border-radius: 8px;
            }}
            QLabel {{
                color: {TEXT};
                border: none;
            }}
        """)

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(9)

        heading = QLabel("PAD SETTINGS")
        heading.setFont(get_font(11, True))
        heading.setStyleSheet(f"color: {ACCENT};")
        layout.addWidget(heading)

        self.selected_label = QLabel("No pad selected")
        self.selected_label.setFont(get_font(10, True))
        layout.addWidget(self.selected_label)

        bank_row = QHBoxLayout()
        bank_row.setSpacing(6)
        bank_caption = QLabel("EDIT BANK")
        bank_caption.setFont(get_font(8, True))
        bank_caption.setStyleSheet(f"color: {MUTED};")
        bank_row.addWidget(bank_caption)
        self.bank_a_button = self.make_button("1", compact=True)
        self.bank_b_button = self.make_button("2", compact=True)
        self.bank_a_button.clicked.connect(lambda: self.set_edit_bank("A"))
        self.bank_b_button.clicked.connect(lambda: self.set_edit_bank("B"))
        bank_row.addWidget(self.bank_a_button)
        bank_row.addWidget(self.bank_b_button)
        layout.addLayout(bank_row)

        self.wav_label = QLabel("No sample assigned")
        self.wav_label.setFont(get_font(8))
        self.wav_label.setWordWrap(True)
        self.wav_label.setStyleSheet(f"color: {MUTED};")
        layout.addWidget(self.wav_label)

        self.wav_button = self.make_button("IMPORT WAV")
        self.wav_button.clicked.connect(self.import_selected_wav)
        layout.addWidget(self.wav_button)

        # Velocity layers (optional)
        layers_title = QLabel("VELOCITY LAYERS (optional)")
        layers_title.setFont(get_font(8, True))
        layers_title.setStyleSheet(f"color: {MUTED};")
        layout.addWidget(layers_title)

        self.layer_list = QListWidget()
        self.layer_list.setFixedHeight(96)
        self.layer_list.setFont(get_font(8))
        self.layer_list.setStyleSheet(f"""
            QListWidget {{
                background-color: #14171d;
                color: {TEXT};
                border: 1px solid #373c48;
                border-radius: 5px;
            }}
            QListWidget::item:selected {{
                background-color: {ACCENT};
                color: {BG};
            }}
        """)
        self.layer_list.itemDoubleClicked.connect(
            lambda _item: self.edit_layer_range()
        )
        layout.addWidget(self.layer_list)

        layer_row = QHBoxLayout()
        layer_row.setSpacing(6)

        self.add_layer_button = self.make_button("+ LAYER", compact=True)
        self.add_layer_button.setToolTip(
            "Add one or more WAV files as velocity layers.\n"
            "Layers are split evenly across 1-127 (first added = softest)."
        )
        self.add_layer_button.clicked.connect(self.add_layer)
        layer_row.addWidget(self.add_layer_button)

        self.layer_range_button = self.make_button("RANGE", compact=True)
        self.layer_range_button.setToolTip(
            "Edit the velocity range of the selected layer (or double-click it)."
        )
        self.layer_range_button.clicked.connect(self.edit_layer_range)
        layer_row.addWidget(self.layer_range_button)

        self.remove_layer_button = self.make_button("REMOVE", compact=True)
        self.remove_layer_button.clicked.connect(self.remove_layer)
        layer_row.addWidget(self.remove_layer_button)

        layout.addLayout(layer_row)

        midi_row = QHBoxLayout()
        midi_row.setSpacing(6)

        self.midi_note_label = QLabel("MIDI Note: Unassigned")
        self.midi_note_label.setFont(get_font(8, True))
        midi_row.addWidget(self.midi_note_label)

        midi_row.addStretch()

        self.learn_button = self.make_button("MIDI LEARN")
        self.learn_button.clicked.connect(self.toggle_midi_learn)
        midi_row.addWidget(self.learn_button)

        self.clear_midi_button = self.make_button("CLR")
        self.clear_midi_button.setToolTip("Clear MIDI Note")
        self.clear_midi_button.clicked.connect(self.clear_selected_midi_note)
        midi_row.addWidget(self.clear_midi_button)

        layout.addLayout(midi_row)

        layout.addWidget(QLabel("Velocity curve"))

        self.curve_combo = QComboBox()
        self.curve_combo.addItems(VELOCITY_CURVES)
        self.curve_combo.currentTextChanged.connect(self.update_velocity_curve)
        layout.addWidget(self.curve_combo)

        self.sens_label = QLabel("Velocity sensitivity: 100%")
        layout.addWidget(self.sens_label)

        self.sens_slider = QSlider(Qt.Orientation.Horizontal)
        self.sens_slider.setRange(0, 100)
        self.sens_slider.setValue(100)
        self.sens_slider.valueChanged.connect(self.update_sensitivity)
        layout.addWidget(self.sens_slider)

        self.bright_label = QLabel("Velocity > brightness: 60%")
        layout.addWidget(self.bright_label)

        self.bright_slider = QSlider(Qt.Orientation.Horizontal)
        self.bright_slider.setRange(0, 100)
        self.bright_slider.setValue(60)
        self.bright_slider.valueChanged.connect(self.update_brightness)
        layout.addWidget(self.bright_slider)

        self.volume_label = QLabel("Volume: 100%")
        layout.addWidget(self.volume_label)

        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, MAX_VOLUME)
        self.volume_slider.setValue(100)
        self.volume_slider.setToolTip(
            "Volume goes up to 150%. Hold the keyboard SHIFT key to snap to the nearest 5%."
        )
        self.volume_slider.valueChanged.connect(self.update_volume)
        layout.addWidget(self.volume_slider)

        self.pitch_label = QLabel("Pitch: 0 semitones")
        layout.addWidget(self.pitch_label)

        self.pitch_slider = QSlider(Qt.Orientation.Horizontal)
        self.pitch_slider.setRange(-24, 24)
        self.pitch_slider.setValue(0)
        self.pitch_slider.valueChanged.connect(self.update_pitch)
        layout.addWidget(self.pitch_slider)

        self.pan_label = QLabel("Pan: Center")
        layout.addWidget(self.pan_label)

        self.pan_slider = QSlider(Qt.Orientation.Horizontal)
        self.pan_slider.setRange(-100, 100)
        self.pan_slider.setValue(0)
        self.pan_slider.valueChanged.connect(self.update_pan)
        layout.addWidget(self.pan_slider)

        layout.addWidget(QLabel("Playback mode"))

        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["One-shot", "Hold"])
        self.mode_combo.currentTextChanged.connect(self.update_mode)
        layout.addWidget(self.mode_combo)

        actions_row = QHBoxLayout()
        actions_row.setSpacing(6)

        self.rename_button = self.make_button("RENAME", compact=True)
        self.rename_button.clicked.connect(self.rename_selected)
        actions_row.addWidget(self.rename_button)

        self.color_button = self.make_button("COLOR", compact=True)
        self.color_button.clicked.connect(self.color_selected)
        actions_row.addWidget(self.color_button)

        self.delete_button = self.make_button("DELETE", compact=True)
        self.delete_button.clicked.connect(self.delete_selected)
        actions_row.addWidget(self.delete_button)

        layout.addLayout(actions_row)

        layout.addStretch()

        # One undo step per slider drag (press -> release) instead of one per tick
        for slider in (
            self.sens_slider,
            self.bright_slider,
            self.volume_slider,
            self.pitch_slider,
            self.pan_slider,
        ):
            slider.sliderPressed.connect(self._begin_slider_edit)
            slider.sliderReleased.connect(self._end_slider_edit)

        return panel

    # Animated heading
    def start_title_animation(self):
        self.title_timer = QTimer(self)
        self.title_timer.timeout.connect(self.animate_title)
        self.title_timer.start(140)

        self.cursor_timer = QTimer(self)
        self.cursor_timer.timeout.connect(self.blink_cursor)
        self.cursor_timer.start(500)

    def animate_title(self):
        if not self.title_deleting:
            self.title_index += 1

            if self.title_index >= len(self.title_text):
                self.title_index = len(self.title_text)
                self.title_deleting = True
        else:
            self.title_index -= 1

            if self.title_index <= 0:
                self.title_index = 0
                self.title_deleting = False

        self.update_title_text()

    def blink_cursor(self):
        self.cursor_visible = not self.cursor_visible
        self.update_title_text()

    def update_title_text(self):
        text = self.title_text[:self.title_index]
        cursor = "_" if self.cursor_visible else " "
        self.title_label.setText(text + cursor)

    # Mouse velocity toggle
    def mouse_velocity_enabled(self):
        return self.mouse_vel_button.isChecked()

    def on_mouse_velocity_toggled(self, checked):
        self.mouse_vel_button.setText(
            f"MOUSE VELOCITY: {'ON' if checked else 'OFF'}"
        )
        self.status_label.setText(
            "MOUSE VELOCITY ON (top of pad = soft, bottom = hard)"
            if checked else "MOUSE VELOCITY OFF (clicks play at 127)"
        )

    # Momentary Shift / dual-bank control
    def _update_shift_button(self):
        state = "B" if self.active_bank == "B" else "A"
        self.shift_button.setText(f"SHIFT: {bank_label(state)}")
        color = ACCENT if state == "B" else TEXT
        border = ACCENT if state == "B" else "#373c48"
        self.shift_button.setStyleSheet(f"""
            QPushButton {{ background-color: {PANEL}; color: {color};
                border: 1px solid {border}; border-radius: 5px; padding: 8px 11px; }}
            QPushButton:hover {{ border: 1px solid {ACCENT}; color: {ACCENT}; }}
        """)

    def _set_active_bank(self, bank):
        bank = "B" if bank == "B" else "A"
        if self.active_bank == bank:
            return
        self.active_bank = bank
        self._update_shift_button()
        self.refresh_grid()

    def show_shift_menu(self):
        menu = QMenu(self)
        key_text = QKeySequence(self.shift_key).toString() if self.shift_key is not None else "Not assigned"
        midi_text = midi_note_to_name(self.shift_midi_note) if self.shift_midi_note is not None else "Not assigned"
        key_action = menu.addAction(f"Assign keyboard key…  [{key_text}]")
        midi_action = menu.addAction(f"Learn MIDI button…  [{midi_text}]")
        clear_key = menu.addAction("Clear keyboard key")
        clear_midi = menu.addAction("Clear MIDI button")
        menu.addSeparator()
        menu.addAction("Momentary mode (hold to use Bank 2)").setEnabled(False)
        selected = menu.exec(self.shift_button.mapToGlobal(self.shift_button.rect().bottomLeft()))
        if selected == key_action:
            self.shift_key_capture = True
            self.status_label.setText("SHIFT SETUP: Press the keyboard key to use as Shift")
        elif selected == midi_action:
            self.shift_midi_learning = True
            self.status_label.setText("SHIFT SETUP: Press a MIDI button/note")
        elif selected == clear_key:
            self._push_undo()
            self.shift_key = None
            self.shift_key_capture = False
            self._update_title()
            self.status_label.setText("SHIFT KEY CLEARED")
        elif selected == clear_midi:
            self._push_undo()
            self.shift_midi_note = None
            self.shift_pressed = False
            self._set_active_bank("A")
            self._update_title()
            self.status_label.setText("SHIFT MIDI CLEARED")

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.ApplicationDeactivate:
            self.shift_pressed = False
            self._set_active_bank("A")
            self._set_shift_modifier(False)
        if event.type() == QEvent.Type.WindowDeactivate and watched is self:
            self.shift_pressed = False
            self._set_active_bank("A")
            self._set_shift_modifier(False)
        if event.type() in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            # Track the physical keyboard SHIFT key (0-150% volume mode while held)
            if event.key() == Qt.Key.Key_Shift:
                self._set_shift_modifier(event.type() == QEvent.Type.KeyPress)
            if QApplication.activeWindow() is self:
                key = event.key()
                if event.type() == QEvent.Type.KeyPress and self.shift_key_capture:
                    if key not in (Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Meta):
                        self._push_undo()
                        self.shift_key = key
                        self.shift_key_capture = False
                        self._update_title()
                        self.status_label.setText(f"SHIFT KEY ASSIGNED: {QKeySequence(key).toString()}")
                    return True
                if self.shift_key is not None and key == self.shift_key:
                    if event.type() == QEvent.Type.KeyPress and not event.isAutoRepeat():
                        self.shift_pressed = True
                        self._set_active_bank("B")
                    elif event.type() == QEvent.Type.KeyRelease and not event.isAutoRepeat():
                        self.shift_pressed = False
                        self._set_active_bank("A")
                    return True
        return super().eventFilter(watched, event)

    # MIDI connection & polling
    def start_midi_poller(self):
        self.midi_timer = QTimer(self)
        self.midi_timer.timeout.connect(self.process_midi_queue)
        self.midi_timer.start(5)

    def refresh_midi_ports(self, auto_select_first=False):
        current = self.midi_combo.currentText()
        ports = self.midi.list_inputs()

        self.midi_combo.blockSignals(True)
        self.midi_combo.clear()
        if ports:
            self.midi_combo.addItems(ports)
            if current in ports:
                self.midi_combo.setCurrentText(current)
            elif auto_select_first:
                self.midi_combo.setCurrentIndex(0)
        else:
            self.midi_combo.addItem("No MIDI inputs found")
        self.midi_combo.blockSignals(False)

        has_real_port = len(ports) > 0 and self.midi.available()
        self.midi_connect_btn.setEnabled(has_real_port or self.midi.is_connected())

        if not self.midi.available():
            self.midi_status_label.setText("PYGAME MIDI MISSING")
            self.midi_status_label.setToolTip(MIDI_IMPORT_ERROR or "")
            self.midi_status_label.setStyleSheet(f"color: {MUTED};")
        elif self.midi.is_connected():
            self.midi_status_label.setText(f"CONNECTED: {self.midi.connected_port}")
            self.midi_status_label.setStyleSheet(f"color: {ACCENT};")
        else:
            self.midi_status_label.setText("DISCONNECTED")
            self.midi_status_label.setStyleSheet(f"color: {MUTED};")

    def toggle_midi_connection(self):
        if self.midi.is_connected():
            self.learning_pad_id = None
            self.shift_pressed = False
            self.shift_midi_learning = False
            self._set_active_bank("A")
            self.midi.disconnect()
            self.midi_connect_btn.setText("CONNECT MIDI")
            self.midi_status_label.setText("DISCONNECTED")
            self.midi_status_label.setStyleSheet(f"color: {MUTED};")
            self.status_label.setText("MIDI DISCONNECTED")
            self._update_learn_button_text()
            return

        port_name = self.midi_combo.currentText()
        if not port_name or port_name == "No MIDI inputs found":
            self.status_label.setText("NO MIDI INPUT SELECTED")
            return

        ok, msg = self.midi.connect(port_name)
        if ok:
            self.midi_connect_btn.setText("DISCONNECT")
            self.midi_status_label.setText(f"CONNECTED: {port_name}")
            self.midi_status_label.setStyleSheet(f"color: {ACCENT};")
        else:
            self.midi_connect_btn.setText("CONNECT MIDI")
            self.midi_status_label.setText("MIDI ERROR")
            self.midi_status_label.setStyleSheet(f"color: {MUTED};")
        self.status_label.setText(msg)

    def toggle_midi_learn(self):
        if not self.selected_pad:
            return

        if self.learning_pad_id == self.selected_pad["id"]:
            self.learning_pad_id = None
            self.status_label.setText("MIDI LEARN CANCELLED")
        else:
            self.learning_pad_id = self.selected_pad["id"]
            self.status_label.setText(
                f"MIDI LEARN: Hit a pad/key for {self.selected_pad['name']}"
            )

        self._update_learn_button_text()

    def clear_selected_midi_note(self):
        if not self.selected_pad:
            return
        if self.learning_pad_id == self.selected_pad["id"]:
            self.learning_pad_id = None
        self._push_undo()
        self.selected_pad["midi_note"] = None
        self.select_pad(self.selected_pad)
        self.refresh_grid()
        self._update_title()
        self.status_label.setText(f"CLEARED MIDI NOTE: {self.selected_pad['name']}")

    def _update_learn_button_text(self):
        is_learning = (
            self.selected_pad is not None
            and self.learning_pad_id == self.selected_pad["id"]
        )
        if is_learning:
            self.learn_button.setText("LISTENING...")
            self.learn_button.setStyleSheet(f"""
                QPushButton {{
                    background-color: {ACCENT};
                    color: {BG};
                    border: 1px solid {ACCENT};
                    border-radius: 5px;
                    padding: 8px 11px;
                }}
                QPushButton:disabled {{
                    color: {MUTED};
                    border: 1px solid #262a33;
                    background-color: #14171d;
                }}
            """)
        else:
            self.learn_button.setText("MIDI LEARN")
            self.learn_button.setStyleSheet(f"""
                QPushButton {{
                    background-color: {PANEL};
                    color: {TEXT};
                    border: 1px solid #373c48;
                    border-radius: 5px;
                    padding: 8px 11px;
                }}
                QPushButton:hover {{
                    border: 1px solid {ACCENT};
                    color: {ACCENT};
                }}
                QPushButton:disabled {{
                    color: {MUTED};
                    border: 1px solid #262a33;
                    background-color: #14171d;
                }}
            """)

    def process_midi_queue(self):
        self.midi.poll()

        while True:
            try:
                event_type, note, velocity = self.midi_queue.get_nowait()
            except queue.Empty:
                break

            if event_type == "note_on":
                self._handle_midi_note_on(note, velocity)
            elif event_type == "note_off":
                self._handle_midi_note_off(note)

    def _handle_midi_note_on(self, note, velocity):
        if self.shift_midi_learning:
            self.shift_midi_learning = False
            self._push_undo()
            self.shift_midi_note = note
            self._update_title()
            self.shift_pressed = True
            self._set_active_bank("B")
            self.status_label.setText(f"SHIFT MIDI ASSIGNED: {midi_note_to_name(note)}")
            return

        if self.shift_midi_note is not None and note == self.shift_midi_note:
            self.shift_pressed = True
            self._set_active_bank("B")
            return

        if self.learning_pad_id is not None:
            target_pad = next(
                (p for p in self.pads if p["id"] == self.learning_pad_id),
                None
            )
            self.learning_pad_id = None

            if target_pad is not None:
                self._push_undo()
                target_pad["midi_note"] = note
                if self.selected_pad and self.selected_pad["id"] == target_pad["id"]:
                    self.select_pad(target_pad)
                self.refresh_grid()
                self._update_title()
                self._update_learn_button_text()
                self.status_label.setText(
                    f"MAPPED {midi_note_to_name(note)} -> {target_pad['name']}"
                )
                return

        matched_pads = [p for p in self.pads if p.get("midi_note") == note]
        if not matched_pads:
            return

        held_list = []
        triggered = []

        for pad in matched_pads:
            try:
                play_pad = self._pad_for_playback(pad)
                is_hold = play_pad.get("mode", "One-shot") == "Hold"
                voice_id, layer_index = self.engine.play(play_pad, velocity=velocity)
                triggered.append(
                    pad["name"] + self._layer_tag(pad, layer_index)
                )
                tile = self.buttons.get(pad["id"])
                if tile is not None:
                    tile.flash()
                if is_hold:
                    held_list.append((pad["id"], voice_id))
            except Exception as error:
                self.status_label.setText(f"MIDI PLAY ERR: {error}")

        if held_list:
            self.midi_holding_voices[note] = held_list

        if triggered:
            self.status_label.setText(
                f"MIDI {midi_note_to_name(note)} (V:{velocity}) -> {', '.join(triggered)}"
            )

    def _handle_midi_note_off(self, note):
        if self.shift_midi_note is not None and note == self.shift_midi_note:
            self.shift_pressed = False
            self._set_active_bank("A")
            return

        held_list = self.midi_holding_voices.pop(note, None)
        if not held_list:
            return

        for _, voice_id in held_list:
            self.engine.stop_voice(voice_id)

        self.status_label.setText(f"MIDI NOTE OFF: {midi_note_to_name(note)}")

    def _layer_tag(self, pad, layer_index):
        if len(get_pad_layers(pad, self.active_bank)) > 1:
            return f" [L{layer_index + 1}]"
        return ""

    def _set_pad_controls_enabled(self, enabled):
        for widget in (
            self.wav_button,
            self.bank_a_button,
            self.bank_b_button,
            self.layer_list,
            self.add_layer_button,
            self.layer_range_button,
            self.remove_layer_button,
            self.learn_button,
            self.clear_midi_button,
            self.curve_combo,
            self.sens_slider,
            self.bright_slider,
            self.volume_slider,
            self.pitch_slider,
            self.pan_slider,
            self.mode_combo,
            self.rename_button,
            self.color_button,
            self.delete_button,
        ):
            widget.setEnabled(enabled)

    # ------------------------------------------------------------------
    # Undo / redo, pad clipboard, dirty-state tracking
    # ------------------------------------------------------------------
    def _state_core(self):
        return {
            "pads": self.pads,
            "next_id": self.next_id,
            "shift_key": self.shift_key,
            "shift_midi_note": self.shift_midi_note,
        }

    def _is_dirty(self):
        return self._state_core() != self._clean_state

    def _snapshot(self):
        return {
            "pads": copy.deepcopy(self.pads),
            "next_id": self.next_id,
            "shift_key": self.shift_key,
            "shift_midi_note": self.shift_midi_note,
            "selected_id": self.selected_pad["id"] if self.selected_pad else None,
        }

    def _snapshot_core(self, snapshot):
        return {
            "pads": snapshot["pads"],
            "next_id": snapshot["next_id"],
            "shift_key": snapshot["shift_key"],
            "shift_midi_note": snapshot["shift_midi_note"],
        }

    def _push_undo(self):
        self.undo_stack.append(self._snapshot())
        if len(self.undo_stack) > 100:
            self.undo_stack.pop(0)
        self.redo_stack.clear()
        self._update_undo_buttons()

    def _begin_slider_edit(self):
        if self._drag_snapshot is None:
            self._drag_snapshot = self._snapshot()

    def _end_slider_edit(self):
        snapshot = self._drag_snapshot
        self._drag_snapshot = None
        if snapshot is not None and self._snapshot_core(snapshot) != self._state_core():
            self.undo_stack.append(snapshot)
            if len(self.undo_stack) > 100:
                self.undo_stack.pop(0)
            self.redo_stack.clear()
            self._update_undo_buttons()

    def _restore_snapshot(self, snapshot):
        self.pads = copy.deepcopy(snapshot["pads"])
        self.next_id = snapshot["next_id"]
        self.shift_key = snapshot["shift_key"]
        self.shift_midi_note = snapshot["shift_midi_note"]
        self.learning_pad_id = None
        self.shift_midi_learning = False
        self.shift_key_capture = False
        self.shift_pressed = False
        self.active_bank = "A"
        self.holding_voices.clear()
        self.midi_holding_voices.clear()
        self.engine.stop_all()
        selected_id = snapshot.get("selected_id")
        self.selected_pad = next(
            (p for p in self.pads if p["id"] == selected_id), None
        )
        if self.selected_pad is None and self.pads:
            self.selected_pad = self.pads[0]
        self.refresh_grid()

    def undo(self):
        if not self.undo_stack:
            return
        self.redo_stack.append(self._snapshot())
        self._restore_snapshot(self.undo_stack.pop())
        self._update_undo_buttons()
        self._update_title()
        self.status_label.setText("UNDO")

    def redo(self):
        if not self.redo_stack:
            return
        self.undo_stack.append(self._snapshot())
        self._restore_snapshot(self.redo_stack.pop())
        self._update_undo_buttons()
        self._update_title()
        self.status_label.setText("REDO")

    def _update_undo_buttons(self):
        self.undo_button.setEnabled(bool(self.undo_stack))
        self.redo_button.setEnabled(bool(self.redo_stack))

    def _clear_history(self):
        self.undo_stack.clear()
        self.redo_stack.clear()
        self._drag_snapshot = None
        self._update_undo_buttons()

    def _update_title(self):
        name = Path(self.current_profile_path).name if self.current_profile_path else "untitled"
        star = " *" if self._is_dirty() else ""
        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION} — {name}{star}")

    def _confirm_unsaved_changes(self):
        """True = safe to continue (saved or discarded), False = user cancelled."""
        if not self._is_dirty():
            return True
        answer = QMessageBox.question(
            self,
            "Unsaved Changes",
            "You have unsaved changes.\nDo you want to save before continuing?",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if answer == QMessageBox.StandardButton.Save:
            return self.save_profile()
        if answer == QMessageBox.StandardButton.Discard:
            return True
        return False

    # ------------------------------------------------------------------
    # Auto-update (startup check against GitHub releases)
    # ------------------------------------------------------------------
    def _start_update_check(self):
        """Non-blocking check for a newer release at startup (packaged exe only)."""
        if not getattr(sys, "frozen", False):
            return
        try:
            threading.Thread(target=self._check_for_updates, daemon=True).start()
        except Exception:
            pass

    def _check_for_updates(self):
        """Ask GitHub for the latest release; if newer, download it, replace the exe and relaunch."""
        try:
            request = urllib.request.Request(
                UPDATE_LATEST_RELEASE_API,
                headers={
                    "User-Agent": f"Node1/{APP_VERSION}",
                    "Accept": "application/vnd.github+json",
                },
            )
            with urllib.request.urlopen(request, timeout=UPDATE_CHECK_TIMEOUT) as response:
                data = json.loads(response.read().decode("utf-8", errors="replace"))

            tag = str(data.get("tag_name") or "")
            if not is_newer_version(tag, APP_VERSION):
                return

            asset_url = ""
            for asset in data.get("assets") or []:
                if str(asset.get("name", "")).lower().endswith(".exe"):
                    asset_url = str(asset.get("browser_download_url") or "")
                    break
            if not asset_url:
                return

            if self._is_dirty():
                return   # never interrupt unsaved edits; next launch will update

            target_exe = os.path.abspath(sys.executable)
            update_dir = os.path.join(tempfile.gettempdir(), "Node1_update")
            os.makedirs(update_dir, exist_ok=True)
            new_exe = os.path.join(update_dir, os.path.basename(target_exe))

            if not download_update_asset(asset_url, new_exe):
                return
            if apply_update_and_restart(new_exe, target_exe):
                os._exit(0)   # the batch script replaces the exe and opens the new version
        except Exception:
            return   # no internet / timeout / private repo / no release: ignore silently

    # Pad management
    def add_pad(self):
        self._push_undo()
        pad = default_pad(self.next_id)
        self.next_id += 1

        self.pads.append(pad)
        self.select_pad(pad)
        self.refresh_grid()
        self._update_title()

        self.status_label.setText(f"CREATED {pad['name']}")

    def duplicate_pad(self, pad):
        self._push_undo()
        new_id = self.next_id
        self.next_id += 1
        duplicated = copy.deepcopy(pad)
        duplicated["id"] = new_id
        duplicated["name"] = f"{pad['name']} Copy"
        duplicated["midi_note"] = None
        index = next(
            (i for i, p in enumerate(self.pads) if p is pad),
            len(self.pads) - 1,
        )
        self.pads.insert(index + 1, duplicated)
        self.selected_pad = duplicated
        self.refresh_grid()
        self._update_title()
        self.status_label.setText(
            f"DUPLICATED: {pad['name']} -> {duplicated['name']} (MIDI note cleared)"
        )

    def copy_pad(self, pad):
        self.pad_clipboard = copy.deepcopy(pad)
        self.status_label.setText(
            f"COPIED: {pad['name']}  (right-click another pad -> Paste Pad)"
        )

    def paste_pad(self, pad):
        if self.pad_clipboard is None:
            self.status_label.setText("NOTHING COPIED YET")
            return
        self._push_undo()
        source_name = self.pad_clipboard.get("name", "Pad")
        defaults = default_pad(pad["id"])
        for key in (
            "color", "wav", "layers", "volume", "pitch", "pan", "mode",
            "velocity_curve", "vel_sensitivity", "brightness", "shift_b",
        ):
            pad[key] = copy.deepcopy(self.pad_clipboard.get(key, defaults[key]))
        self.select_pad(pad)
        self.refresh_grid()
        self._update_title()
        self.status_label.setText(f"PASTED '{source_name}' INTO: {pad['name']}")

    def shift_select_pad(self, pad):
        self.select_pad(pad)
        self.status_label.setText(f"SELECTED: {pad['name']}")

    def refresh_grid(self):
        while self.grid.count():
            item = self.grid.takeAt(0)
            widget = item.widget()

            if widget:
                widget.deleteLater()

        self.buttons = {}

        for index, pad in enumerate(self.pads):
            row = index // COLUMNS
            column = index % COLUMNS

            button = PadButton(
                pad,
                on_shift_select=self.shift_select_pad,
                velocity_enabled=self.mouse_velocity_enabled,
                active_bank=self.active_bank
            )
            self.buttons[pad["id"]] = button

            button.pressed.connect(
                lambda p=pad, b=button: self.pad_pressed(p, b)
            )

            button.released.connect(
                lambda p=pad, b=button: self.pad_released(p, b)
            )

            button.setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu
            )

            button.customContextMenuRequested.connect(
                lambda pos, p=pad, b=button:
                    self.show_pad_menu(p, b, pos)
            )

            self.grid.addWidget(button, row, column)

        self.pad_count_label.setText(f"{len(self.pads)} PADS")
        self._update_shift_button()

        if self.selected_pad:
            matching = next(
                (
                    p for p in self.pads
                    if p["id"] == self.selected_pad["id"]
                ),
                None
            )
            self.select_pad(matching)
        else:
            self.select_pad(None)

    def set_edit_bank(self, bank):
        self.edit_bank = "B" if bank == "B" else "A"
        self._update_bank_buttons()
        if self.selected_pad:
            self.select_pad(self.selected_pad)

    def _update_bank_buttons(self):
        for bank, button in (("A", self.bank_a_button), ("B", self.bank_b_button)):
            selected = self.edit_bank == bank
            color = ACCENT if selected else TEXT
            border = ACCENT if selected else "#373c48"
            button.setStyleSheet(f"""
                QPushButton {{ background-color: {PANEL}; color: {color};
                    border: 1px solid {border}; border-radius: 5px; padding: 6px 6px; }}
                QPushButton:hover {{ border: 1px solid {ACCENT}; color: {ACCENT}; }}
            """)

    def _shift_held(self):
        """True while the real keyboard SHIFT key is held down (the capital-letters key)."""
        return self.shift_modifier_down or bool(
            QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier
        )

    def _set_shift_modifier(self, down):
        down = bool(down)
        if down == self.shift_modifier_down:
            return
        self.shift_modifier_down = down
        self._configure_volume_slider()
        # Re-show the selected bank's stored volume inside the new slider range
        if self.selected_pad:
            settings = get_bank_settings(self.selected_pad, self.edit_bank)
            self.volume_slider.blockSignals(True)
            self.volume_slider.setValue(settings["volume"])
            self.volume_slider.blockSignals(False)

    def _configure_volume_slider(self):
        """Volume slider always spans 0-150%; while keyboard SHIFT is held it steps/snaps by 5%."""
        slider = self.volume_slider
        was_blocked = slider.blockSignals(True)
        slider.setRange(0, MAX_VOLUME)
        slider.setSingleStep(SHIFT_VOLUME_STEP if self._shift_held() else 1)
        slider.setPageStep(10)
        slider.blockSignals(was_blocked)

    def _edit_target(self, pad):
        """Sound-settings dict for the bank selected in EDIT BANK (1 = pad, 2 = shift_b)."""
        if self.edit_bank == "B":
            return ensure_bank_settings(pad)
        return pad

    def _pad_for_playback(self, pad):
        """Build a playback view without mutating the saved pad data."""
        if self.active_bank == "A":
            return pad
        bank_b = pad.get("shift_b") or {}
        layers_b = bank_b.get("layers") or []
        wav_b = bank_b.get("wav", "")
        # No Bank 2 sound: the Bank 1 (first) sound and its settings play in both banks.
        if not layers_b and not wav_b:
            return pad
        result = dict(pad)
        result["wav"] = wav_b
        result["layers"] = layers_b
        result.update(get_bank_settings(pad, "B"))
        return result

    def refresh_layer_list(self):
        row = self.layer_list.currentRow()

        self.layer_list.blockSignals(True)
        self.layer_list.clear()

        pad = self.selected_pad
        if pad:
            bank_data = pad if self.edit_bank == "A" else pad.get("shift_b", {})
            layers = bank_data.get("layers") or []
        else:
            layers = []

        for index, layer in enumerate(layers):
            name = Path(layer["wav"]).name
            self.layer_list.addItem(
                f"{index + 1}. {name}   [{layer['vel_min']}-{layer['vel_max']}]"
            )

        if layers:
            self.layer_list.setCurrentRow(min(max(row, 0), len(layers) - 1))

        self.layer_list.blockSignals(False)

    def select_pad(self, pad):
        self.selected_pad = pad

        if not pad:
            self.selected_label.setText("No pad selected")
            self.wav_label.setText("No sample assigned")
            self.wav_button.setText("IMPORT WAV")
            self.midi_note_label.setText("MIDI Note: Unassigned")
            self.layer_list.clear()
            self._update_learn_button_text()
            self._set_pad_controls_enabled(False)
            return

        self._set_pad_controls_enabled(True)
        self.selected_label.setText(pad["name"])

        bank_data = pad if self.edit_bank == "A" else pad.setdefault("shift_b", {"wav": "", "layers": []})
        layers = bank_data.get("layers") or []
        wav = bank_data.get("wav", "")

        self._update_bank_buttons()
        if layers:
            self.wav_label.setText(f"BANK {bank_label(self.edit_bank)} · {len(layers)} velocity layers")
            self.wav_button.setText("REPLACE LAYER")
        else:
            self.wav_label.setText(
                (f"BANK {bank_label(self.edit_bank)} · " + Path(wav).name) if wav else f"BANK {bank_label(self.edit_bank)} · No sample assigned"
            )
            self.wav_button.setText("IMPORT WAV")

        self.refresh_layer_list()

        self.midi_note_label.setText(
            f"MIDI Note: {midi_note_to_name(pad.get('midi_note'))}"
        )
        self._update_learn_button_text()

        sliders_and_combos = (
            self.curve_combo,
            self.sens_slider,
            self.bright_slider,
            self.volume_slider,
            self.pitch_slider,
            self.pan_slider,
            self.mode_combo,
        )
        for widget in sliders_and_combos:
            widget.blockSignals(True)

        # Show the settings of the bank selected in EDIT BANK (each bank has its own)
        settings = get_bank_settings(pad, self.edit_bank)
        self._configure_volume_slider()

        curve = settings["velocity_curve"]
        if curve not in VELOCITY_CURVES:
            curve = "Normal"
        self.curve_combo.setCurrentText(curve)

        self.sens_slider.setValue(settings["vel_sensitivity"])
        self.bright_slider.setValue(settings["brightness"])
        self.volume_slider.setValue(settings["volume"])
        self.pitch_slider.setValue(settings["pitch"])
        self.pan_slider.setValue(settings["pan"])

        mode = settings["mode"]
        self.mode_combo.setCurrentText(mode if mode in ("One-shot", "Hold") else "One-shot")

        for widget in sliders_and_combos:
            widget.blockSignals(False)

        self.sens_label.setText(
            f"Velocity sensitivity: {settings['vel_sensitivity']}%"
        )
        self.bright_label.setText(
            f"Velocity > brightness: {settings['brightness']}%"
        )
        self.volume_label.setText(
            f"Volume: {settings['volume']}%"
        )

        self.pitch_label.setText(
            f"Pitch: {settings['pitch']} semitones"
        )

        pan = settings["pan"]
        pan_text = "Center" if pan == 0 else (
            f"{abs(pan)}% {'Left' if pan < 0 else 'Right'}"
        )

        self.pan_label.setText(f"Pan: {pan_text}")

    # Playback
    def pad_pressed(self, pad, button):
        if QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.select_pad(pad)
            return

        velocity = getattr(button, "click_velocity", 127)
        play_pad = self._pad_for_playback(pad)
        is_hold = play_pad.get("mode", "One-shot") == "Hold"
        if not get_pad_layers(play_pad):
            self.select_pad(pad)
            self.status_label.setText(f"BANK {bank_label(self.active_bank)} EMPTY: {pad['name']}")
            return

        try:
            voice_id, layer_index = self.engine.play(play_pad, velocity=velocity)
        except Exception as error:
            self.select_pad(pad)
            self.show_audio_error(error)
            return

        if is_hold:
            self.holding_voices[pad["id"]] = voice_id

        button.flash()
        self.select_pad(pad)
        self.status_label.setText(
            f"{'HOLDING' if is_hold else 'PLAYING'}: {pad['name']}"
            f"  V:{velocity}{self._layer_tag(pad, layer_index)}"
        )

    def pad_released(self, pad, button):
        voice_id = self.holding_voices.pop(
            pad["id"], None
        )

        if voice_id is not None:
            self.engine.stop_voice(voice_id)
            self.status_label.setText(
                f"STOPPED: {pad['name']}"
            )

    def stop_all(self):
        self.engine.stop_all()
        self.holding_voices.clear()
        self.midi_holding_voices.clear()
        self.status_label.setText("ALL AUDIO STOPPED")

    def show_audio_error(self, error):
        self.status_label.setText("PLAYBACK ERROR")

        QMessageBox.warning(
            self,
            "Audio Playback Error",
            str(error)
        )

    # Pad settings
    def import_selected_wav(self):
        pad = self.selected_pad

        if not pad:
            return

        bank_data = pad if self.edit_bank == "A" else pad.setdefault("shift_b", {"wav": "", "layers": []})
        layers = bank_data.get("layers") or []

        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select WAV File",
            "",
            "WAV Audio (*.wav)"
        )

        if not file_path:
            return

        try:
            self.engine.load_sample(file_path)
            self._push_undo()

            if layers:
                row = self.layer_list.currentRow()
                if not (0 <= row < len(layers)):
                    row = 0
                layers[row]["wav"] = file_path
                bank_data["wav"] = layers[0]["wav"]
            else:
                bank_data["wav"] = file_path

            self.select_pad(pad)
            self.refresh_grid()
            self._update_title()
            self.status_label.setText(
                "LAYER REPLACED" if layers else "WAV IMPORTED"
            )

        except Exception as error:
            self.show_audio_error(error)

    # Layers
    def add_layer(self):
        pad = self.selected_pad

        if not pad:
            return

        file_paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Select Layer WAV File(s) - softest first",
            "",
            "WAV Audio (*.wav)"
        )

        if not file_paths:
            return

        bank_data = pad if self.edit_bank == "A" else pad.setdefault("shift_b", {"wav": "", "layers": []})

        loaded_paths = []
        for path in file_paths:
            try:
                self.engine.load_sample(path)
            except Exception as error:
                self.show_audio_error(error)
                continue
            loaded_paths.append(path)

        if not loaded_paths:
            return

        self._push_undo()
        layers = bank_data.setdefault("layers", [])

        # The pad's existing single sample becomes the first (softest) layer
        if not layers and bank_data.get("wav"):
            layers.append({"wav": bank_data["wav"], "vel_min": 1, "vel_max": 127})

        for path in loaded_paths:
            layers.append({"wav": path, "vel_min": 1, "vel_max": 127})
        added = len(loaded_paths)

        redistribute_layers(layers)
        bank_data["wav"] = layers[0]["wav"]

        self.select_pad(pad)
        self.refresh_grid()
        self._update_title()
        self.status_label.setText(
            f"ADDED {added} LAYER(S) - {len(layers)} TOTAL"
        )

    def edit_layer_range(self):
        pad = self.selected_pad

        if not pad:
            return

        bank_data = pad if self.edit_bank == "A" else pad.setdefault("shift_b", {"wav": "", "layers": []})
        layers = bank_data.get("layers") or []
        row = self.layer_list.currentRow()

        if not (0 <= row < len(layers)):
            self.status_label.setText("SELECT A LAYER FIRST")
            return

        layer = layers[row]

        vel_min, ok = QInputDialog.getInt(
            self, "Layer Range", "Minimum velocity (1-127):",
            layer["vel_min"], 1, 127
        )
        if not ok:
            return

        vel_max, ok = QInputDialog.getInt(
            self, "Layer Range", "Maximum velocity:",
            max(layer["vel_max"], vel_min), vel_min, 127
        )
        if not ok:
            return

        self._push_undo()
        layer["vel_min"] = vel_min
        layer["vel_max"] = vel_max
        layers.sort(key=lambda item: item["vel_min"])
        bank_data["wav"] = layers[0]["wav"]

        self.select_pad(pad)
        self.refresh_grid()
        self._update_title()
        self.status_label.setText("LAYER RANGE UPDATED")

    def remove_layer(self):
        pad = self.selected_pad

        if not pad:
            return

        bank_data = pad if self.edit_bank == "A" else pad.setdefault("shift_b", {"wav": "", "layers": []})
        layers = bank_data.get("layers") or []
        row = self.layer_list.currentRow()

        if not (0 <= row < len(layers)):
            self.status_label.setText("SELECT A LAYER FIRST")
            return

        self._push_undo()
        layers.pop(row)

        if layers:
            redistribute_layers(layers)
            bank_data["wav"] = layers[0]["wav"]
        else:
            bank_data["wav"] = ""

        self.select_pad(pad)
        self.refresh_grid()
        self._update_title()
        self.status_label.setText("LAYER REMOVED")

    def rename_selected(self):
        pad = self.selected_pad

        if not pad:
            return

        name, accepted = QInputDialog.getText(
            self,
            "Rename Pad",
            "Enter a new name:",
            text=pad["name"]
        )

        if accepted and name.strip():
            self._push_undo()
            pad["name"] = name.strip()
            self.select_pad(pad)
            self.refresh_grid()
            self._update_title()
            self.status_label.setText(f"RENAMED TO {pad['name']}")

    def color_selected(self):
        pad = self.selected_pad

        if not pad:
            return

        initial = QColor(pad.get("color", "#343a46"))
        if not initial.isValid():
            initial = QColor("#343a46")

        color = QColorDialog.getColor(
            initial,
            self,
            "Select Pad Color"
        )

        if color.isValid():
            self._push_undo()
            pad["color"] = color.name()
            self.select_pad(pad)
            self.refresh_grid()
            self._update_title()
            self.status_label.setText(f"COLOR UPDATED: {pad['name']}")

    def remove_bank_sound(self, pad, bank):
        """Remove the sound assigned to ONE bank (1 or 2) only, keeping the pad."""
        bank = "B" if bank == "B" else "A"
        self._push_undo()
        if bank == "B":
            # keep Bank 2's own sound settings, only remove its sound
            existing = pad.get("shift_b") or {}
            cleared = {"wav": "", "layers": []}
            for key in BANK_SETTING_KEYS:
                cleared[key] = existing.get(key, pad.get(key, BANK_SETTING_DEFAULTS[key]))
            pad["shift_b"] = cleared
        else:
            pad["wav"] = ""
            pad["layers"] = []

        if self.learning_pad_id == pad["id"]:
            self.learning_pad_id = None

        # stop any held voices triggered from this pad
        voice_id = self.holding_voices.pop(pad["id"], None)
        if voice_id is not None:
            self.engine.stop_voice(voice_id)
        for note in list(self.midi_holding_voices.keys()):
            remaining = []
            for pid, vid in self.midi_holding_voices[note]:
                if pid == pad["id"]:
                    self.engine.stop_voice(vid)
                else:
                    remaining.append((pid, vid))
            if remaining:
                self.midi_holding_voices[note] = remaining
            else:
                self.midi_holding_voices.pop(note, None)

        if self.selected_pad and self.selected_pad["id"] == pad["id"]:
            self.select_pad(pad)
        self.refresh_grid()
        self._update_title()
        self.status_label.setText(
            f"BANK {bank_label(bank)} SOUND REMOVED: {pad['name']}"
        )

    def delete_selected(self):
        pad = self.selected_pad
        if pad:
            self.delete_pad(pad)

    def delete_pad(self, pad):
        target_id = pad["id"]
        old_index = next(
            (i for i, p in enumerate(self.pads) if p["id"] == target_id),
            None
        )
        if old_index is None:
            return
        self._push_undo()
        if self.learning_pad_id == target_id:
            self.learning_pad_id = None

        voice_id = self.holding_voices.pop(target_id, None)
        if voice_id is not None:
            self.engine.stop_voice(voice_id)

        for note in list(self.midi_holding_voices.keys()):
            remaining = []
            for pid, vid in self.midi_holding_voices[note]:
                if pid == target_id:
                    self.engine.stop_voice(vid)
                else:
                    remaining.append((pid, vid))
            if remaining:
                self.midi_holding_voices[note] = remaining
            else:
                self.midi_holding_voices.pop(note, None)

        self.pads = [p for p in self.pads if p["id"] != target_id]

        was_selected = (
            self.selected_pad is not None
            and self.selected_pad["id"] == target_id
        )

        if was_selected:
            if self.pads and old_index is not None:
                next_index = min(old_index, len(self.pads) - 1)
                self.selected_pad = self.pads[next_index]
            else:
                self.selected_pad = None

        self.refresh_grid()
        self._update_title()
        self.status_label.setText("PAD DELETED")

    def update_velocity_curve(self, value):
        pad = self.selected_pad
        if pad and value in VELOCITY_CURVES:
            target = self._edit_target(pad)
            if target.get("velocity_curve") != value:
                self._push_undo()
                target["velocity_curve"] = value
                self._update_title()

    def update_sensitivity(self, value):
        pad = self.selected_pad
        if pad:
            if self._drag_snapshot is None:
                self._push_undo()
            self._edit_target(pad)["vel_sensitivity"] = value
            self.sens_label.setText(f"Velocity sensitivity: {value}%")
            self._update_title()

    def update_brightness(self, value):
        pad = self.selected_pad
        if pad:
            if self._drag_snapshot is None:
                self._push_undo()
            self._edit_target(pad)["brightness"] = value
            self.bright_label.setText(f"Velocity > brightness: {value}%")
            self._update_title()

    def update_volume(self, value):
        pad = self.selected_pad
        if not pad:
            return
        if self._shift_held():
            # While the keyboard SHIFT key is held: snap to the closest 5% (on both banks)
            snapped = int(round(int(value) / SHIFT_VOLUME_STEP) * SHIFT_VOLUME_STEP)
            value = max(0, min(MAX_VOLUME, snapped))
            if value != self.volume_slider.value():
                self.volume_slider.blockSignals(True)
                self.volume_slider.setValue(value)
                self.volume_slider.blockSignals(False)
        if self._drag_snapshot is None:
            self._push_undo()
        self._edit_target(pad)["volume"] = value
        self.volume_label.setText(f"Volume: {value}%")
        self._update_title()

    def update_pitch(self, value):
        pad = self.selected_pad
        if pad:
            if self._drag_snapshot is None:
                self._push_undo()
            self._edit_target(pad)["pitch"] = value
            self.pitch_label.setText(
                f"Pitch: {value} semitones"
            )
            self._update_title()

    def update_pan(self, value):
        pad = self.selected_pad
        if pad:
            if self._drag_snapshot is None:
                self._push_undo()
            self._edit_target(pad)["pan"] = value

            pan_text = "Center" if value == 0 else (
                f"{abs(value)}% {'Left' if value < 0 else 'Right'}"
            )

            self.pan_label.setText(f"Pan: {pan_text}")
            self._update_title()

    def update_mode(self, value):
        pad = self.selected_pad
        if pad:
            target = self._edit_target(pad)
            if target.get("mode") != value:
                self._push_undo()
                target["mode"] = value
                self._update_title()

    # Right-click menu
    def show_pad_menu(self, pad, button, position):
        menu = QMenu(self)
        rename = menu.addAction("Rename Pad")
        wav = menu.addAction("Import WAV")
        add_layer = menu.addAction("Add Velocity Layer(s)")
        color = menu.addAction("Change Color")
        learn = menu.addAction("MIDI Learn")
        clear_midi = menu.addAction("Clear MIDI Note")
        settings = menu.addAction("Pad Settings")
        duplicate = menu.addAction("Duplicate Pad")
        copy_pad = menu.addAction("Copy Pad")
        paste_pad = menu.addAction("Paste Pad")
        paste_pad.setEnabled(self.pad_clipboard is not None)
        menu.addSeparator()
        remove_bank_1 = menu.addAction("Remove Sound from Bank 1")
        remove_bank_1.setEnabled(bank_has_sound(pad, "A"))
        remove_bank_2 = menu.addAction("Remove Sound from Bank 2")
        remove_bank_2.setEnabled(bank_has_sound(pad, "B"))
        menu.addSeparator()
        delete = menu.addAction("Delete Pad")

        selected = menu.exec(button.mapToGlobal(position))

        if selected == rename:
            self.select_pad(pad)
            self.rename_selected()

        elif selected == wav:
            self.select_pad(pad)
            self.import_selected_wav()

        elif selected == add_layer:
            self.select_pad(pad)
            self.add_layer()

        elif selected == color:
            self.select_pad(pad)
            self.color_selected()

        elif selected == learn:
            self.select_pad(pad)
            self.learning_pad_id = None
            self.toggle_midi_learn()

        elif selected == clear_midi:
            self.select_pad(pad)
            self.clear_selected_midi_note()

        elif selected == settings:
            self.select_pad(pad)

        elif selected == duplicate:
            self.select_pad(pad)
            self.duplicate_pad(pad)

        elif selected == copy_pad:
            self.select_pad(pad)
            self.copy_pad(pad)

        elif selected == paste_pad:
            self.paste_pad(pad)

        elif selected == remove_bank_1:
            self.remove_bank_sound(pad, "A")

        elif selected == remove_bank_2:
            self.remove_bank_sound(pad, "B")

        elif selected == delete:
            self.delete_pad(pad)

    # Profile management
    def save_profile(self):
        if self.current_profile_path:
            suggested = Path(self.current_profile_path).name
        else:
            suggested = "node1_profile.json"

        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Node 1 Profile",
            suggested,
            "JSON Files (*.json)"
        )

        if not file_path:
            return False
        if not file_path.lower().endswith(".json"):
            file_path += ".json"

        data = {
            "version": 7,
            "next_id": self.next_id,
            "shift_key": self.shift_key,
            "shift_midi_note": self.shift_midi_note,
            "pads": self.pads
        }

        try:
            with open(file_path, "w", encoding="utf-8") as file:
                json.dump(data, file, indent=4)

            self.current_profile_path = file_path
            self._clean_state = copy.deepcopy(self._state_core())
            self._update_title()
            self.status_label.setText(f"PROFILE SAVED: {Path(file_path).name}")
            return True

        except Exception as error:
            QMessageBox.critical(
                self,
                "Save Error",
                str(error)
            )
            return False

    def load_profile(self):
        if not self._confirm_unsaved_changes():
            return

        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Load Node 1 Profile",
            "",
            "JSON Files (*.json)"
        )

        if not file_path:
            return

        try:
            with open(file_path, "r", encoding="utf-8") as file:
                data = json.load(file)

            loaded = data.get("pads", [])
            new_pads = []

            for old_pad in loaded:
                pad = default_pad(
                    old_pad.get("id", self.next_id)
                )

                raw_curve = old_pad.get("velocity_curve", "Normal")
                raw_curve = LEGACY_CURVES.get(raw_curve, raw_curve)
                curve = raw_curve if raw_curve in VELOCITY_CURVES else "Normal"

                raw_note = old_pad.get("midi_note", None)
                midi_note = (
                    int(raw_note)
                    if isinstance(raw_note, (int, float)) and not isinstance(raw_note, bool) and 0 <= int(raw_note) <= 127
                    else None
                )

                layers = []
                for layer in old_pad.get("layers") or []:
                    if not isinstance(layer, dict) or not layer.get("wav"):
                        continue
                    vel_min = clamp_int(layer.get("vel_min"), 1, 127, 1)
                    vel_max = clamp_int(layer.get("vel_max"), 1, 127, 127)
                    if vel_max < vel_min:
                        vel_min, vel_max = vel_max, vel_min
                    layers.append({
                        "wav": str(layer["wav"]),
                        "vel_min": vel_min,
                        "vel_max": vel_max,
                    })
                layers.sort(key=lambda item: item["vel_min"])

                wav = old_pad.get("wav", "")
                if layers:
                    wav = layers[0]["wav"]

                raw_b = old_pad.get("shift_b") or {}
                layers_b = []
                for layer in raw_b.get("layers") or []:
                    if not isinstance(layer, dict) or not layer.get("wav"):
                        continue
                    lo = clamp_int(layer.get("vel_min"), 1, 127, 1)
                    hi = clamp_int(layer.get("vel_max"), 1, 127, 127)
                    if hi < lo:
                        lo, hi = hi, lo
                    layers_b.append({"wav": str(layer["wav"]), "vel_min": lo, "vel_max": hi})
                layers_b.sort(key=lambda item: item["vel_min"])
                wav_b = str(raw_b.get("wav", ""))
                if layers_b:
                    wav_b = layers_b[0]["wav"]

                pad.update({
                    "name": old_pad.get("name", pad["name"]),
                    "color": old_pad.get("color", pad["color"]),
                    "wav": wav,
                    "layers": layers,
                    "volume": old_pad.get("volume", 100),
                    "pitch": old_pad.get("pitch", 0),
                    "pan": old_pad.get("pan", 0),
                    "mode": old_pad.get("mode", "One-shot"),
                    "midi_note": midi_note,
                    "velocity_curve": curve,
                    "vel_sensitivity": clamp_int(
                        old_pad.get("vel_sensitivity"), 0, 100, 100
                    ),
                    "brightness": clamp_int(
                        old_pad.get("brightness"), 0, 100, pad["brightness"]
                    ),
                    "shift_b": {"wav": wav_b, "layers": layers_b},
                })

                # Bank 2 has its own sound settings (old profiles inherit Bank 1's values)
                pad["shift_b"].update(normalize_bank_settings(raw_b, pad))

                new_pads.append(pad)

            self.learning_pad_id = None
            self.shift_midi_learning = False
            self.shift_key_capture = False
            self.shift_key = data.get("shift_key")
            self.shift_midi_note = data.get("shift_midi_note")
            if not isinstance(self.shift_midi_note, int) or not 0 <= self.shift_midi_note <= 127:
                self.shift_midi_note = None
            if not isinstance(self.shift_key, int) or self.shift_key <= 0:
                self.shift_key = None
            self.shift_pressed = False
            self._set_active_bank("A")
            self.stop_all()
            self.pads = new_pads

            highest_id = max(
                (p["id"] for p in self.pads),
                default=0
            )

            self.next_id = max(
                data.get("next_id", highest_id + 1),
                highest_id + 1
            )

            missing_wavs = 0
            for pad in self.pads:
                for wav_path in pad_wav_paths(pad):
                    try:
                        self.engine.load_sample(wav_path)
                    except Exception:
                        missing_wavs += 1

            self.selected_pad = self.pads[0] if self.pads else None
            self.refresh_grid()

            self.current_profile_path = file_path
            self._clean_state = copy.deepcopy(self._state_core())
            self._clear_history()
            self._update_title()

            if missing_wavs:
                self.status_label.setText(
                    f"PROFILE LOADED ({missing_wavs} MISSING WAV)"
                )
            else:
                self.status_label.setText("PROFILE LOADED")

        except Exception as error:
            QMessageBox.critical(
                self,
                "Load Error",
                str(error)
            )

    def closeEvent(self, event):
        if not self._confirm_unsaved_changes():
            event.ignore()
            return
        self.learning_pad_id = None
        QApplication.instance().removeEventFilter(self)
        if hasattr(self, "midi_timer"):
            self.midi_timer.stop()
        self.midi.close()
        self.engine.close()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setFont(get_font(10))

    window = MainWindow()
    window.show()

    sys.exit(app.exec())