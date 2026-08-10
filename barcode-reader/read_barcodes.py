#!/usr/bin/env python3
"""
Read DataMatrix barcodes from a 96-well plate image and export to CSV.
Grid: 8 rows (A-H) x 12 columns (1-12), top-left = A1.

Usage:
    python3 read_barcodes.py [image.png]
"""

import sys
import csv
import cv2
import numpy as np
import zxingcpp
from pathlib import Path

ROWS = "ABCDEFGH"
COLS = list(range(1, 13))


def find_grid_centers(gray):
    """Detect tube ring positions via Hough circles, cluster into 12x8 grid."""
    circles = cv2.HoughCircles(
        gray, cv2.HOUGH_GRADIENT, dp=1, minDist=100,
        param1=80, param2=30, minRadius=50, maxRadius=120
    )
    if circles is None:
        raise RuntimeError("No circles found — check that the image contains a 96-well plate.")
    circles = np.round(circles[0]).astype(int)
    cx = circles[:, 0].astype(float)
    cy = circles[:, 1].astype(float)

    def cluster_1d(values, k):
        centers = np.linspace(values.min(), values.max(), k)
        for _ in range(200):
            labels = np.argmin(np.abs(values[:, None] - centers[None, :]), axis=1)
            new_centers = np.array([
                values[labels == i].mean() if (labels == i).any() else centers[i]
                for i in range(k)
            ])
            if np.allclose(centers, new_centers):
                break
            centers = new_centers
        return np.sort(centers)

    col_centers = cluster_1d(cx, 12)
    row_centers = cluster_1d(cy, 8)
    return col_centers, row_centers


def nearest_well(x, y, col_centers, row_centers):
    """Return (row_idx, col_idx) for the grid cell nearest to (x, y)."""
    ci = int(np.argmin(np.abs(col_centers - x)))
    ri = int(np.argmin(np.abs(row_centers - y)))
    return ri, ci


def image_variants(gray):
    """Yield (name, image) preprocessing variants for maximising read rate."""
    yield "raw", gray

    sharp_k = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]])
    yield "sharp", cv2.filter2D(gray, -1, sharp_k)

    yield "clahe", cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(gray)

    denoised = cv2.fastNlMeansDenoising(gray, h=8)
    yield "denoise_sharp", cv2.filter2D(denoised, -1, sharp_k)

    lut = np.array([min(255, int(((i / 255) ** 0.5) * 255)) for i in range(256)], dtype=np.uint8)
    yield "gamma", cv2.LUT(gray, lut)


def scan_image(image, scale, col_centers, row_centers, well_reads):
    """Scan a preprocessed, already-upscaled image; populate well_reads dict."""
    for binarizer in [zxingcpp.Binarizer.LocalAverage, zxingcpp.Binarizer.GlobalHistogram]:
        results = zxingcpp.read_barcodes(
            image,
            formats=zxingcpp.BarcodeFormat.DataMatrix,
            binarizer=binarizer,
        )
        for r in results:
            if not r.text:
                continue
            cx = (r.position.top_left.x + r.position.bottom_right.x) / 2 / scale
            cy = (r.position.top_left.y + r.position.bottom_right.y) / 2 / scale
            ri, ci = nearest_well(cx, cy, col_centers, row_centers)
            well = f"{ROWS[ri]}{COLS[ci]}"
            if well not in well_reads:
                well_reads[well] = r.text


def read_plate(image_path):
    img = cv2.imread(str(image_path))
    if img is None:
        sys.exit(f"Cannot load image: {image_path}")
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

    print("Detecting well grid...", end=" ", flush=True)
    col_centers, row_centers = find_grid_centers(gray)
    col_sp = np.median(np.diff(col_centers))
    row_sp = np.median(np.diff(row_centers))
    print(f"OK  (col spacing {col_sp:.0f}px, row spacing {row_sp:.0f}px)")

    well_reads = {}

    scale = 2
    for name, variant in image_variants(gray):
        upscaled = cv2.resize(variant, None, fx=scale, fy=scale, interpolation=cv2.INTER_LANCZOS4)
        before = len(well_reads)
        scan_image(upscaled, scale, col_centers, row_centers, well_reads)
        added = len(well_reads) - before
        if added:
            print(f"  {name:15s}: +{added:2d} wells  (total {len(well_reads)})")

    # Build ordered results: all 96 wells, empty string for no-reads
    results = []
    for ri, row_letter in enumerate(ROWS):
        for ci, col_num in enumerate(COLS):
            well = f"{row_letter}{col_num}"
            results.append((well, well_reads.get(well, "")))

    return results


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


def main():
    if len(sys.argv) > 1:
        image_path = Path(sys.argv[1])
    else:
        image_path = find_latest_image(Path(__file__).parent)
        print(f"Auto-detected: {image_path.name}")

    out_path = image_path.with_suffix(".csv")

    print(f"Image: {image_path.name}")
    results = read_plate(image_path)
    write_csv(results, out_path)


if __name__ == "__main__":
    main()
