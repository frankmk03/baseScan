#!/usr/bin/env python3
"""
Read DataMatrix barcodes from a 96-well plate image and export to CSV.
Grid: 8 rows (A-H) x 12 columns (1-12), top-left = A1.

Usage:
    python3 read_barcodes.py [image.png] [--origin {top-left,top-right,bottom-left,bottom-right}]
"""

import argparse
import sys
import csv
import cv2
import numpy as np
import zxingcpp
from pathlib import Path

ROWS = "ABCDEFGH"
COLS = list(range(1, 13))


def find_peaks_nms(profile, k, min_distance):
    """Greedy peak-picking: take the largest remaining value, zero out its
    neighborhood, repeat until k peaks are found."""
    profile = profile.copy()
    peaks = []
    for _ in range(k):
        i = int(np.argmax(profile))
        if profile[i] <= 0:
            break
        peaks.append(i)
        lo, hi = max(0, i - min_distance), min(len(profile), i + min_distance)
        profile[lo:hi] = -1
    return np.array(sorted(peaks), dtype=float)


def find_grid_centers(gray):
    """Locate the 12x8 well grid from row/column brightness projections.

    Hough circle detection on the tube rims is unreliable here — the fine
    DataMatrix texture inside each well dominates the edge map, so
    HoughCircles often lands on noise in the gaps between tubes rather than
    the tubes themselves, and can miss an entire row/column outright.
    Wells are reliably brighter than the pitch-black background between
    them, though, so summing pixel intensity per row/column (after a wide
    blur that washes out the barcode texture but preserves the coarser
    well-vs-gap structure) produces a clean periodic profile with one peak
    per row/column, including at the edges.
    """
    h, w = gray.shape
    blurred = cv2.GaussianBlur(gray.astype(np.float64), (31, 31), 0)
    row_profile = blurred.sum(axis=1)
    col_profile = blurred.sum(axis=0)
    row_centers = find_peaks_nms(row_profile, 8, int(h / 8 * 0.6))
    col_centers = find_peaks_nms(col_profile, 12, int(w / 12 * 0.6))
    if len(row_centers) != 8 or len(col_centers) != 12:
        raise RuntimeError("Could not locate a full 12x8 well grid in the image.")
    return col_centers, row_centers



def image_variants(gray):
    """Yield (name, image) preprocessing variants for maximising read rate."""
    yield "raw", gray

    sharp_k = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]])
    yield "sharp", cv2.filter2D(gray, -1, sharp_k)

    yield "clahe", cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(gray)

    denoised = cv2.fastNlMeansDenoising(gray, h=8)
    yield "denoise_sharp", cv2.filter2D(denoised, -1, sharp_k)

    # Brighten shadows (helps underexposed wells)
    lut_bright = np.array([min(255, int(((i / 255) ** 0.5) * 255)) for i in range(256)], dtype=np.uint8)
    yield "gamma_bright", cv2.LUT(gray, lut_bright)

    # Compress highlights (helps overexposed/LED-adjacent wells)
    lut_dark = np.array([int((i / 255) ** 2.0 * 255) for i in range(256)], dtype=np.uint8)
    yield "gamma_dark", cv2.LUT(gray, lut_dark)


def scan_well_crop(crop):
    """Try every preprocessing variant and both binarizers on a single well crop.

    ZXing fails when the code occupies most of the frame, so we downscale rather
    than upscale, and add a small border to give the finder pattern room.
    Both 0.5x and 0.75x are tried because optimal scale varies with illumination.
    """
    bordered_base = cv2.copyMakeBorder(crop, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=0)
    for _name, variant in image_variants(bordered_base):
        for scale in [0.5, 0.75]:
            small = cv2.resize(variant, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            for binarizer in [zxingcpp.Binarizer.LocalAverage, zxingcpp.Binarizer.GlobalHistogram]:
                results = zxingcpp.read_barcodes(
                    small,
                    formats=zxingcpp.BarcodeFormat.DataMatrix,
                    binarizer=binarizer,
                )
                for r in results:
                    if r.text:
                        return r.text
    return ""


def read_plate(image_path):
    img = cv2.imread(str(image_path))
    if img is None:
        sys.exit(f"Cannot load image: {image_path}")
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape

    print("Detecting well grid...", end=" ", flush=True)
    col_centers, row_centers = find_grid_centers(gray)
    col_sp = np.median(np.diff(col_centers))
    row_sp = np.median(np.diff(row_centers))
    print(f"OK  (col spacing {col_sp:.0f}px, row spacing {row_sp:.0f}px)")

    # Crop half-extents: slightly more than half the spacing so adjacent wells don't bleed in
    half_w = int(col_sp * 0.55)
    half_h = int(row_sp * 0.55)

    print("Scanning wells...", flush=True)
    well_reads = {}
    for ri, row_letter in enumerate(ROWS):
        for ci, col_num in enumerate(COLS):
            cx = int(round(col_centers[ci]))
            cy = int(round(row_centers[ri]))
            x1, x2 = max(0, cx - half_w), min(w, cx + half_w)
            y1, y2 = max(0, cy - half_h), min(h, cy + half_h)
            crop = gray[y1:y2, x1:x2]
            text = scan_well_crop(crop)
            well = f"{row_letter}{col_num}"
            if text:
                well_reads[well] = text

    # Second pass: retry failed wells with positional shifts to compensate
    # for any grid centre estimate that landed off the true barcode centre.
    # Dense raster scan over ±35% of well spacing with ~12% step size.
    n1 = max(15, int(min(col_sp, row_sp) * 0.12))
    n2 = max(30, int(min(col_sp, row_sp) * 0.35))
    axis = list(range(-n2, n2 + 1, n1))
    if 0 not in axis:
        axis.append(0)
    axis.sort()
    shifts = [(dx, dy) for dx in axis for dy in axis if (dx, dy) != (0, 0)]

    failed = [(ri, ci, f"{ROWS[ri]}{COLS[ci]}")
              for ri in range(8) for ci in range(12)
              if f"{ROWS[ri]}{COLS[ci]}" not in well_reads]
    if failed:
        print(f"  retrying {len(failed)} wells with position shifts...", flush=True)
        for ri, ci, well in failed:
            cx = int(round(col_centers[ci]))
            cy = int(round(row_centers[ri]))
            for dx, dy in shifts:
                x1 = max(0, cx + dx - half_w)
                x2 = min(w, cx + dx + half_w)
                y1 = max(0, cy + dy - half_h)
                y2 = min(h, cy + dy + half_h)
                text = scan_well_crop(gray[y1:y2, x1:x2])
                if text:
                    well_reads[well] = text
                    break

    # Build ordered results: all 96 wells, empty string for no-reads
    results = []
    for ri, row_letter in enumerate(ROWS):
        for ci, col_num in enumerate(COLS):
            well = f"{row_letter}{col_num}"
            results.append((well, well_reads.get(well, "")))

    return results


def reorient_plate(results, origin):
    """Remap well labels so A1 is at the specified corner of the captured image.

    origin values:
      "top-left"     – default; A1 is at the top-left of the image
      "bottom-right" – plate rotated 180°; A1 is at the bottom-right
      "top-right"    – plate flipped horizontally; A1 is at the top-right
      "bottom-left"  – plate flipped vertically; A1 is at the bottom-left
    """
    if origin == "top-left":
        return results
    barcodes = [b for _, b in results]
    if origin == "bottom-right":
        barcodes = list(reversed(barcodes))
    elif origin == "top-right":
        barcodes = [barcodes[ri * 12 + (11 - ci)] for ri in range(8) for ci in range(12)]
    elif origin == "bottom-left":
        barcodes = [barcodes[(7 - ri) * 12 + ci] for ri in range(8) for ci in range(12)]
    return [
        (f"{ROWS[ri]}{COLS[ci]}", barcodes[ri * 12 + ci])
        for ri in range(8) for ci in range(12)
    ]


def write_csv(results, out_path):
    with open(out_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["Well", "Barcode"])
        writer.writerows(results)
    decoded = sum(1 for _, b in results if b)
    no_read = len(results) - decoded
    print(f"\nSaved to: {out_path}")
    print(f"  Decoded: {decoded}/96  |  No read: {no_read}")


SUPPORTED_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}


def find_latest_image(directory):
    """Return the most recently modified image in directory, excluding any CSV-paired ones."""
    candidates = [
        p for p in directory.iterdir()
        if p.suffix.lower() in SUPPORTED_EXTS
    ]
    if not candidates:
        sys.exit(f"No image files found in {directory}")
    return max(candidates, key=lambda p: p.stat().st_mtime)


def parse_args():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("image", nargs="?", help="Image to read (default: most recently modified image in this directory)")
    p.add_argument("--origin", default="top-left",
                   choices=["top-left", "top-right", "bottom-left", "bottom-right"],
                   help="Corner of the image where A1 actually is (default: top-left)")
    return p.parse_args()


def main():
    args = parse_args()
    image_path = Path(args.image) if args.image else find_latest_image(Path(__file__).parent)
    if not args.image:
        print(f"Auto-detected: {image_path.name}")

    out_path = image_path.with_suffix(".csv")

    print(f"Image: {image_path.name}")
    results = read_plate(image_path)
    results = reorient_plate(results, args.origin)
    write_csv(results, out_path)


if __name__ == "__main__":
    main()
