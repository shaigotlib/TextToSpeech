"""NVIDIA GPU detection for the optional CUDA acceleration of the local diagram model.

Only ``nvidia-smi`` (installed with every NVIDIA driver) is used: no network, no extra packages.
Used at install time (is the "NVIDIA acceleration" add-on worth offering?) and at runtime (VRAM
before/after loading the model, driver version for re-running the self-test after driver changes).
Intel/AMD integrated GPUs and Vulkan are never used (Vulkan breaks the image encoder's output).
"""

import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable, List, Optional

CREATE_NO_WINDOW = 0x08000000
MIN_VRAM_MB = 5800  # "6 GB" cards report 6144 MiB; leave room for rounding
MIN_CUDA = (12, 4)


@dataclass
class NvidiaGpu:
    name: str
    vram_total_mb: int
    driver_version: str


@dataclass
class NvidiaInfo:
    gpus: List[NvidiaGpu]
    cuda_version: str  # highest CUDA version the driver supports, e.g. "12.8" ("" if unknown)

    @property
    def driver_version(self) -> str:
        return self.gpus[0].driver_version if self.gpus else ""


def nvidia_smi_path() -> Optional[str]:
    found = shutil.which("nvidia-smi")
    if found:
        return found
    cand = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvidia-smi.exe")
    return cand if os.path.isfile(cand) else None


def _run(args: List[str], timeout: float = 10.0) -> Optional[str]:
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                             creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
    except Exception as e:
        logging.debug(f"{args[0]} failed: {e!r}")
        return None
    return out.stdout if out.returncode == 0 else None


def query_nvidia(run: Callable[[List[str]], Optional[str]] = _run) -> Optional[NvidiaInfo]:
    """GPUs and supported CUDA version, or None when there is no NVIDIA driver."""
    exe = nvidia_smi_path() if run is _run else "nvidia-smi"
    if not exe:
        return None
    csv = run([exe, "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"])
    if not csv:
        return None
    gpus = []
    for line in csv.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3:
            try:
                gpus.append(NvidiaGpu(parts[0], int(float(parts[1])), parts[2]))
            except ValueError:
                continue
    banner = run([exe]) or ""
    m = re.search(r"CUDA Version:\s*([\d.]+)", banner)
    return NvidiaInfo(gpus, m.group(1) if m else "")


def cuda_version_ok(version: str) -> bool:
    try:
        major, minor = (int(x) for x in (version.split(".") + ["0"])[:2])
    except ValueError:
        return False
    return (major, minor) >= MIN_CUDA


def cuda_eligibility(info: Optional[NvidiaInfo]) -> (bool, str):
    """(eligible, human-readable reason) for offering the CUDA add-on."""
    if info is None or not info.gpus:
        return False, "no NVIDIA graphics card was found"
    best = max(info.gpus, key=lambda g: g.vram_total_mb)
    if best.vram_total_mb < MIN_VRAM_MB:
        return False, f"{best.name} has {best.vram_total_mb} MB of graphics memory; at least 6 GB is needed"
    if not cuda_version_ok(info.cuda_version):
        return False, f"the NVIDIA driver ({best.driver_version}) supports CUDA {info.cuda_version or 'unknown'}; CUDA 12.4 or newer is needed (update the driver)"
    return True, f"{best.name}, {best.vram_total_mb} MB, driver {best.driver_version}, CUDA {info.cuda_version}"


def vram_used_mb(run: Callable[[List[str]], Optional[str]] = _run) -> Optional[int]:
    """Total VRAM in use on the first NVIDIA GPU (MB), or None."""
    exe = nvidia_smi_path() if run is _run else "nvidia-smi"
    if not exe:
        return None
    out = run([exe, "--query-gpu=memory.used", "--format=csv,noheader,nounits"])
    try:
        return int(float(out.strip().splitlines()[0])) if out else None
    except (ValueError, IndexError):
        return None
