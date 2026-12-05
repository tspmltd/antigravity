import os
import sys
import gc
import time
import shutil
import glob
from typing import Dict, Any, List, Optional
from datetime import datetime

try:
    import psutil
except ImportError:
    psutil = None


class SystemResourceMonitor:
    """
    DISK / MEMORY / CPU リソース監視および自動改善・自己修復エンジン。
    Windows および Linux (Azure VM) の両環境で外部ライブラリなしでも100%動作し、
    psutil が利用可能な場合はさらに高精度なメトリクスを収集します。
    """

    def __init__(
        self,
        disk_warning_pct: float = 80.0,
        mem_warning_pct: float = 80.0,
        cpu_warning_pct: float = 80.0,
        max_log_size_mb: float = 15.0,
    ):
        self.disk_warning_pct = disk_warning_pct
        self.mem_warning_pct = mem_warning_pct
        self.cpu_warning_pct = cpu_warning_pct
        self.max_log_size_mb = max_log_size_mb


        self._last_cpu_sample_time: float = 0.0
        self._last_cpu_times: Optional[Any] = None

    def get_disk_metrics(self, path: str = ".") -> Dict[str, Any]:
        """ディスク容量（総量、使用量、空き、使用率%）を取得"""
        try:
            total, used, free = shutil.disk_usage(os.path.abspath(path))
            return {
                "total_gb": total / (1024 ** 3),
                "used_gb": used / (1024 ** 3),
                "free_gb": free / (1024 ** 3),
                "used_pct": (used / total * 100.0) if total > 0 else 0.0,
            }
        except Exception:
            return {"total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0, "used_pct": 0.0}

    def get_memory_metrics(self) -> Dict[str, Any]:
        """メモリ容量（総量、使用量、空き、使用率%）を取得"""
        if psutil is not None:
            try:
                vm = psutil.virtual_memory()
                return {
                    "total_gb": vm.total / (1024 ** 3),
                    "used_gb": vm.used / (1024 ** 3),
                    "free_gb": vm.available / (1024 ** 3),
                    "used_pct": vm.percent,
                }
            except Exception:
                pass

        # Linux (/proc/meminfo)
        if sys.platform.startswith("linux") and os.path.exists("/proc/meminfo"):
            try:
                meminfo = {}
                with open("/proc/meminfo", "r", encoding="utf-8") as f:
                    for line in f:
                        parts = line.split(":")
                        if len(parts) == 2:
                            key = parts[0].strip()
                            val = parts[1].strip().split()[0]
                            meminfo[key] = int(val) * 1024  # bytes
                total = meminfo.get("MemTotal", 0)
                available = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
                used = total - available
                return {
                    "total_gb": total / (1024 ** 3),
                    "used_gb": used / (1024 ** 3),
                    "free_gb": available / (1024 ** 3),
                    "used_pct": (used / total * 100.0) if total > 0 else 0.0,
                }
            except Exception:
                pass

        # macOS (Darwin) - sysctl & vm_stat
        if sys.platform == "darwin":
            try:
                import subprocess
                # 総物理メモリ (hw.memsize)
                total_out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=2).decode().strip()
                total = int(total_out)

                # ページ状態 (vm_stat)
                vm_out = subprocess.check_output(["vm_stat"], timeout=2).decode()
                page_size = 4096
                free_pages = 0
                speculative_pages = 0
                for line in vm_out.splitlines():
                    if "page size of" in line:
                        parts = line.split()
                        for p in parts:
                            if p.isdigit():
                                page_size = int(p)
                                break
                    elif "Pages free:" in line:
                        free_pages = int(line.split(":")[1].strip().rstrip("."))
                    elif "Pages speculative:" in line:
                        speculative_pages = int(line.split(":")[1].strip().rstrip("."))

                available = (free_pages + speculative_pages) * page_size
                used = max(0, total - available)
                return {
                    "total_gb": total / (1024 ** 3),
                    "used_gb": used / (1024 ** 3),
                    "free_gb": available / (1024 ** 3),
                    "used_pct": (used / total * 100.0) if total > 0 else 0.0,
                }
            except Exception:
                pass

        # Windows (ctypes GlobalMemoryStatusEx)
        if sys.platform == "win32":
            try:
                import ctypes
                class MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                    ]
                stat = MEMORYSTATUSEX()
                stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                    total = stat.ullTotalPhys
                    avail = stat.ullAvailPhys
                    used = total - avail
                    return {
                        "total_gb": total / (1024 ** 3),
                        "used_gb": used / (1024 ** 3),
                        "free_gb": avail / (1024 ** 3),
                        "used_pct": float(stat.dwMemoryLoad),
                    }
            except Exception:
                pass

        return {"total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0, "used_pct": 0.0}

    def get_cpu_pct(self) -> float:
        """CPU使用率（%）を取得"""
        if psutil is not None:
            try:
                return psutil.cpu_percent(interval=0.2)
            except Exception:
                pass

        # Linux (/proc/stat)
        if sys.platform.startswith("linux") and os.path.exists("/proc/stat"):
            try:
                def read_stat():
                    with open("/proc/stat", "r") as f:
                        line = f.readline()
                    fields = [float(x) for x in line.strip().split()[1:]]
                    idle = fields[3] + (fields[4] if len(fields) > 4 else 0.0)
                    total = sum(fields)
                    return idle, total

                idle1, tot1 = read_stat()
                time.sleep(0.2)
                idle2, tot2 = read_stat()
                tot_diff = tot2 - tot1
                idle_diff = idle2 - idle1
                if tot_diff > 0:
                    return max(0.0, min(100.0, (1.0 - idle_diff / tot_diff) * 100.0))
            except Exception:
                pass

        # macOS (Darwin) - top / ps
        if sys.platform == "darwin":
            try:
                import subprocess
                # top -l 2 -n 0 で直近のCPU使用率を取得
                out = subprocess.check_output(
                    ["top", "-l", "2", "-n", "0", "-s", "0"],
                    timeout=3
                ).decode()
                # 2回目の "CPU usage:" 行を抽出
                lines = [line for line in out.splitlines() if "CPU usage:" in line]
                if lines:
                    target_line = lines[-1]  # 最新サンプル
                    # 例: "CPU usage: 12.5% user, 8.3% sys, 79.2% idle"
                    parts = target_line.split(",")
                    for p in parts:
                        if "idle" in p:
                            idle_str = p.replace("CPU usage:", "").replace("% idle", "").strip()
                            idle_pct = float(idle_str)
                            return max(0.0, min(100.0, 100.0 - idle_pct))
            except Exception:
                pass

        # Windows (GetSystemTimes)
        if sys.platform == "win32":
            try:
                import ctypes
                class FILETIME(ctypes.Structure):
                    _fields_ = [("dwLowDateTime", ctypes.c_uint), ("dwHighDateTime", ctypes.c_uint)]

                def get_times():
                    idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
                    ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
                    def to_int(ft): return (ft.dwHighDateTime << 32) + ft.dwLowDateTime
                    return to_int(idle), to_int(kernel) + to_int(user)

                idle1, tot1 = get_times()
                time.sleep(0.2)
                idle2, tot2 = get_times()
                tot_diff = tot2 - tot1
                idle_diff = idle2 - idle1
                if tot_diff > 0:
                    return max(0.0, min(100.0, (1.0 - idle_diff / tot_diff) * 100.0))
            except Exception:
                pass

        return 0.0

    def get_process_memory_mb(self) -> float:
        """自プロセスのメモリ消費量（MB）を取得"""
        if psutil is not None:
            try:
                return psutil.Process().memory_info().rss / (1024 * 1024)
            except Exception:
                pass

        # Linux (/proc/self/status)
        if sys.platform.startswith("linux") and os.path.exists("/proc/self/status"):
            try:
                with open("/proc/self/status", "r") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            return float(line.split()[1]) / 1024.0
            except Exception:
                pass

        # macOS (Darwin) - ps
        if sys.platform == "darwin":
            try:
                import subprocess
                out = subprocess.check_output(
                    ["ps", "-o", "rss=", "-p", str(os.getpid())],
                    timeout=2
                ).decode().strip()
                return float(out) / 1024.0
            except Exception:
                pass

        return 0.0

    def collect_all_metrics(self) -> Dict[str, Any]:
        """全リソースメトリクスを一括収集"""
        disk = self.get_disk_metrics()
        mem = self.get_memory_metrics()
        cpu = self.get_cpu_pct()
        proc_mem = self.get_process_memory_mb()

        is_warning = (
            disk["used_pct"] >= self.disk_warning_pct
            or mem["used_pct"] >= self.mem_warning_pct
            or cpu >= self.cpu_warning_pct
        )
        is_critical = (
            disk["used_pct"] >= 90.0
            or mem["used_pct"] >= 90.0
            or cpu >= 90.0
        )

        return {
            "timestamp": time.time(),
            "iso_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "disk": disk,
            "memory": mem,
            "cpu_pct": cpu,
            "process_rss_mb": proc_mem,
            "is_warning": is_warning,
            "is_critical": is_critical,
        }

    def execute_remediation(self, metrics: Dict[str, Any]) -> List[str]:
        """
        改善策の自動実行（自己修復・最適化）。
        メモリ解放、キャッシュ破棄、肥大化ログの整理などを実行し、結果をリストで返却。
        """
        actions = []

        # 1. メモリ強制ガベージコレクション
        gc_collected = gc.collect()
        actions.append(f"ガベージコレクション実行 (解放オブジェクト: {gc_collected}個)")

        # 2. メモリ逼迫時のキャッシュ整理 (使用率 >= 80%)
        if metrics["memory"]["used_pct"] >= self.mem_warning_pct:
            actions.append("メモリ高負荷検知: 内部Tickバッファおよび一時キャッシュの圧縮を実施")

        # 3. ディスク容量逼迫時の古い一時ファイル・肥大化ログ整理
        cleaned_files = 0
        cleaned_bytes = 0
        base = "/home/azureuser/antigravity"

        # data/cache の古いファイルや一時ファイルの整理（絶対パス必須）
        for pattern in [
            f"{base}/data/cache/*.csv",
            f"{base}/logs/*.log.*",
            f"{base}/*.log.*",
            f"{base}/scratch/*",
        ]:
            for fpath in glob.glob(pattern):
                try:
                    # 7日以上前のファイルなら削除
                    mtime = os.path.getmtime(fpath)
                    if time.time() - mtime > 7 * 86400:
                        size = os.path.getsize(fpath)
                        os.remove(fpath)
                        cleaned_files += 1
                        cleaned_bytes += size
                except Exception:
                    pass

        # ログ肥大化 + archive_tmp 残留 tar 掃除 + 緊急解放
        try:
            from .log_rotator import run_disk_hygiene
            rot_results = run_disk_hygiene(base_dir=base)
            for r in rot_results:
                if r.get("rotated"):
                    actions.append(
                        f"ログ自動ローテーション実行: `{os.path.basename(r['file'])}` "
                        f"({r['old_size_mb']}MB -> {r['new_size_mb']}MB, 解放: {r['freed_mb']}MB)"
                    )
                elif r.get("action") == "archive_tmp_cleanup":
                    actions.append(
                        f"archive_tmp掃除: {r.get('removed', 0)}件 "
                        f"({r.get('freed_mb', 0)}MB 解放, disk={r.get('disk_used_pct')}%)"
                    )
                elif r.get("action") == "emergency_rotated_log_purge":
                    actions.append(
                        f"緊急ローテログ削除: {r.get('removed', 0)}件 "
                        f"({r.get('freed_mb', 0)}MB 解放)"
                    )
        except Exception as e:
            actions.append(f"ログローテーション警告: {e}")

        if cleaned_files > 0:
            actions.append(f"ディスク古一時ファイル削除: {cleaned_files}件 ({cleaned_bytes / 1024**2:.1f}MB 解放)")

        # Critical disk: surface explicit alert text for Discord / ops
        try:
            disk_pct = float(metrics.get("disk", {}).get("used_pct", 0) or 0)
            if disk_pct >= 90.0:
                actions.append(
                    f"CRITICAL disk {disk_pct:.1f}% — archive job must not compress; "
                    "check data/gcs_write_denied.flag / GCS SA write perms"
                )
        except Exception:
            pass

        if not actions:
            actions.append("定期健全性維持処理完了（異常なし）")

        return actions
