#!/usr/bin/env python3
"""
Read DataMatrix barcodes from an ordinary photo of a 96-well plate (phone
photo, emailed image, etc) rather than a controlled scanner capture.

Unlike read_barcodes.py, this does not assume a dark background or a fixed
camera distance/angle: it first finds the plate itself in the photo and
perspective-corrects it, then applies the same well-finding and decoding
approach.

Since there's no orientation sensor for a manually-taken photo, you must
say where A1 actually is with --origin — look at the photo and pick the
corner A1 is in.

Usage:
    python3 read_plate_photo.py photo.jpg --origin top-left
"""

import argparse
import sys
import cv2
import numpy as np
from pathlib import Path

from read_barcodes import scan_well_crop, write_csv

ROWS = "ABCDEFGH"
COLS = list(range(1, 13))

ORIGINS_LANDSCAPE = {"top-left", "bottom-right"}
ORIGINS_PORTRAIT = {"top-right", "bottom-left"}


def order_corners(pts):
    """Sort 4 points into [top-left, top-right, bottom-right, bottom-left]."""
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).flatten()
    tl = pts[np.argmin(s)]
    br = pts[np.argmax(s)]
    tr = pts[np.argmin(d)]
    bl = pts[np.argmax(d)]
    return np.array([tl, tr, br, bl], dtype=np.float32)


def find_plate(img):
    """Locate the plate's rectangular boundary and perspective-warp it flat.

    The plate is a solid, low-saturation (black/grey) object against
    whatever background it's sitting on — a wood table, in the reference
    photo this was built against. Saturation separates it far more
    reliably than brightness: shadows on a wood-grain background are still
    warm-toned, while the plate is neutral at any brightness. A morphological
    open then breaks any thin bridge to a same-toned patch of background
    (e.g. a glare/shadow region) that Otsu's threshold pulls in alongside
    the plate, which would otherwise throw off the bounding box.

    There's no reliable automatic way to tell which corner is A1 — it
    needs a --origin from the caller. (An earlier version of this
    function tried to detect it from a corner marking on the plate, but
    that kept identifying the wrong feature, so it was dropped in favor
    of just asking.)
    """
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    sat = hsv[:, :, 1]
    _, thresh = cv2.threshold(sat, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    kernel = np.ones((25, 25), np.uint8)
    opened = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel)

    contours, _ = cv2.findContours(opened, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        raise RuntimeError("Could not find the plate in this photo.")
    c = max(contours, key=cv2.contourArea)
    if cv2.contourArea(c) < 0.05 * img.shape[0] * img.shape[1]:
        raise RuntimeError("Could not find the plate in this photo.")

    rect = cv2.minAreaRect(c)
    box = cv2.boxPoints(rect)
    src = order_corners(box)

    w = int(round(np.linalg.norm(src[0] - src[1])))
    h = int(round(np.linalg.norm(src[1] - src[2])))
    dst = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]], dtype=np.float32)
    M = cv2.getPerspectiveTransform(src, dst)
    return cv2.warpPerspective(img, M, (w, h))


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


def find_grid(gray, n_img_rows, n_img_cols):
    """Locate well centers via row/column brightness projection.

    Same idea as read_barcodes.py's find_grid_centers: wells are lighter
    (DataMatrix labels) against the darker plate plastic, so a blurred
    brightness projection gives one clean peak per row/column. The warped
    plate image still includes its outer wall/rim though, which is bright
    enough relative to the gaps to register as a spurious extra peak — so
    trim a margin first to leave just the well area.
    """
    h, w = gray.shape
    my, mx = int(h * 0.06), int(w * 0.08)
    trimmed = gray[my:h - my, mx:w - mx]
    th, tw = trimmed.shape

    blurred = cv2.GaussianBlur(trimmed.astype(np.float64), (31, 31), 0)
    row_peaks = find_peaks_nms(blurred.sum(axis=1), n_img_rows, int(th / n_img_rows * 0.6))
    col_peaks = find_peaks_nms(blurred.sum(axis=0), n_img_cols, int(tw / n_img_cols * 0.6))
    if len(row_peaks) != n_img_rows or len(col_peaks) != n_img_cols:
        raise RuntimeError(f"Could not locate a full {n_img_cols}x{n_img_rows} well grid in the photo.")
    return row_peaks + my, col_peaks + mx


def scan_grid(gray, row_centers, col_centers):
    """Decode every well, then retry misses with small positional shifts —
    same two-pass approach as read_barcodes.py's read_plate()."""
    h, w = gray.shape
    row_sp = np.median(np.diff(row_centers))
    col_sp = np.median(np.diff(col_centers))
    half_h = int(row_sp * 0.55)
    half_w = int(col_sp * 0.55)

    n_rows, n_cols = len(row_centers), len(col_centers)
    grid = [["" for _ in range(n_cols)] for _ in range(n_rows)]

    print("Scanning wells...", flush=True)
    for ri, cy in enumerate(row_centers):
        for ci, cx in enumerate(col_centers):
            x1, x2 = max(0, int(cx - half_w)), min(w, int(cx + half_w))
            y1, y2 = max(0, int(cy - half_h)), min(h, int(cy + half_h))
            grid[ri][ci] = scan_well_crop(gray[y1:y2, x1:x2])

    n1 = max(15, int(min(col_sp, row_sp) * 0.12))
    n2 = max(30, int(min(col_sp, row_sp) * 0.35))
    axis = sorted(set(range(-n2, n2 + 1, n1)) | {0})
    shifts = [(dx, dy) for dx in axis for dy in axis if (dx, dy) != (0, 0)]

    failed = [(ri, ci) for ri in range(n_rows) for ci in range(n_cols) if not grid[ri][ci]]
    if failed:
        print(f"  retrying {len(failed)} wells with position shifts...", flush=True)
        for ri, ci in failed:
            cx, cy = col_centers[ci], row_centers[ri]
            for dx, dy in shifts:
                x1, x2 = max(0, int(cx + dx - half_w)), min(w, int(cx + dx + half_w))
                y1, y2 = max(0, int(cy + dy - half_h)), min(h, int(cy + dy + half_h))
                text = scan_well_crop(gray[y1:y2, x1:x2])
                if text:
                    grid[ri][ci] = text
                    break

    return grid


def build_plate_grid(grid, origin):
    """Map an image-order well grid onto standard A1-H12 labels.

    These four mappings were derived empirically (by tracing a real photo
    with known-correct ground truth from the scanner, for all 4 origins
    via synthetic rotations of that one photo) rather than reasoned out
    geometrically — an earlier hand-derived version got the formula wrong
    for all four cases, including the supposedly-trivial top-left
    identity case, so don't "simplify" these without re-verifying against
    real decoded data.
    """
    n_img_rows = len(grid)
    n_img_cols = len(grid[0])
    is_portrait = n_img_rows == 12 and n_img_cols == 8
    is_landscape = n_img_rows == 8 and n_img_cols == 12
    if origin in ORIGINS_LANDSCAPE and not is_landscape:
        raise RuntimeError(
            f"--origin {origin} implies a landscape (8x12) plate, but the photo is portrait (12x8). "
            f"Did you mean --origin {'bottom-left' if origin == 'top-left' else 'top-right'}?"
        )
    if origin in ORIGINS_PORTRAIT and not is_portrait:
        raise RuntimeError(
            f"--origin {origin} implies a portrait (12x8) plate, but the photo is landscape (8x12). "
            f"Did you mean --origin {'top-left' if origin == 'top-right' else 'bottom-right'}?"
        )

    results = []
    for ri, row_letter in enumerate(ROWS):
        for ci, col_num in enumerate(COLS):
            if origin == "top-left":
                img_r, img_c = ri, 11 - ci
            elif origin == "bottom-right":
                img_r, img_c = 7 - ri, ci
            elif origin == "top-right":
                img_r, img_c = 11 - ci, 7 - ri
            elif origin == "bottom-left":
                img_r, img_c = ci, ri
            results.append((f"{row_letter}{col_num}", grid[img_r][img_c]))
    return results


def read_plate_photo(image_path):
    img = cv2.imread(str(image_path))
    if img is None:
        sys.exit(f"Cannot load image: {image_path}")

    print("Locating plate...", end=" ", flush=True)
    plate = find_plate(img)
    gray = cv2.cvtColor(plate, cv2.COLOR_BGR2GRAY)
    ph, pw = gray.shape
    is_portrait = ph > pw
    n_img_rows, n_img_cols = (12, 8) if is_portrait else (8, 12)
    print(f"OK  ({'portrait' if is_portrait else 'landscape'}, {pw}x{ph})")

    print("Detecting well grid...", end=" ", flush=True)
    row_centers, col_centers = find_grid(gray, n_img_rows, n_img_cols)
    print(f"OK  (row spacing {np.median(np.diff(row_centers)):.0f}px, "
          f"col spacing {np.median(np.diff(col_centers)):.0f}px)")

    return scan_grid(gray, row_centers, col_centers)


def parse_args():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("image", help="Photo of the plate to read")
    p.add_argument("--origin", required=True,
                   choices=["top-left", "top-right", "bottom-left", "bottom-right"],
                   help="Corner of the PHOTO where well A1 is")
    return p.parse_args()


def main():
    args = parse_args()
    image_path = Path(args.image)
    out_path = image_path.with_suffix(".csv")

    print(f"Image: {image_path.name}")
    grid = read_plate_photo(image_path)
    results = build_plate_grid(grid, args.origin)
    write_csv(results, out_path)


if __name__ == "__main__":
    main()
