#!/usr/bin/env python3
"""Build Mapbox GL raster-dem Terrain-RGB tiles from downloaded FABDEM archives."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


REGIONS = {
    # Covers mainland China, Hainan, Taiwan, and surrounding border overlap.
    "china": (73.0, 18.0, 135.5, 53.6),
}
EXPECTED_ARCHIVE_COUNTS = {
    "china": 35,
}
EXTRA_TOOL_DIRS = (
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
)


@dataclass(frozen=True)
class ArchiveRecord:
    name: str
    path: Path
    size: int
    bounds: tuple[float, float, float, float] | None


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def load_json(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if not path.exists():
        return default or {}
    return json.loads(path.read_text(encoding="utf-8"))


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


def parse_bbox(value: str) -> tuple[float, float, float, float]:
    parts = [float(part.strip()) for part in value.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("bbox must be west,south,east,north")
    west, south, east, north = parts
    if west >= east or south >= north:
        raise argparse.ArgumentTypeError("bbox must satisfy west < east and south < north")
    return west, south, east, north


def intersects(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    west, south, east, north = a
    other_west, other_south, other_east, other_north = b
    return west < other_east and east > other_west and south < other_north and north > other_south


def completed_archives(
    manifest_path: Path,
    bbox: tuple[float, float, float, float] | None,
    require_all: bool,
) -> list[ArchiveRecord]:
    manifest = load_json(manifest_path, {"archives": {}})
    archives: dict[str, Any] = manifest.get("archives", {})
    complete: list[ArchiveRecord] = []
    incomplete: list[str] = []

    for name, record in sorted(archives.items()):
        path = Path(record.get("path", ""))
        expected_size = int(record.get("size") or 0)
        bounds_value = record.get("bounds")
        bounds = tuple(float(part) for part in bounds_value) if bounds_value else None

        if bbox and bounds and not intersects(bounds, bbox):
            continue

        local_complete = expected_size > 0 and path.exists() and path.stat().st_size == expected_size
        if record.get("status") == "complete" and local_complete:
            complete.append(ArchiveRecord(name=name, path=path, size=expected_size, bounds=bounds))
        else:
            incomplete.append(name)

    if require_all and incomplete:
        sample = ", ".join(incomplete[:5])
        more = "" if len(incomplete) <= 5 else f", ... ({len(incomplete)} total)"
        raise RuntimeError(f"download manifest still has incomplete archives: {sample}{more}")

    if not complete:
        raise RuntimeError(f"no complete archives found in {manifest_path}")

    return complete


def tool_path(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for directory in EXTRA_TOOL_DIRS:
        candidate = directory / name
        if candidate.exists():
            return str(candidate)
    return name


def tool_exists(name: str) -> bool:
    return tool_path(name) != name or shutil.which(name) is not None


def missing_tools() -> list[str]:
    missing = [
        tool
        for tool in ("gdalbuildvrt", "gdalwarp", "gdal_translate", "gdal_fillnodata.py")
        if not tool_exists(tool)
    ]
    if not tool_exists("gdal_calc.py") and not module_exists("osgeo_utils.gdal_calc"):
        missing.append("gdal_calc.py")
    return missing


def require_tools() -> None:
    missing = missing_tools()
    if missing:
        install_hint = "Install GDAL first, for example: brew install gdal"
        raise RuntimeError(f"missing required command(s): {', '.join(missing)}. {install_hint}")


def module_exists(name: str) -> bool:
    return subprocess.run(
        [sys.executable, "-c", f"import {name}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode == 0


def run(cmd: list[str], dry_run: bool = False) -> None:
    print("+ " + " ".join(cmd), flush=True)
    if not dry_run:
        subprocess.run(cmd, check=True)


def archive_extract_dir(archive: ArchiveRecord, extract_dir: Path) -> Path:
    return extract_dir / archive.path.stem


def extract_archive(archive: ArchiveRecord, extract_dir: Path, force: bool = False) -> list[Path]:
    target_dir = archive_extract_dir(archive, extract_dir)
    marker = target_dir / ".extract_manifest.json"
    existing = load_json(marker, {})
    if (
        not force
        and existing.get("archive_size") == archive.size
        and existing.get("archive_mtime_ns") == archive.path.stat().st_mtime_ns
    ):
        tifs = sorted(path for path in target_dir.rglob("*") if path.suffix.lower() in {".tif", ".tiff"})
        if tifs:
            return tifs

    target_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive.path) as zf:
        tif_members = [member for member in zf.namelist() if member.lower().endswith((".tif", ".tiff"))]
        if not tif_members:
            raise RuntimeError(f"{archive.path} does not contain GeoTIFF files")
        for member in tif_members:
            zf.extract(member, target_dir)

    tifs = sorted(path for path in target_dir.rglob("*") if path.suffix.lower() in {".tif", ".tiff"})
    save_json(
        marker,
        {
            "archive": archive.name,
            "archive_size": archive.size,
            "archive_mtime_ns": archive.path.stat().st_mtime_ns,
            "extracted_at": now_iso(),
            "tifs": [str(path) for path in tifs],
        },
    )
    return tifs


def archive_tif_paths(archive: ArchiveRecord, extract_dir: Path) -> list[Path]:
    target_dir = archive_extract_dir(archive, extract_dir)
    with zipfile.ZipFile(archive.path) as zf:
        return [
            target_dir / member
            for member in zf.namelist()
            if member.lower().endswith((".tif", ".tiff"))
        ]


def build_tilejson(
    tilejson_path: Path,
    tile_url_template: str,
    min_zoom: int,
    max_zoom: int,
    bounds: tuple[float, float, float, float],
    tile_size: int,
) -> None:
    save_json(
        tilejson_path,
        {
            "tilejson": "3.0.0",
            "name": "FABDEM Terrain-RGB",
            "version": "1.0.0",
            "scheme": "xyz",
            "tiles": [tile_url_template],
            "bounds": list(bounds),
            "minzoom": min_zoom,
            "maxzoom": max_zoom,
            "tileSize": tile_size,
            "encoding": "mapbox",
            "attribution": "FABDEM V1-2, University of Bristol, CC BY-NC-SA 4.0",
        },
    )


def gdal_calc_command(source: Path, output: Path) -> list[str]:
    calc = tool_path("gdal_calc.py")
    if calc != "gdal_calc.py":
        base = [calc]
    elif module_exists("osgeo_utils.gdal_calc"):
        base = [sys.executable, "-m", "osgeo_utils.gdal_calc"]
    else:
        base = ["gdal_calc.py"]
    encoded = "floor(clip((A+10000)*10,0,16777215)+0.5)"
    return [
        *base,
        "-A",
        str(source),
        "--A_band=1",
        "--outfile",
        str(output),
        "--overwrite",
        "--type=Byte",
        "--format=GTiff",
        "--NoDataValue=0",
        "--creation-option=TILED=YES",
        "--creation-option=COMPRESS=DEFLATE",
        "--creation-option=BIGTIFF=IF_SAFER",
        f"--calc=floor({encoded}/65536)%256",
        f"--calc=floor({encoded}/256)%256",
        f"--calc={encoded}%256",
    ]


def gdal_translate_png_command(source: Path, output: Path) -> list[str]:
    return [
        tool_path("gdal_translate"),
        "-of",
        "PNG",
        "-co",
        "ZLEVEL=9",
        "-co",
        "WRITE_METADATA_AS_TEXT=FALSE",
        str(source),
        str(output),
    ]


def gdal_translate_tile_png_command(
    source: Path,
    output: Path,
    src_x: int,
    src_y: int,
    tile_size: int,
) -> list[str]:
    return [
        tool_path("gdal_translate"),
        "-of",
        "PNG",
        "-co",
        "ZLEVEL=9",
        "-co",
        "WRITE_METADATA_AS_TEXT=FALSE",
        "-srcwin",
        str(src_x),
        str(src_y),
        str(tile_size),
        str(tile_size),
        str(source),
        str(output),
    ]


def gdal_fillnodata_command(
    source: Path,
    output: Path,
    max_distance: int,
    interpolation: str,
) -> list[str]:
    return [
        tool_path("gdal_fillnodata.py"),
        "-q",
        "-md",
        str(max_distance),
        "-interp",
        interpolation,
        "-of",
        "GTiff",
        "-co",
        "TILED=YES",
        "-co",
        "COMPRESS=DEFLATE",
        str(source),
        str(output),
    ]


def gdal_smooth_command(source: Path, output: Path) -> list[str]:
    return [
        tool_path("gdal_calc.py"),
        "-A",
        str(source),
        "--A_band=1",
        "--outfile",
        str(output),
        "--overwrite",
        "--type=Float32",
        "--format=GTiff",
        "--NoDataValue=-10000",
        "--creation-option=TILED=YES",
        "--creation-option=COMPRESS=DEFLATE",
        "--calc=(A+roll(A,1,0)+roll(A,-1,0)+roll(A,1,1)+roll(A,-1,1)+roll(roll(A,1,0),1,1)+roll(roll(A,1,0),-1,1)+roll(roll(A,-1,0),1,1)+roll(roll(A,-1,0),-1,1))/9.0",
    ]


def python_with_osgeo() -> str:
    candidates = [sys.executable, "/opt/homebrew/bin/python3", "/usr/local/bin/python3", "python3"]
    for candidate in candidates:
        if subprocess.run(
            [candidate, "-c", "from osgeo import gdal"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode == 0:
            return candidate
    return sys.executable


def stitch_seams(
    tiles_dir: Path,
    min_zoom: int,
    max_zoom: int,
    tile_size: int,
    dry_run: bool,
) -> None:
    cmd = [
        python_with_osgeo(),
        "scripts/stitch_tile_seams.py",
        "--tiles-dir",
        str(tiles_dir),
        "--min-zoom",
        str(min_zoom),
        "--max-zoom",
        str(max_zoom),
        "--tile-size",
        str(tile_size),
    ]
    run(cmd, dry_run)


def clamp(value: int, minimum: int, maximum: int) -> int:
    return min(max(value, minimum), maximum)


def lon_to_tile_x(lon: float, zoom: int) -> int:
    return math.floor((lon + 180.0) / 360.0 * (2**zoom))


def lat_to_tile_y(lat: float, zoom: int) -> int:
    lat = max(min(lat, 85.05112878), -85.05112878)
    rad = math.radians(lat)
    return math.floor((1.0 - math.log(math.tan(rad) + 1.0 / math.cos(rad)) / math.pi) / 2.0 * (2**zoom))


def tile_ranges(
    bbox: tuple[float, float, float, float],
    min_zoom: int,
    max_zoom: int,
) -> dict[int, tuple[int, int, int, int]]:
    west, south, east, north = bbox
    ranges: dict[int, tuple[int, int, int, int]] = {}
    epsilon = 1e-12
    for zoom in range(min_zoom, max_zoom + 1):
        max_index = (2**zoom) - 1
        x_min = clamp(lon_to_tile_x(west, zoom), 0, max_index)
        x_max = clamp(lon_to_tile_x(east - epsilon, zoom), 0, max_index)
        y_min = clamp(lat_to_tile_y(north, zoom), 0, max_index)
        y_max = clamp(lat_to_tile_y(south + epsilon, zoom), 0, max_index)
        ranges[zoom] = (x_min, x_max, y_min, y_max)
    return ranges


def xyz_tile_bounds_3857(
    zoom: int,
    x: int,
    y: int,
    logical_tile_size: int,
) -> tuple[float, float, float, float]:
    origin_shift = 20037508.342789244
    tile_span = (origin_shift * 2.0) / (2**zoom)
    min_x = -origin_shift + x * tile_span
    max_x = min_x + tile_span
    max_y = origin_shift - y * tile_span
    min_y = max_y - tile_span
    padding = tile_span / logical_tile_size
    return min_x - padding, min_y - padding, max_x + padding, max_y + padding


def xyz_metatile_bounds_3857(
    zoom: int,
    x_min: int,
    x_max: int,
    y_min: int,
    y_max: int,
    logical_tile_size: int,
) -> tuple[float, float, float, float]:
    origin_shift = 20037508.342789244
    tile_span = (origin_shift * 2.0) / (2**zoom)
    min_x = -origin_shift + x_min * tile_span
    max_x = -origin_shift + (x_max + 1) * tile_span
    max_y = origin_shift - y_min * tile_span
    min_y = origin_shift - (y_max + 1) * tile_span
    padding = tile_span / logical_tile_size
    return min_x - padding, min_y - padding, max_x + padding, max_y + padding


def xyz_pixel_size_3857(zoom: int, logical_tile_size: int) -> float:
    origin_shift = 20037508.342789244
    return (origin_shift * 2.0) / ((2**zoom) * logical_tile_size)


def warp_tile_command(
    source: Path,
    output: Path,
    zoom: int,
    x: int,
    y: int,
    tile_size: int,
    resampling: str,
) -> list[str]:
    logical_tile_size = tile_size - 2
    min_x, min_y, max_x, max_y = xyz_tile_bounds_3857(zoom, x, y, logical_tile_size)
    pixel_size = xyz_pixel_size_3857(zoom, logical_tile_size)
    return [
        tool_path("gdalwarp"),
        "-overwrite",
        "-t_srs",
        "EPSG:3857",
        "-et",
        "0",
        "-te",
        str(min_x),
        str(min_y),
        str(max_x),
        str(max_y),
        "-tr",
        str(pixel_size),
        str(pixel_size),
        "-r",
        resampling,
        "-wo",
        "SOURCE_EXTRA=2",
        "-dstnodata",
        "-10000",
        "-ot",
        "Float32",
        "-of",
        "GTiff",
        "-co",
        "TILED=YES",
        "-co",
        "COMPRESS=DEFLATE",
        str(source),
        str(output),
    ]


def warp_metatile_command(
    source: Path,
    output: Path,
    zoom: int,
    x_min: int,
    x_max: int,
    y_min: int,
    y_max: int,
    tile_size: int,
    resampling: str,
) -> list[str]:
    logical_tile_size = tile_size - 2
    min_x, min_y, max_x, max_y = xyz_metatile_bounds_3857(
        zoom, x_min, x_max, y_min, y_max, logical_tile_size
    )
    width = (x_max - x_min + 1) * logical_tile_size + 2
    height = (y_max - y_min + 1) * logical_tile_size + 2
    return [
        tool_path("gdalwarp"),
        "-overwrite",
        "-t_srs",
        "EPSG:3857",
        "-et",
        "0",
        "-te",
        str(min_x),
        str(min_y),
        str(max_x),
        str(max_y),
        "-ts",
        str(width),
        str(height),
        "-r",
        resampling,
        "-wo",
        "SOURCE_EXTRA=2",
        "-dstnodata",
        "-10000",
        "-ot",
        "Float32",
        "-of",
        "GTiff",
        "-co",
        "TILED=YES",
        "-co",
        "COMPRESS=DEFLATE",
        str(source),
        str(output),
    ]


def cleanup_tile_work(paths: list[Path]) -> None:
    for path in paths:
        for candidate in (path, path.with_suffix(path.suffix + ".aux.xml")):
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass


def cleanup_aux_xml(path: Path) -> None:
    try:
        path.with_suffix(path.suffix + ".aux.xml").unlink()
    except FileNotFoundError:
        pass


def render_tile(
    source: Path,
    tiles_dir: Path,
    tile_work_dir: Path,
    tile_size: int,
    resampling: str,
    resume: bool,
    tile: tuple[int, int, int],
) -> Path:
    zoom, x, y = tile
    output = tiles_dir / str(zoom) / str(x) / f"{y}.png"
    if resume and output.exists() and output.stat().st_size > 0:
        return output
    output.parent.mkdir(parents=True, exist_ok=True)
    work_prefix = tile_work_dir / str(zoom) / str(x)
    work_prefix.mkdir(parents=True, exist_ok=True)
    float_tile = work_prefix / f"{y}_float32.tif"
    rgb_tile = work_prefix / f"{y}_terrain_rgb.tif"
    try:
        subprocess.run(
            warp_tile_command(source, float_tile, zoom, x, y, tile_size, resampling),
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(gdal_calc_command(float_tile, rgb_tile), check=True, stdout=subprocess.DEVNULL)
        subprocess.run(gdal_translate_png_command(rgb_tile, output), check=True, stdout=subprocess.DEVNULL)
        cleanup_aux_xml(output)
    finally:
        cleanup_tile_work([float_tile, rgb_tile])
    return output


def metatile_jobs(
    ranges: dict[int, tuple[int, int, int, int]],
    metatile_size: int,
) -> list[tuple[int, int, int, int, int]]:
    jobs: list[tuple[int, int, int, int, int]] = []
    for zoom, (x_min, x_max, y_min, y_max) in ranges.items():
        x = x_min
        while x <= x_max:
            group_x_max = min(x + metatile_size - 1, x_max)
            y = y_min
            while y <= y_max:
                group_y_max = min(y + metatile_size - 1, y_max)
                jobs.append((zoom, x, group_x_max, y, group_y_max))
                y = group_y_max + 1
            x = group_x_max + 1
    return jobs


def render_metatile(
    source: Path,
    tiles_dir: Path,
    tile_work_dir: Path,
    tile_size: int,
    resampling: str,
    fill_nodata: bool,
    fill_nodata_distance: int,
    fill_nodata_interpolation: str,
    smooth_iterations: int,
    resume: bool,
    job: tuple[int, int, int, int, int],
) -> int:
    zoom, x_min, x_max, y_min, y_max = job
    logical_tile_size = tile_size - 2
    pending: list[tuple[int, int]] = []
    for x in range(x_min, x_max + 1):
        for y in range(y_min, y_max + 1):
            output = tiles_dir / str(zoom) / str(x) / f"{y}.png"
            if not (resume and output.exists() and output.stat().st_size > 0):
                pending.append((x, y))
    if not pending:
        return 0

    work_prefix = tile_work_dir / "metatile" / str(zoom) / f"{x_min}-{x_max}" / f"{y_min}-{y_max}"
    work_prefix.mkdir(parents=True, exist_ok=True)
    float_tile = work_prefix / "float32.tif"
    filled_float_tile = work_prefix / "float32_filled.tif"
    smooth_a_tile = work_prefix / "float32_smooth_a.tif"
    smooth_b_tile = work_prefix / "float32_smooth_b.tif"
    rgb_tile = work_prefix / "terrain_rgb.tif"
    written = 0
    try:
        subprocess.run(
            warp_metatile_command(source, float_tile, zoom, x_min, x_max, y_min, y_max, tile_size, resampling),
            check=True,
            stdout=subprocess.DEVNULL,
        )
        dem_for_encoding = float_tile
        if fill_nodata:
            subprocess.run(
                gdal_fillnodata_command(
                    float_tile,
                    filled_float_tile,
                    fill_nodata_distance,
                    fill_nodata_interpolation,
                ),
                check=True,
                stdout=subprocess.DEVNULL,
            )
            dem_for_encoding = filled_float_tile
        smooth_inputs = [filled_float_tile if fill_nodata else float_tile, smooth_a_tile, smooth_b_tile]
        for iteration in range(smooth_iterations):
            smooth_output = smooth_a_tile if iteration % 2 == 0 else smooth_b_tile
            subprocess.run(gdal_smooth_command(dem_for_encoding, smooth_output), check=True, stdout=subprocess.DEVNULL)
            dem_for_encoding = smooth_output
        subprocess.run(gdal_calc_command(dem_for_encoding, rgb_tile), check=True, stdout=subprocess.DEVNULL)
        for x, y in pending:
            output = tiles_dir / str(zoom) / str(x) / f"{y}.png"
            output.parent.mkdir(parents=True, exist_ok=True)
            src_x = (x - x_min) * logical_tile_size
            src_y = (y - y_min) * logical_tile_size
            subprocess.run(
                gdal_translate_tile_png_command(rgb_tile, output, src_x, src_y, tile_size),
                check=True,
                stdout=subprocess.DEVNULL,
            )
            cleanup_aux_xml(output)
            written += 1
    finally:
        cleanup_tile_work([float_tile, filled_float_tile, smooth_a_tile, smooth_b_tile, rgb_tile])
    return written


def render_tiles(
    source: Path,
    tiles_dir: Path,
    tile_work_dir: Path,
    bbox: tuple[float, float, float, float],
    min_zoom: int,
    max_zoom: int,
    tile_size: int,
    resampling: str,
    processes: int,
    metatile_size: int,
    fill_nodata: bool,
    fill_nodata_distance: int,
    fill_nodata_interpolation: str,
    smooth_iterations: int,
    resume: bool,
    dry_run: bool,
) -> int:
    ranges = tile_ranges(bbox, min_zoom, max_zoom)
    tiles = [
        (zoom, x, y)
        for zoom, (x_min, x_max, y_min, y_max) in ranges.items()
        for x in range(x_min, x_max + 1)
        for y in range(y_min, y_max + 1)
    ]
    print(f"terrain tiles selected: {len(tiles)}", flush=True)
    jobs = metatile_jobs(ranges, max(1, metatile_size))
    print(f"metatiles selected: {len(jobs)} ({max(1, metatile_size)}x{max(1, metatile_size)})", flush=True)
    if dry_run:
        for job in jobs[:3]:
            zoom, x_min, x_max, y_min, y_max = job
            work_prefix = tile_work_dir / "metatile" / str(zoom) / f"{x_min}-{x_max}" / f"{y_min}-{y_max}"
            float_tile = work_prefix / "float32.tif"
            filled_float_tile = work_prefix / "float32_filled.tif"
            smooth_tile = work_prefix / "float32_smooth_a.tif"
            rgb_tile = work_prefix / "terrain_rgb.tif"
            run(warp_metatile_command(source, float_tile, zoom, x_min, x_max, y_min, y_max, tile_size, resampling), dry_run=True)
            dem_for_encoding = float_tile
            if fill_nodata:
                run(
                    gdal_fillnodata_command(
                        float_tile,
                        filled_float_tile,
                        fill_nodata_distance,
                        fill_nodata_interpolation,
                    ),
                    dry_run=True,
                )
                dem_for_encoding = filled_float_tile
            if smooth_iterations:
                run(gdal_smooth_command(dem_for_encoding, smooth_tile), dry_run=True)
                dem_for_encoding = smooth_tile
            run(gdal_calc_command(dem_for_encoding, rgb_tile), dry_run=True)
            output = tiles_dir / str(zoom) / str(x_min) / f"{y_min}.png"
            run(gdal_translate_tile_png_command(rgb_tile, output, 0, 0, tile_size), dry_run=True)
        if len(jobs) > 3:
            print(f"... {len(jobs) - 3} more metatile job(s)", flush=True)
        return len(tiles)

    completed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, processes)) as executor:
        futures = [
            executor.submit(
                render_metatile,
                source,
                tiles_dir,
                tile_work_dir,
                tile_size,
                resampling,
                fill_nodata,
                fill_nodata_distance,
                fill_nodata_interpolation,
                smooth_iterations,
                resume,
                job,
            )
            for job in jobs
        ]
        for future in concurrent.futures.as_completed(futures):
            completed += future.result()
            if completed == len(tiles) or completed % 500 == 0:
                print(f"rendered terrain tiles: {completed}/{len(tiles)}", flush=True)
    return len(tiles)


def build_tiles(args: argparse.Namespace) -> None:
    if args.dry_run:
        missing = missing_tools()
        if missing:
            print(
                "warning: missing GDAL command(s), but continuing dry-run: " + ", ".join(missing),
                file=sys.stderr,
                flush=True,
            )
    else:
        require_tools()
    bbox = args.bbox or REGIONS[args.region]
    work_dir: Path = args.work_dir
    extract_dir = work_dir / "extracted"
    tile_work_dir = work_dir / "tile_work"
    vrt_path = work_dir / "fabdem.vrt"
    tiles_dir: Path = args.tiles_dir

    archives = completed_archives(args.download_manifest, bbox, args.require_all)
    if args.require_all and args.bbox is None:
        expected_count = EXPECTED_ARCHIVE_COUNTS.get(args.region)
        if expected_count is not None and len(archives) < expected_count:
            raise RuntimeError(
                f"region={args.region} needs {expected_count} complete archives, "
                f"but manifest currently has {len(archives)}"
            )
    print(f"complete archives selected: {len(archives)}", flush=True)

    all_tifs: list[Path] = []
    for archive in archives:
        if args.dry_run:
            print(f"would extract {archive.path} -> {archive_extract_dir(archive, extract_dir)}", flush=True)
            all_tifs.extend(archive_tif_paths(archive, extract_dir))
        else:
            all_tifs.extend(extract_archive(archive, extract_dir, force=args.force_extract))

    if not all_tifs:
        raise RuntimeError("no GeoTIFF files were extracted")

    if not args.dry_run:
        work_dir.mkdir(parents=True, exist_ok=True)
    tile_manifest = load_json(args.tile_manifest, {"steps": {}})
    tile_manifest.update(
        {
            "source_manifest": str(args.download_manifest),
            "updated_at": now_iso(),
            "encoding": "mapbox-terrain-rgb",
            "bounds": list(bbox),
            "min_zoom": args.min_zoom,
            "max_zoom": args.max_zoom,
            "tile_size": args.tile_size,
            "logical_tile_size": args.tile_size - 2,
            "metatile_size": args.metatile_size,
            "fill_nodata": args.fill_nodata,
            "fill_nodata_distance": args.fill_nodata_distance,
            "fill_nodata_interpolation": args.fill_nodata_interpolation,
            "smooth_iterations": args.smooth_iterations,
            "pipeline": "source-vrt-to-per-tile-float32-to-terrain-rgb-png",
        }
    )

    input_list = work_dir / "fabdem_tifs.txt"
    if args.dry_run:
        print(f"would write {input_list} with {len(all_tifs)} GeoTIFF path(s)", flush=True)
    else:
        input_list.write_text("\n".join(str(path) for path in all_tifs) + "\n", encoding="utf-8")

    run([tool_path("gdalbuildvrt"), "-overwrite", "-input_file_list", str(input_list), str(vrt_path)], args.dry_run)
    tile_manifest.setdefault("steps", {})["build_vrt"] = {"path": str(vrt_path), "completed_at": now_iso()}
    if not args.dry_run:
        save_json(args.tile_manifest, tile_manifest)

    tile_count = render_tiles(
        source=vrt_path,
        tiles_dir=tiles_dir,
        tile_work_dir=tile_work_dir,
        bbox=bbox,
        min_zoom=args.min_zoom,
        max_zoom=args.max_zoom,
        tile_size=args.tile_size,
        resampling=args.resampling,
        processes=args.processes,
        metatile_size=args.metatile_size,
        fill_nodata=args.fill_nodata,
        fill_nodata_distance=args.fill_nodata_distance,
        fill_nodata_interpolation=args.fill_nodata_interpolation,
        smooth_iterations=args.smooth_iterations,
        resume=args.resume,
        dry_run=args.dry_run,
    )

    if args.stitch_seams:
        stitch_seams(args.tiles_dir, args.min_zoom, args.max_zoom, args.tile_size, args.dry_run)

    if args.dry_run:
        print(f"would write TileJSON {args.tilejson}", flush=True)
    else:
        build_tilejson(args.tilejson, args.tile_url_template, args.min_zoom, args.max_zoom, bbox, args.tile_size)
    tile_manifest["steps"]["render_padded_xyz_tiles"] = {
        "path": str(tiles_dir),
        "tilejson": str(args.tilejson),
        "tiles": tile_count,
        "stitch_seams": args.stitch_seams,
        "completed_at": now_iso(),
    }
    if args.dry_run:
        print(f"would write processing manifest {args.tile_manifest}", flush=True)
    else:
        save_json(args.tile_manifest, tile_manifest)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", choices=sorted(REGIONS), default="china")
    parser.add_argument("--bbox", type=parse_bbox, help="Override region bbox: west,south,east,north")
    parser.add_argument("--download-manifest", type=Path, default=Path("data/metadata/fabdem_download_manifest.json"))
    parser.add_argument("--tile-manifest", type=Path, default=Path("data/metadata/fabdem_tiles_manifest.json"))
    parser.add_argument("--work-dir", type=Path, default=Path("data/processed/fabdem"))
    parser.add_argument("--tiles-dir", type=Path, default=Path("data/tiles/fabdem-raster-dem"))
    parser.add_argument("--tilejson", type=Path, default=Path("data/tiles/fabdem-raster-dem/tilejson.json"))
    parser.add_argument("--tile-url-template", default="./{z}/{x}/{y}.png")
    parser.add_argument("--min-zoom", type=int, default=0)
    parser.add_argument("--max-zoom", type=int, default=12)
    parser.add_argument("--tile-size", type=int, default=514)
    parser.add_argument("--processes", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    parser.add_argument("--metatile-size", type=int, default=4)
    parser.add_argument("--fill-nodata", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--fill-nodata-distance", type=int, default=4096)
    parser.add_argument("--fill-nodata-interpolation", choices=("nearest", "inv_dist"), default="nearest")
    parser.add_argument("--smooth-iterations", type=int, default=0)
    parser.add_argument("--resampling", choices=("near", "bilinear", "cubic", "cubicspline"), default="bilinear")
    parser.add_argument("--require-all", action="store_true", help="Fail if any selected archive is not fully downloaded")
    parser.add_argument("--force-extract", action="store_true")
    parser.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--stitch-seams", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.min_zoom < 0 or args.max_zoom < args.min_zoom:
        parser.error("zoom range must satisfy 0 <= min_zoom <= max_zoom")
    if args.tile_size < 3:
        parser.error("--tile-size must include a 1px padding border on each side, e.g. 514 for a 512px logical tile")
    if args.metatile_size < 1:
        parser.error("--metatile-size must be >= 1")
    if args.fill_nodata_distance < 0:
        parser.error("--fill-nodata-distance must be >= 0")
    if args.smooth_iterations < 0:
        parser.error("--smooth-iterations must be >= 0")

    try:
        build_tiles(args)
    except (RuntimeError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
