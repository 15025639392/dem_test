#!/usr/bin/env python3
"""Make neighboring padded Terrain-RGB tiles share identical edge pixels."""

from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path

import numpy as np
from osgeo import gdal


gdal.UseExceptions()


def read_rgb(path: Path) -> np.ndarray:
    dataset = gdal.Open(str(path))
    if dataset is None:
        raise RuntimeError(f"cannot open {path}")
    bands = [dataset.GetRasterBand(index).ReadAsArray().astype(np.uint8) for index in (1, 2, 3)]
    return np.stack(bands, axis=0)


def write_rgb(path: Path, rgb: np.ndarray) -> None:
    driver = gdal.GetDriverByName("MEM")
    _, height, width = rgb.shape
    dataset = driver.Create("", width, height, 3, gdal.GDT_Byte)
    for index in range(3):
        band = dataset.GetRasterBand(index + 1)
        band.WriteArray(rgb[index])
        band.SetNoDataValue(0)

    png_driver = gdal.GetDriverByName("PNG")
    fd, tmp_name = tempfile.mkstemp(prefix=path.name, suffix=".tmp.png", dir=path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        png_driver.CreateCopy(str(tmp_path), dataset, strict=0)
        os.replace(tmp_path, path)
        aux = path.with_suffix(path.suffix + ".aux.xml")
        if aux.exists():
            aux.unlink()
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def stitch_pair(primary: Path, neighbor: Path, direction: str, tile_size: int) -> int:
    primary_rgb = read_rgb(primary)
    neighbor_rgb = read_rgb(neighbor)
    changed = 0

    if direction == "right":
        if not np.array_equal(neighbor_rgb[:, :, 0], primary_rgb[:, :, tile_size - 2]):
            neighbor_rgb[:, :, 0] = primary_rgb[:, :, tile_size - 2]
            changed += 1
        if not np.array_equal(primary_rgb[:, :, tile_size - 1], neighbor_rgb[:, :, 1]):
            primary_rgb[:, :, tile_size - 1] = neighbor_rgb[:, :, 1]
            changed += 1
    elif direction == "down":
        if not np.array_equal(neighbor_rgb[:, 0, :], primary_rgb[:, tile_size - 2, :]):
            neighbor_rgb[:, 0, :] = primary_rgb[:, tile_size - 2, :]
            changed += 1
        if not np.array_equal(primary_rgb[:, tile_size - 1, :], neighbor_rgb[:, 1, :]):
            primary_rgb[:, tile_size - 1, :] = neighbor_rgb[:, 1, :]
            changed += 1
    else:
        raise ValueError(direction)

    if changed:
        write_rgb(primary, primary_rgb)
        write_rgb(neighbor, neighbor_rgb)
    return changed


def stitch_zoom(tiles_dir: Path, zoom: int, tile_size: int) -> tuple[int, int]:
    paths = {
        (int(path.parent.name), int(path.stem)): path
        for path in (tiles_dir / str(zoom)).glob("*/*.png")
    }
    pairs = 0
    changed = 0
    for (x, y), path in sorted(paths.items()):
        right = paths.get((x + 1, y))
        if right:
            pairs += 1
            changed += stitch_pair(path, right, "right", tile_size)
        down = paths.get((x, y + 1))
        if down:
            pairs += 1
            changed += stitch_pair(path, down, "down", tile_size)
    return pairs, changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tiles-dir", type=Path, default=Path("data/tiles/fabdem-raster-dem"))
    parser.add_argument("--min-zoom", type=int, default=0)
    parser.add_argument("--max-zoom", type=int, default=12)
    parser.add_argument("--tile-size", type=int, default=514)
    args = parser.parse_args()

    total_pairs = 0
    total_changed = 0
    for zoom in range(args.min_zoom, args.max_zoom + 1):
        zoom_dir = args.tiles_dir / str(zoom)
        if not zoom_dir.exists():
            continue
        pairs, changed = stitch_zoom(args.tiles_dir, zoom, args.tile_size)
        total_pairs += pairs
        total_changed += changed
        print(f"z{zoom}\tpairs={pairs}\tchanged_edges={changed}", flush=True)

    print(f"total\tpairs={total_pairs}\tchanged_edges={total_changed}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
