from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.common import (
    SCHEMA_VERSION,
    read_gzip_csv_rows,
    sha256_file,
    taipei_now,
    write_json,
)


def _describe_eod_file(path: Path) -> tuple[str | None, str | None]:
    rows = read_gzip_csv_rows(path)
    if not rows:
        return None, None
    dates = [r[0] for r in rows]
    return min(dates), max(dates)


def _describe_calendar_file(path: Path) -> tuple[str | None, str | None]:
    data = json.loads(path.read_text(encoding="utf-8"))
    yr = int(data["year"])
    return f"{yr:04d}-01-01", f"{yr:04d}-12-31"


def build_manifest(dist_dir: Path, generated_at: str | None = None) -> dict[str, Any]:
    """Scan dist_dir and write manifest.json adhering to schemaVersion 1."""
    files_entries: list[dict[str, Any]] = []
    latest_eod_date: str | None = None

    eod_dir = dist_dir / "eod"
    if eod_dir.exists():
        for path in sorted(eod_dir.glob("*.csv.gz")):
            covers_from, covers_to = _describe_eod_file(path)
            if covers_to and (latest_eod_date is None or covers_to > latest_eod_date):
                latest_eod_date = covers_to
            files_entries.append(
                {
                    "path": f"eod/{path.name}",
                    "sha256": sha256_file(path),
                    "bytes": path.stat().st_size,
                    "kind": "eod",
                    "coversFrom": covers_from,
                    "coversTo": covers_to,
                }
            )

    meta_path = dist_dir / "metadata.json.gz"
    if meta_path.exists():
        files_entries.append(
            {
                "path": "metadata.json.gz",
                "sha256": sha256_file(meta_path),
                "bytes": meta_path.stat().st_size,
                "kind": "metadata",
                "coversFrom": latest_eod_date,
                "coversTo": latest_eod_date,
            }
        )

    cal_dir = dist_dir / "calendar"
    if cal_dir.exists():
        for path in sorted(cal_dir.glob("*.json")):
            covers_from, covers_to = _describe_calendar_file(path)
            files_entries.append(
                {
                    "path": f"calendar/{path.name}",
                    "sha256": sha256_file(path),
                    "bytes": path.stat().st_size,
                    "kind": "calendar",
                    "coversFrom": covers_from,
                    "coversTo": covers_to,
                }
            )

    manifest = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": generated_at or taipei_now().isoformat(timespec="seconds"),
        "latestEodDate": latest_eod_date,
        "files": files_entries,
    }
    write_json(dist_dir / "manifest.json", manifest)
    return manifest
