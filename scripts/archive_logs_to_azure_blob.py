#!/usr/bin/env python3
"""Compress bot logs on the Azure VM and upload to Azure Blob via Managed Identity.

Auth: VM system-assigned Managed Identity (DefaultAzureCredential).
Data-plane RBAC required on the storage account / container:
  - Storage Blob Data Contributor  (upload)
  - Storage Blob Data Reader       (download only)

Control-plane roles (Contributor) alone are NOT enough → HTTP 403
  "This request is not authorized to perform this operation using this permission."

Env (required):
  AZURE_STORAGE_ACCOUNT   storage account name (no URL)
  AZURE_BLOB_CONTAINER    container name (created if MI can create)

Env (optional):
  AZURE_BLOB_PREFIX       blob key prefix (default: vm-archives/YYYY/MM)
  ARCHIVE_SOURCES         colon-separated dirs (default: antigravity/logs)
  ARCHIVE_TMP_DIR         local scratch (default: data/archive_tmp)
  ARCHIVE_NAME            archive basename without ext (default: auto)
  UPLOAD_EXISTING         path to an existing .tar.zst to upload (skip compress)
  DELETE_LOCAL_AFTER_OK   1 = delete local archive after verified upload
  ZSTD_LEVEL              default 3
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence

ROOT = Path("/home/azureuser/antigravity")
DEFAULT_SOURCES = [str(ROOT / "logs")]
DEFAULT_TMP = ROOT / "data" / "archive_tmp"
VENV_PY = Path("/home/azureuser/gapcore-backups/azure-blob-venv/bin/python")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _default_prefix() -> str:
    now = datetime.now(timezone.utc)
    return f"vm-archives/{now:%Y/%m}"


def _sha256_file(path: Path, chunk: int = 8 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _run(cmd: Sequence[str]) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(list(cmd), check=True)


def compress_sources(sources: List[Path], out_zst: Path, zstd_level: int) -> None:
    out_zst.parent.mkdir(parents=True, exist_ok=True)
    if out_zst.exists():
        out_zst.unlink()
    missing = [str(p) for p in sources if not p.exists()]
    if missing:
        raise FileNotFoundError(f"source paths missing: {missing}")

    # Build a tar of multiple absolute paths via -C /
    rels = [str(p.resolve()).lstrip("/") for p in sources]
    tar = subprocess.Popen(
        ["tar", "-C", "/", "--ignore-failed-read", "-cf", "-", *rels],
        stdout=subprocess.PIPE,
    )
    assert tar.stdout is not None
    zstd = subprocess.Popen(
        ["zstd", "-T0", f"-{zstd_level}", "-o", str(out_zst)],
        stdin=tar.stdout,
    )
    tar.stdout.close()
    z_ec = zstd.wait()
    t_ec = tar.wait()
    # tar 0/1 OK (1 = file changed while reading); zstd must be 0
    if z_ec != 0 or t_ec not in (0, 1):
        if out_zst.exists():
            out_zst.unlink()
        raise RuntimeError(f"compress failed tar_ec={t_ec} zstd_ec={z_ec}")
    print(f"compressed -> {out_zst} ({out_zst.stat().st_size} bytes) tar_ec={t_ec}", flush=True)


def upload_blob(
    *,
    account: str,
    container: str,
    blob_name: str,
    local_path: Path,
    sha256: str,
) -> str:
    # Import inside so --help works without venv if invoked wrongly.
    from azure.core.exceptions import HttpResponseError
    from azure.identity import ManagedIdentityCredential
    from azure.storage.blob import BlobServiceClient, ContentSettings

    account_url = f"https://{account}.blob.core.windows.net"
    cred = ManagedIdentityCredential()
    svc = BlobServiceClient(account_url=account_url, credential=cred)
    try:
        cc = svc.get_container_client(container)
        if not cc.exists():
            print(f"creating container {container}", flush=True)
            cc.create_container()
        blob = cc.get_blob_client(blob_name)
        length = local_path.stat().st_size
        print(f"uploading {local_path} -> {account_url}/{container}/{blob_name} ({length} bytes)", flush=True)
        with local_path.open("rb") as fh:
            blob.upload_blob(
                fh,
                overwrite=True,
                length=length,
                content_settings=ContentSettings(content_type="application/zstd"),
                metadata={"sha256": sha256, "source_host": os.uname().nodename},
            )
        # verify
        props = blob.get_blob_properties()
        if int(props.size) != length:
            raise RuntimeError(f"size mismatch remote={props.size} local={length}")
        url = blob.url
        print(f"upload OK size={props.size} sha256={sha256}", flush=True)
        return url
    except HttpResponseError as exc:
        status = getattr(exc, "status_code", None)
        msg = str(exc)
        if status == 403 or "AuthorizationPermissionMismatch" in msg or "not authorized" in msg.lower():
            print(
                "\nERROR: Managed Identity token worked, but Blob DATA-plane RBAC is missing.\n"
                "Grant this VM's system-assigned identity on the storage account (or container):\n"
                "  role: Storage Blob Data Contributor\n"
                "  principal: VM system-assigned managed identity\n"
                "Azure Contributor alone does NOT grant blob read/write.\n",
                file=sys.stderr,
                flush=True,
            )
        raise


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--account", default=os.getenv("AZURE_STORAGE_ACCOUNT", ""))
    p.add_argument("--container", default=os.getenv("AZURE_BLOB_CONTAINER", "vm-bot-archives"))
    p.add_argument("--prefix", default=os.getenv("AZURE_BLOB_PREFIX", _default_prefix()))
    p.add_argument(
        "--source",
        action="append",
        default=None,
        help="Source directory (repeatable). Default: ARCHIVE_SOURCES or antigravity/logs",
    )
    p.add_argument("--tmp-dir", default=os.getenv("ARCHIVE_TMP_DIR", str(DEFAULT_TMP)))
    p.add_argument("--name", default=os.getenv("ARCHIVE_NAME", ""))
    p.add_argument("--upload-existing", default=os.getenv("UPLOAD_EXISTING", ""), help="Skip compress; upload this file")
    p.add_argument("--upload-dir", default="", help="Upload all *.tar.zst under this directory")
    p.add_argument("--zstd-level", type=int, default=int(os.getenv("ZSTD_LEVEL", "3")))
    p.add_argument(
        "--delete-local-after-ok",
        action="store_true",
        default=os.getenv("DELETE_LOCAL_AFTER_OK", "0") == "1",
    )
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args()


def resolve_sources(args: argparse.Namespace) -> List[Path]:
    if args.source:
        return [Path(s) for s in args.source]
    env = os.getenv("ARCHIVE_SOURCES", "")
    if env.strip():
        return [Path(s) for s in env.split(":") if s.strip()]
    return [Path(s) for s in DEFAULT_SOURCES]


def main() -> int:
    args = parse_args()
    if not args.account:
        print(
            "AZURE_STORAGE_ACCOUNT is required (storage account name only).\n"
            "Example:\n"
            "  export AZURE_STORAGE_ACCOUNT=mystorageacct\n"
            "  export AZURE_BLOB_CONTAINER=vm-bot-archives\n",
            file=sys.stderr,
        )
        return 2

    uploads: List[Path] = []
    tmp = Path(args.tmp_dir)
    tmp.mkdir(parents=True, exist_ok=True)

    if args.upload_dir:
        d = Path(args.upload_dir)
        uploads = sorted(d.glob("*.tar.zst"))
        if not uploads:
            print(f"no *.tar.zst in {d}", file=sys.stderr)
            return 2
    elif args.upload_existing:
        uploads = [Path(args.upload_existing)]
    else:
        sources = resolve_sources(args)
        name = args.name or f"bot-logs-{_utc_stamp()}"
        out = tmp / f"{name}.tar.zst"
        print(f"sources={sources}", flush=True)
        if args.dry_run:
            print(f"dry-run compress -> {out}")
        else:
            compress_sources(sources, out, args.zstd_level)
        uploads = [out]

    for local in uploads:
        if not local.is_file():
            print(f"missing file {local}", file=sys.stderr)
            return 2
        sha = _sha256_file(local) if not args.dry_run else "dry-run"
        blob_name = f"{args.prefix.rstrip('/')}/{local.name}"
        if args.dry_run:
            print(f"dry-run upload {local} -> {args.account}/{args.container}/{blob_name}")
            continue
        url = upload_blob(
            account=args.account,
            container=args.container,
            blob_name=blob_name,
            local_path=local,
            sha256=sha,
        )
        print(f"BLOB_URL={url}", flush=True)
        if args.delete_local_after_ok:
            local.unlink(missing_ok=True)
            print(f"deleted local {local}", flush=True)
    return 0


if __name__ == "__main__":
    # Prefer dedicated venv interpreter if this file was started with system python.
    try:
        same = Path(sys.executable).resolve() == VENV_PY.resolve()
    except OSError:
        same = False
    if (not same) and VENV_PY.exists():
        os.execv(str(VENV_PY), [str(VENV_PY), str(Path(__file__).resolve()), *sys.argv[1:]])
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
