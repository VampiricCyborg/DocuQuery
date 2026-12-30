"""
Resident-set-size probes for the ingestion path.

Ingestion is the only part of this application whose memory cost scales with its
input rather than with request volume: a 200-page PDF becomes page text, then
overlapping chunks that duplicate most of that text, then one float vector per
chunk, and for a while all three exist at once. On a 512 MB container that is the
difference between indexing a document and being SIGKILLed halfway through.

RSS rather than `tracemalloc`: what gets a process killed is the resident set the
kernel sees, which includes the ONNX arena and native allocations that Python's
allocator never hears about. `tracemalloc` is the right tool for locating a leak
in Python objects, and is used for that separately -- it is the wrong tool for
deciding whether a container is about to die.

Every probe degrades to None when psutil is missing, so importing this module can
never be the reason ingestion fails.
"""

from __future__ import annotations

import logging
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

try:  # psutil is in requirements, but ingestion must not depend on it
    import psutil

    _PROCESS = psutil.Process(os.getpid())
except Exception:  # pragma: no cover - environment without psutil
    psutil = None
    _PROCESS = None


def rss_mb() -> float | None:
    """Current resident set size in MB, or None when it cannot be read."""
    if _PROCESS is None:
        return None
    try:
        return round(_PROCESS.memory_info().rss / (1024 * 1024), 1)
    except Exception:
        return None


def high_water_mb() -> float | None:
    """
    The highest RSS this process has reached since it started, in MB.

    Sampling either side of a stage misses anything allocated and freed inside
    it -- ONNX intermediate tensors during a batch, for instance -- and that
    transient is exactly what the OOM killer sees. The kernel keeps the true
    high-water mark, so read it rather than infer it.
    """
    if _PROCESS is None:
        return None
    try:
        peak = getattr(_PROCESS.memory_info(), "peak_wset", None)  # Windows
        if peak is None:
            import resource

            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            # ru_maxrss is kilobytes on Linux, bytes on macOS.
            if sys.platform != "darwin":
                peak *= 1024
        return round(peak / (1024 * 1024), 1)
    except Exception:
        return None


@dataclass
class StageMemory:
    """RSS either side of one pipeline stage, and the high-water mark after it."""

    stage: str
    before_mb: float | None = None
    after_mb: float | None = None
    high_water_mb: float | None = None

    @property
    def delta_mb(self) -> float | None:
        if self.before_mb is None or self.after_mb is None:
            return None
        return round(self.after_mb - self.before_mb, 1)


@dataclass
class MemoryTrace:
    """Every stage measurement taken for one document."""

    stages: list[StageMemory] = field(default_factory=list)

    def record(self, stage: StageMemory) -> None:
        self.stages.append(stage)

    @property
    def peak_mb(self) -> float | None:
        """Largest RSS actually sampled. A lower bound on the true peak."""
        seen = [s.after_mb for s in self.stages if s.after_mb is not None]
        seen += [s.before_mb for s in self.stages if s.before_mb is not None]
        return max(seen) if seen else None

    @property
    def high_water_mb(self) -> float | None:
        """Process high-water mark as of the last stage: the true peak so far."""
        seen = [s.high_water_mb for s in self.stages if s.high_water_mb is not None]
        return max(seen) if seen else None

    def as_dict(self) -> dict:
        return {
            "peak_rss_mb": self.peak_mb,
            "high_water_mb": self.high_water_mb,
            "stages": {
                s.stage: {
                    "before_mb": s.before_mb,
                    "after_mb": s.after_mb,
                    "delta_mb": s.delta_mb,
                    "high_water_mb": s.high_water_mb,
                }
                for s in self.stages
            },
        }


@contextmanager
def measure(stage: str, trace: MemoryTrace | None = None, log: bool = True):
    """
    Record RSS either side of a stage.

        with measure("embed", trace):
            embeddings = embedder.embed(texts)

    The `StageMemory` is yielded so a caller can attach its own counts to the
    surrounding log line.
    """
    entry = StageMemory(stage=stage, before_mb=rss_mb())
    try:
        yield entry
    finally:
        entry.after_mb = rss_mb()
        entry.high_water_mb = high_water_mb()
        if trace is not None:
            trace.record(entry)
        if log and entry.delta_mb is not None:
            logger.info(
                "[memory] %-6s rss %7.1f -> %7.1f MB  (%+.1f MB)",
                entry.stage, entry.before_mb, entry.after_mb, entry.delta_mb,
            )
