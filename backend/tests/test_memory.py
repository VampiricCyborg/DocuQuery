"""
Memory probes for the ingestion path (app.core.memory).

Pure unit tests: no database, no model. The probes read the real process where
that is safe, and are forced into their failure branches with monkeypatch.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import memory
from app.core.memory import MemoryTrace, StageMemory, high_water_mb, measure, rss_mb


# ---------------------------------------------------------------------------
# probes
# ---------------------------------------------------------------------------

class TestProbes:
    def test_rss_reads_this_process(self):
        value = rss_mb()
        assert isinstance(value, float)
        assert value > 0

    def test_high_water_is_at_least_current_rss(self):
        current = rss_mb()
        peak = high_water_mb()
        assert isinstance(peak, float)
        # Both are rounded to 0.1 MB, and RSS can move between the two reads.
        assert peak >= current - 1.0

    def test_probes_return_none_without_psutil(self, monkeypatch):
        monkeypatch.setattr(memory, "_PROCESS", None)
        assert rss_mb() is None
        assert high_water_mb() is None

    def test_probes_return_none_when_the_read_fails(self, monkeypatch):
        broken = MagicMock()
        broken.memory_info.side_effect = OSError("access denied")
        monkeypatch.setattr(memory, "_PROCESS", broken)
        assert rss_mb() is None
        assert high_water_mb() is None

    def test_high_water_prefers_peak_wset(self, monkeypatch):
        proc = MagicMock()
        proc.memory_info.return_value = MagicMock(peak_wset=300 * 1024 * 1024)
        monkeypatch.setattr(memory, "_PROCESS", proc)
        assert high_water_mb() == 300.0

    def test_high_water_falls_back_to_ru_maxrss_in_kilobytes(self, monkeypatch):
        resource = pytest.importorskip("resource")
        proc = MagicMock()
        proc.memory_info.return_value = MagicMock(spec=["rss"])  # no peak_wset
        monkeypatch.setattr(memory, "_PROCESS", proc)
        monkeypatch.setattr(memory.sys, "platform", "linux")
        monkeypatch.setattr(
            resource, "getrusage", lambda _who: MagicMock(ru_maxrss=512 * 1024)
        )
        assert high_water_mb() == 512.0


# ---------------------------------------------------------------------------
# StageMemory / MemoryTrace
# ---------------------------------------------------------------------------

class TestTrace:
    def test_delta(self):
        assert StageMemory("embed", before_mb=100.0, after_mb=160.4).delta_mb == 60.4

    def test_delta_is_none_when_either_side_is_missing(self):
        assert StageMemory("embed", before_mb=None, after_mb=160.0).delta_mb is None
        assert StageMemory("embed", before_mb=100.0, after_mb=None).delta_mb is None

    def test_peak_takes_before_values_too(self):
        # A stage that frees memory: its entry reading is the peak.
        trace = MemoryTrace()
        trace.record(StageMemory("parse", before_mb=100.0, after_mb=180.0))
        trace.record(StageMemory("clean", before_mb=190.0, after_mb=120.0))
        assert trace.peak_mb == 190.0

    def test_empty_trace_has_no_peak(self):
        trace = MemoryTrace()
        assert trace.peak_mb is None
        assert trace.high_water_mb is None

    def test_high_water_is_the_max_across_stages(self):
        trace = MemoryTrace()
        trace.record(StageMemory("parse", high_water_mb=200.0))
        trace.record(StageMemory("embed", high_water_mb=450.0))
        trace.record(StageMemory("store", high_water_mb=None))
        assert trace.high_water_mb == 450.0

    def test_as_dict(self):
        trace = MemoryTrace()
        trace.record(StageMemory("embed", before_mb=100.0, after_mb=150.0, high_water_mb=210.0))
        assert trace.as_dict() == {
            "peak_rss_mb": 150.0,
            "high_water_mb": 210.0,
            "stages": {
                "embed": {
                    "before_mb": 100.0,
                    "after_mb": 150.0,
                    "delta_mb": 50.0,
                    "high_water_mb": 210.0,
                }
            },
        }


# ---------------------------------------------------------------------------
# measure()
# ---------------------------------------------------------------------------

class TestMeasure:
    def test_records_both_sides_into_the_trace(self):
        trace = MemoryTrace()
        with measure("chunk", trace) as entry:
            pass
        assert trace.stages == [entry]
        assert entry.stage == "chunk"
        assert entry.before_mb is not None
        assert entry.after_mb is not None
        assert entry.high_water_mb is not None

    def test_records_the_stage_even_when_it_raises(self):
        trace = MemoryTrace()
        with pytest.raises(RuntimeError, match="corrupt"):
            with measure("parse", trace):
                raise RuntimeError("corrupt")
        assert [s.stage for s in trace.stages] == ["parse"]
        assert trace.stages[0].after_mb is not None

    def test_works_without_a_trace(self):
        with measure("embed") as entry:
            pass
        assert entry.after_mb is not None

    def test_logs_one_line_per_stage(self, caplog):
        with caplog.at_level(logging.INFO, logger="app.core.memory"):
            with measure("embed"):
                pass
        assert len(caplog.records) == 1
        assert "[memory] embed" in caplog.records[0].getMessage()

    def test_log_false_is_silent(self, caplog):
        with caplog.at_level(logging.INFO, logger="app.core.memory"):
            with measure("embed", log=False):
                pass
        assert caplog.records == []

    def test_does_not_log_or_fail_without_psutil(self, monkeypatch, caplog):
        monkeypatch.setattr(memory, "_PROCESS", None)
        trace = MemoryTrace()
        with caplog.at_level(logging.INFO, logger="app.core.memory"):
            with measure("embed", trace) as entry:
                pass
        assert entry.before_mb is None and entry.after_mb is None
        assert entry.delta_mb is None
        assert trace.peak_mb is None
        assert caplog.records == []


# ---------------------------------------------------------------------------
# pipeline wiring
# ---------------------------------------------------------------------------

def _pipeline_patches(**overrides):
    from app.ingestion.parser import ParsedPage

    pages = [ParsedPage(page_number=1, text="Some content " * 20)]
    chunk = MagicMock(text="Some content")
    embedder = MagicMock()
    embedder.embed.return_value = [[0.1] * 384]
    embedder.model_name = "test"

    targets = {
        "parse_document": dict(return_value=pages),
        "clean_pages": dict(return_value=pages),
        "chunk_pages": dict(return_value=[chunk]),
        "get_embedding_service": dict(return_value=embedder),
        "store_chunks": dict(new_callable=AsyncMock),
        "update_document_status": dict(new_callable=AsyncMock),
    }
    for name, kwargs in overrides.items():
        targets[name] = kwargs
    return [patch(f"app.ingestion.pipeline.{name}", **kw) for name, kw in targets.items()]


async def _run(trace, **overrides):
    from contextlib import ExitStack

    from app.ingestion.pipeline import run_ingestion_pipeline

    db = AsyncMock()
    with ExitStack() as stack:
        for p in _pipeline_patches(**overrides):
            stack.enter_context(p)
        await run_ingestion_pipeline("d1", "/fake/path.txt", "f.txt", db, trace=trace)


@pytest.mark.asyncio
async def test_pipeline_measures_every_stage():
    trace = MemoryTrace()
    await _run(trace)
    assert [s.stage for s in trace.stages] == ["parse", "clean", "chunk", "embed", "store"]
    assert trace.peak_mb is not None


@pytest.mark.asyncio
async def test_pipeline_trace_stops_at_the_failing_stage():
    trace = MemoryTrace()
    await _run(trace, parse_document=dict(side_effect=RuntimeError("corrupt")))
    assert [s.stage for s in trace.stages] == ["parse"]


@pytest.mark.asyncio
async def test_pipeline_runs_without_a_trace_argument():
    from contextlib import ExitStack

    from app.ingestion.pipeline import run_ingestion_pipeline

    db = AsyncMock()
    with ExitStack() as stack:
        mocks = [stack.enter_context(p) for p in _pipeline_patches()]
        await run_ingestion_pipeline("d1", "/fake/path.txt", "f.txt", db)
    store_chunks = mocks[4]
    store_chunks.assert_awaited_once()


# ---------------------------------------------------------------------------
# embedding session
# ---------------------------------------------------------------------------

def test_embedding_session_disables_the_cpu_arena(monkeypatch, tmp_path):
    """
    With the arena on, one long batch pins its peak for the life of the process:
    a 216-page PDF left the production image at 1.8 GB RSS. Guard the option.
    """
    ort = pytest.importorskip("onnxruntime")
    tokenizers = pytest.importorskip("tokenizers")
    from app.core.config import get_settings
    from app.ingestion.embeddings import EmbeddingService

    # The real model is gitignored and absent in CI; warm_up() only checks the
    # files exist before handing their paths to the (faked) loaders.
    (tmp_path / "model.onnx").touch()
    (tmp_path / "tokenizer.json").touch()
    monkeypatch.setattr(get_settings(), "embedding_model_dir", str(tmp_path))
    monkeypatch.setattr(tokenizers, "Tokenizer", MagicMock())

    captured = {}

    class FakeSession:
        def __init__(self, path, sess_options=None, providers=None):
            captured["options"] = sess_options

        def get_inputs(self):
            return []

    monkeypatch.setattr(ort, "InferenceSession", FakeSession)
    monkeypatch.setattr(EmbeddingService, "_instance", None)
    monkeypatch.setattr(EmbeddingService, "_session", None)
    monkeypatch.setattr(EmbeddingService, "_tokenizer", None)

    svc = EmbeddingService()
    try:
        svc.warm_up()
    finally:
        # warm_up() set these on the instance; drop it so no later test
        # inherits a fake session through the singleton.
        EmbeddingService._instance = None

    assert captured["options"].enable_cpu_mem_arena is False
