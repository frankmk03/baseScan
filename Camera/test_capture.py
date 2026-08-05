#!/usr/bin/env python3
"""
Capture test for the ABS Jena UK1275 camera.

Requires: pyusb, Pillow+numpy  (pip install pyusb pillow numpy)
Linux udev rule (run once):
  echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="0525", ATTR{idProduct}=="a860", MODE="0666"' \
    | sudo tee /etc/udev/rules.d/99-uk1275.rules && sudo udevadm control --reload-rules

Protocol sequence (from capture05):
  1. init_camera()     — device query + config
  2. arm_capture()     — b4 arm + post-arm init (once per power cycle)
  3. exposure_setup()  — ~5 s auto-exposure metering loop
  4. grab_one_frame()  — streaming trigger (2×a3 + post-cmds + 6×a6) + EP 0x88 read
"""

import sys
import time
from pathlib import Path

import usb.core

sys.path.insert(0, str(Path(__file__).parent))
from uk1275_camera import (
    open_device, init_camera, arm_capture, exposure_setup, grab_one_frame,
    decode_frame, get_device_address, FRAME_WIDTH, FRAME_HEIGHT,
)

OUTPUT_DIR = Path("captures")


def save_frame(raw: bytes, stem: str) -> Path:
    OUTPUT_DIR.mkdir(exist_ok=True)

    n = len(raw)
    print(f"  Raw bytes: {n:,}  ({n / (FRAME_WIDTH * FRAME_HEIGHT):.2f}× a full {FRAME_WIDTH}×{FRAME_HEIGHT} frame)")

    # JPEG / PNG pass-through
    if raw[:3] == b"\xff\xd8\xff":
        out = OUTPUT_DIR / f"{stem}.jpg"
        out.write_bytes(raw)
        print(f"  Format: JPEG → {out.name}")
        return out
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        out = OUTPUT_DIR / f"{stem}.png"
        out.write_bytes(raw)
        print(f"  Format: PNG → {out.name}")
        return out

    try:
        from PIL import Image

        if n == FRAME_WIDTH * FRAME_HEIGHT:
            # Full frame — flip, strip blanking columns, rotate 90°
            arr = decode_frame(raw)
            img = Image.fromarray(arr, mode="L")
            out = OUTPUT_DIR / f"{stem}_{FRAME_WIDTH}x{FRAME_HEIGHT}_grey8.png"
            img.save(out)
            print(f"  Rendered as {FRAME_WIDTH}×{FRAME_HEIGHT} greyscale → {out.name}")
            return out

        # Partial frame — render as-is without correction
        import numpy as np
        arr = np.frombuffer(raw, dtype=np.uint8)
        if n >= FRAME_WIDTH * 4:
            h = n // FRAME_WIDTH
            img = Image.fromarray(arr[:FRAME_WIDTH * h].reshape(h, FRAME_WIDTH), mode="L")
            out = OUTPUT_DIR / f"{stem}_{FRAME_WIDTH}x{h}_partial.png"
            img.save(out)
            print(f"  Rendered as {FRAME_WIDTH}×{h} (partial) → {out.name}")
            return out

    except ImportError:
        print("  pip install pillow numpy for image rendering")

    out = OUTPUT_DIR / f"{stem}.bin"
    out.write_bytes(raw)
    print(f"  Saved raw binary → {out.name}")
    return out


def main():
    print("=== UK1275 capture test ===")

    print("Opening camera…")
    try:
        dev = open_device()
    except RuntimeError as e:
        print(f"ERROR: {e}")
        sys.exit(1)

    addr = get_device_address(dev)
    print(f"  USB device address: {addr}  (expected response marker: 0x{0x80 | addr:02x})")

    print("Running init sequence…")
    init_camera(dev, verbose=True)

    print("Arming (b4 + post-arm init)…")
    arm_capture(dev, verbose=True)

    print("Running exposure setup (~5 s)…")
    exposure_setup(dev, verbose=True)

    print("Grabbing frame (2×a3 trigger + 6×a6 pump + EP 0x88 read)…")
    t0 = time.time()
    raw = grab_one_frame(dev)
    elapsed = time.time() - t0
    print(f"  Got {len(raw):,} bytes in {elapsed:.2f} s")

    if not raw:
        print("ERROR: no frame data received.")
        sys.exit(1)

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    stem = f"uk1275_{timestamp}"

    print("Saving…")
    out = save_frame(raw, stem)
    print(f"  → {out}")
    print("Done.")


if __name__ == "__main__":
    main()
