"""Подбор локальных GGUF-моделей под железо ноутбука.

Модуль определяет объём ОЗУ и видеопамяти, а затем советует модели,
которые помещаются в память с запасом. Используется вкладкой «Модели»
в магазине.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

from nemus.core.providers.hf_catalog import HFModel


@dataclass(frozen=True)
class HardwareProfile:
    """Что удалось узнать о компьютере пользователя."""

    ram_gb: float = 0.0
    vram_gb: float = 0.0
    gpu: str = ""
    cpu_threads: int = 0

    @property
    def budget_gb(self) -> float:
        """Сколько гигабайт модели реально поместится без тормозов."""
        if self.vram_gb >= 2.0:
            return round(self.vram_gb * 0.85, 1)
        if self.ram_gb > 0:
            return round(max(0.5, self.ram_gb * 0.5), 1)
        return 4.0

    def summary(self) -> str:
        parts: list[str] = []
        if self.ram_gb > 0:
            parts.append(f"RAM {self.ram_gb:.0f} GB")
        if self.vram_gb > 0:
            parts.append(f"VRAM {self.vram_gb:.0f} GB")
        if self.gpu:
            parts.append(self.gpu)
        return " · ".join(parts) or "hardware not detected"


@dataclass(frozen=True)
class RecommendedModel:
    """Готовая рекомендация из проверенных GGUF-репозиториев."""

    repo_id: str
    params_b: float
    approx_gb: float


#: проверенные GGUF-репозитории с Q4_K_M в наличии
RECOMMENDED_MODELS: tuple[RecommendedModel, ...] = (
    RecommendedModel("bartowski/Llama-3.2-1B-Instruct-GGUF", 1.2, 0.8),
    RecommendedModel("Qwen/Qwen2.5-1.5B-Instruct-GGUF", 1.5, 1.1),
    RecommendedModel("bartowski/gemma-2-2b-it-GGUF", 2.6, 1.7),
    RecommendedModel("Qwen/Qwen2.5-3B-Instruct-GGUF", 3.1, 2.1),
    RecommendedModel("bartowski/Llama-3.2-3B-Instruct-GGUF", 3.2, 2.1),
    RecommendedModel("Qwen/Qwen2.5-7B-Instruct-GGUF", 7.6, 4.7),
    RecommendedModel("Qwen/Qwen2.5-Coder-7B-Instruct-GGUF", 7.6, 4.7),
    RecommendedModel("Qwen/Qwen2.5-14B-Instruct-GGUF", 14.8, 9.0),
)

#: фильтры по числу параметров: ключ, минимум (исключительно), максимум
PARAM_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("all", 0.0, 0.0),
    ("le2", 0.0, 2.0),
    ("b3_5", 2.0, 5.0),
    ("b6_10", 5.0, 10.0),
    ("gt10", 10.0, 1e9),
)

_PARAMS_RE = re.compile(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)b(?![a-z0-9])", re.IGNORECASE)


def estimate_params_b(text: str) -> float:
    """Оценивает размер модели в миллиардах параметров по имени репозитория."""
    match = _PARAMS_RE.search(str(text or ""))
    if not match:
        return 0.0
    try:
        return float(match.group(1))
    except ValueError:
        return 0.0


def filter_by_params(models: list[HFModel], bucket: str) -> list[HFModel]:
    """Оставляет модели из выбранного весового диапазона."""
    bounds = next(
        ((low, high) for key, low, high in PARAM_BUCKETS if key == bucket),
        (0.0, 0.0),
    )
    low, high = bounds
    if bucket in ("", "all"):
        return list(models)
    out: list[HFModel] = []
    for model in models:
        params = estimate_params_b(model.repo_id)
        if params <= 0:
            continue
        if params <= (low if low else 0.0):
            continue
        if params > high:
            continue
        out.append(model)
    return out


def sort_models(models: list[HFModel], key: str) -> list[HFModel]:
    """Сортирует результаты поиска: звёзды (лайки), скачивания или имя."""
    if key == "likes":
        return sorted(models, key=lambda m: (-m.likes, -m.downloads, m.repo_id.lower()))
    if key == "name":
        return sorted(models, key=lambda m: m.repo_id.lower())
    return sorted(
        models, key=lambda m: (-m.downloads, -m.likes, m.repo_id.lower())
    )


def recommend_models(
    hardware: HardwareProfile, limit: int = 4
) -> list[RecommendedModel]:
    """Возвращает модели, которые помещаются в память ноутбука."""
    budget = hardware.budget_gb
    fits = [item for item in RECOMMENDED_MODELS if item.approx_gb <= budget]
    if not fits:
        fits = [min(RECOMMENDED_MODELS, key=lambda item: item.approx_gb)]
    fits.sort(key=lambda item: (-item.params_b, item.repo_id))
    return fits[: max(1, limit)]


def _windows_ram_gb() -> float:
    try:
        import ctypes

        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return round(status.ullTotalPhys / (1024**3), 1)
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def _linux_ram_gb() -> float:
    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    kb = float(line.split()[1])
                    return round(kb / (1024**2), 1)
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def _detect_ram_gb() -> float:
    if sys.platform.startswith("win"):
        return _windows_ram_gb()
    if sys.platform.startswith("linux"):
        return _linux_ram_gb()
    return 0.0


def _detect_nvidia() -> tuple[str, float]:
    """Возвращает имя видеокарты и объём памяти через nvidia-smi."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return "", 0.0
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [
                exe,
                "--query-gpu=name,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "", 0.0
    for line in (proc.stdout or "").splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            vram = round(float(parts[1]) / 1024, 1)
        except ValueError:
            vram = 0.0
        return parts[0], vram
    return "", 0.0


def _detect_gpu_windows() -> tuple[str, float]:
    """Имя встроенной/дискретной видеокарты через PowerShell (без VRAM)."""
    exe = shutil.which("powershell")
    if not exe:
        return "", 0.0
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    script = (
        "Get-CimInstance Win32_VideoController | "
        "Select-Object Name,AdapterRAM | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            [exe, "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "", 0.0
    raw = (proc.stdout or "").strip()
    if not raw:
        return "", 0.0
    try:
        data = json.loads(raw)
    except ValueError:
        return "", 0.0
    items = data if isinstance(data, list) else [data]
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or "").strip()
        if not name:
            continue
        try:
            adapter = int(item.get("AdapterRAM") or 0)
        except (TypeError, ValueError):
            adapter = 0
        if 0 < adapter < 4 * 1024**3:
            # Win32_VideoController отдаёт 32-битное значение и часто врёт
            vram = round(adapter / (1024**3), 1)
        else:
            vram = 0.0
        return name, vram
    return "", 0.0


def detect_hardware() -> HardwareProfile:
    """Собирает сведения о железе; ошибки не поднимает наружу."""
    ram = _detect_ram_gb()
    gpu, vram = _detect_nvidia()
    if not gpu and sys.platform.startswith("win"):
        gpu, vram = _detect_gpu_windows()
    threads = os.cpu_count() or 0
    return HardwareProfile(
        ram_gb=ram, vram_gb=vram, gpu=gpu, cpu_threads=threads
    )


__all__ = [
    "HardwareProfile",
    "PARAM_BUCKETS",
    "RECOMMENDED_MODELS",
    "RecommendedModel",
    "detect_hardware",
    "estimate_params_b",
    "filter_by_params",
    "recommend_models",
    "sort_models",
]
