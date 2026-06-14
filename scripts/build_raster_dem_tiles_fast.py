#!/usr/bin/env python3
"""Fast Terrain-RGB tiler using WebMercator Float32 COG cache blocks."""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

try:
    import numpy as np
    from osgeo import gdal
except ModuleNotFoundError:
    homebrew_python = Path("/opt/homebrew/bin/python3")
    if homebrew_python.exists() and Path(sys.executable) != homebrew_python:
        os.execv(str(homebrew_python), [str(homebrew_python), *sys.argv])
    raise

import build_raster_dem_tiles as base


gdal.UseExceptions()

LOGICAL_TILE_SIZE = 512


def run(cmd: list[str], dry_run: bool = False) -> None:
    print("+ " + " ".join(cmd), flush=True)
    if not dry_run:
        subprocess.run(cmd, check=True)


def block_jobs(
    bbox: tuple[float, float, float, float],
    min_zoom: int,
    max_zoom: int,
    block_tiles: int,
) -> list[tuple[int, int, int, int, int]]:
    jobs: list[tuple[int, int, int, int, int]] = []
    ranges = base.tile_ranges(bbox, min_zoom, max_zoom)
    for zoom, (x_min, x_max, y_min, y_max) in ranges.items():
        x = x_min
        while x <= x_max:
            group_x_max = min(x + block_tiles - 1, x_max)
            y = y_min
            while y <= y_max:
                group_y_max = min(y + block_tiles - 1, y_max)
                jobs.append((zoom, x, group_x_max, y, group_y_max))
                y = group_y_max + 1
            x = group_x_max + 1
    return jobs


def tile_count_for_jobs(jobs: list[tuple[int, int, int, int, int]]) -> int:
    return sum((x_max - x_min + 1) * (y_max - y_min + 1) for _, x_min, x_max, y_min, y_max in jobs)


def cache_path(cache_dir: Path, job: tuple[int, int, int, int, int]) -> Path:
    zoom, x_min, x_max, y_min, y_max = job
    return cache_dir / str(zoom) / f"x{x_min}-{x_max}" / f"y{y_min}-{y_max}.tif"


def warp_cache_command(
    source_vrt: Path,
    output: Path,
    job: tuple[int, int, int, int, int],
    resampling: str,
) -> list[str]:
    zoom, x_min, x_max, y_min, y_max = job
    min_x, min_y, max_x, max_y = base.xyz_metatile_bounds_3857(
        zoom, x_min, x_max, y_min, y_max, LOGICAL_TILE_SIZE
    )
    width = (x_max - x_min + 1) * LOGICAL_TILE_SIZE + 2
    height = (y_max - y_min + 1) * LOGICAL_TILE_SIZE + 2
    return [
        base.tool_path("gdalwarp"),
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
        "-co",
        "PREDICTOR=3",
        str(source_vrt),
        str(output),
    ]


def cog_translate_command(source: Path, output: Path) -> list[str]:
    return [
        base.tool_path("gdal_translate"),
        "-of",
        "COG",
        "-co",
        "COMPRESS=DEFLATE",
        "-co",
        "PREDICTOR=FLOATING_POINT",
        "-co",
        "LEVEL=6",
        "-co",
        "OVERVIEWS=AUTO",
        "-co",
        "OVERVIEW_RESAMPLING=AVERAGE",
        "-co",
        "BIGTIFF=IF_SAFER",
        str(source),
        str(output),
    ]


def write_png(path: Path, rgb: np.ndarray, zlevel: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _, height, width = rgb.shape
    mem = gdal.GetDriverByName("MEM").Create("", width, height, 3, gdal.GDT_Byte)
    for index in range(3):
        mem.GetRasterBand(index + 1).WriteArray(rgb[index])

    fd, tmp_name = tempfile.mkstemp(prefix=path.name, suffix=".tmp.png", dir=path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        gdal.GetDriverByName("PNG").CreateCopy(
            str(tmp_path),
            mem,
            strict=0,
            options=[f"ZLEVEL={zlevel}", "WRITE_METADATA_AS_TEXT=FALSE"],
        )
        os.replace(tmp_path, path)
        aux = path.with_suffix(path.suffix + ".aux.xml")
        if aux.exists():
            aux.unlink()
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def encode_terrain_rgb(height: np.ndarray) -> np.ndarray:
    encoded = np.rint((height.astype(np.float64) + 10000.0) * 10.0)
    encoded = np.clip(encoded, 0, 16777215).astype(np.uint32)
    rgb = np.empty((3, height.shape[0], height.shape[1]), dtype=np.uint8)
    rgb[0] = ((encoded >> 16) & 255).astype(np.uint8)
    rgb[1] = ((encoded >> 8) & 255).astype(np.uint8)
    rgb[2] = (encoded & 255).astype(np.uint8)
    return rgb


def smooth_array(values: np.ndarray, iterations: int) -> np.ndarray:
    result = values
    for _ in range(iterations):
        padded = np.pad(result, 1, mode="edge")
        result = (
            padded[1:-1, 1:-1]
            + padded[:-2, 1:-1]
            + padded[2:, 1:-1]
            + padded[1:-1, :-2]
            + padded[1:-1, 2:]
            + padded[:-2, :-2]
            + padded[:-2, 2:]
            + padded[2:, :-2]
            + padded[2:, 2:]
        ) / 9.0
    return result


def outputs_pending(
    tiles_dir: Path,
    job: tuple[int, int, int, int, int],
    resume: bool,
) -> list[tuple[int, int]]:
    zoom, x_min, x_max, y_min, y_max = job
    pending: list[tuple[int, int]] = []
    for x in range(x_min, x_max + 1):
        for y in range(y_min, y_max + 1):
            output = tiles_dir / str(zoom) / str(x) / f"{y}.png"
            if not (resume and output.exists() and output.stat().st_size > 0):
                pending.append((x, y))
    return pending


def process_cache_job(payload: dict[str, Any]) -> int:
    source_vrt = Path(payload["source_vrt"])
    cache_dir = Path(payload["cache_dir"])
    tiles_dir = Path(payload["tiles_dir"])
    job = tuple(payload["job"])
    resume = bool(payload["resume"])
    resume_cache = bool(payload["resume_cache"])
    resampling = str(payload["resampling"])
    fill_nodata = bool(payload["fill_nodata"])
    fill_nodata_distance = int(payload["fill_nodata_distance"])
    fill_nodata_interpolation = str(payload["fill_nodata_interpolation"])
    smooth_iterations = int(payload["smooth_iterations"])
    png_zlevel = int(payload["png_zlevel"])

    pending = outputs_pending(tiles_dir, job, resume)
    if not pending:
        return 0

    cache = cache_path(cache_dir, job)
    if not (resume_cache and cache.exists() and cache.stat().st_size > 0):
        cache.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="dem-cache-") as tmp:
            tmp_dir = Path(tmp)
            warped = tmp_dir / "warp.tif"
            filled = tmp_dir / "filled.tif"
            smoothed = tmp_dir / "smooth.tif"
            run(warp_cache_command(source_vrt, warped, job, resampling))
            source_for_cache = warped
            if fill_nodata:
                run(
                    base.gdal_fillnodata_command(
                        warped,
                        filled,
                        fill_nodata_distance,
                        fill_nodata_interpolation,
                    )
                )
                source_for_cache = filled
            if smooth_iterations:
                # Use GDAL once for parity with the non-fast script. Extra iterations
                # are handled in numpy during tile encoding if requested.
                run(base.gdal_smooth_command(source_for_cache, smoothed))
                source_for_cache = smoothed
            tmp_cog = tmp_dir / "cache.tif"
            run(cog_translate_command(source_for_cache, tmp_cog))
            os.replace(tmp_cog, cache)

    dataset = gdal.Open(str(cache))
    if dataset is None:
        raise RuntimeError(f"cannot open cache {cache}")
    height = dataset.GetRasterBand(1).ReadAsArray().astype(np.float32)
    if smooth_iterations > 1:
        height = smooth_array(height, smooth_iterations - 1)

    zoom, x_min, _, y_min, _ = job
    written = 0
    for x, y in pending:
        src_x = (x - x_min) * LOGICAL_TILE_SIZE
        src_y = (y - y_min) * LOGICAL_TILE_SIZE
        tile_height = height[src_y : src_y + 514, src_x : src_x + 514]
        if tile_height.shape != (514, 514):
            raise RuntimeError(f"unexpected tile shape {tile_height.shape} for z{zoom}/{x}/{y}")
        rgb = encode_terrain_rgb(tile_height)
        write_png(tiles_dir / str(zoom) / str(x) / f"{y}.png", rgb, png_zlevel)
        written += 1
    return written


def build_vrt(args: argparse.Namespace, bbox: tuple[float, float, float, float]) -> Path:
    archives = base.completed_archives(args.download_manifest, bbox, args.require_all)
    if args.require_all and args.bbox is None:
        expected_count = base.EXPECTED_ARCHIVE_COUNTS.get(args.region)
        if expected_count is not None and len(archives) < expected_count:
            raise RuntimeError(
                f"region={args.region} needs {expected_count} complete archives, "
                f"but manifest currently has {len(archives)}"
            )
    print(f"complete archives selected: {len(archives)}", flush=True)

    extract_dir = args.work_dir / "extracted"
    all_tifs: list[Path] = []
    for archive in archives:
        if args.dry_run:
            print(f"would extract {archive.path} -> {base.archive_extract_dir(archive, extract_dir)}", flush=True)
            all_tifs.extend(base.archive_tif_paths(archive, extract_dir))
        else:
            all_tifs.extend(base.extract_archive(archive, extract_dir, force=args.force_extract))
    if not all_tifs:
        raise RuntimeError("no GeoTIFF files were extracted")

    args.work_dir.mkdir(parents=True, exist_ok=True)
    input_list = args.work_dir / "fabdem_tifs.txt"
    vrt_path = args.work_dir / "fabdem.vrt"
    if args.dry_run:
        print(f"would write {input_list} with {len(all_tifs)} GeoTIFF path(s)", flush=True)
    else:
        input_list.write_text("\n".join(str(path) for path in all_tifs) + "\n", encoding="utf-8")
    run([base.tool_path("gdalbuildvrt"), "-overwrite", "-input_file_list", str(input_list), str(vrt_path)], args.dry_run)
    return vrt_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", choices=sorted(base.REGIONS), default="china")
    parser.add_argument("--bbox", type=base.parse_bbox, help="Override region bbox: west,south,east,north")
    parser.add_argument("--download-manifest", type=Path, default=Path("data/metadata/fabdem_download_manifest.json"))
    parser.add_argument("--tile-manifest", type=Path, default=Path("data/metadata/fabdem_tiles_fast_manifest.json"))
    parser.add_argument("--work-dir", type=Path, default=Path("data/processed/fabdem"))
    parser.add_argument("--cache-dir", type=Path, default=Path("data/cache/fabdem-3857-cog"))
    parser.add_argument("--tiles-dir", type=Path, default=Path("data/tiles/fabdem-raster-dem"))
    parser.add_argument("--tilejson", type=Path, default=Path("data/tiles/fabdem-raster-dem/tilejson.json"))
    parser.add_argument("--tile-url-template", default="./{z}/{x}/{y}.png")
    parser.add_argument("--min-zoom", type=int, default=0)
    parser.add_argument("--max-zoom", type=int, default=12)
    parser.add_argument("--cache-block-tiles", type=int, default=16)
    parser.add_argument("--processes", type=int, default=max(1, min(4, (os.cpu_count() or 2) // 2)))
    parser.add_argument("--resampling", choices=("near", "bilinear", "cubic", "cubicspline"), default="bilinear")
    parser.add_argument("--fill-nodata", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--fill-nodata-distance", type=int, default=128)
    parser.add_argument("--fill-nodata-interpolation", choices=("nearest", "inv_dist"), default="nearest")
    parser.add_argument("--smooth-iterations", type=int, default=0)
    parser.add_argument("--png-zlevel", type=int, default=6)
    parser.add_argument("--require-all", action="store_true")
    parser.add_argument("--force-extract", action="store_true")
    parser.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--resume-cache", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--stitch-seams", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.min_zoom < 0 or args.max_zoom < args.min_zoom:
        parser.error("zoom range must satisfy 0 <= min_zoom <= max_zoom")
    if args.cache_block_tiles < 1:
        parser.error("--cache-block-tiles must be >= 1")
    if args.fill_nodata_distance < 0:
        parser.error("--fill-nodata-distance must be >= 0")
    if args.smooth_iterations < 0:
        parser.error("--smooth-iterations must be >= 0")
    if args.png_zlevel < 0 or args.png_zlevel > 9:
        parser.error("--png-zlevel must be between 0 and 9")

    bbox = args.bbox or base.REGIONS[args.region]
    try:
        vrt_path = build_vrt(args, bbox)
        jobs = block_jobs(bbox, args.min_zoom, args.max_zoom, args.cache_block_tiles)
        tile_total = tile_count_for_jobs(jobs)
        print(f"terrain tiles selected: {tile_total}", flush=True)
        print(f"cache blocks selected: {len(jobs)} ({args.cache_block_tiles}x{args.cache_block_tiles})", flush=True)

        if args.dry_run:
            for job in jobs[:5]:
                print(f"would cache {cache_path(args.cache_dir, job)} for job={job}", flush=True)
            if len(jobs) > 5:
                print(f"... {len(jobs) - 5} more cache job(s)", flush=True)
        else:
            completed = 0
            payloads = [
                {
                    "source_vrt": str(vrt_path),
                    "cache_dir": str(args.cache_dir),
                    "tiles_dir": str(args.tiles_dir),
                    "job": job,
                    "resume": args.resume,
                    "resume_cache": args.resume_cache,
                    "resampling": args.resampling,
                    "fill_nodata": args.fill_nodata,
                    "fill_nodata_distance": args.fill_nodata_distance,
                    "fill_nodata_interpolation": args.fill_nodata_interpolation,
                    "smooth_iterations": args.smooth_iterations,
                    "png_zlevel": args.png_zlevel,
                }
                for job in jobs
            ]
            with concurrent.futures.ProcessPoolExecutor(max_workers=max(1, args.processes)) as executor:
                futures = [executor.submit(process_cache_job, payload) for payload in payloads]
                for future in concurrent.futures.as_completed(futures):
                    completed += future.result()
                    if completed == tile_total or completed % 5000 == 0:
                        print(f"rendered terrain tiles: {completed}/{tile_total}", flush=True)

        if args.stitch_seams:
            base.stitch_seams(args.tiles_dir, args.min_zoom, args.max_zoom, 514, args.dry_run)

        if args.dry_run:
            print(f"would write TileJSON {args.tilejson}", flush=True)
            print(f"would write processing manifest {args.tile_manifest}", flush=True)
        else:
            base.build_tilejson(args.tilejson, args.tile_url_template, args.min_zoom, args.max_zoom, bbox, 514)
            base.save_json(
                args.tile_manifest,
                {
                    "source_manifest": str(args.download_manifest),
                    "cache_dir": str(args.cache_dir),
                    "tiles_dir": str(args.tiles_dir),
                    "tilejson": str(args.tilejson),
                    "bounds": list(bbox),
                    "min_zoom": args.min_zoom,
                    "max_zoom": args.max_zoom,
                    "tile_size": 514,
                    "logical_tile_size": 512,
                    "cache_block_tiles": args.cache_block_tiles,
                    "cache_blocks": len(jobs),
                    "tiles": tile_total,
                    "pipeline": "source-vrt-to-webmercator-float32-cog-cache-to-terrain-rgb-png",
                    "fill_nodata": args.fill_nodata,
                    "fill_nodata_distance": args.fill_nodata_distance,
                    "fill_nodata_interpolation": args.fill_nodata_interpolation,
                    "smooth_iterations": args.smooth_iterations,
                    "stitch_seams": args.stitch_seams,
                },
            )
    except (RuntimeError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
