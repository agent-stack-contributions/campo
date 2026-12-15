"""Read cumulative NVIDIA GPU energy counters via NVML without spawning subprocesses."""

from __future__ import annotations

import ctypes
import importlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EnergyReading:
    """Cumulative GPU energy in millijoules across selected devices."""

    total_millijoules: int
    gpu_count: int
    source: str


class NvmlReader:
    """Read cumulative energy (millijoules) from NVIDIA GPUs via pynvml or libnvidia-ml."""

    def __init__(self, gpu_indices: Sequence[int] | None = None) -> None:
        self._gpu_indices = tuple(gpu_indices) if gpu_indices is not None else None
        self._backend: Any = None
        self._handles: list[Any] = []
        self._mode: str | None = None
        self._init_backend()

    def _init_backend(self) -> None:
        if self._try_pynvml():
            return
        self._try_ctypes_nvml()

    def _try_pynvml(self) -> bool:
        try:
            pynvml = importlib.import_module("pynvml")
            pynvml.nvmlInit()
            count = int(pynvml.nvmlDeviceGetCount())
            indices = (
                self._gpu_indices
                if self._gpu_indices is not None
                else tuple(range(count))
            )
            handles = [pynvml.nvmlDeviceGetHandleByIndex(i) for i in indices]
        except Exception:
            return False
        if not handles:
            return False
        self._backend = pynvml
        self._handles = handles
        self._mode = "pynvml"
        return True

    def _try_ctypes_nvml(self) -> bool:
        try:
            lib = ctypes.CDLL("libnvidia-ml.so.1")
            if lib.nvmlInit_v2() != 0:
                return False
            count = ctypes.c_uint(0)
            if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != 0 or count.value == 0:
                return False
            indices = (
                self._gpu_indices
                if self._gpu_indices is not None
                else tuple(range(count.value))
            )
            handles = []
            for idx in indices:
                handle = ctypes.c_void_p()
                if (
                    lib.nvmlDeviceGetHandleByIndex_v2(
                        ctypes.c_uint(idx), ctypes.byref(handle)
                    )
                    != 0
                ):
                    return False
                handles.append(handle)
        except OSError:
            return False
        if not handles:
            return False
        self._backend = lib
        self._handles = handles
        self._mode = "ctypes_nvml"
        return True

    @property
    def available(self) -> bool:
        """True when at least one GPU handle is ready for energy sampling."""
        return self._mode is not None and bool(self._handles)

    def read_energy_mj(self) -> EnergyReading | None:
        """Return summed cumulative GPU energy in millijoules, or None if unavailable."""
        if not self.available:
            return None
        total = 0
        if self._mode == "pynvml":
            try:
                for handle in self._handles:
                    total += int(
                        self._backend.nvmlDeviceGetTotalEnergyConsumption(handle)
                    )
            except Exception:
                return None
            return EnergyReading(
                total_millijoules=total,
                gpu_count=len(self._handles),
                source="nvml_energy_mj",
            )
        if self._mode == "ctypes_nvml":
            energy = ctypes.c_ulonglong(0)
            for handle in self._handles:
                if (
                    self._backend.nvmlDeviceGetTotalEnergyConsumption(
                        handle, ctypes.byref(energy)
                    )
                    != 0
                ):
                    return None
                total += int(energy.value)
            return EnergyReading(
                total_millijoules=total,
                gpu_count=len(self._handles),
                source="nvml_energy_mj",
            )
        return None
