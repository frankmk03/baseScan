#!/usr/bin/env python3
"""Capture a photo from the ESP32 Wrover over USB serial."""

import serial
import sys
import time

PORT     = "/dev/ttyUSB0"   # Windows: "COM3", Mac: "/dev/cu.usbserial-..."
BAUD     = 460800
OUT_FILE = "photo.jpg"

def main():
    print(f"Opening {PORT} at {BAUD} baud...")
    try:
        ser = serial.Serial(PORT, BAUD, timeout=30)
    except serial.SerialException as e:
        print(f"Error: {e}")
        print("Check that the port is correct and no other program (like Serial Monitor) is using it.")
        sys.exit(1)

    # Wait for the ESP32 to boot and signal ready
    print("Waiting for ESP32... (press reset button if nothing happens)")
    while True:
        line = ser.readline().decode(errors="ignore").strip()
        if line == "READY":
            print("ESP32 ready.")
            break
        if line.startswith("ERR:"):
            print(f"ESP32 error: {line}")
            sys.exit(1)

    # Send capture command
    print("Sending capture command...")
    ser.write(b"CAPTURE\n")

    # Read size header
    header = ser.readline().decode(errors="ignore").strip()
    if not header.startswith("IMG_SIZE:"):
        print(f"Unexpected response: {header}")
        sys.exit(1)

    size = int(header.split(":")[1])
    print(f"Receiving {size} bytes...")

    # Read raw JPEG bytes
    data = b""
    while len(data) < size:
        chunk = ser.read(size - len(data))
        if not chunk:
            print("Timeout waiting for image data.")
            sys.exit(1)
        data += chunk

    ser.close()

    with open(OUT_FILE, "wb") as f:
        f.write(data)

    print(f"Saved to {OUT_FILE}  ({size} bytes)")

if __name__ == "__main__":
    main()
