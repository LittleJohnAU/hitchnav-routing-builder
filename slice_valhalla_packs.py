#!/usr/bin/env python3
"""Deterministic Valhalla tile slicer for HitchNav Phase 7B.1.

Slices a unified Valhalla tile directory (from a single `valhalla_build_tiles` run so
all GraphIds stay aligned) into:
  - spine.tar.gz                       (all Australian Level 0 / 4-deg tiles)
  - states/{state_id}.tar.gz           (buffered state L2/L1/L0 packs, self-contained)
  - australia_full.tar.gz              (all Australian tiles in one compressed archive)
  - tiles/{build_id}/{level}/...gph.gz (individual gzipped tiles for corridors)
  - tiles/{build_id}/tile_index.json.gz (index of valid tiles with sizes & SHA-256)
  - manifest_v2.json                   (v2 manifest referencing all outputs)

Pure Python stdlib — zero third-party packages required.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import gzip
import hashlib
import json
import math
import re
import tarfile
from pathlib import Path

# Valhalla global tile grid (origin -180, -90, row-major).
LEVEL_SPECS: dict[int, tuple[float, int, int]] = {
    0: (4.0, 90, 45),
    1: (1.0, 360, 180),
    2: (0.25, 1440, 720),
}
BUFFER_DEG = 0.26  # ~29 km border overlap so cross-border towns sit in both states.

_TILE_PATH_RE = re.compile(r"^([012])/(\d{3})/(\d{3})(?:/(\d{3}))?\.gph(?:\.gz)?$")

Ring = list[tuple[float, float]]


@dataclasses.dataclass(frozen=True)
class StateSpec:
    state_id: str
    name: str
    rings: list[Ring]


@dataclasses.dataclass(frozen=True)
class TileRecord:
    level: int
    tile_id: int
    rel_path: str
    abs_path: Path
    bounds: tuple[float, float, float, float]  # (lon_min, lat_min, lon_max, lat_max)
    uncompressed_bytes: int


# Accurate simplified multi-ring Australian state polygons (lon, lat).
# IDs match OfflineMapStorage.kt exactly. Strictly excludes PNG, Indonesia, and NZ.
AUSTRALIAN_STATES: list[StateSpec] = [
    StateSpec(
        state_id="qld",
        name="Queensland",
        rings=[
            [
                (138.00, -26.00), (141.00, -26.00), (141.00, -29.00),
                (149.00, -29.00), (149.85, -28.68), (150.31, -28.55),
                (151.10, -28.85), (151.90, -28.60), (152.50, -28.34),
                (153.20, -28.25), (153.55, -28.165), (153.62, -27.40),
                (153.30, -26.40), (153.30, -25.10), (152.80, -24.50),
                (151.40, -23.40), (150.50, -22.20), (149.30, -20.80),
                (148.20, -19.80), (146.50, -18.50), (145.65, -16.80),
                (145.35, -15.45), (144.20, -14.20), (143.40, -12.60),
                (142.80, -11.30), (142.55, -10.68), (142.05, -10.90),
                (141.60, -12.40), (141.55, -14.20), (140.95, -16.10),
                (139.50, -17.45), (138.00, -16.70), (138.00, -26.00),
            ],
        ],
    ),
    StateSpec(
        state_id="nsw_act",
        name="New South Wales & ACT",
        rings=[
            [
                (141.00, -34.02), (141.00, -29.00), (149.00, -29.00),
                (149.85, -28.68), (150.31, -28.55), (151.10, -28.85),
                (151.90, -28.60), (152.50, -28.34), (153.20, -28.25),
                (153.55, -28.165), (153.68, -28.65), (153.55, -29.80),
                (153.15, -30.70), (152.60, -31.85), (151.80, -32.95),
                (151.35, -33.85), (150.90, -34.80), (150.25, -35.85),
                (150.00, -36.90), (149.97, -37.50), (149.00, -37.20),
                (148.20, -36.80), (147.80, -36.10), (146.91, -36.08),
                (145.90, -35.95), (144.75, -36.12), (143.56, -35.34),
                (142.85, -34.70), (142.16, -34.18), (141.40, -34.05),
                (141.00, -34.02),
            ],
        ],
    ),
    StateSpec(
        state_id="vic",
        name="Victoria",
        rings=[
            [
                (140.96, -38.06), (140.96, -34.02), (141.40, -34.05),
                (142.16, -34.18), (142.85, -34.70), (143.56, -35.34),
                (144.75, -36.12), (145.90, -35.95), (146.91, -36.08),
                (147.80, -36.10), (148.20, -36.80), (149.00, -37.20),
                (149.97, -37.50), (149.55, -37.80), (148.20, -37.95),
                (146.90, -38.65), (146.30, -39.15), (145.20, -38.65),
                (144.40, -38.45), (143.50, -38.85), (142.45, -38.45),
                (141.55, -38.30), (140.96, -38.06),
            ],
        ],
    ),
    StateSpec(
        state_id="sa",
        name="South Australia",
        rings=[
            [
                (129.00, -31.68), (129.00, -26.00), (138.00, -26.00),
                (141.00, -26.00), (141.00, -34.02), (140.96, -34.02),
                (140.96, -38.06), (140.10, -37.45), (139.65, -36.10),
                (138.55, -35.65), (137.75, -34.80), (136.80, -35.10),
                (135.80, -34.95), (134.85, -33.70), (133.50, -32.35),
                (131.60, -31.55), (129.00, -31.68),
            ],
            # Kangaroo Island
            [
                (136.50, -35.65), (138.15, -35.65), (138.15, -36.12),
                (136.50, -36.12), (136.50, -35.65),
            ],
        ],
    ),
    StateSpec(
        state_id="wa",
        name="Western Australia",
        rings=[
            [
                (112.90, -26.20), (113.60, -22.20), (114.20, -21.60),
                (116.50, -20.55), (118.60, -20.20), (120.80, -19.60),
                (122.20, -18.00), (123.00, -16.40), (124.80, -15.30),
                (126.50, -13.90), (128.00, -14.20), (129.00, -14.80),
                (129.00, -31.68), (127.00, -32.25), (124.80, -33.30),
                (123.00, -34.05), (121.00, -34.05), (119.00, -34.60),
                (117.60, -35.15), (115.05, -34.40), (115.30, -32.70),
                (115.40, -31.20), (114.50, -29.00), (113.60, -26.80),
                (112.90, -26.20),
            ],
        ],
    ),
    StateSpec(
        state_id="nt",
        name="Northern Territory",
        rings=[
            [
                (129.00, -26.00), (129.00, -14.80), (129.50, -13.50),
                (130.60, -12.30), (131.60, -12.10), (132.80, -11.40),
                (134.50, -11.80), (136.40, -12.00), (136.90, -13.10),
                (136.10, -14.20), (135.60, -15.40), (136.90, -16.00),
                (138.00, -16.70), (138.00, -26.00), (129.00, -26.00),
            ],
            # Tiwi Islands (Bathurst & Melville)
            [
                (130.00, -11.20), (131.65, -11.20), (131.65, -11.95),
                (130.00, -11.95), (130.00, -11.20),
            ],
        ],
    ),
    StateSpec(
        state_id="tas",
        name="Tasmania",
        rings=[
            # Mainland Tasmania
            [
                (144.60, -40.70), (145.60, -40.95), (146.90, -41.05),
                (148.35, -40.80), (148.35, -42.10), (147.95, -43.25),
                (146.85, -43.65), (145.95, -43.45), (145.20, -42.25),
                (144.60, -41.05), (144.60, -40.70),
            ],
            # King Island
            [
                (143.80, -39.55), (144.18, -39.55), (144.18, -40.20),
                (143.80, -40.20), (143.80, -39.55),
            ],
            # Flinders / Furneaux Group
            [
                (147.65, -39.68), (148.45, -39.68), (148.45, -40.55),
                (147.65, -40.55), (147.65, -39.68),
            ],
        ],
    ),
]


def coord_to_tile_id(lon: float, lat: float, level: int) -> int:
    """Convert (lon, lat) in EPSG:4326 to Valhalla's row-major tile_id."""
    if level not in LEVEL_SPECS:
        raise ValueError(f"Unsupported Valhalla level: {level}")
    size, ncols, nrows = LEVEL_SPECS[level]
    col = int(math.floor((lon + 180.0) / size))
    row = int(math.floor((lat + 90.0) / size))
    col = max(0, min(ncols - 1, col))
    row = max(0, min(nrows - 1, row))
    return row * ncols + col


def tile_id_to_rel_path(level: int, tile_id: int) -> str:
    """Format a Valhalla (level, tile_id) into its canonical relative .gph path."""
    if level not in LEVEL_SPECS:
        raise ValueError(f"Unsupported Valhalla level: {level}")
    _, ncols, nrows = LEVEL_SPECS[level]
    if tile_id < 0 or tile_id >= ncols * nrows:
        raise ValueError(f"tile_id {tile_id} out of range for level {level}")
    if level in (0, 1):
        return f"{level}/{tile_id // 1000:03d}/{tile_id % 1000:03d}.gph"
    return f"2/{tile_id // 1_000_000:03d}/{(tile_id // 1000) % 1000:03d}/{tile_id % 1000:03d}.gph"


def rel_path_to_tile(rel_path: str) -> tuple[int, int]:
    """Parse a relative Valhalla tile path (.gph or .gph.gz) into (level, tile_id)."""
    norm = rel_path.replace("\\", "/").lstrip("/")
    m = _TILE_PATH_RE.match(norm)
    if not m:
        raise ValueError(f"Invalid Valhalla tile path: {rel_path}")
    level = int(m.group(1))
    p1, p2, p3 = int(m.group(2)), int(m.group(3)), m.group(4)
    if level in (0, 1):
        if p3 is not None:
            raise ValueError(f"Unexpected 3-part path for level {level}: {rel_path}")
        return level, p1 * 1000 + p2
    if p3 is None:
        raise ValueError(f"Expected 3-part path for level 2: {rel_path}")
    return level, p1 * 1_000_000 + p2 * 1000 + int(p3)


def tile_bounds(level: int, tile_id: int) -> tuple[float, float, float, float]:
    """Return (lon_min, lat_min, lon_max, lat_max) for a Valhalla tile."""
    if level not in LEVEL_SPECS:
        raise ValueError(f"Unsupported Valhalla level: {level}")
    size, ncols, nrows = LEVEL_SPECS[level]
    if tile_id < 0 or tile_id >= ncols * nrows:
        raise ValueError(f"tile_id {tile_id} out of range for level {level}")
    row, col = divmod(tile_id, ncols)
    lon_min = -180.0 + col * size
    lat_min = -90.0 + row * size
    return (lon_min, lat_min, lon_min + size, lat_min + size)


def parent_tile_id(level: int, tile_id: int, target_level: int) -> int:
    """Return the enclosing ancestor tile_id at target_level (<= level)."""
    if target_level > level:
        raise ValueError(f"target_level {target_level} must be <= level {level}")
    if target_level == level:
        return tile_id
    lon_min, lat_min, lon_max, lat_max = tile_bounds(level, tile_id)
    return coord_to_tile_id((lon_min + lon_max) * 0.5, (lat_min + lat_max) * 0.5, target_level)


def _point_in_ring(x: float, y: float, ring: Ring) -> bool:
    """Ray-casting point-in-polygon check (inclusive of boundary via small epsilon)."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _on_segment(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> bool:
    return (
        min(ax, bx) - 1e-12 <= px <= max(ax, bx) + 1e-12
        and min(ay, by) - 1e-12 <= py <= max(ay, by) + 1e-12
    )


def _segments_intersect(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
) -> bool:
    o1 = _orient(ax, ay, bx, by, cx, cy)
    o2 = _orient(ax, ay, bx, by, dx, dy)
    o3 = _orient(cx, cy, dx, dy, ax, ay)
    o4 = _orient(cx, cy, dx, dy, bx, by)
    if (o1 > 0) != (o2 > 0) and (o3 > 0) != (o4 > 0):
        return True
    if abs(o1) <= 1e-12 and _on_segment(ax, ay, bx, by, cx, cy):
        return True
    if abs(o2) <= 1e-12 and _on_segment(ax, ay, bx, by, dx, dy):
        return True
    if abs(o3) <= 1e-12 and _on_segment(cx, cy, dx, dy, ax, ay):
        return True
    if abs(o4) <= 1e-12 and _on_segment(cx, cy, dx, dy, bx, by):
        return True
    return False


def rect_intersects_ring(
    rmin_x: float, rmin_y: float, rmax_x: float, rmax_y: float, ring: Ring
) -> bool:
    """Exact axis-aligned rectangle vs simple polygon ring intersection test."""
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    if rmax_x < min(xs) or rmin_x > max(xs) or rmax_y < min(ys) or rmin_y > max(ys):
        return False
    # 1. Any polygon vertex inside rectangle
    for px, py in ring:
        if rmin_x <= px <= rmax_x and rmin_y <= py <= rmax_y:
            return True
    # 2. Any rectangle corner inside polygon
    corners = [(rmin_x, rmin_y), (rmax_x, rmin_y), (rmax_x, rmax_y), (rmin_x, rmax_y)]
    for cx, cy in corners:
        if _point_in_ring(cx, cy, ring):
            return True
    # 3. Any polygon edge crosses any rectangle edge
    rect_edges = [
        (rmin_x, rmin_y, rmax_x, rmin_y),
        (rmax_x, rmin_y, rmax_x, rmax_y),
        (rmax_x, rmax_y, rmin_x, rmax_y),
        (rmin_x, rmax_y, rmin_x, rmin_y),
    ]
    for i in range(len(ring)):
        ax, ay = ring[i]
        bx, by = ring[(i + 1) % len(ring)]
        for cx, cy, dx, dy in rect_edges:
            if _segments_intersect(ax, ay, bx, by, cx, cy, dx, dy):
                return True
    return False


def tile_intersects_state(
    bounds: tuple[float, float, float, float],
    state: StateSpec,
    buffer_deg: float = BUFFER_DEG,
) -> bool:
    lon_min, lat_min, lon_max, lat_max = bounds
    bx0, by0 = lon_min - buffer_deg, lat_min - buffer_deg
    bx1, by1 = lon_max + buffer_deg, lat_max + buffer_deg
    return any(rect_intersects_ring(bx0, by0, bx1, by1, ring) for ring in state.rings)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_deterministic_tar_gz(records: list[TileRecord], out_path: Path) -> tuple[int, int, str]:
    """Write a deterministic gzipped tar of sorted Valhalla tiles."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(records, key=lambda r: r.rel_path)
    uncompressed_total = 0
    with out_path.open("wb") as raw_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0, compresslevel=6) as gz_f:
            with tarfile.open(fileobj=gz_f, mode="w") as tf:
                for rec in ordered:
                    data = rec.abs_path.read_bytes()
                    uncompressed_total += len(data)
                    info = tarfile.TarInfo(name=rec.rel_path)
                    info.size = len(data)
                    info.mtime = 0
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    info.mode = 0o644
                    tf.addfile(info, _BytesReader(data))
    compressed_bytes = out_path.stat().st_size
    return compressed_bytes, uncompressed_total, sha256_file(out_path)


class _BytesReader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk


def write_deterministic_gz(data: bytes, out_path: Path) -> tuple[int, str]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as raw_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0, compresslevel=6) as gz_f:
            gz_f.write(data)
    return out_path.stat().st_size, sha256_file(out_path)


def scan_tiles(tiles_dir: Path) -> dict[str, TileRecord]:
    records: dict[str, TileRecord] = {}
    for p in sorted(tiles_dir.rglob("*.gph")):
        if not p.is_file():
            continue
        rel = p.relative_to(tiles_dir).as_posix()
        level, tile_id = rel_path_to_tile(rel)
        canonical = tile_id_to_rel_path(level, tile_id)
        records[canonical] = TileRecord(
            level=level,
            tile_id=tile_id,
            rel_path=canonical,
            abs_path=p,
            bounds=tile_bounds(level, tile_id),
            uncompressed_bytes=p.stat().st_size,
        )
    return records


def _add_with_ancestors(
    target_paths: set[str],
    rec: TileRecord,
    all_tiles: dict[str, TileRecord],
) -> None:
    target_paths.add(rec.rel_path)
    for lvl in range(rec.level - 1, -1, -1):
        anc_id = parent_tile_id(rec.level, rec.tile_id, lvl)
        anc_path = tile_id_to_rel_path(lvl, anc_id)
        if anc_path in all_tiles:
            target_paths.add(anc_path)


def _fmt_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):6.2f} MB"


def slice_packs(
    tiles_dir: Path,
    out_dir: Path,
    build_id: str,
    built_at_utc: str,
    public_base_url: str,
    tile_format_version: int = 1,
    min_app_version: int = 2,
    buffer_deg: float = BUFFER_DEG,
) -> dict:
    base_url = public_base_url.rstrip("/")
    all_tiles = scan_tiles(tiles_dir)
    if not all_tiles:
        raise RuntimeError(f"No .gph tiles found under {tiles_dir}")

    # Partition tiles into buffered state packs (with full L1/L0 ancestor closure).
    state_paths: dict[str, set[str]] = {s.state_id: set() for s in AUSTRALIAN_STATES}
    au_paths: set[str] = set()
    for rec in all_tiles.values():
        matched_any = False
        for state in AUSTRALIAN_STATES:
            if tile_intersects_state(rec.bounds, state, buffer_deg=buffer_deg):
                _add_with_ancestors(state_paths[state.state_id], rec, all_tiles)
                matched_any = True
        if matched_any:
            _add_with_ancestors(au_paths, rec, all_tiles)

    if not au_paths:
        raise RuntimeError("No tiles matched any Australian state polygon.")

    out_dir.mkdir(parents=True, exist_ok=True)
    au_records = [all_tiles[p] for p in sorted(au_paths)]
    spine_records = [r for r in au_records if r.level == 0]

    # 1. Spine (Level 0)
    spine_name = "spine.tar.gz"
    sp_c, sp_u, sp_sha = write_deterministic_tar_gz(spine_records, out_dir / spine_name)

    # 2. Full Australia
    full_name = "australia_full.tar.gz"
    fu_c, fu_u, fu_sha = write_deterministic_tar_gz(au_records, out_dir / full_name)

    # 3. State packs (emit every non-empty state)
    states_manifest: dict[str, dict] = {}
    for state in AUSTRALIAN_STATES:
        paths = state_paths[state.state_id]
        if not paths:
            continue
        recs = [all_tiles[p] for p in sorted(paths)]
        rel_name = f"states/{state.state_id}.tar.gz"
        c_bytes, u_bytes, sha = write_deterministic_tar_gz(recs, out_dir / rel_name)
        states_manifest[state.state_id] = {
            "name": state.name,
            "fileName": rel_name,
            "url": f"{base_url}/{rel_name}",
            "compressedBytes": c_bytes,
            "uncompressedBytes": u_bytes,
            "sha256": sha,
            "tileCount": len(recs),
        }

    # 4. Individual corridor .gph.gz tiles + tile_index.json.gz
    versioned_tiles_dir = out_dir / "tiles" / build_id
    tile_index_entries: dict[str, dict] = {}
    for rec in au_records:
        gz_rel = f"{rec.rel_path}.gz"
        raw_data = rec.abs_path.read_bytes()
        c_bytes, sha = write_deterministic_gz(raw_data, versioned_tiles_dir / gz_rel)
        tile_index_entries[rec.rel_path] = {
            "gzPath": gz_rel,
            "compressedBytes": c_bytes,
            "uncompressedBytes": len(raw_data),
            "sha256": sha,
        }

    tile_index_obj = {
        "schemaVersion": 1,
        "buildId": build_id,
        "tileCount": len(tile_index_entries),
        "tiles": tile_index_entries,
    }
    idx_bytes = json.dumps(tile_index_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    idx_gz_path = versioned_tiles_dir / "tile_index.json.gz"
    idx_c_bytes, idx_sha = write_deterministic_gz(idx_bytes, idx_gz_path)

    manifest = {
        "schemaVersion": 2,
        "buildId": build_id,
        "builtAtUtc": built_at_utc,
        "tileFormatVersion": tile_format_version,
        "minAppVersion": min_app_version,
        "tilesBaseUrl": f"{base_url}/tiles/{build_id}/",
        "tileIndex": {
            "url": f"{base_url}/tiles/{build_id}/tile_index.json.gz",
            "sizeBytes": idx_c_bytes,
            "sha256": idx_sha,
        },
        "spine": {
            "fileName": spine_name,
            "url": f"{base_url}/{spine_name}",
            "compressedBytes": sp_c,
            "uncompressedBytes": sp_u,
            "sha256": sp_sha,
            "tileCount": len(spine_records),
        },
        "fullAustralia": {
            "fileName": full_name,
            "url": f"{base_url}/{full_name}",
            "compressedBytes": fu_c,
            "uncompressedBytes": fu_u,
            "sha256": fu_sha,
            "tileCount": len(au_records),
        },
        "states": states_manifest,
    }
    (out_dir / "manifest_v2.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    # Summary table
    raw_total = sum(r.uncompressed_bytes for r in au_records)
    print(f"\n=== Valhalla v2 Slice Summary (buildId={build_id}) ===")
    print(f"{'Pack':<24} {'Tiles':>7} {'Raw':>10} {'Compressed':>12}")
    print("-" * 57)
    print(f"{'spine (L0)':<24} {len(spine_records):>7} {_fmt_mb(sp_u):>10} {_fmt_mb(sp_c):>12}")
    for sid, info in states_manifest.items():
        print(f"{'state:' + sid:<24} {info['tileCount']:>7} {_fmt_mb(info['uncompressedBytes']):>10} {_fmt_mb(info['compressedBytes']):>12}")
    print("-" * 57)
    print(f"{'australia_full':<24} {len(au_records):>7} {_fmt_mb(raw_total):>10} {_fmt_mb(fu_c):>12}")
    print(f"Corridor index: {len(tile_index_entries)} tiles ({_fmt_mb(idx_c_bytes).strip()} gzipped)\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Slice unified Valhalla tiles into HitchNav v2 packs.")
    parser.add_argument("--tiles-dir", required=True, type=Path, help="Input directory containing Valhalla .gph tiles")
    parser.add_argument("--out-dir", required=True, type=Path, help="Output staging directory")
    parser.add_argument("--build-id", required=True, help="Version identifier, e.g. 2026-Q4 or 2026-12-20")
    parser.add_argument(
        "--built-at-utc",
        default=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        help="ISO-8601 UTC timestamp",
    )
    parser.add_argument("--public-base-url", default="https://downloads.hitchnav.au/routing")
    parser.add_argument("--tile-format-version", type=int, default=1)
    parser.add_argument("--min-app-version", type=int, default=2)
    args = parser.parse_args()
    slice_packs(
        tiles_dir=args.tiles_dir,
        out_dir=args.out_dir,
        build_id=args.build_id,
        built_at_utc=args.built_at_utc,
        public_base_url=args.public_base_url,
        tile_format_version=args.tile_format_version,
        min_app_version=args.min_app_version,
    )


if __name__ == "__main__":
    main()
