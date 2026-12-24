# Node 1 — MIDI Sample Control System

A desktop MIDI sample pad controller built with PySide6.

## Features

- Low-latency audio engine (sounddevice + soundfile) with WASAPI low-latency stream setup
- MIDI input support (pygame.midi) with MIDI Learn per pad
- Per-pad velocity layers with editable ranges, velocity curves, sensitivity,
  velocity-to-brightness, volume, pitch, pan, One-shot / Hold modes
- Two sound banks per pad (Bank 1 / Bank 2), switched momentarily with the SHIFT
  key or a learned MIDI note. If Bank 2 has no sound, Bank 1's sound plays in both
  banks
- Each bank has its own sound settings: volume, pitch, pan, velocity curve,
  velocity sensitivity, velocity-to-brightness and playback mode
- Volume goes up to 150%; hold the keyboard SHIFT key to snap it to 5% steps
- Remove a single bank's sound from the pad's right-click menu
- Pad duplication, copy / paste, undo / redo (Ctrl+Z / Ctrl+Y)
- Trigger flash on pad tiles
- JSON profile save / load with unsaved-changes warning
- Startup update check against GitHub Releases: if a newer release exists, the exe
  is downloaded, swapped in and the app reopens automatically (packaged exe only;
  silently skipped when offline or when no release is available)

## Running from source

```bat
python Node1.py
```

Requires: `PySide6`, `numpy`, `sounddevice`, `soundfile`, `pygame-ce` (optional, for MIDI input).

The app's virtual environment lives in `MIDI-Control-Studio\.venv`.

## Profiles

Profiles are JSON files stored in `profiles\`.

## Version

v0.8.0
