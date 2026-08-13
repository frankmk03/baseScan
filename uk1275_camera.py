"""
ABS Jena UK1275-0-C camera - experimental Python driver
Reverse-engineered from USB captures (Wireshark + USBPcap): capture01-05.pcapng

REQUIRES: on Linux, add a udev rule granting raw USB access:
  echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="0525", ATTR{idProduct}=="a860", MODE="0666"' \
    | sudo tee /etc/udev/rules.d/99-uk1275.rules && sudo udevadm control --reload-rules

=====================================================================
PROTOCOL SUMMARY (from capture05 full session trace)
=====================================================================
  VID:PID = 0x0525:0xA860

  Endpoints:
    EP 0x02 OUT  = command channel (host -> camera)
    EP 0x86 IN   = status/ack channel (camera -> host, ~91 byte replies)
    EP 0x88 IN   = bulk data channel (camera -> host, image data / cal tables)

  Response framing: response[0] = (request[0] & 0x3F)
                    response[1] = 0x80 | device_address
  (confirmed across two sessions: address 7 -> 0x87, address 5 -> 0x85)

  Full session sequence (from capture05):

  PHASE 1 — pre-arm init (fast, <200 ms):
    a0  get device info
    a2  status poll
    a1  get parameter
    a8  set configuration  (22 bytes)
    a0  get device info (second time)
    a2  status poll
    a2  status poll

  PHASE 2 — arm + post-arm init (b4 fires once per session):
    b4  ARM / start acquisition  → camera enters active state
    [wait ~500 ms]
    a9  heartbeat (short variant)
    [wait ~800 ms]
    a2  status poll
    a1  get parameter
    a0  get device info
    a2  status poll
    a9  heartbeat (long variant)
    a1  get parameter
    aa  get parameter (sensor id / serial block)
    b6  unknown config command (required — camera doesn't stream without it)
    ab  calibration table reads × 17 (full table)

  PHASE 3 — exposure / metering setup (~5 s):
    ac/ab/ad commands configuring the exposure engine
    31× ac1600… poll at ~12 ms intervals (exposure metering)
    final ad exposure values written
    → camera is ready to stream immediately after the last ad

  PHASE 4 — streaming:
    a3  frame poll (a30402000000a104) → EP 0x86 ack + EP 0x88 frame data
    a6  secondary poll every ~50 ms alongside a3

  FRAME SIZE: 65536 bytes per bulk transfer × 48 transfers + 512 bytes = 3,146,240
  bytes per full-resolution frame.  The 65563-byte reads in earlier testing
  were PREVIEW data; the real full-res stream is read in 65536-byte chunks.

  NOTE on the 0xaf command: fires once during exposure setup with a payload
  that looks like a Windows performance-counter timestamp.  Replaying the
  captured fixed value works; if image timestamps are wrong in metadata this
  is where to look.
=====================================================================
"""

import usb.core
import usb.util
import time

VID = 0x0525
PID = 0xA860

EP_CMD_OUT   = 0x02
EP_STATUS_IN = 0x86
EP_DATA_IN   = 0x88

FRAME_WIDTH  = 2048
FRAME_HEIGHT = 1536

# ── Command constants ──────────────────────────────────────────────────────────
CMD_GET_INFO      = bytes.fromhex("a000a000")
CMD_GET_PARAM_A1  = bytes.fromhex("a100a100")
CMD_GET_STATUS_A2 = bytes.fromhex("a200a200")
CMD_SET_CONFIG_A8 = bytes.fromhex("a812010000000000000000000000000000000000a912")
CMD_GET_AA        = bytes.fromhex("aa00aa00")

# Fires once per session, right after the second a2 in phase 1.
CMD_ARM = bytes.fromhex("b400b400")

# Fires right after aa in phase 2; appears to enable some subsystem.
# Skipping this causes the camera to never enter streaming mode.
CMD_B6 = bytes.fromhex("b60e0000000000400000000000000000b64e")

# Timestamp-like value sent during exposure setup; replaying captured bytes works.
CMD_AF = bytes.fromhex("af0a0000408552b59f010000223b")

# Heartbeat / keepalive variants seen in capture05.
CMD_HEARTBEAT_SHORT = bytes.fromhex(
    "a91e000002000000000000000000000000000000"
    "000000000000000000000000ab1e"
)   # 34 bytes
CMD_HEARTBEAT_LONG = bytes.fromhex(
    "a91e00000100000001000000be0a000088635e0affffffff"
    "9040600a4a75550a2e48"
)   # 34 bytes

# a3 variants:
#   SETUP  — sent 3 times during exposure setup (preview / test readout)
#   STREAM — sent repeatedly once streaming; each call yields one frame on EP 0x88
CMD_A3_SETUP  = bytes.fromhex("a30400010000a305")
CMD_POLL_FRAME = bytes.fromhex("a30402000000a104")   # streaming variant

# Secondary poll sent every ~50 ms alongside CMD_POLL_FRAME during streaming.
CMD_POLL_SECONDARY = bytes.fromhex("a600a600")

# ac command that repeats ~31× during the metering poll loop (~12 ms each).
CMD_AC_POLL = bytes.fromhex(
    "ac1600000000000400000000000000000000000400000000ac16"
)

# ── Calibration table (17 entries, full sequence from capture05) ───────────────
CMD_AB_SEQUENCE = [
    bytes.fromhex("ab0e0000000000000000000000000000ab0e"),
    bytes.fromhex("ab0e0000010000000000000000000000aa0e"),
    bytes.fromhex("ab0e0000080000000000000000000000a30e"),
    bytes.fromhex("ab0e0000040000000000000000000000af0e"),
    bytes.fromhex("ab0e0000000200000000000000000000ab0c"),
    bytes.fromhex("ab0e0000000400000000000000000000ab0a"),
    bytes.fromhex("ab0e0000000800000000000000000000ab06"),
    bytes.fromhex("ab0e0000000004000000000000000000af0e"),
    bytes.fromhex("ab0e0000000010000000000000000000bb0e"),
    bytes.fromhex("ab0e0000000008000000000000000000a30e"),
    bytes.fromhex("ab0e0000004000000000000000000000ab4e"),
    bytes.fromhex("ab0e0000008000000000000000000000ab8e"),
    bytes.fromhex("ab0e00000000200000000000000000008b0e"),
    bytes.fromhex("ab0e00008000000000000000000000002b0e"),
    bytes.fromhex("ab0e0000000000020000000000000000ab0c"),
    bytes.fromhex("ab0e0000000100000000000000000000ab0f"),
    bytes.fromhex("ab0e0000000000040000000000000000ab0a"),
]


# ── Low-level helpers ──────────────────────────────────────────────────────────

def open_device():
    dev = usb.core.find(idVendor=VID, idProduct=PID)
    if dev is None:
        raise RuntimeError(
            "Camera not found. Check it is plugged in and your udev rule is in place "
            "(see module docstring)."
        )
    try:
        if dev.is_kernel_driver_active(0):
            dev.detach_kernel_driver(0)
    except usb.core.USBError:
        pass
    try:
        dev.set_configuration()
    except usb.core.USBError:
        pass  # already configured
    return dev


def get_device_address(dev):
    return dev.address


def send_cmd(dev, cmd_bytes, read_status=True, status_len=91, timeout=1000,
             drain88=True, drain88_timeout=30):
    """
    Send a command, optionally read the EP 0x86 status ack, and optionally
    drain any small EP 0x88 response the camera produces.

    Almost every command — aa, b6, each ab, each ac, each ad — produces a
    small (2–64 byte) EP 0x88 packet in addition to the EP 0x86 ack.  Leaving
    these unread causes the endpoint to stall by the time streaming starts.
    drain88=True (default) handles this transparently.
    """
    dev.write(EP_CMD_OUT, cmd_bytes)
    ack = None
    if read_status:
        try:
            ack = bytes(dev.read(EP_STATUS_IN, status_len, timeout=timeout))
        except usb.core.USBError:
            pass
    if drain88:
        try:
            dev.read(EP_DATA_IN, 65536, timeout=drain88_timeout)
        except usb.core.USBError:
            pass
    return ack


def check_response(cmd_bytes, response, device_addr):
    """Sanity-check framing: response[0]==cmd[0]&0x3F, response[1]==0x80|addr."""
    if response is None or len(response) < 2:
        return False
    return (response[0] == (cmd_bytes[0] & 0x3F) and
            response[1] == (0x80 | (device_addr & 0x7F)))


SENSOR_BLANKING_COLS = 40  # dark reference columns at the start of each raw row;
                           # after fliplr these appear at the right — roll them left

def decode_frame(raw: bytes) -> "np.ndarray":
    """
    Reshape raw EP 0x88 bytes into a (FRAME_HEIGHT, FRAME_WIDTH) uint8 array.
    The sensor outputs each row right-to-left (corrected with fliplr), and has
    40 optical-black/blanking columns at the start of each row that end up on
    the right after the flip (corrected with roll +40).
    Returns a numpy array ready to pass to PIL.Image.fromarray(..., mode='L').
    """
    import numpy as np
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(FRAME_HEIGHT, FRAME_WIDTH)
    return np.roll(np.fliplr(arr), SENSOR_BLANKING_COLS, axis=1)


def _flush_ep88(dev, timeout=300):
    """Drain all pending data on EP 0x88."""
    while True:
        try:
            dev.read(EP_DATA_IN, 65536, timeout=timeout)
        except usb.core.USBError:
            break


# ── Protocol phases ────────────────────────────────────────────────────────────

def init_camera(dev, verbose=True):
    """
    Phase 1 — pre-arm init.  Matches the sequence sent before b4 in capture05:
    a0, a2, a1, a8, a0, a2, a2.
    """
    addr = get_device_address(dev)

    r = send_cmd(dev, CMD_GET_INFO)
    if verbose:
        print(f"  a0 (get info)  -> ok={check_response(CMD_GET_INFO, r, addr)}")

    r = send_cmd(dev, CMD_GET_STATUS_A2)
    if verbose:
        print(f"  a2 (status)    -> ok={check_response(CMD_GET_STATUS_A2, r, addr)}")

    r = send_cmd(dev, CMD_GET_PARAM_A1)
    if verbose:
        print(f"  a1 (param)     -> ok={check_response(CMD_GET_PARAM_A1, r, addr)}")

    r = send_cmd(dev, CMD_SET_CONFIG_A8)
    if verbose:
        print(f"  a8 (set cfg)   -> ok={check_response(CMD_SET_CONFIG_A8, r, addr)}")

    # Second get-info + two status polls (seen in capture05 just before b4)
    send_cmd(dev, CMD_GET_INFO)
    send_cmd(dev, CMD_GET_STATUS_A2)
    send_cmd(dev, CMD_GET_STATUS_A2)


def arm_capture(dev, verbose=True):
    """
    Phase 2 — arm the camera and run the post-arm init sequence.

    Sends b4 (arm), then the follow-up commands that the vendor software runs
    ~1.3 seconds later: status re-check, aa, b6, and the full 17-entry
    calibration-table read.  The camera is NOT ready to stream until
    exposure_setup() is also called.
    """
    addr = get_device_address(dev)

    r = send_cmd(dev, CMD_ARM)
    if verbose:
        print(f"  b4 (arm)       -> ok={check_response(CMD_ARM, r, addr)}")

    time.sleep(0.5)
    send_cmd(dev, CMD_HEARTBEAT_SHORT)
    time.sleep(0.8)

    # Post-arm re-query (a2, a1, a0, a2)
    send_cmd(dev, CMD_GET_STATUS_A2)
    send_cmd(dev, CMD_GET_PARAM_A1)
    send_cmd(dev, CMD_GET_INFO)
    send_cmd(dev, CMD_GET_STATUS_A2)

    send_cmd(dev, CMD_HEARTBEAT_LONG)
    send_cmd(dev, CMD_GET_PARAM_A1)
    send_cmd(dev, CMD_GET_AA)

    # b6 — required; enables an unknown subsystem
    send_cmd(dev, CMD_B6)
    if verbose:
        print("  b6 (enable)    -> sent")

    # Full 17-entry calibration table
    for cmd in CMD_AB_SEQUENCE:
        send_cmd(dev, cmd)
        time.sleep(0.001)
    if verbose:
        print("  ab×17 (cal)    -> done")


def exposure_setup(dev, verbose=True):
    """
    Phase 3 — exposure / metering loop.  Takes ~5 seconds.

    Replays the exact ac/ab/ad command sequence extracted from capture05.
    The camera is ready to stream immediately after this returns.
    """

    def c(hex_str):
        send_cmd(dev, bytes.fromhex(hex_str), timeout=500)

    # Exposure engine init
    c("ac0e0000000000040000000000000000ac0a")
    c("ab0e00000000000080000000000000002b0e")
    c("ac1a0000000008000000000000000000020000000000000000080100a712")
    c("ad1000000040000000000000000000000000ad50")
    c("ad10000080000000000000000000000000c92dd9")
    c("ad12000001000000000000000000000008000801ac13")
    c("ab0e0000000000040000000000000000ab0a")
    send_cmd(dev, CMD_AF, timeout=500)

    # Three setup frame polls (each produces 64 bytes on EP 0x88, drained by send_cmd)
    send_cmd(dev, CMD_A3_SETUP)
    send_cmd(dev, CMD_GET_STATUS_A2)
    send_cmd(dev, CMD_A3_SETUP)

    # First exposure iteration
    for hx in [
        "ad12000000020000000000000000000000000000ad10",
        "ad1000000040000000000000000000000100ac50",
        "ad2200000000000000000000000000000000000000080006000000000000000001000000ac2c",
    ]:
        c(hx)

    c("ab0e0000080000000000000000000000a30e")
    c("ab0e0000000000040000000000000000ab0a")

    for hx in [
        "ad12000001000000000000000000000008000801ac13",
        "ab0e0000000000040000000000000000ab0a",
        "ad12000008000000000000000000000032c3000097d1",
        "ad26000004000000000000000000000019000000b80b0000b80b0000b80b00000000000000000000082d",
        "ad120000000100000000000000000000e80300004510",
        "ad12000000000002000000000000000000000000ad10",
        "ad10000080000000000000000000000000002d10",
        "ad12000000020000000000000000000000000000ad10",
        "ad2e00000004000000000000000000000100000000000000000000000000000000000000000000000000000000000000ac2a",
        "ad12000000800000000000000000000000366e01c3a5",
        "ad160000000000040000000000000000e02e0000000000004d3c",
    ]:
        c(hx)

    c("ab0e0000080000000000000000000000a30e")
    send_cmd(dev, CMD_A3_SETUP)
    c("ac120000010000000000000000000000b0c9cf00d2db")

    for _ in range(4):
        send_cmd(dev, CMD_GET_STATUS_A2)

    # Exposure readiness check
    c("ac0e0000000000000000000000000000ac0e")
    c("ac16000000000004000000000000000000000004438a82076d9b")

    # Iterative ab+ab+ad configuration rounds (9 rounds)
    ad_cmds = [
        "ad2200000000000000000000000000000000000000080006000000000000000001000000ac2c",
        "ad220000000000000000000000000000e000a8004006b0040000000000000000010000001420",
        "ad22000000000000000000000000000080010001000500040000000000000000010000002c23",
        "ad2200000000000000000000000000000000000000080006010001000000000001000000ac2c",
        "ad220000000000000000000000000000e000a8004006b0040100010000000000010000001420",
        "ad220000000000000000000000000000400034008007a005020002000000000001000000f820",
        "ad220000000000000000000000000000800120010005c003040004000000000001000000cc24",
        "ad2200000000000000000000000000000000000000080006000000000000000001000000ac2c",
        "ad160000000000040000000000000000e02e0000000000004d3c",
    ]
    for hx in ad_cmds:
        c("ab0e0000080000000000000000000000a30e")
        c("ab0e0000000000040000000000000000ab0a")
        c(hx)

    c("ab0e0000080000000000000000000000a30e")

    # Poll-loop preamble
    c("ac1000000040000000000000000000000000ac50")
    c("ac12000001000000000000000000000003000000ae12")
    c("ac0e0000000000000000000000000000ac0e")

    # Main metering poll loop: 31 × ~12 ms
    if verbose:
        print("  Exposure metering (~31 polls × 12 ms)…", end="", flush=True)
    for _ in range(31):
        send_cmd(dev, CMD_AC_POLL, timeout=500)
        time.sleep(0.012)
    if verbose:
        print(" done")

    # Post-loop cleanup
    c("ad160000000000040000000000000000e02e0000000000004d3c")
    c("ab0e0000080000000000000000000000a30e")
    send_cmd(dev, CMD_AC_POLL, timeout=500)

    # Final exposure values (from metering result, captured from this camera)
    for hx in [
        "ad260000040000000000000000000000080000001027000080531171ffffffff9040600a3042550ab521",
        "ad260000040000000000000000000000010000001027000080531171ffffffff9040600a3042550abc21",
        "ad260000040000000000000000000000100000001027000080531171ffffffff9040600a3042550aad21",
        "ad160000000000040000000000000000a00f0000000000000d1d",
    ]:
        c(hx)

    c("ab0e0000080000000000000000000000a30e")
    send_cmd(dev, CMD_AC_POLL, timeout=500)

    c("ad120000080000000000000000000000859f0000208d")
    c("ac1000000040000000000000000000000000ac50")
    c("ad1000000040000000000000000000000300ae50")
    c("ac1000000040000000000000000000000000ac50")
    c("ad1000000040000000000000000000000200af50")

    time.sleep(0.04)

    c("ac1000000040000000000000000000009d2f317f")
    c("ad1000000040000000000000000000000000ad50")
    c("ac1000000040000000000000000000007469d839")
    c("ad1000000040000000000000000000000100ac50")

    # Flush any residual EP 0x88 data before streaming starts
    _flush_ep88(dev, timeout=200)

    if verbose:
        print("  Exposure setup complete — camera ready to stream.")


def grab_one_frame(dev, chunk_timeout_ms=5000, max_chunks=48):
    """
    Full streaming trigger sequence + read one complete frame from EP 0x88.

    Sequence from capture05 (t=531.601-531.917):
      1. Send CMD_POLL_FRAME TWICE, each followed by EP 0x86 ack read
      2. Five post-streaming init commands (ad/ab/a2/ad/ab)
      3. Six CMD_POLL_SECONDARY (a6) at ~50 ms intervals (~300 ms total)
      4. Read EP 0x88 chunks until timeout or max_chunks reached

    Frame data begins arriving ~316 ms after the first a3 poll.
    Each USB bulk transfer is up to 65,536 bytes.  One full-res frame is
    48 × 65,536 = 3,145,728 bytes (2048 × 1536 × 1 byte/pixel).
    """
    # Guard against stale EP 0x88 data (e.g. left behind by a drain that
    # timed out too early on this platform's USB backend) bleeding into
    # this frame's chunks.
    _flush_ep88(dev)

    # Step 1: two CMD_POLL_FRAME (a3) triggers
    for _ in range(2):
        dev.write(EP_CMD_OUT, CMD_POLL_FRAME)
        try:
            dev.read(EP_STATUS_IN, 91, timeout=1000)
        except usb.core.USBError:
            pass

    # Step 2: post-streaming init (5 commands, each drains its own EP 0x88 fragment)
    for hx in [
        "ad160000000000040000000000000000a00f0000000000000d1d",
        "ab0e0000080000000000000000000000a30e",
        "a200a200",
        "ad12000001000000000000000000000008000801ac13",
        "ab0e0000000000040000000000000000ab0a",
    ]:
        send_cmd(dev, bytes.fromhex(hx), timeout=500)

    # Step 3: six a6 secondary polls at ~50 ms intervals (total ~300 ms)
    for _ in range(6):
        dev.write(EP_CMD_OUT, CMD_POLL_SECONDARY)
        try:
            dev.read(EP_STATUS_IN, 91, timeout=200)
        except usb.core.USBError:
            pass
        time.sleep(0.05)

    # Step 4: read bulk frame data — arrives ~316 ms after first a3
    chunks = []
    for i in range(max_chunks):
        try:
            chunk = bytes(dev.read(EP_DATA_IN, 65536, timeout=chunk_timeout_ms))
            chunks.append(chunk)
        except usb.core.USBError:
            break   # timeout = end of frame

    return b"".join(chunks)


def main():
    dev = open_device()
    addr = get_device_address(dev)
    print(f"Camera opened at USB address {addr}.")

    print("Phase 1 — init…")
    init_camera(dev)

    print("Phase 2 — arm + post-arm init…")
    arm_capture(dev)

    print("Phase 3 — exposure setup…")
    exposure_setup(dev)

    print("Grabbing one frame…")
    frame = grab_one_frame(dev)
    print(f"Got {len(frame):,} bytes")

    with open("frame_raw.bin", "wb") as f:
        f.write(frame)
    print("Saved to frame_raw.bin")


if __name__ == "__main__":
    main()
