"""Read only two explicit local manifests. No archive or image decoding."""

import csv
import hashlib
import json
import re
from pathlib import Path, PureWindowsPath


def source_path(root: Path, key: str) -> Path | None:
    config = root / "runtime" / "knowledge-sources.json"
    if not config.exists():
        return None
    with config.open("rb") as f:
        data = json.loads(f.read(16385).decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("invalid source config")
    value = data.get(key)
    if not value:
        return None
    if (
        not isinstance(value, str)
        or not Path(value).is_absolute()
        or value.startswith(("\\\\", "//"))
    ):
        raise ValueError("local absolute path required")
    return Path(value)


def _local(base: Path, rel: str) -> Path:
    relpath = PureWindowsPath(rel)
    if not rel or relpath.anchor or ".." in relpath.parts or ":" in rel or "\x00" in rel:
        raise ValueError("bad item")
    result = base.joinpath(*relpath.parts).resolve()
    if not result.is_relative_to(base.resolve()):
        raise ValueError("outside library")
    return result


def _rows(base, rel, fields):
    path = _local(base, rel)
    if not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("missing or oversized index")
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = csv.DictReader(f, strict=True)
        if not set(fields) <= set(rows.fieldnames or []):
            raise ValueError("invalid header")
        for i, row in enumerate(rows):
            if i >= 50000 or not all(row.get(k) and len(row[k]) <= 1024 for k in fields):
                raise ValueError("invalid row")
            yield [row[k].strip() for k in fields]


def search_assets(data_root: Path, query: str, scope="all", limit=6, *, notices=None):
    words = query.casefold().split()
    if not words or len(query) > 120 or scope not in {"all", "ready", "archive"}:
        raise ValueError("invalid search")
    base = source_path(data_root, "ui_root")
    if not base:
        raise FileNotFoundError("not configured")
    matches = []
    readable = 0
    for archive, file, fields in (
        (False, "素材来源.csv", ("用途", "名称", "系列", "路径", "SHA256")),
        (True, "00-原包索引/原包清单.csv", ("分类", "文件", "格式", "原包相对路径")),
    ):
        if scope == ("ready" if archive else "archive"):
            continue
        candidates = []
        try:
            for label, name, series, rel, *digest in _rows(base, file, fields):
                title = (label + " " + name).casefold()
                haystack = f"{title} {series} {rel}".casefold()
                if not all(w in haystack for w in words):
                    continue
                score = sum(w in title for w in words) + 3 * (
                    query.casefold() in (label.casefold(), name.casefold())
                )
                candidates.append((-score, archive, name, label, series, rel, digest))
        except (OSError, ValueError, csv.Error):
            if notices is None or scope != "all":
                raise
            notices.append(f"{file} 缺失或不可读，结果仅来自另一份清单。请检查路径和格式。")
            continue
        readable += 1
        matches.extend(candidates)
    if not readable:
        raise ValueError("no readable manifest")
    results = []
    for _, archive, name, label, series, rel, digest in sorted(matches)[: max(1, min(20, limit))]:
        item = {
            "name": name,
            "label": label,
            "license": "需核对",
            "locator": rel,
            "state": "archive_only",
            "series_or_format": series,
        }
        if not archive:
            path = _local(base, rel)
            item["state"] = "missing"
            if path.is_file() and path.suffix.lower() in {".svg", ".png", ".jpg", ".jpeg", ".webp"}:
                item["state"] = "checksum_failed"
                if (
                    path.stat().st_size <= 8 * 1024 * 1024
                    and re.fullmatch("[0-9a-fA-F]{64}", digest[0])
                    and hashlib.sha256(path.read_bytes()).hexdigest() == digest[0].lower()
                ):
                    item.update(state="verified", local_path=str(path))
                    license_file = _local(base, str(Path(rel).parent / "LICENSE"))
                    if license_file.is_file():
                        item["license_file"] = str(license_file)
        results.append(item)
    return results
