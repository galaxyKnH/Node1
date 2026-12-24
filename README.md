# Node 1 — MIDI Sample Control System

A desktop MIDI sample pad controller built with PySide6.

## Features

- Low-latency audio engine (sounddevice + soundfile) with WASAPI low-latency stream setup
- MIDI input support (pygame.midi) with MIDI Learn per pad
- Per-pad velocity layers with editable ranges, velocity curves, sensitivity,
  velocity-to-brightness, volume, pitch, pan, One-shot / Hold modes
- Two sound banks per pad (Bank 1 / Bank 2), switched momentarily with the SHIFT
  key or a learned MIDI note
- Pad duplication, copy / paste, undo / redo (Ctrl+Z / Ctrl+Y)
- Trigger flash on pad tiles
- JSON profile save / load with unsaved-changes warning

## Running from source

```bat
python temp.py
```

Requires: `PySide6`, `numpy`, `sounddevice`, `soundfile`, `pygame-ce` (optional, for MIDI input).

The app's virtual environment lives in `MIDI-Control-Studio\.venv`.

## Profiles

Profiles are JSON files stored in `profiles\`. They reference WAV files by their
absolute path (samples are kept outside of this repository in
`D:\.Main\FLstudio\DrumSamples\`).

## Version

v0.6.0
