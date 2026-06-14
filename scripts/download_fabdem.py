#!/usr/bin/env python3
"""Download FABDEM V1-2 archives for a region with a reusable manifest."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DATASET_INDEX_URL = "https://data.bris.ac.uk/datasets/s5hqmjcdj8yo2ibzi9b4ew3sn/"
ZIP_RE = re.compile(
    r"(?P<south>[NS]\d{2})(?P<west>[EW]\d{3})-"
    r"(?P<north>[NS]\d{2})(?P<east>[EW]\d{3})_FABDEM_V1-2\.zip"
)

REGIONS = {
    # Covers mainland China, Hainan, Taiwan, and surrounding border overlap.
    "china": (73.0, 18.0, 135.5, 53.6),
}


@dataclass(frozen=True)
class FabdemArchive:
    name: str
    url: str
    size: int
    bounds: tuple[float, float, float, float]


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def parse_axis(value: str) -> int:
    sign = -1 if value[0] in {"S", "W"} else 1
    return sign * int(value[1:])


def parse_bounds(name: str) -> tuple[float, float, float, float] | None:
    match = ZIP_RE.fullmatch(name)
    if not match:
        return None
    south = parse_axis(match.group("south"))
    west = parse_axis(match.group("west"))
    north = parse_axis(match.group("north"))
    east = parse_axis(match.group("east"))
    return (float(west), float(south), float(east), float(north))


def intersects(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    west, south, east, north = a
    other_west, other_south, other_east, other_north = b
    return west < other_east and east > other_west and south < other_north and north > other_south


def fetch_index() -> str:
    request = urllib.request.Request(DATASET_INDEX_URL, headers={"User-Agent": "dems-fabdem-downloader/0.1"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode("utf-8", errors="replace")


def discover_archives() -> list[FabdemArchive]:
    html = fetch_index()
    archives: list[FabdemArchive] = []
    seen: set[str] = set()

    for match in ZIP_RE.finditer(html):
        name = match.group(0)
        if name in seen:
            continue
        seen.add(name)
        bounds = parse_bounds(name)
        if bounds is None:
            continue

        size_match = re.search(
            rf'<a href="{re.escape(name)}">{re.escape(name)}</a></td>\s*'
            rf"<td>[^<]+</td>\s*<td>(\d+)</td>",
            html,
        )
        size = int(size_match.group(1)) if size_match else 0
        url = urllib.parse.urljoin(DATASET_INDEX_URL, urllib.parse.quote(name))
        archives.append(FabdemArchive(name=name, url=url, size=size, bounds=bounds))

    return sorted(archives, key=lambda item: item.name)


def load_manifest(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"source": DATASET_INDEX_URL, "updated_at": None, "archives": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_manifest(path: Path, manifest: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest["updated_at"] = now_iso()
    fd, tmp_name = tempfile.mkstemp(prefix=path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def local_complete(path: Path, expected_size: int) -> bool:
    return expected_size > 0 and path.exists() and path.stat().st_size == expected_size


def resumable_size(path: Path, expected_size: int) -> int:
    if not path.exists():
        return 0
    size = path.stat().st_size
    if expected_size > 0 and size >= expected_size:
        path.unlink()
        return 0
    return size


def partial_record(
    archive: FabdemArchive,
    path: Path,
    error: str | None = None,
) -> dict[str, Any]:
    downloaded = path.stat().st_size if path.exists() else 0
    record: dict[str, Any] = {
        "status": "partial",
        "path": str(path),
        "url": archive.url,
        "size": archive.size,
        "downloaded": downloaded,
        "bounds": archive.bounds,
        "updated_at": now_iso(),
    }
    if error:
        record["error"] = error
    return record


def download_one(
    archive: FabdemArchive,
    output_dir: Path,
    retries: int,
    progress_seconds: float,
) -> tuple[str, dict[str, Any]]:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / archive.name
    resume_from = resumable_size(path, archive.size)

    if local_complete(path, archive.size):
        return archive.name, {
            "status": "complete",
            "path": str(path),
            "url": archive.url,
            "size": archive.size,
            "downloaded": archive.size,
            "bounds": archive.bounds,
            "completed_at": now_iso(),
        }

    for attempt in range(1, retries + 1):
        if attempt == 1:
            print(
                f"start\t{archive.name}\t{resume_from / 1024**3:.2f}/{archive.size / 1024**3:.2f} GiB",
                flush=True,
            )
        else:
            print(
                f"retry\t{archive.name}\tattempt={attempt}/{retries}\t"
                f"{resume_from / 1024**3:.2f}/{archive.size / 1024**3:.2f} GiB",
                flush=True,
            )
        headers = {"User-Agent": "dems-fabdem-downloader/0.1"}
        if resume_from > 0:
            headers["Range"] = f"bytes={resume_from}-"
        request = urllib.request.Request(archive.url, headers=headers)

        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                status = getattr(response, "status", 200)
                mode = "ab" if resume_from > 0 and status == 206 else "wb"
                if mode == "wb":
                    resume_from = 0
                with path.open(mode) as handle:
                    last_progress = time.monotonic()
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        handle.write(chunk)
                        if progress_seconds > 0 and time.monotonic() - last_progress >= progress_seconds:
                            downloaded = path.stat().st_size
                            print(
                                f"progress\t{archive.name}\t"
                                f"{downloaded / 1024**3:.2f}/{archive.size / 1024**3:.2f} GiB",
                                flush=True,
                            )
                            last_progress = time.monotonic()

            downloaded = path.stat().st_size if path.exists() else 0
            if archive.size > 0 and downloaded != archive.size:
                raise RuntimeError(f"downloaded {downloaded} bytes, expected {archive.size}")

            return archive.name, {
                "status": "complete",
                "path": str(path),
                "url": archive.url,
                "size": archive.size,
                "downloaded": downloaded,
                "bounds": archive.bounds,
                "completed_at": now_iso(),
            }
        except (OSError, RuntimeError, urllib.error.URLError, urllib.error.HTTPError) as exc:
            resume_from = resumable_size(path, archive.size)
            print(
                f"error\t{archive.name}\tattempt={attempt}/{retries}\t{exc}",
                flush=True,
            )
            if attempt == retries:
                return archive.name, partial_record(archive, path, str(exc))
            time.sleep(min(30, 2**attempt))

    raise AssertionError("unreachable")


def parse_bbox(value: str) -> tuple[float, float, float, float]:
    parts = [float(part.strip()) for part in value.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("bbox must be west,south,east,north")
    west, south, east, north = parts
    if west >= east or south >= north:
        raise argparse.ArgumentTypeError("bbox must satisfy west < east and south < north")
    return west, south, east, north


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", choices=sorted(REGIONS), default="china")
    parser.add_argument("--bbox", type=parse_bbox, help="Override region bbox: west,south,east,north")
    parser.add_argument("--output-dir", type=Path, default=Path("data/raw/fabdem/zips"))
    parser.add_argument("--manifest", type=Path, default=Path("data/metadata/fabdem_download_manifest.json"))
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--retries", type=int, default=4)
    parser.add_argument("--progress-seconds", type=float, default=30.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    bbox = args.bbox or REGIONS[args.region]
    archives = [archive for archive in discover_archives() if intersects(archive.bounds, bbox)]
    manifest = load_manifest(args.manifest)
    records: dict[str, Any] = manifest.setdefault("archives", {})

    selected: list[FabdemArchive] = []
    for archive in archives:
        path = args.output_dir / archive.name
        record = records.get(archive.name, {})
        if record.get("status") == "complete" and local_complete(path, archive.size):
            continue
        if local_complete(path, archive.size):
            records[archive.name] = {
                "status": "complete",
                "path": str(path),
                "url": archive.url,
                "size": archive.size,
                "downloaded": archive.size,
                "bounds": archive.bounds,
                "completed_at": record.get("completed_at") or now_iso(),
            }
            continue
        selected.append(archive)

    total_size = sum(archive.size for archive in archives)
    pending_size = sum(archive.size for archive in selected)
    print(f"region={args.region} bbox={bbox}", flush=True)
    print(f"archives={len(archives)} total={total_size / 1024**3:.2f} GiB", flush=True)
    print(f"pending={len(selected)} pending_size={pending_size / 1024**3:.2f} GiB", flush=True)

    if args.dry_run:
        for archive in archives:
            status = "pending" if archive in selected else "complete"
            print(f"{status}\t{archive.name}\t{archive.size / 1024**3:.2f} GiB", flush=True)
        save_manifest(args.manifest, manifest)
        return 0

    save_manifest(args.manifest, manifest)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
        future_to_archive = {
            executor.submit(download_one, archive, args.output_dir, args.retries, args.progress_seconds): archive
            for archive in selected
        }
        for future in concurrent.futures.as_completed(future_to_archive):
            archive = future_to_archive[future]
            name, record = future.result()
            records[name] = record
            save_manifest(args.manifest, manifest)
            print(
                f"{record['status']}\t{archive.name}\t{record.get('downloaded', 0) / 1024**3:.2f} GiB",
                flush=True,
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
