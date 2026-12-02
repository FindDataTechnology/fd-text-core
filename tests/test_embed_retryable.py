"""Transient failures must not fail the round; permanent ones must."""
from fd_text_core import embed_worker as w


def test_rate_limit_and_timeout_are_retryable():
    assert w.is_retryable("EmbeddingUnavailable: 嵌入重试耗尽: 嵌入请求 status=429 body={'error': {'message': 'Upstream rate limit exceeded'}}")
    assert w.is_retryable("read timeout")
    assert w.is_retryable("connection reset by peer")
    assert w.is_retryable("upstream status=503")


def test_permanent_failures_are_not_retryable():
    assert not w.is_retryable("嵌入返回 0 条，期望 3 条")
    assert not w.is_retryable("invalid vector dimension 512 != 1024")
    assert not w.is_retryable(None)


def test_requeue_rule_and_classifier_share_one_list():
    # the SQL the requeue uses is generated from the same tuple, so a new hint
    # cannot be added to one path only
    assert w._RETRYABLE_SQL.count("error LIKE %s") == len(w.RETRYABLE_HINTS)


def test_a_rate_limited_round_is_not_a_job_failure():
    """The bug: 9/10 embedded, 1 hit 429 and was requeued, yet the Job went Failed.

    Production 2026-11-08: three consecutive fd-info-ship-spool Jobs red while
    each one embedded 40-50 documents; every failure was 429 and requeued by
    retry_rate_limited(). The loader now fails only on permanent failures, and the
    backlog-age gate (max_backlog_hours) stays the signal for "green but vectors
    missing".
    """
    import re
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "scripts" / "load_news_spool.py").read_text()
    assert "if failed - retryable:" in src, "the loader must discount transient failures"
    assert "if failed:" not in re.sub(r"if failed - retryable:", "", src), \
        "no bare 'if failed:' may remain — that is the false-red path"


# ── request size cap (2026-11-08: one call carried ~2,500 inputs) ─────────────

class _Recorder:
    """Embedder double that records every call's input count."""

    def __init__(self, fail_at: int | None = None):
        self.calls: list[int] = []
        self.fail_at = fail_at

    def embed(self, texts):
        self.calls.append(len(texts))
        if self.fail_at is not None and len(self.calls) == self.fail_at:
            raise RuntimeError("upstream 503")
        n = len(texts)

        class _R:
            vectors = [[float(i)] * 3 for i in range(n)]
        return _R()


def test_batch_embedding_is_sliced_into_small_requests(monkeypatch):
    """A 248-chunk document must not turn one call into a 2,500-input payload."""
    from fd_text_core import embed_worker as w

    monkeypatch.setattr(w, "EMBED_INPUTS_PER_CALL", 96)
    rec = _Recorder()
    texts = [f"t{i}" for i in range(250)]
    vectors = w._embed_all(rec, texts)
    assert len(vectors) == 250, "every input must come back"
    assert rec.calls == [96, 96, 58], rec.calls
    assert max(rec.calls) <= 96


def test_slice_order_is_preserved():
    """Vectors must map back to their own text — the writer zips them by position."""
    from fd_text_core import embed_worker as w

    rec = _Recorder()
    vectors = w._embed_all(rec, ["a", "b", "c"])
    assert [v[0] for v in vectors] == [0.0, 1.0, 2.0]


def test_a_failed_slice_raises_so_the_caller_can_fall_back(monkeypatch):
    """A slice failure must surface, not silently truncate the vector list."""
    from fd_text_core import embed_worker as w

    monkeypatch.setattr(w, "EMBED_INPUTS_PER_CALL", 2)
    rec = _Recorder(fail_at=2)
    try:
        w._embed_all(rec, ["a", "b", "c", "d"])
    except RuntimeError as exc:
        assert "503" in str(exc)
    else:
        raise AssertionError("a failed slice must raise")


def test_self_check_unavailable_is_not_model_drift():
    """An unanswerable probe must be its own error, not a similarity failure.

    Production 2026-11-08: one 503 on the anchor probe aborted whole rounds, so
    rounds embedded ~10 chunks and exited red. "Cannot check" writes nothing and is
    safe to skip; "cosine below floor" must still stop the worker.
    """
    from fd_text_core import embed_worker as w

    assert issubclass(w.SelfCheckUnavailable, RuntimeError)
    src = (__import__("pathlib").Path(__file__).resolve().parents[1]
           / "scripts" / "load_news_spool.py").read_text()
    assert "except embed_worker.SelfCheckUnavailable" in src
    assert "本轮不做" in src


def test_partial_chunk_write_is_completed_on_rerun(monkeypatch):
    """崩溃后重跑必须补齐缺失切块，不能因已有前缀块就整体跳过。

    回归：ensure_chunks 旧实现见任意一块即 return 0。execute 逐块提交，
    SIGKILL/驱逐会留下已提交前缀；reclaim_stale 把任务放回 pending 后，
    旧逻辑让尾块永久缺失（关键词/向量/read_chunks 一起丢正文）。
    """
    from types import SimpleNamespace

    from fd_text_core import embed_worker as w

    chunks = [
        SimpleNamespace(chunk_no=i, chunk_text=f"t{i}", char_start=i, char_end=i + 1, section_path=None)
        for i in range(3)
    ]
    writes = []
    monkeypatch.setattr(w, "get_strategy", lambda d: object())
    monkeypatch.setattr(w, "chunk_text", lambda text, strat: chunks)
    monkeypatch.setattr(w, "verify_lossless", lambda text, cs: (True, ""))
    monkeypatch.setattr(w, "fetch_one", lambda *a, **k: {"n": 1})  # 已提交 1/3 块
    monkeypatch.setattr(w, "execute", lambda sql, params=None: writes.append(params))
    monkeypatch.setattr(w, "_cjk_enabled", lambda d: False)
    monkeypatch.setattr(w, "_tsv_config", lambda d: "simple")

    n = w.ensure_chunks({"id": 7, "domain": "papers"}, "abc")
    assert [p[2] for p in writes] == [0, 1, 2], "重跑必须补齐缺失尾块"
    assert n == len(chunks)


def test_complete_chunks_are_still_skipped(monkeypatch):
    """已写全的文档不重复切/写（保持原幂等语义）。"""
    from fd_text_core import embed_worker as w

    writes = []
    monkeypatch.setattr(w, "get_strategy", lambda d: object())
    monkeypatch.setattr(w, "chunk_text", lambda text, strat: [object(), object()])
    monkeypatch.setattr(w, "fetch_one", lambda *a, **k: {"n": 2})
    monkeypatch.setattr(w, "execute", lambda sql, params=None: writes.append(params))

    assert w.ensure_chunks({"id": 7, "domain": "papers"}, "abc") == 0
    assert writes == []
