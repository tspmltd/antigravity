"""
Log Rotator & Disk Hygiene Sentinel
===================================
- Truncate oversized ``*.log`` files (keep recent lines).
- Sweep failed GCS archive leftovers under ``data/archive_tmp``.
- Emergency free-space reclaim when the root filesystem is critically full.
"""
from __future__ import annotations

import glob
import os
import shutil
import time
from typing import Any, Dict, List

MAX_LOG_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
KEEP_LINES = 5000
ARCHIVE_TMP_DIR = "/home/azureuser/antigravity/data/archive_tmp"
# Trigger emergency archive_tmp wipe + aggressive log trim.
EMERGENCY_DISK_USED_PCT = 90.0
# Soft cleanup of archive_tmp when above this watermark.
SOFT_DISK_USED_PCT = 85.0


def rotate_log_file(
    fpath: str,
    max_bytes: int = MAX_LOG_SIZE_BYTES,
    keep_lines: int = KEEP_LINES,
) -> Dict[str, Any]:
    """Inspect one log file and truncate safely when over max_bytes."""
    if not os.path.exists(fpath):
        return {"file": fpath, "rotated": False, "reason": "not_found"}

    try:
        size = os.path.getsize(fpath)
        if size <= max_bytes:
            return {
                "file": fpath,
                "rotated": False,
                "size_mb": round(size / (1024 * 1024), 2),
            }

        with open(fpath, "rb") as fin:
            lines = fin.readlines()
        tail_lines = lines[-keep_lines:] if len(lines) > keep_lines else lines

        # Prefer atomic replace when free space allows; otherwise truncate in place.
        free = shutil.disk_usage(os.path.dirname(fpath) or "/").free
        if free > size + 2 * 1024 * 1024:
            tmp_path = f"{fpath}.rot.tmp"
            with open(tmp_path, "wb") as fout:
                fout.writelines(tail_lines)
            os.replace(tmp_path, fpath)
        else:
            with open(fpath, "wb") as fout:
                fout.writelines(tail_lines)

        new_size = os.path.getsize(fpath)
        return {
            "file": fpath,
            "rotated": True,
            "old_size_mb": round(size / (1024 * 1024), 2),
            "new_size_mb": round(new_size / (1024 * 1024), 2),
            "freed_mb": round((size - new_size) / (1024 * 1024), 2),
        }
    except Exception as e:  # noqa: BLE001
        return {"file": fpath, "rotated": False, "error": str(e)}


def cleanup_archive_tmp(
    max_age_hours: float = 0.0,
) -> Dict[str, Any]:
    """Remove leftover ``*.tar.gz`` under archive_tmp (failed GCS uploads).

    ``max_age_hours=0`` deletes all leftovers.
    """
    os.makedirs(ARCHIVE_TMP_DIR, exist_ok=True)
    removed = 0
    freed = 0
    now = time.time()
    errors: List[str] = []
    for fpath in glob.glob(os.path.join(ARCHIVE_TMP_DIR, "*.tar.gz")):
        try:
            st = os.stat(fpath)
            age_h = (now - st.st_mtime) / 3600.0
            if max_age_hours > 0 and age_h < max_age_hours:
                continue
            size = st.st_size
            os.remove(fpath)
            removed += 1
            freed += size
        except OSError as exc:
            errors.append(f"{fpath}: {exc}")
    return {
        "action": "archive_tmp_cleanup",
        "removed": removed,
        "freed_mb": round(freed / (1024 * 1024), 2),
        "errors": errors,
    }


def disk_used_pct(path: str = "/") -> float:
    usage = shutil.disk_usage(path)
    if usage.total <= 0:
        return 0.0
    return 100.0 * usage.used / usage.total


def run_disk_hygiene(base_dir: str = "/home/azureuser/antigravity") -> List[Dict[str, Any]]:
    """Log rotate + archive_tmp sweep + emergency reclaim."""
    results: List[Dict[str, Any]] = []
    used = disk_used_pct("/")

    # Soft / emergency: always wipe archive_tmp leftovers when disk is hot.
    if used >= SOFT_DISK_USED_PCT:
        res = cleanup_archive_tmp(max_age_hours=0.0)
        if res["removed"] or res["errors"]:
            results.append({**res, "disk_used_pct": round(used, 1)})
    else:
        # Keep any in-flight archive younger than 6h; drop older failures.
        res = cleanup_archive_tmp(max_age_hours=6.0)
        if res["removed"]:
            results.append({**res, "disk_used_pct": round(used, 1)})

    results.extend(run_all_log_rotations(base_dir=base_dir))

    if used >= EMERGENCY_DISK_USED_PCT:
        # Drop aged rotated logs (*.log.1 etc.) older than 1 day under pressure.
        cleaned = 0
        freed = 0
        for pattern in (
            os.path.join(base_dir, "logs", "*.log.*"),
            os.path.join(base_dir, "*.log.*"),
            os.path.join(base_dir, "news_pipeline", "logs", "*.log.*"),
        ):
            for fpath in glob.glob(pattern):
                try:
                    if time.time() - os.path.getmtime(fpath) < 86400:
                        continue
                    size = os.path.getsize(fpath)
                    os.remove(fpath)
                    cleaned += 1
                    freed += size
                except OSError:
                    pass
        if cleaned:
            results.append(
                {
                    "action": "emergency_rotated_log_purge",
                    "removed": cleaned,
                    "freed_mb": round(freed / (1024 * 1024), 2),
                    "disk_used_pct": round(used, 1),
                }
            )

    return results


def run_all_log_rotations(base_dir: str = "/home/azureuser/antigravity") -> List[Dict[str, Any]]:
    """Scan and truncate oversized text logs."""
    target_patterns = [
        os.path.join(base_dir, "*.log"),
        os.path.join(base_dir, "logs", "*.log"),
        os.path.join(base_dir, "news_pipeline", "logs", "*.log"),
        "/tmp/*.log",
    ]

    results: List[Dict[str, Any]] = []
    for pattern in target_patterns:
        for fpath in glob.glob(pattern):
            res = rotate_log_file(fpath)
            if res.get("rotated"):
                results.append(res)
    return results


if __name__ == "__main__":
    print("[LogRotator] disk hygiene start...")
    res = run_disk_hygiene()
    if res:
        for r in res:
            if r.get("rotated"):
                print(
                    f"  • {r['file']}: {r['old_size_mb']}MB -> {r['new_size_mb']}MB "
                    f"(freed {r['freed_mb']}MB)"
                )
            else:
                print(f"  • {r}")
    else:
        print("  • healthy (logs <=10MB, archive_tmp clean)")
