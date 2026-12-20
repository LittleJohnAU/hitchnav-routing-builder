#!/usr/bin/env python3
"""Read-only QA verification gate for HitchNav Phase 7B.1 Valhalla slices.

Exits 0 if all integrity checks pass; exits 1 with detailed error messages otherwise.
Checks:
  1. manifest_v2.json schema & required fields
  2. SHA-256 & byte sizes for spine, fullAustralia, all state packs, and tile_index.json.gz
  3. Level 0 / Level 1 ancestor closure inside every state .tar.gz archive
  4. Cross-border overlap in both adjacent state packs (australia builds)
  5. Exact match between tile_index.json.gz and actual .gph.gz files on disk
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
import tarfile
from pathlib import Path

from slice_valhalla_packs import (
    coord_to_tile_id,
    parent_tile_id,
    rel_path_to_tile,
    sha256_file,
    tile_id_to_rel_path,
)

# (label, lat, lon, state_a, state_b)
BORDER_CHECKS: list[tuple[str, float, float, str, str]] = [
    ("Coolangatta/Tweed", -28.17, 153.54, "qld", "nsw_act"),
    ("Goondiwindi", -28.55, 150.31, "qld", "nsw_act"),
    ("Albury/Wodonga", -36.08, 146.91, "nsw_act", "vic"),
    ("Broken Hill", -31.96, 141.46, "nsw_act", "sa"),
    ("Mildura", -34.18, 142.16, "vic", "nsw_act"),
    ("Serviceton/Wolseley", -36.374, 140.985, "sa", "vic"),
]

REQUIRED_TOP_KEYS = (
    "schemaVersion",
    "buildId",
    "builtAtUtc",
    "tileFormatVersion",
    "minAppVersion",
    "tilesBaseUrl",
    "tileIndex",
    "spine",
    "fullAustralia",
    "states",
)


def _check_archive(path: Path, expected_bytes: int, expected_sha: str, label: str, errors: list[str]) -> bool:
    if not path.is_file():
        errors.append(f"MISSING {label}: {path}")
        return False
    actual_bytes = path.stat().st_size
    if actual_bytes != expected_bytes:
        errors.append(f"SIZE MISMATCH {label}: expected {expected_bytes}, got {actual_bytes}")
        return False
    actual_sha = sha256_file(path)
    if actual_sha.lower() != expected_sha.lower():
        errors.append(f"SHA256 MISMATCH {label}: expected {expected_sha}, got {actual_sha}")
        return False
    return True


def _tar_member_set(tar_gz_path: Path) -> set[str]:
    with tarfile.open(tar_gz_path, mode="r:gz") as tf:
        return {m.name.lstrip("./") for m in tf.getmembers() if m.isfile()}


def verify_slice_dir(out_dir: Path, region: str = "australia") -> list[str]:
    errors: list[str] = []
    manifest_path = out_dir / "manifest_v2.json"
    if not manifest_path.is_file():
        return [f"MISSING manifest_v2.json at {manifest_path}"]

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for key in REQUIRED_TOP_KEYS:
        if key not in manifest:
            errors.append(f"manifest_v2.json missing required key: {key}")
    if manifest.get("schemaVersion") != 2:
        errors.append(f"Expected schemaVersion=2, got {manifest.get('schemaVersion')}")
    if errors:
        return errors

    build_id = str(manifest["buildId"])

    # 1. Verify spine & fullAustralia archives
    for pack_key in ("spine", "fullAustralia"):
        info = manifest[pack_key]
        _check_archive(
            out_dir / info["fileName"],
            int(info["compressedBytes"]),
            str(info["sha256"]),
            pack_key,
            errors,
        )

    # 2. Verify tile_index.json.gz
    idx_info = manifest["tileIndex"]
    idx_path = out_dir / "tiles" / build_id / "tile_index.json.gz"
    idx_ok = _check_archive(idx_path, int(idx_info["sizeBytes"]), str(idx_info["sha256"]), "tileIndex", errors)

    indexed_tiles: dict[str, dict] = {}
    if idx_ok:
        try:
            with gzip.open(idx_path, "rb") as f:
                idx_obj = json.loads(f.read().decode("utf-8"))
            indexed_tiles = idx_obj.get("tiles", {})
            if idx_obj.get("buildId") != build_id:
                errors.append(f"tile_index buildId mismatch: expected {build_id}, got {idx_obj.get('buildId')}")
            if int(idx_obj.get("tileCount", -1)) != len(indexed_tiles):
                errors.append(f"tile_index tileCount mismatch: header={idx_obj.get('tileCount')} actual={len(indexed_tiles)}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Failed to read tile_index.json.gz: {exc}")

    # 3. Verify every .gph.gz on disk matches tile_index.json.gz
    tiles_root = out_dir / "tiles" / build_id
    actual_gz_files: dict[str, Path] = {}
    if tiles_root.is_dir():
        for p in sorted(tiles_root.rglob("*.gph.gz")):
            rel_gz = p.relative_to(tiles_root).as_posix()
            actual_gz_files[rel_gz] = p
    else:
        errors.append(f"MISSING versioned tiles dir: {tiles_root}")

    expected_gz_paths: set[str] = set()
    for rel_gph, entry in indexed_tiles.items():
        gz_rel = str(entry.get("gzPath", ""))
        expected_gz_paths.add(gz_rel)
        gz_file = actual_gz_files.get(gz_rel)
        if gz_file is None:
            errors.append(f"MISSING corridor tile on disk: {gz_rel}")
            continue
        actual_c = gz_file.stat().st_size
        if actual_c != int(entry["compressedBytes"]):
            errors.append(f"TILE SIZE MISMATCH {gz_rel}: expected {entry['compressedBytes']}, got {actual_c}")
        actual_sha = sha256_file(gz_file)
        if actual_sha.lower() != str(entry["sha256"]).lower():
            errors.append(f"TILE SHA256 MISMATCH {gz_rel}: expected {entry['sha256']}, got {actual_sha}")
            continue
        try:
            with gzip.open(gz_file, "rb") as gf:
                raw_len = len(gf.read())
            if raw_len != int(entry["uncompressedBytes"]):
                errors.append(
                    f"TILE UNCOMPRESSED SIZE MISMATCH {gz_rel}: expected {entry['uncompressedBytes']}, got {raw_len}"
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"CORRUPT GZIP TILE {gz_rel}: {exc}")

    extra_gz = sorted(set(actual_gz_files.keys()) - expected_gz_paths)
    if extra_gz:
        errors.append(f"UNINDEXED .gph.gz files found ({len(extra_gz)}): {extra_gz[:5]}")

    # 4. Verify each state archive & ancestor closure against tiles built in tile_index.json.gz
    states = manifest.get("states", {})
    if not states:
        errors.append("manifest_v2.json has empty states map")
    state_members: dict[str, set[str]] = {}
    sparse_ancestors_skipped = 0
    for sid, info in states.items():
        tar_path = out_dir / info["fileName"]
        ok = _check_archive(tar_path, int(info["compressedBytes"]), str(info["sha256"]), f"state:{sid}", errors)
        if not ok:
            continue
        members = _tar_member_set(tar_path)
        state_members[sid] = members
        if len(members) != int(info["tileCount"]):
            errors.append(f"TILE COUNT MISMATCH state:{sid}: manifest={info['tileCount']}, tar={len(members)}")
        for member in sorted(members):
            level, tid = rel_path_to_tile(member)
            for anc_lvl in range(level - 1, -1, -1):
                anc_path = tile_id_to_rel_path(anc_lvl, parent_tile_id(level, tid, anc_lvl))
                if anc_path not in indexed_tiles:
                    sparse_ancestors_skipped += 1
                    continue
                if anc_path not in members:
                    errors.append(f"MISSING ANCESTOR state:{sid}: {member} requires L{anc_lvl} {anc_path}")
    if sparse_ancestors_skipped:
        print(
            f"INFO: Skipped {sparse_ancestors_skipped} sparse ancestor reference(s) not present in tile_index.json.gz."
        )

    # 5. Cross-border overlap check (australia builds only)
    if region == "australia":
        for label, lat, lon, st_a, st_b in BORDER_CHECKS:
            l2_path = tile_id_to_rel_path(2, coord_to_tile_id(lon, lat, 2))
            if l2_path not in indexed_tiles:
                continue
            for st in (st_a, st_b):
                if st not in state_members:
                    errors.append(f"BORDER CHECK {label}: missing state pack '{st}'")
                elif l2_path not in state_members[st]:
                    errors.append(f"BORDER CHECK {label}: {l2_path} missing from state '{st}'")

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify HitchNav Valhalla v2 slice integrity.")
    parser.add_argument("--out-dir", required=True, type=Path, help="Staging directory containing manifest_v2.json")
    parser.add_argument("--region", default="australia", choices=("australia", "tasmania"))
    args = parser.parse_args()

    errors = verify_slice_dir(args.out_dir, region=args.region)
    if errors:
        print(f"FAIL: {len(errors)} verification error(s):")
        for e in errors:
            print(f"  - {e}")
        return 1
    print(f"PASS: Valhalla v2 slice verification passed (region={args.region}, dir={args.out_dir}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
