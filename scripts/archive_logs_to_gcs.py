#!/usr/bin/env python3
"""Compress aged logs/parquet and transfer to GCS.

Upload via ``gcloud storage`` + CLOUDSDK_CORE_ACCOUNT (owner ADC),
NOT the read-only cursor-gcs-reader SA.

Rules:
  1. Probe write before creating large archives.
  2. Never leave failed/partial tar.gz in archive_tmp.
  3. Delete local *sources* ONLY after size-verified GCS upload.
  4. On GCS failure: KEEP all source data, Discord ALERT, exit non-zero.
  5. Never purge research/parquet/logs just because upload failed.
"""
from __future__ import annotations

import glob
import logging
import os
import shutil
import subprocess
import sys
import tarfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from dotenv import load_dotenv

load_dotenv("/home/azureuser/antigravity/.env")

# Allow `from antigravity...` when run as scripts/archive_logs_to_gcs.py
_ROOT = Path("/home/azureuser/antigravity")
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

logger = logging.getLogger("gcs_archiver")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

GCS_BUCKET_NAME = os.getenv("GCS_LOG_BUCKET", "bf-hft-trading-logs")
LOGS_DIR = "/home/azureuser/antigravity/logs"
PARQUET_DIR = "/home/azureuser/antigravity/data/parquet"
ARCHIVE_TMP_DIR = "/home/azureuser/antigravity/data/archive_tmp"
DENY_MARKER = Path("/home/azureuser/antigravity/data/gcs_write_denied.flag")
GCLOUD_BIN = os.getenv(
    "GCLOUD_BIN",
    "/home/azureuser/google-cloud-sdk/google-cloud-sdk/bin/gcloud",
)
GCS_UPLOAD_ACCOUNT = os.getenv("GCS_UPLOAD_ACCOUNT", "akatame23@gmail.com")

MIN_FREE_BYTES = int(os.getenv("ARCHIVE_MIN_FREE_GB", "6")) * 1024**3
PARQUET_BATCH_SIZE = int(os.getenv("ARCHIVE_PARQUET_BATCH", "3"))
PARQUET_BATCH_MAX_RAW = int(float(os.getenv("ARCHIVE_PARQUET_BATCH_GB", "1.5")) * 1024**3)


def _discord_alert(title: str, message: str, level: str = "critical") -> bool:
    """Post to DISCORD_ALERT_WEBHOOK_URL. Never raises."""
    try:
        from antigravity.risk_guard.notifier import DiscordNotifier

        ok = DiscordNotifier().send_alert(title=title, message=message, level=level, target="alert")
        logger.info("discord alert sent=%s title=%s", ok, title)
        return bool(ok)
    except Exception as exc:  # noqa: BLE001
        logger.error("discord alert failed: %s", exc)
        return False


def _gcloud_env() -> dict:
    env = os.environ.copy()
    # Critical: do NOT use reader SA for uploads.
    env.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
    env["CLOUDSDK_CORE_ACCOUNT"] = GCS_UPLOAD_ACCOUNT
    env["CLOUDSDK_CORE_DISABLE_PROMPTS"] = "1"
    gcloud_dir = str(Path(GCLOUD_BIN).parent)
    env["PATH"] = f"{gcloud_dir}:{env.get('PATH', '')}"
    return env


def _run_gcloud(args: List[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        [GCLOUD_BIN, *args],
        env=_gcloud_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _free_bytes(path: str = ARCHIVE_TMP_DIR) -> int:
    os.makedirs(path, exist_ok=True)
    return shutil.disk_usage(path).free


def _safe_remove(path: str) -> None:
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        logger.warning("remove failed %s: %s", path, exc)


def cleanup_stale_archives(max_age_hours: float = 0.0) -> Tuple[int, int]:
    """Remove leftover tar.gz only (failed compress/upload temps). Never touches sources."""
    os.makedirs(ARCHIVE_TMP_DIR, exist_ok=True)
    removed = 0
    freed = 0
    now = datetime.now().timestamp()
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
            logger.info(
                "stale archive removed: %s (%.1fMB, age=%.1fh)",
                fpath,
                size / 1024**2,
                age_h,
            )
        except OSError as exc:
            logger.warning("stale archive cleanup failed %s: %s", fpath, exc)
    return removed, freed


def _estimate_bytes(paths: Sequence[str]) -> int:
    total = 0
    for item in paths:
        if os.path.isfile(item):
            total += os.path.getsize(item)
        elif os.path.isdir(item):
            for root, _dirs, files in os.walk(item):
                for name in files:
                    try:
                        total += os.path.getsize(os.path.join(root, name))
                    except OSError:
                        pass
    return total


def _gcs_remote_size(gs_uri: str) -> int | None:
    proc = _run_gcloud(
        ["storage", "objects", "describe", gs_uri, "--format=value(size)"],
        timeout=120,
    )
    if proc.returncode != 0:
        return None
    text = (proc.stdout or "").strip()
    return int(text) if text.isdigit() else None


def _gcs_upload_verify(local_path: str, gs_uri: str) -> Tuple[bool, str]:
    local_size = os.path.getsize(local_path)
    proc = _run_gcloud(["storage", "cp", local_path, gs_uri], timeout=3600)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return False, err or f"gcloud cp exit={proc.returncode}"
    remote = _gcs_remote_size(gs_uri)
    if remote is None or remote != local_size:
        return False, f"size mismatch local={local_size} remote={remote}"
    return True, "ok"


def _probe_gcs_write() -> Tuple[bool, str]:
    if DENY_MARKER.exists() and os.getenv("ARCHIVE_FORCE_GCS_PROBE", "0") != "1":
        age = datetime.now().timestamp() - DENY_MARKER.stat().st_mtime
        if age < 3600:
            return False, f"deny marker present ({DENY_MARKER})"

    if not os.path.isfile(GCLOUD_BIN):
        return False, f"gcloud missing: {GCLOUD_BIN}"

    probe_local = os.path.join(ARCHIVE_TMP_DIR, f"_probe_{os.getpid()}.txt")
    os.makedirs(ARCHIVE_TMP_DIR, exist_ok=True)
    probe_uri = (
        f"gs://{GCS_BUCKET_NAME}/archives/_write_probe/"
        f"probe_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{os.getpid()}.txt"
    )
    try:
        with open(probe_local, "w", encoding="utf-8") as fh:
            fh.write(f"antigravity archive probe {datetime.now().isoformat()}\n")
        ok, reason = _gcs_upload_verify(probe_local, probe_uri)
        if ok:
            _run_gcloud(["storage", "rm", probe_uri], timeout=60)
            if DENY_MARKER.exists():
                DENY_MARKER.unlink(missing_ok=True)
            logger.info(
                "GCS write probe OK bucket=%s account=%s",
                GCS_BUCKET_NAME,
                GCS_UPLOAD_ACCOUNT,
            )
            return True, "ok"
        try:
            DENY_MARKER.write_text(
                f"{datetime.now().isoformat()} account={GCS_UPLOAD_ACCOUNT}\n{reason}\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        logger.error("GCS write probe FAILED: %s", reason)
        return False, reason
    finally:
        _safe_remove(probe_local)


def _arcname_for(item: str) -> str:
    try:
        rel = os.path.relpath(item, PARQUET_DIR)
        if not rel.startswith(".."):
            return rel.replace(os.sep, "/")
    except ValueError:
        pass
    return os.path.basename(item)


def _compress_and_upload(
    files_or_dirs: List[str],
    archive_prefix: str,
    *,
    gcs_writable: bool,
    failures: List[str],
) -> bool:
    if not files_or_dirs:
        return True

    os.makedirs(ARCHIVE_TMP_DIR, exist_ok=True)
    free = _free_bytes()
    est = _estimate_bytes(files_or_dirs)
    need = max(MIN_FREE_BYTES, min(est // 2 + 1024**3, est + 2 * 1024**3))
    if free < need:
        msg = (
            f"insufficient free disk before compress: free={free/1024**3:.1f}GB "
            f"need={need/1024**3:.1f}GB est_raw={est/1024**3:.1f}GB batch={len(files_or_dirs)}"
        )
        logger.error(msg)
        failures.append(msg)
        return False

    if not gcs_writable:
        msg = f"GCS not writable — leaving {len(files_or_dirs)} sources intact (NO DELETE)"
        logger.error(msg)
        failures.append(msg)
        return False

    archive_filename = os.path.join(
        ARCHIVE_TMP_DIR,
        f"{archive_prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.tar.gz",
    )
    logger.info(
        "%d items -> compress %s (est_raw=%.1fGB free=%.1fGB)",
        len(files_or_dirs),
        archive_filename,
        est / 1024**3,
        free / 1024**3,
    )

    try:
        with tarfile.open(archive_filename, "w:gz") as tar:
            for item in files_or_dirs:
                tar.add(item, arcname=_arcname_for(item))
    except Exception as exc:  # noqa: BLE001
        msg = f"compress error: {exc}"
        logger.error(msg)
        _safe_remove(archive_filename)
        failures.append(msg)
        return False

    gs_uri = (
        f"gs://{GCS_BUCKET_NAME}/archives/{archive_prefix}/"
        f"{os.path.basename(archive_filename)}"
    )
    ok, reason = _gcs_upload_verify(archive_filename, gs_uri)
    if ok:
        logger.info(
            "GCS upload OK %s (%.1fMB)",
            gs_uri,
            os.path.getsize(archive_filename) / 1024**2,
        )
        # Sources deleted ONLY after verified upload.
        for item in files_or_dirs:
            _safe_remove(item)
        _safe_remove(archive_filename)
        return True

    msg = f"GCS upload error ({archive_prefix}): {reason[:500]}"
    logger.error(msg)
    _safe_remove(archive_filename)  # temp tar only — sources kept
    failures.append(msg)
    permanent = any(
        tok in reason
        for tok in ("403", "Forbidden", "storage.objects.create", "Permission", "does not have")
    )
    if permanent:
        try:
            DENY_MARKER.write_text(
                f"{datetime.now().isoformat()}\n{reason}\n", encoding="utf-8"
            )
        except OSError:
            pass
    return False


def archive_text_logs(
    days_old: int = 3, *, gcs_writable: bool, failures: List[str]
) -> Tuple[int, int]:
    """Returns (attempted_batches, ok_batches)."""
    logger.info("=== text log archive (mtime < %dd) ===", days_old)
    cutoff = datetime.now() - timedelta(days=days_old)
    files: List[str] = []
    for filepath in glob.glob(os.path.join(LOGS_DIR, "*.log.*")):
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(filepath))
        except OSError:
            continue
        if mtime < cutoff:
            files.append(filepath)
    if not files:
        logger.info("no aged rotated text logs")
        return 0, 0
    attempted = ok = 0
    for i in range(0, len(files), 20):
        attempted += 1
        if _compress_and_upload(
            files[i : i + 20], "text_logs", gcs_writable=gcs_writable, failures=failures
        ):
            ok += 1
        else:
            break
    return attempted, ok


def _batched_partitions(dirs: List[str]) -> List[List[str]]:
    batches: List[List[str]] = []
    cur: List[str] = []
    cur_sz = 0
    for d in dirs:
        sz = _estimate_bytes([d])
        if cur and (len(cur) >= PARQUET_BATCH_SIZE or cur_sz + sz > PARQUET_BATCH_MAX_RAW):
            batches.append(cur)
            cur = []
            cur_sz = 0
        cur.append(d)
        cur_sz += sz
        if sz > PARQUET_BATCH_MAX_RAW and len(cur) == 1:
            batches.append(cur)
            cur = []
            cur_sz = 0
    if cur:
        batches.append(cur)
    return batches


def _list_aged_parquet(days_old: int = 30) -> List[str]:
    cutoff = datetime.now() - timedelta(days=days_old)
    dirs: List[str] = []
    if not os.path.isdir(PARQUET_DIR):
        return dirs
    for table_dir in sorted(os.listdir(PARQUET_DIR)):
        table_path = os.path.join(PARQUET_DIR, table_dir)
        if not os.path.isdir(table_path):
            continue
        for partition_dir in sorted(os.listdir(table_path)):
            if not partition_dir.startswith("date="):
                continue
            date_str = partition_dir.replace("date=", "", 1)
            try:
                part_date = datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                continue
            if part_date < cutoff:
                dirs.append(os.path.join(table_path, partition_dir))
    return dirs


def archive_parquet_partitions(
    days_old: int = 30, *, gcs_writable: bool, failures: List[str]
) -> Tuple[int, int, int]:
    """Returns (aged_count, attempted_batches, ok_batches)."""
    logger.info("=== parquet archive (date < %dd) ===", days_old)
    dirs = _list_aged_parquet(days_old)
    if not dirs:
        logger.info("no aged parquet partitions")
        return 0, 0, 0

    batches = _batched_partitions(dirs)
    logger.info(
        "aged parquet partitions: %d -> %d batches (cap=%d / %.1fGB)",
        len(dirs),
        len(batches),
        PARQUET_BATCH_SIZE,
        PARQUET_BATCH_MAX_RAW / 1024**3,
    )
    attempted = ok = 0
    for i, chunk in enumerate(batches):
        attempted += 1
        if _compress_and_upload(
            chunk, "parquet_data", gcs_writable=gcs_writable, failures=failures
        ):
            ok += 1
        else:
            logger.error("parquet batch %d/%d failed — stopping", i + 1, len(batches))
            break
    logger.info("parquet batches completed=%d/%d", ok, attempted)
    return len(dirs), attempted, ok


def main() -> int:
    logger.info("=== log archive / GCS transfer START ===")
    logger.info(
        "upload_account=%s bucket=%s policy=NO_SOURCE_DELETE_ON_FAIL",
        GCS_UPLOAD_ACCOUNT,
        GCS_BUCKET_NAME,
    )
    failures: List[str] = []
    removed, freed = cleanup_stale_archives(max_age_hours=0.0)
    if removed:
        logger.info("pre-clean: removed %d stale tar.gz (%.1fGB)", removed, freed / 1024**3)

    free_before = _free_bytes()
    logger.info("free disk before job: %.1fGB", free_before / 1024**3)

    gcs_ok = False
    reason = "unknown"
    if free_before < MIN_FREE_BYTES:
        reason = (
            f"disk-too-low free={free_before/1024**3:.1f}GB "
            f"< MIN_FREE={MIN_FREE_BYTES/1024**3:.1f}GB — refusing to compress; "
            "sources kept"
        )
        logger.error(reason)
        failures.append(reason)
    else:
        gcs_ok, reason = _probe_gcs_write()
        if not gcs_ok:
            failures.append(f"GCS write probe failed: {reason}")

    text_att, text_ok = archive_text_logs(
        days_old=3, gcs_writable=gcs_ok, failures=failures
    )
    aged_n, pq_att, pq_ok = archive_parquet_partitions(
        days_old=30, gcs_writable=gcs_ok, failures=failures
    )

    cleanup_stale_archives(max_age_hours=0.0)
    free_after = _free_bytes()
    remaining = _list_aged_parquet(30)
    remaining_sz = _estimate_bytes(remaining) if remaining else 0

    logger.info(
        "=== log archive / GCS transfer END free=%.1fGB remaining_aged=%d (%.1fGB) ===",
        free_after / 1024**3,
        len(remaining),
        remaining_sz / 1024**3,
    )

    job_failed = (not gcs_ok) or bool(failures) or (pq_att > pq_ok) or (text_att > text_ok)
    if job_failed:
        detail = "\n".join(f"• {f}" for f in failures[:8]) or "unknown failure"
        _discord_alert(
            title="🚨 GCSアーカイブ移管失敗 — データは削除していません",
            message=(
                f"**bucket**: `gs://{GCS_BUCKET_NAME}`\n"
                f"**account**: `{GCS_UPLOAD_ACCOUNT}`\n"
                f"**probe**: `{'OK' if gcs_ok else 'FAIL'}` — {reason[:300]}\n"
                f"**text batches**: {text_ok}/{text_att}\n"
                f"**parquet batches**: {pq_ok}/{pq_att} (aged_at_start={aged_n})\n"
                f"**remaining aged parquet**: {len(remaining)} ({remaining_sz/1024**3:.1f}GB) **KEPT**\n"
                f"**disk free**: {free_before/1024**3:.1f}GB → {free_after/1024**3:.1f}GB\n"
                f"**policy**: 移管成功までソース削除禁止\n\n"
                f"**errors**:\n{detail}"
            ),
            level="critical",
        )
        return 1

    if aged_n or text_att:
        _discord_alert(
            title="✅ GCSアーカイブ移管成功",
            message=(
                f"**bucket**: `gs://{GCS_BUCKET_NAME}`\n"
                f"**text**: {text_ok}/{text_att}\n"
                f"**parquet**: {pq_ok}/{pq_att}\n"
                f"**disk free**: {free_after/1024**3:.1f}GB"
            ),
            level="success",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
