#!/usr/bin/env python3
"""
Parse a pcapng USB capture and print every host→camera command and camera→host
response in chronological order.  Designed for UK1275 protocol analysis.

Usage:
    python3 parse_capture.py [--device 5] [--opcodes ac,ad] capture05.pcapng
"""

import struct
import sys
from pathlib import Path

PCAPNG_SHB = 0x0A0D0D0A
PCAPNG_IDB = 0x00000001
PCAPNG_EPB = 0x00000006

DLT_USB_LINUX         = 189
DLT_USB_LINUX_MMAPPED = 220
DLT_USBPCAP           = 249   # Windows USBPcap format


def iter_blocks(data: bytes):
    """Yield (block_type, body_bytes, endian_char) from a pcapng byte string."""
    pos    = 0
    endian = '<'
    while pos + 8 <= len(data):
        btype = struct.unpack_from('<I', data, pos)[0]
        blen  = struct.unpack_from('<I', data, pos + 4)[0]
        if blen < 12 or pos + blen > len(data):
            break
        body = data[pos + 8 : pos + blen - 4]
        yield btype, body, endian
        if btype == PCAPNG_SHB and len(body) >= 4:
            bom    = struct.unpack_from('<I', body, 0)[0]
            endian = '<' if bom == 0x1A2B3C4D else '>'
        pos += blen


def _parse_usbpcap(pkt: bytes, dev_addr, opcode_filter, ts):
    """
    Parse a single USBPcap (DLT 249) packet.
    Header layout (all little-endian):
      0-1   headerLen  (USHORT) — variable, use this not a fixed constant
      2-9   irpId      (UINT64)
      10-13 status     (UINT)
      14-15 function   (USHORT)
      16    info       (UCHAR)  bit0: 0=request(PDO→FDO), 1=response(FDO→PDO)
      17-18 bus        (USHORT)
      19-20 device     (USHORT)
      21    endpoint   (UCHAR)  bit7: 1=IN direction
      22    transfer   (UCHAR)  3=bulk
      23-26 dataLength (UINT)
      [27+] for control requests: 8 bytes setup data
    """
    if len(pkt) < 27:
        return None

    hdr_len,  = struct.unpack_from('<H', pkt, 0)
    info      = pkt[16]
    device    = struct.unpack_from('<H', pkt, 19)[0]
    endpoint  = pkt[21]
    transfer  = pkt[22]

    if transfer != 3:           # bulk only
        return None
    if dev_addr is not None and device != dev_addr:
        return None

    ep_in    = bool(endpoint & 0x80)
    ep       = endpoint & 0x7F
    is_resp  = bool(info & 1)   # 1 = response from device
    payload  = pkt[hdr_len:]

    if not payload:
        return None

    if not ep_in and not is_resp:           # OUT request = command host → device
        if opcode_filter and payload[0] not in opcode_filter:
            return None
        return dict(ts=ts, direction='OUT', ep=ep, devnum=device, payload=payload)

    if ep_in and is_resp:                   # IN response = data device → host
        return dict(ts=ts, direction='IN', ep=ep, devnum=device, payload=payload)

    return None


def _parse_usbmon(pkt: bytes, hdr_len: int, dev_addr, opcode_filter, ts):
    """Parse a Linux usbmon (DLT 189 or 220) packet."""
    if len(pkt) < hdr_len:
        return None

    event_type = pkt[8]    # ord('S')=83 Submit, ord('C')=67 Complete
    xfer_type  = pkt[9]    # 3 = bulk
    epnum_raw  = pkt[10]
    devnum     = pkt[11]

    if xfer_type != 3:
        return None
    if dev_addr is not None and devnum != dev_addr:
        return None

    ep_in   = bool(epnum_raw & 0x80)
    ep      = epnum_raw & 0x7F
    payload = pkt[hdr_len:]

    if not payload:
        return None

    if event_type == 83 and not ep_in:      # Submit OUT = command
        if opcode_filter and payload[0] not in opcode_filter:
            return None
        return dict(ts=ts, direction='OUT', ep=ep, devnum=devnum, payload=payload)

    if event_type == 67 and ep_in:          # Complete IN = response
        return dict(ts=ts, direction='IN', ep=ep, devnum=devnum, payload=payload)

    return None


def parse(path: str, dev_addr: int | None = None, opcode_filter: set | None = None):
    """
    Yield dicts { ts, direction ('OUT'|'IN'), ep, devnum, payload }
    for every relevant bulk transfer in the pcapng file.
    """
    data      = Path(path).read_bytes()
    link_type = None
    hdr_len   = 0   # for usbmon variants

    for btype, body, endian in iter_blocks(data):

        if btype == PCAPNG_IDB:
            lt        = struct.unpack_from(endian + 'H', body, 0)[0]
            link_type = lt
            hdr_len   = (48 if lt == DLT_USB_LINUX else
                         64 if lt == DLT_USB_LINUX_MMAPPED else 0)
            name = {189: 'USB_LINUX', 220: 'USB_LINUX_MMAPPED',
                    249: 'USBPCAP'}.get(lt, f'unknown({lt})')
            print(f"[IDB] link_type={lt} ({name})", file=sys.stderr)
            continue

        if btype != PCAPNG_EPB or link_type is None:
            continue

        if len(body) < 20:
            continue
        ts_hi, ts_lo, cap_len = struct.unpack_from(endian + 'III', body, 4)
        pkt = body[20 : 20 + cap_len]
        ts  = (ts_hi << 32 | ts_lo) / 1_000_000

        if link_type == DLT_USBPCAP:
            rec = _parse_usbpcap(pkt, dev_addr, opcode_filter, ts)
        elif hdr_len:
            rec = _parse_usbmon(pkt, hdr_len, dev_addr, opcode_filter, ts)
        else:
            continue

        if rec:
            yield rec


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('pcapng', nargs='?',
                    default='/home/mark/Projects/baseScan/Camera/capture05.pcapng')
    ap.add_argument('--device', '-d', type=lambda x: int(x, 0), default=5,
                    help='USB device address (default 5)')
    ap.add_argument('--opcodes', '-o', default=None,
                    help='comma-separated hex opcodes to filter, e.g. ac,ad')
    ap.add_argument('--out-only', action='store_true',
                    help='show OUT (command) packets only')
    ap.add_argument('--summary', '-s', action='store_true',
                    help='show opcode frequency summary and exit')
    args = ap.parse_args()

    opcode_filter = None
    if args.opcodes:
        opcode_filter = {int(x, 16) for x in args.opcodes.split(',')}

    packets    = list(parse(args.pcapng, args.device, opcode_filter))
    prev_ts    = None
    cmd_counts = {}

    if args.summary:
        for p in packets:
            if p['direction'] == 'OUT':
                op = p['payload'][0]
                cmd_counts[op] = cmd_counts.get(op, 0) + 1
        print(f"\n=== OUT command frequency (device {args.device}) ===")
        for op, n in sorted(cmd_counts.items()):
            print(f"  0x{op:02x}  {n:5d}×")
        return

    print(f"\n=== USB traffic for device {args.device} ===\n")
    for p in packets:
        if args.out_only and p['direction'] == 'IN':
            continue

        ts  = p['ts']
        pay = p['payload']
        ep  = p['ep']

        delta_str = f"+{ts - prev_ts:8.4f}s" if prev_ts is not None else "          "
        prev_ts   = ts

        # Abbreviate large payloads (image data etc.)
        if len(pay) > 64:
            hex_str = pay[:32].hex() + f"… ({len(pay):,} bytes total)"
        else:
            hex_str = pay.hex()

        direction_tag = f"{'→' if p['direction']=='OUT' else '←'} EP{ep:02x}"
        opcode_tag    = f"op=0x{pay[0]:02x}" if p['direction'] == 'OUT' else f"   r[1]=0x{pay[1]:02x}" if len(pay) >= 2 else ""

        print(f"t={ts:10.3f}  {delta_str}  {direction_tag}  {opcode_tag}  {hex_str}")


if __name__ == '__main__':
    main()
