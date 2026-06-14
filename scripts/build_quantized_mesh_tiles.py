#!/usr/bin/env python3
"""Build Cesium quantized-mesh terrain tiles from downloaded FABDEM archives."""

from __future__ import annotations

import argparse
import math
import datetime as dt
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import build_raster_dem_tiles as base
import build_raster_dem_tiles_fast as fast


DEFAULT_TILES_DIR = Path("data/tiles/fabdem-quantized-mesh")
DEFAULT_TILE_TEMPLATE = "./{z}/{x}/{y}.terrain"
WGS84_A = 6378137.0
WGS84_E2 = 6.6943799901413165e-3


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def save_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def tool_path(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for directory in base.EXTRA_TOOL_DIRS:
        candidate = directory / name
        if candidate.exists():
            return str(candidate)
    return None


def default_generator_template() -> str | None:
    ctb_tile = tool_path("ctb-tile")
    if not ctb_tile:
        return None
    return (
        f"{shlex.quote(ctb_tile)} -f Mesh -C -N "
        "-s {min_zoom} -e {max_zoom} -o {tiles_dir} {vrt}"
    )


def default_mago_jar() -> Path:
    candidates = sorted(Path("tools").glob("mago-3d-terrainer-*.jar"), reverse=True)
    if candidates:
        return candidates[0]
    return Path("tools/mago-3d-terrainer-1.13.0-release.jar")


def java_path() -> str:
    for candidate in ("/opt/homebrew/opt/openjdk@25/bin/java", "java", "/opt/homebrew/opt/openjdk@17/bin/java"):
        found = tool_path(candidate) if candidate == "java" else candidate
        if found and Path(found).exists():
            return found
    return "java"


def mago_generator_command(args: argparse.Namespace, source_dir: Path) -> list[str]:
    jar = args.mago_jar or default_mago_jar()
    if not jar.exists():
        raise RuntimeError(
            f"missing mago-3d-terrainer jar: {jar}. Download it from "
            "https://github.com/Gaia3D/mago-3d-terrainer/releases"
        )
    return [
        java_path(),
        "-jar",
        str(jar),
        "-i",
        str(source_dir),
        "-o",
        str(args.tiles_dir),
        "-min",
        str(args.min_zoom),
        "-max",
        str(args.max_zoom),
        "-nv",
        str(args.nodata_value),
    ]


def mago_layer_json_command(args: argparse.Namespace, source_dir: Path) -> list[str]:
    jar = args.mago_jar or default_mago_jar()
    return [
        java_path(),
        "-jar",
        str(jar),
        "-i",
        str(source_dir),
        "-o",
        str(args.tiles_dir),
        "-j",
        "-min",
        str(args.min_zoom),
        "-max",
        str(args.max_zoom),
        "-nv",
        str(args.nodata_value),
    ]


def format_generator_command(template: str, args: argparse.Namespace, vrt: Path) -> list[str]:
    values = {
        "vrt": shlex.quote(str(vrt)),
        "tiles_dir": shlex.quote(str(args.tiles_dir)),
        "layer_json": shlex.quote(str(args.layer_json)),
        "min_zoom": str(args.min_zoom),
        "max_zoom": str(args.max_zoom),
        "west": str(args.bbox_value[0]),
        "south": str(args.bbox_value[1]),
        "east": str(args.bbox_value[2]),
        "north": str(args.bbox_value[3]),
    }
    return shlex.split(template.format(**values))


def ensure_vrt(args: argparse.Namespace, bbox: tuple[float, float, float, float]) -> Path:
    vrt_path = args.work_dir / "fabdem.vrt"
    if args.reuse_vrt and vrt_path.exists() and vrt_path.stat().st_size > 0:
        print(f"using existing VRT {vrt_path}", flush=True)
        return vrt_path
    return fast.build_vrt(args, bbox)


def available_tile_ranges(tiles_dir: Path) -> list[list[dict[str, int]]]:
    by_level: dict[int, list[tuple[int, int]]] = {}
    for path in tiles_dir.rglob("*.terrain"):
        try:
            level = int(path.parent.parent.name)
            x = int(path.parent.name)
            y = int(path.stem)
        except ValueError:
            continue
        by_level.setdefault(level, []).append((x, y))

    available: list[list[dict[str, int]]] = []
    for level in range(max(by_level.keys(), default=-1) + 1):
        coords = by_level.get(level, [])
        if not coords:
            available.append([])
            continue
        ranges: list[dict[str, int]] = []
        by_y: dict[int, list[int]] = {}
        for x, y in coords:
            by_y.setdefault(y, []).append(x)
        for y, xs in sorted(by_y.items()):
            xs = sorted(set(xs))
            start = previous = xs[0]
            for x in xs[1:]:
                if x == previous + 1:
                    previous = x
                    continue
                ranges.append({"startX": start, "startY": y, "endX": previous, "endY": y})
                start = previous = x
            ranges.append({"startX": start, "startY": y, "endX": previous, "endY": y})
        available.append(ranges)
    return available


def build_layer_json(args: argparse.Namespace, bbox: tuple[float, float, float, float]) -> dict[str, Any]:
    layer = {
        "attribution": "FABDEM V1-2, University of Bristol, CC BY-NC-SA 4.0",
        "bounds": list(bbox),
        "format": "quantized-mesh-1.0",
        "maxzoom": args.max_zoom,
        "minzoom": args.min_zoom,
        "name": "FABDEM Quantized Mesh",
        "projection": args.projection,
        "scheme": args.scheme,
        "tilejson": "2.1.0",
        "tiles": [args.tile_url_template],
        "version": "1.0.0",
    }
    available = available_tile_ranges(args.tiles_dir)
    if available:
        layer["available"] = available
    return layer


def count_terrain_files(tiles_dir: Path) -> int:
    if not tiles_dir.exists():
        return 0
    return sum(1 for path in tiles_dir.rglob("*.terrain") if path.is_file())


def clamp(value: int, minimum: int, maximum: int) -> int:
    return min(max(value, minimum), maximum)


def geographic_tile_counts(level: int) -> tuple[int, int]:
    # Cesium Quantized Mesh defaults to EPSG:4326 TMS/global-geodetic:
    # level 0 has two tiles in X and one tile in Y.
    return 2 << level, 1 << level


def lon_to_geographic_x(lon: float, level: int) -> int:
    x_tiles, _ = geographic_tile_counts(level)
    return math.floor((lon + 180.0) / 360.0 * x_tiles)


def lat_to_geographic_y_tms(lat: float, level: int) -> int:
    _, y_tiles = geographic_tile_counts(level)
    return math.floor((lat + 90.0) / 180.0 * y_tiles)


def geographic_tile_bounds(level: int, x: int, y: int) -> tuple[float, float, float, float]:
    x_tiles, y_tiles = geographic_tile_counts(level)
    lon_span = 360.0 / x_tiles
    lat_span = 180.0 / y_tiles
    west = -180.0 + x * lon_span
    south = -90.0 + y * lat_span
    return west, south, west + lon_span, south + lat_span


def geographic_tile_ranges(
    bbox: tuple[float, float, float, float],
    min_zoom: int,
    max_zoom: int,
) -> dict[int, tuple[int, int, int, int]]:
    west, south, east, north = bbox
    ranges: dict[int, tuple[int, int, int, int]] = {}
    epsilon = 1e-12
    for level in range(min_zoom, max_zoom + 1):
        x_tiles, y_tiles = geographic_tile_counts(level)
        x_min = clamp(lon_to_geographic_x(west, level), 0, x_tiles - 1)
        x_max = clamp(lon_to_geographic_x(east - epsilon, level), 0, x_tiles - 1)
        y_min = clamp(lat_to_geographic_y_tms(south, level), 0, y_tiles - 1)
        y_max = clamp(lat_to_geographic_y_tms(north - epsilon, level), 0, y_tiles - 1)
        ranges[level] = (x_min, x_max, y_min, y_max)
    return ranges


def ecef_from_lon_lat_height(lon: float, lat: float, height: float) -> tuple[float, float, float]:
    lon_rad = math.radians(lon)
    lat_rad = math.radians(lat)
    sin_lat = math.sin(lat_rad)
    cos_lat = math.cos(lat_rad)
    normal = WGS84_A / math.sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
    x = (normal + height) * cos_lat * math.cos(lon_rad)
    y = (normal + height) * cos_lat * math.sin(lon_rad)
    z = (normal * (1.0 - WGS84_E2) + height) * sin_lat
    return x, y, z


def zigzag_encode(value: int) -> int:
    return (value << 1) ^ (value >> 31)


def delta_encode(values: list[int]) -> list[int]:
    encoded: list[int] = []
    previous = 0
    for value in values:
        encoded.append(zigzag_encode(value - previous))
        previous = value
    return encoded


def high_water_mark_encode(indices: list[int]) -> list[int]:
    highest = 0
    encoded: list[int] = []
    for index in indices:
        encoded.append(highest - index)
        if index == highest:
            highest += 1
    return encoded


def sample_height_grid(
    vrt: Path,
    bounds: tuple[float, float, float, float],
    grid_size: int,
):
    from osgeo import gdal

    west, south, east, north = bounds
    dataset = gdal.Warp(
        "",
        str(vrt),
        format="MEM",
        dstSRS="EPSG:4326",
        outputBounds=(west, south, east, north),
        width=grid_size,
        height=grid_size,
        resampleAlg="bilinear",
        dstNodata=-10000,
        outputType=gdal.GDT_Float32,
    )
    if dataset is None:
        raise RuntimeError(f"failed to sample {vrt}")
    array = dataset.GetRasterBand(1).ReadAsArray()
    return array[::-1, :]


def build_preview_source(
    source_vrt: Path,
    output: Path,
    bbox: tuple[float, float, float, float],
    grid_size: int,
) -> Path:
    from osgeo import gdal

    west, south, east, north = bbox
    # A small reusable crop keeps low-zoom preview tiles from warping the full
    # multi-thousand-file FABDEM VRT.
    pixel_width = max(256, grid_size * 4)
    pixel_height = max(256, grid_size * 4)
    output.parent.mkdir(parents=True, exist_ok=True)
    dataset = gdal.Warp(
        str(output),
        str(source_vrt),
        format="GTiff",
        dstSRS="EPSG:4326",
        outputBounds=(west, south, east, north),
        width=pixel_width,
        height=pixel_height,
        resampleAlg="bilinear",
        dstNodata=-10000,
        outputType=gdal.GDT_Float32,
        creationOptions=["TILED=YES", "COMPRESS=DEFLATE", "PREDICTOR=3"],
    )
    if dataset is None:
        raise RuntimeError(f"failed to build preview source {output}")
    dataset = None
    return output


def build_mago_source_dir(args: argparse.Namespace, vrt: Path, bbox: tuple[float, float, float, float]) -> Path:
    source_dir = args.mago_source_dir
    source_dir.mkdir(parents=True, exist_ok=True)
    source_tif = source_dir / "source.tif"
    if source_tif.exists() and not args.force_mago_source:
        return source_dir
    from osgeo import gdal

    west, south, east, north = bbox
    dataset = gdal.Warp(
        str(source_tif),
        str(vrt),
        format="GTiff",
        dstSRS="EPSG:4326",
        outputBounds=(west, south, east, north),
        xRes=args.mago_source_resolution,
        yRes=args.mago_source_resolution,
        resampleAlg="bilinear",
        dstNodata=-10000,
        outputType=gdal.GDT_Float32,
        creationOptions=["TILED=YES", "COMPRESS=DEFLATE", "PREDICTOR=3"],
    )
    if dataset is None:
        raise RuntimeError(f"failed to build mago source {source_tif}")
    dataset = None
    return source_dir


def write_quantized_mesh_tile(
    output: Path,
    bounds: tuple[float, float, float, float],
    heights,
) -> None:
    import struct
    import numpy as np

    grid_size = int(heights.shape[0])
    if heights.shape != (grid_size, grid_size):
        raise RuntimeError(f"height grid must be square, got {heights.shape}")

    heights = np.where(heights <= -9999, 0.0, heights).astype(np.float64)
    min_height = float(np.min(heights))
    max_height = float(np.max(heights))
    if max_height <= min_height:
        max_height = min_height + 1.0

    west, south, east, north = bounds
    center_height = (min_height + max_height) * 0.5
    center = ecef_from_lon_lat_height((west + east) * 0.5, (south + north) * 0.5, center_height)

    u_values: list[int] = []
    v_values: list[int] = []
    h_values: list[int] = []
    vertices_ecef: list[tuple[float, float, float]] = []
    for row in range(grid_size):
        lat = south + (north - south) * (row / (grid_size - 1))
        for col in range(grid_size):
            lon = west + (east - west) * (col / (grid_size - 1))
            height = float(heights[row, col])
            u_values.append(round(32767 * col / (grid_size - 1)))
            v_values.append(round(32767 * row / (grid_size - 1)))
            h_values.append(round(32767 * (height - min_height) / (max_height - min_height)))
            vertices_ecef.append(ecef_from_lon_lat_height(lon, lat, height))

    radius = max(
        math.sqrt((x - center[0]) ** 2 + (y - center[1]) ** 2 + (z - center[2]) ** 2)
        for x, y, z in vertices_ecef
    )

    indices: list[int] = []
    for row in range(grid_size - 1):
        for col in range(grid_size - 1):
            southwest = row * grid_size + col
            southeast = southwest + 1
            northwest = southwest + grid_size
            northeast = northwest + 1
            indices.extend([southwest, southeast, northwest, southeast, northeast, northwest])

    # High-water-mark encoding can only introduce vertices in ascending order.
    # Reorder the vertex arrays by first use in the triangle index stream.
    remap: dict[int, int] = {}
    reordered_indices: list[int] = []
    for index in indices:
        if index not in remap:
            remap[index] = len(remap)
        reordered_indices.append(remap[index])

    u_values = [u for _, u in sorted((remap[index], u_values[index]) for index in remap)]
    v_values = [v for _, v in sorted((remap[index], v_values[index]) for index in remap)]
    h_values = [h for _, h in sorted((remap[index], h_values[index]) for index in remap)]

    west_edge = [remap[row * grid_size] for row in range(grid_size)]
    south_edge = [remap[col] for col in range(grid_size)]
    east_edge = [remap[row * grid_size + grid_size - 1] for row in range(grid_size)]
    north_edge = [remap[(grid_size - 1) * grid_size + col] for col in range(grid_size)]

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as handle:
        handle.write(struct.pack("<3d2f3dd3d", *center, min_height, max_height, *center, radius, 0.0, 0.0, 0.0))
        handle.write(struct.pack("<I", len(u_values)))
        for values in (u_values, v_values, h_values):
            handle.write(struct.pack(f"<{len(values)}H", *delta_encode(values)))

        handle.write(b"\x00\x00" if handle.tell() % 4 else b"")
        handle.write(struct.pack("<I", len(reordered_indices) // 3))
        encoded_indices = high_water_mark_encode(reordered_indices)
        handle.write(struct.pack(f"<{len(encoded_indices)}H", *encoded_indices))

        for edge in (west_edge, south_edge, east_edge, north_edge):
            handle.write(struct.pack("<I", len(edge)))
            handle.write(struct.pack(f"<{len(edge)}H", *edge))


def run_internal_grid_generator(args: argparse.Namespace, vrt: Path, bbox: tuple[float, float, float, float]) -> int:
    ranges = geographic_tile_ranges(bbox, args.min_zoom, args.max_zoom)
    selected = sum(
        (x_max - x_min + 1) * (y_max - y_min + 1)
        for x_min, x_max, y_min, y_max in ranges.values()
    )
    print(f"internal grid terrain tiles selected: {selected}", flush=True)
    if args.dry_run:
        return selected

    sample_source = vrt
    if args.preview_source:
        sample_source = args.preview_source
        if not sample_source.exists() or args.force_preview_source:
            print(f"building preview source {sample_source}", flush=True)
            sample_source = build_preview_source(vrt, sample_source, bbox, args.grid_size)

    written = 0
    for level, (x_min, x_max, y_min, y_max) in ranges.items():
        for x in range(x_min, x_max + 1):
            for y in range(y_min, y_max + 1):
                bounds = geographic_tile_bounds(level, x, y)
                heights = sample_height_grid(sample_source, bounds, args.grid_size)
                write_quantized_mesh_tile(args.tiles_dir / str(level) / str(x) / f"{y}.terrain", bounds, heights)
                written += 1
                if written == selected or written % 100 == 0:
                    print(f"rendered quantized-mesh tiles: {written}/{selected}", flush=True)
    return written


def build_tiles(args: argparse.Namespace) -> None:
    bbox = args.bbox or base.REGIONS[args.region]
    args.bbox_value = bbox
    if args.layer_json is None:
        args.layer_json = args.tiles_dir / "layer.json"

    vrt = ensure_vrt(args, bbox)
    args.tiles_dir.mkdir(parents=True, exist_ok=True)

    if args.generator == "internal-grid":
        generated_count = run_internal_grid_generator(args, vrt, bbox)
        template = "internal-grid"
    elif args.generator == "mago":
        source_dir = build_mago_source_dir(args, vrt, bbox)
        cmd = mago_generator_command(args, source_dir)
        print("+ " + " ".join(shlex.quote(part) for part in cmd), flush=True)
        if not args.dry_run:
            subprocess.run(cmd, check=True)
            layer_cmd = mago_layer_json_command(args, source_dir)
            print("+ " + " ".join(shlex.quote(part) for part in layer_cmd), flush=True)
            layer_result = subprocess.run(layer_cmd, check=False)
            if layer_result.returncode != 0:
                print("warning: mago layer.json generation failed; writing repository layer.json fallback", flush=True)
        generated_count = count_terrain_files(args.tiles_dir)
        template = "mago-3d-terrainer"
    else:
        template = args.generator_command or default_generator_template()
        if template is None:
            raise RuntimeError(
                "missing quantized-mesh generator. Install ctb-tile, use "
                "--generator internal-grid for a preview build, or pass "
                "--generator-command with a command template that writes .terrain tiles."
            )

        cmd = format_generator_command(template, args, vrt)
        print("+ " + " ".join(shlex.quote(part) for part in cmd), flush=True)
        if not args.dry_run:
            subprocess.run(cmd, check=True)
        generated_count = count_terrain_files(args.tiles_dir)

    layer_exists = args.layer_json.exists()
    if args.dry_run:
        if not layer_exists or args.force_layer_json:
            print(f"would write layer.json {args.layer_json}", flush=True)
    elif not layer_exists or args.force_layer_json:
        save_json(args.layer_json, build_layer_json(args, bbox))

    terrain_count = count_terrain_files(args.tiles_dir) if not args.dry_run else generated_count
    manifest = {
        "bounds": list(bbox),
        "generator_command": template,
        "layer_json": str(args.layer_json),
        "max_zoom": args.max_zoom,
        "min_zoom": args.min_zoom,
        "pipeline": "source-vrt-to-quantized-mesh-terrain",
        "projection": args.projection,
        "scheme": args.scheme,
        "source_manifest": str(args.download_manifest),
        "terrain_files": terrain_count,
        "tiles_dir": str(args.tiles_dir),
        "updated_at": now_iso(),
        "vrt": str(vrt),
    }
    if args.dry_run:
        print(f"would write processing manifest {args.tile_manifest}", flush=True)
    else:
        save_json(args.tile_manifest, manifest)
        print(f"terrain files present: {terrain_count}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", choices=sorted(base.REGIONS), default="china")
    parser.add_argument("--bbox", type=base.parse_bbox, help="Override region bbox: west,south,east,north")
    parser.add_argument("--download-manifest", type=Path, default=Path("data/metadata/fabdem_download_manifest.json"))
    parser.add_argument("--tile-manifest", type=Path, default=Path("data/metadata/fabdem_quantized_mesh_manifest.json"))
    parser.add_argument("--work-dir", type=Path, default=Path("data/processed/fabdem"))
    parser.add_argument("--tiles-dir", type=Path, default=DEFAULT_TILES_DIR)
    parser.add_argument("--layer-json", type=Path)
    parser.add_argument("--tile-url-template", default=DEFAULT_TILE_TEMPLATE)
    parser.add_argument("--min-zoom", type=int, default=0)
    parser.add_argument("--max-zoom", type=int, default=12)
    parser.add_argument("--projection", default="EPSG:4326")
    parser.add_argument("--scheme", choices=("tms", "slippyMap"), default="tms")
    parser.add_argument("--generator", choices=("external", "internal-grid", "mago"), default="external")
    parser.add_argument("--generator-command", help="Command template. Available fields: {vrt}, {tiles_dir}, {layer_json}, {min_zoom}, {max_zoom}, {west}, {south}, {east}, {north}")
    parser.add_argument("--grid-size", type=int, default=65, help="Internal preview grid size per tile")
    parser.add_argument("--preview-source", type=Path, default=Path("data/processed/fabdem/quantized_mesh_preview_source.tif"))
    parser.add_argument("--force-preview-source", action="store_true")
    parser.add_argument("--mago-jar", type=Path)
    parser.add_argument("--mago-source-dir", type=Path, default=Path("data/processed/fabdem/mago_source"))
    parser.add_argument("--mago-source-resolution", type=float, default=1.0 / 3600.0)
    parser.add_argument("--force-mago-source", action="store_true")
    parser.add_argument("--nodata-value", type=float, default=-10000.0)
    parser.add_argument("--require-all", action="store_true", help="Fail if any selected archive is not fully downloaded")
    parser.add_argument("--force-extract", action="store_true")
    parser.add_argument("--reuse-vrt", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--force-layer-json", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.min_zoom < 0 or args.max_zoom < args.min_zoom:
        parser.error("zoom range must satisfy 0 <= min_zoom <= max_zoom")
    if args.grid_size < 3 or args.grid_size > 255:
        parser.error("--grid-size must be between 3 and 255")

    try:
        build_tiles(args)
    except (RuntimeError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
