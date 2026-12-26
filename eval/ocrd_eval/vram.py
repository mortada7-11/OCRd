"""GPU VRAM sampling via nvidia-smi (WSL/Linux/Windows)."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from typing import Any


def _nvidia_smi() -> str | None:
    return shutil.which("nvidia-smi")


def query_gpu_info() -> dict[str, Any] | None:
    exe = _nvidia_smi()
    if not exe:
        return None
    try:
        out = subprocess.run(
            [
                exe,
                "--query-gpu=index,name,memory.total,memory.used",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()
    except Exception:
        return None
    gpus = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            gpus.append(
                {
                    "index": int(parts[0]),
                    "name": parts[1],
                    "total_mib": int(float(parts[2])),
                    "used_mib": int(float(parts[3])),
                }
            )
        except ValueError:
            continue
    if not gpus:
        return None
    gpu = gpus[0]
    return {"gpu": gpu, "all_gpus": gpus}


def query_used_mib() -> int | None:
    info = query_gpu_info()
    if not info:
        return None
    return int(info["gpu"]["used_mib"])


class VramSampler:
    """Sample GPU memory in a background thread while a run executes."""

    def __init__(self, interval_s: float = 0.25) -> None:
        self.interval_s = interval_s
        self.samples: list[int] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.gpu_info = query_gpu_info()

    def _loop(self) -> None:
        while not self._stop.is_set():
            used = query_used_mib()
            if used is not None:
                self.samples.append(used)
            self._stop.wait(self.interval_s)

    def start(self) -> "VramSampler":
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        used = query_used_mib()
        if used is not None:
            self.samples.append(used)
        info = self.gpu_info or query_gpu_info()
        gpu = (info or {}).get("gpu", {})
        return {
            "gpu_name": gpu.get("name"),
            "total_mib": gpu.get("total_mib"),
            "idle_or_baseline_mib": self.samples[0] if self.samples else gpu.get("used_mib"),
            "peak_mib": max(self.samples) if self.samples else gpu.get("used_mib"),
            "min_mib": min(self.samples) if self.samples else gpu.get("used_mib"),
            "samples": len(self.samples),
        }

    def __enter__(self) -> "VramSampler":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
