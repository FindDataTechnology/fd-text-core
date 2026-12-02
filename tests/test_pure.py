"""不依赖外部服务的单元层：切块不变量、冷存格式、provenance、facet 与 RRF。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fd_text_core.chunking import SlidingWindow, chunk_text, verify_lossless
from fd_text_core.coldstore import BlockFormatError, decode_block, encode_block
from fd_text_core.provenance import Provenance, require_triplet
from fd_text_core.querylib import FacetError, _validate_facets, rrf_fuse
from fd_text_core.verticals.registry import get, list_verticals


@pytest.mark.parametrize(
    "text",
    [
        "第一节内容。这是验证句子，长度足够触发切块。" * 40,
        "Transformer attention improves sequence modeling. " * 30,
        "x" * 5000,
        "短。",
        "x",
    ],
)
def test_lossless_invariant(text):
    chunks = chunk_text(text, SlidingWindow(target=200, max_size=400))
    ok, detail = verify_lossless(text, chunks)
    assert ok, detail


def test_lossless_detects_missing_chunk():
    text = "第一节内容。这是验证句子。" * 20
    chunks = chunk_text(text, SlidingWindow(target=100, max_size=200))
    chunks.pop(1)
    ok, _ = verify_lossless(text, chunks)
    assert not ok


def test_lossless_detects_text_corruption():
    text = "abcd。" * 50
    chunks = chunk_text(text, SlidingWindow(target=100, max_size=200))
    chunks[0].chunk_text = chunks[0].chunk_text[:-2]
    ok, _ = verify_lossless(text, chunks)
    assert not ok


def test_coldstore_roundtrip_and_rejects_bad_block():
    text = "冷存往返验证。" * 500
    assert decode_block(encode_block(text)) == text
    blob = encode_block("x")
    with pytest.raises(BlockFormatError):
        decode_block(b"XX" + blob[2:])
    with pytest.raises(BlockFormatError):
        decode_block(b"tiny")
    with pytest.raises(BlockFormatError):
        decode_block(blob[:12] + bytes([2]) + blob[13:])


def test_coldstore_default_read_is_not_truncated():
    """回归守门：冷存读取默认必须返回全文，不得截断。

    缺陷史（2026-10-13 实测）：decode_block 默认 max_chars=200_000 曾与摄取侧
    阈值 cold_store_min_chars=200_000 撞成同一个数，导致凡正文 ≥ 阈值的文档
    「存全文、读回只剩前 20 万字符」——超出部分永久不进入切块与索引。
    实测受害：doc 31（索福克勒斯三部曲）冷存 243,485 字符，索引只覆盖
    200,000，17.9% 正文从未被检索到。本用例把「默认不截断」钉死。
    """
    long_text = "长文" * 120_000  # 24 万字符 > 摄取阈值 20 万
    assert len(long_text) > 200_000
    blob = encode_block(long_text)
    assert decode_block(blob) == long_text, "默认读取被截断——冷存职责是无损保存"
    # 截断仍可用，但必须由调用方显式要求
    assert len(decode_block(blob, max_chars=200_000)) == 200_000


def test_provenance_triplet_required():
    p = Provenance.now("arxiv", "2601.00001")
    assert require_triplet(p)["stable_id"] == "2601.00001"
    with pytest.raises(ValueError, match="as_of"):
        require_triplet({"source": "arxiv", "stable_id": "1"})


def test_facet_validation():
    assert _validate_facets("papers", {"cat": "q-fin"}) == {"cat": ["q-fin"]}
    with pytest.raises(FacetError):
        _validate_facets("papers", {"nosuch": "x"})
    with pytest.raises(FacetError):
        _validate_facets("papers", {"cat": "astro-ph"})
    with pytest.raises(FacetError):
        _validate_facets("papers", {"a;drop": "1"})


def test_rrf_fusion_merges_channels():
    a = [{"id": 1, "by": "keyword"}, {"id": 2, "by": "keyword"}]
    b = [{"id": 1, "by": "vector"}, {"id": 3, "by": "vector"}]
    fused = rrf_fuse([a, b])
    ids = [r["id"] for r in fused]
    assert ids[0] == 1  # 双通道命中者排前
    top = fused[0]
    assert set(top["matched_by"]) == {"keyword", "vector"}
    assert 3 in ids and 2 in ids


def test_verticals_registered():
    names = list_verticals()
    assert "papers" in names and "screenplay" in names
    assert get("papers").tsv_config == "simple"


def test_screenplay_vertical_uses_own_strategy():
    # 不同垂域可有不同切块参数，但共用同一不变量
    text = "场景一 内景 日。角色甲：台词若干。" * 60
    chunks = chunk_text(text, get("screenplay").strategy)
    ok, detail = verify_lossless(text, chunks)
    assert ok, detail


def test_short_document_stores_content_and_blocks_decompose():
    """回归：阈值以下文档正文须存入 content 列并可被切块
    （缺陷实录：4 部剧本曾因正文无归处而 3 部失败）。
    """
    from fd_text_core.ingest import COLD_STORE_MIN_CHARS, Doc

    short = "短篇正文，长度远低于冷存阈值。" * 3
    assert len(short) < COLD_STORE_MIN_CHARS
    d = Doc(domain="papers", source="s", source_id="short1", title="t", content=short)
    # 不传 cold_block_key：修复前会写出「无正文」文档
    assert d.cold_block_key is None
    chunks = chunk_text(short, SlidingWindow(target=80, max_size=120))
    assert chunks, "短文档必须能切块"
    ok, detail = verify_lossless(short, chunks)
    assert ok, detail


def test_empty_both_paths_is_rejected_by_doc_validation():
    """content 与 cold_block_key 不得同时为空——入口须拒绝。"""
    import inspect

    from fd_text_core import ingest

    # 归处判定在 2026-11-08 的批量化里搬进了 _placement（逐条与批量共用同一份判定）
    src = inspect.getsource(ingest._placement)
    assert "正文无归处" in src, "摄取入口应校验正文归处并明确报错"

    # 行为断言：空串 content 不是 None，若不拦会被静默当成合法正文入库，
    # 随后 embed worker「无正文可用」永久失败——须在入口按契约拒绝。
    import pytest

    from fd_text_core.ingest import Doc, _placement

    with pytest.raises(ValueError, match="正文无归处"):
        _placement(Doc(domain="papers", source="s", source_id="empty", title="t", content=""))


def test_doc_strips_nul_bytes_from_content_title_and_metadata():
    """回归：正文里的 NUL 必须于入口清除。

    实录（2026-11-08）：fd-info-ship-spool 连续 13 天每 5 分钟失败，原因是一条
    `psycopg.DataError: PostgreSQL text fields cannot contain NUL (0x00) bytes`——
    5000 条待入库被 13 条脏数据整体拖死。脏数据落盘形如 JSON 转义 `\\u0000`
    （6 个 ASCII 字符，原始字节里根本没有 0x00），`json.loads` 之后才是真 NUL。
    因此这里同时断言「原始字节无损、解码后有 NUL」这一前提，避免测试自身造错场景。
    """
    import hashlib
    import json

    from fd_text_core.ingest import Doc

    dirty_content = "正文左\u0000右"
    # 前提：JSON 里是转义串，字节里没有 0x00（正是它躲过字节级扫描的原因）
    payload = json.dumps({"content": dirty_content}, ensure_ascii=False)
    assert b"\x00" not in payload.encode("utf-8")
    assert json.loads(payload)["content"] == dirty_content, "解码后才出现 NUL"

    d = Doc(
        domain="news",
        source="_t_nul",
        source_id="nul1",
        title="标\u0000题",
        content=dirty_content,
        metadata={"entities": ["A\u0000B"], "raw_title": "t\u0000t", "\u0000k": "v"},
    )

    assert "\x00" not in d.content and d.content == "正文左右"
    assert "\x00" not in (d.title or "") and d.title == "标题"
    assert "\x00" not in json.dumps(d.metadata), "metadata 里也不许残留（jsonb 同样拒收）"
    assert d.metadata["entities"] == ["AB"]
    assert "k" in d.metadata, "dict 的键也要清洗"
    # 清洗在 content_hash 之前：脏数据反复摄取应得到同一哈希（否则每轮都判为新版）
    assert d.content_hash == hashlib.sha256("正文左右".encode()).hexdigest()


def test_doc_leaves_clean_text_untouched_and_silent(caplog):
    """干净文档不得被改动，也不得刷警告（否则日志里全是噪音）。"""
    import logging

    from fd_text_core.ingest import Doc

    with caplog.at_level(logging.WARNING, logger="fd_text_core.ingest"):
        d = Doc(domain="news", source="_t_clean", source_id="c1",
                title="题", content="正文", metadata={"lang": "zh"})
    assert (d.title, d.content, d.metadata) == ("题", "正文", {"lang": "zh"})
    assert not [r for r in caplog.records if "NUL" in r.getMessage()]


def test_dedup_query_pins_current_status():
    """回归：去重查询必须只看 `status='current'` 的那一行。

    实录（2026-11-08，fd-info-ship-spool 追赶期）：
      `psycopg.errors.UniqueViolation: … uq_document_current_only`
      `DETAIL: Key (domain, source, source_id)=(news, cninfo, 1225615052) already exists.`
    生产库上对同一 key 直查取证（只读）：
      · 不带 status 的查询 → id 27884 **superseded**（h=7f8a52cf0537）
      · 带 status='current' → id 28423 current（h=5642894e63ec）
    即引擎拿**已退役行的哈希**比对 → 判为"新版" → 把「退役」打在死行上（no-op）
    → 盲插新 current → 撞部分唯一索引。取到哪一行取决于堆上物理行序，属运气。

    为什么不用 DB 用例锁这条：行序由 PG 物理布局决定，本机造不出生产那个布局
    （试过"先插 superseded 再插 current"的最坏序，新旧实现都绿——那样的用例是自证）。
    所以这里守的是**查询形状**：去重查询必须带 status 谓词。

    2026-11-08 批量化后去重有两条路径（`_load_one` 逐条、`_load_batch` 成批），
    两条都必须钉，漏一条就等于留了同一个洞。
    """
    import inspect

    from fd_text_core import ingest

    for fn in (ingest._load_one, ingest._load_batch):
        src = inspect.getsource(fn)
        assert "status=%s" in src, f"{fn.__name__} 的去重查询必须钉 status"
        assert "CURRENT" in src, f"{fn.__name__} 的 status 谓词应绑定 CURRENT 常量"


class TestEmbedderDimensions:
    """MRL 截断维度是显式契约（text-embedding-upgrade-8b）：8B 原生 4096 维
    超出 pgvector HNSW 的 2000 维上限，必须请求 dimensions=1024。"""

    def _embedder(self, **kw):
        from fd_text_core.embedding import Embedder

        calls = []

        def fake_post(url, payload, headers, timeout):
            calls.append(payload)
            return 200, {"data": [{"index": 0, "embedding": [0.1] * 4}]}

        e = Embedder("https://x/v1", "k", "Qwen/Qwen3-Embedding-8B",
                     post=fake_post, sleep=lambda s: None, **kw)
        return e, calls

    def test_dimensions_goes_into_request_body(self):
        e, calls = self._embedder(dimensions=1024)
        e.embed(["hello"])
        assert calls[0]["dimensions"] == 1024

    def test_no_dimensions_key_when_unset(self):
        e, calls = self._embedder()
        e.embed(["hello"])
        assert "dimensions" not in calls[0]

    def test_default_model_is_8b(self):
        from fd_text_core.config import Settings

        assert Settings.__dataclass_fields__["embedding_model"].default == "Qwen/Qwen3-Embedding-8B"


class TestVerticalLoading:
    """回归：垂域模块必须被显式导入，否则 replace() 从不执行、引擎静默用兜底配置。

    实测事故（2026-10-11）：screenplay 的 cjk=True 从未生效，中文关键词检索
    0 命中——根因就是没有任何地方 import 垂域模块。
    """

    def test_builtin_verticals_loaded_and_authoritative(self):
        from fd_text_core.verticals.registry import get, list_verticals, load_verticals

        load_verticals()
        assert set(list_verticals()) >= {"papers", "screenplay"}
        # 垂域目录的权威配置须胜出（不是 bootstrap 兜底）
        assert get("screenplay").cjk is True
        assert get("papers").cjk is False

    def test_load_verticals_idempotent(self):
        from fd_text_core.verticals.registry import load_verticals

        a = load_verticals()
        b = load_verticals()
        assert a == b

    def test_cjk_toggle_reaches_query_layer(self):
        from fd_text_core.querylib import _cjk_enabled
        from fd_text_core.verticals.registry import load_verticals

        load_verticals()
        assert _cjk_enabled("screenplay") is True
        assert _cjk_enabled("papers") is False
        assert _cjk_enabled("nonexistent") is False


class TestPresets:
    """预设=声明式参数封装，不得成为绕过 facet 校验/新增检索路径的后门。"""

    def _load(self):
        from fd_text_core.verticals.registry import load_verticals

        load_verticals()

    def test_screenplay_has_four_presets(self):
        self._load()
        from fd_text_core.presets import list_presets

        names = {p["name"] for p in list_presets("screenplay")}
        assert names == {"structure", "character", "scene", "similar"}

    def test_papers_has_four_presets(self):
        # 四件配置的第四件在 papers 域同样落地（此前只有 screenplay 有）
        self._load()
        from fd_text_core.presets import list_presets

        names = {p["name"] for p in list_presets("papers")}
        assert names == {"survey", "method", "similar", "recent"}

    def test_unknown_preset_rejected_with_available_list(self):
        self._load()
        from fd_text_core.presets import PresetError, run_preset

        try:
            run_preset("screenplay", "nope", "x")
            raise AssertionError("应拒绝未知预设")
        except PresetError as exc:
            assert "nope" in str(exc) and "structure" in str(exc)

    def test_no_preset_vertical_returns_empty_list(self):
        """无预设垂域如实返回空集（两个内置域现均有预设 → 用临时注册域验证契约）。"""
        self._load()
        from fd_text_core.chunking import SlidingWindow
        from fd_text_core.presets import list_presets
        from fd_text_core.verticals import registry as R

        name = "_test_nopresets"
        fresh = R.Vertical(name=name, strategy=SlidingWindow(target=500, max_size=800), facets={})
        R._REGISTRY[name] = fresh  # 直插注册表：本测试只为覆盖「无预设」契约
        try:
            assert list_presets(name) == []
        finally:
            R._REGISTRY.pop(name, None)

    def test_query_template_renders_name(self):
        from fd_text_core.presets import Preset

        p = Preset(name="character", description="", query_template="{name}")
        assert p.render_query("", {"name": "竇娥"}) == "竇娥"

    def test_query_template_unknown_placeholder_kept(self):
        from fd_text_core.presets import Preset

        p = Preset(name="x", description="", query_template="{name} {unknown}")
        assert p.render_query("", {"name": "A"}) == "A {unknown}"

    def test_no_template_passes_query_through(self):
        from fd_text_core.presets import Preset

        p = Preset(name="x", description="")
        assert p.render_query("原始查询", {}) == "原始查询"

    def test_merge_caller_overrides_and_facets_merge_per_key(self):
        from fd_text_core.presets import Preset, _merge_params

        p = Preset(name="x", description="", params={"facets": {"tradition": "chinese-classic"}, "limit": 10})
        m = _merge_params(p, {"limit": 50, "facets": {"language": "zh"}})
        assert m["limit"] == 50
        assert m["facets"] == {"tradition": "chinese-classic", "language": "zh"}

    def test_manifest_shape(self):
        self._load()
        from fd_text_core.presets import presets_manifest

        man = presets_manifest("screenplay")
        assert man["schema"] == "facet-preset-suite/v1"
        assert len(man["presets"]) == 4

    def test_preset_still_validates_facets(self):
        """预设不得绕过词表校验：非法 facet 经预设调用仍须被拒。"""
        self._load()
        from fd_text_core.presets import run_preset
        from fd_text_core.querylib import FacetError

        try:
            run_preset("screenplay", "structure", "x", facets={"tradition": "nope"})
            raise AssertionError("预设不应绕过 facet 校验")
        except FacetError:
            pass

    def test_committed_manifest_payload_matches_code(self):
        """落盘的 manifest 与代码里的预置必须逐条相同（2026-11-15 审计补）。

        `presets_manifest()` 此前**只有测试在调**，而 `deploy/presets/` 下那份是
        手工维护的 ⇒ 谁在代码里加/改预置，给市场看的那份就静默落后。这里钉的是
        **载荷**：信封键（visibility/commercial_ready/…）由市场侧手写，归
        `MARKET_ENVELOPE`，不由生成器造。
        """
        self._load()
        import json
        from pathlib import Path

        from fd_text_core.presets import MARKET_ENVELOPE, presets_manifest

        path = Path(__file__).resolve().parents[1] / "deploy" / "presets" / "screenplay-presets.json"
        disk = json.loads(path.read_text(encoding="utf-8"))
        code = presets_manifest("screenplay")
        assert disk["schema"] == code["schema"]
        assert disk["presets"] == code["presets"], "落盘预置与代码不一致：跑 python -m fd_text_core.presets screenplay <path> --write"
        # 信封键只许是已知那几个，防止有人往这份文件里塞生成器管不到又不登记的字段
        assert set(disk) - set(code) <= set(MARKET_ENVELOPE), sorted(set(disk) - set(code) - set(MARKET_ENVELOPE))

    def test_character_preset_documents_the_callable_shape(self):
        """`character` 的说明必须写出可调用的形状（2026-11-15 生产实测补）。

        工具契约里 `query` 是必填（4 个垂域的 `*_search` 被 `test_kg_tools.py` 的冻结
        快照钉着 `required:[query]`），而本预置的模板是 `{name}` —— 现场实测：只传
        `name` 会被参数校验拒（`Missing required argument: query`），说明里若不写
        「query 传空串」，调用方照着文档做必然失败。这里把**形状**钉住：
        模板替换只认 name，query 的内容不参与检索。
        """
        self._load()
        from fd_text_core.verticals.registry import get

        p = get("screenplay").presets["character"]
        assert p.query_template == "{name}"
        assert p.render_query("", {"name": "Hamlet"}) == "Hamlet"
        assert p.render_query("任意文字", {"name": "竇娥"}) == "竇娥"
        assert "空串" in p.description, "说明没写 query 可传空串 ⇒ 照文档调用会被参数校验拒"

    def test_merge_manifest_keeps_envelope_and_refreshes_payload(self):
        """merge 只接管代码该拥有的键；市场信封原样带过，陈旧预置被刷掉。"""
        self._load()
        from fd_text_core.presets import merge_manifest, presets_manifest

        stale = {
            "schema": "facet-preset-suite/v1",
            "id": "text-screenplay-presets",
            "brand_name": "旧品牌名",
            "description": "旧的描述",
            "mcp_servers": ["fd-text-core"],
            "presets": [{"name": "gone", "description": "已从代码里删掉的预置",
                         "params": {}, "query_template": None}],
            "visibility": "public",
            "commercial_ready": False,
            "commercial_blockers": ["未注册公网 gateway"],
            "tags": ["剧本"],
        }
        merged = merge_manifest("screenplay", stale)
        code = presets_manifest("screenplay")
        assert merged["presets"] == code["presets"]            # 载荷归代码
        assert merged["brand_name"] == code["brand_name"]      # 品牌名归代码
        assert "gone" not in [p["name"] for p in merged["presets"]]
        for k in ("visibility", "commercial_ready", "commercial_blockers", "tags"):
            assert merged[k] == stale[k], k                    # 信封原样带过



# ---------- 融合权重（change fusion-weight-vector-tilt） ----------

def test_rrf_weights_none_equals_explicit_ones():
    """weights=None 与显式 [1.0,1.0] 逐位等价——默认语义不因加参而变。"""
    a = [{"id": 1, "by": "keyword"}, {"id": 2, "by": "keyword"}]
    b = [{"id": 2, "by": "vector"}, {"id": 3, "by": "vector"}]
    base = rrf_fuse([a, b])
    same = rrf_fuse([a, b], weights=[1.0, 1.0])
    assert [r["id"] for r in base] == [r["id"] for r in same]
    assert [r["rrf"] for r in base] == [r["rrf"] for r in same]


def test_rrf_vector_weight_promotes_vector_only_candidate():
    """提高向量侧权重使「仅向量命中且位次高」的候选前移——权重的机制本身。

    构造：id=1 仅关键词第 1；id=2 仅向量第 1。均匀权重下两者 rrf 相同、
    按 id 决胜（1 在前）；向量侧加权后 id=2 应前移。
    """
    a = [{"id": 1, "by": "keyword"}]
    b = [{"id": 2, "by": "vector"}]
    even = [r["id"] for r in rrf_fuse([a, b])]
    assert even[0] == 1
    tilted = [r["id"] for r in rrf_fuse([a, b], weights=[1.0, 2.0])]
    assert tilted[0] == 2


def test_rrf_weights_length_mismatch_raises():
    """权重与通道数不匹配即报错——不静默忽略（配置错误要能被看见）。"""
    import pytest as _pytest
    a = [{"id": 1, "by": "keyword"}]
    with _pytest.raises(ValueError, match="weights 长度"):
        rrf_fuse([a], weights=[1.0, 2.0])


def test_config_fingerprint_includes_weights(monkeypatch):
    """改融合权重必须改指纹——否则「同一指纹下指标变了」无法归因。"""
    from fd_text_core.eval.runner import compute_config_fingerprint

    monkeypatch.delenv("FDTEXT_RRF_W_VEC", raising=False)
    fp_default = compute_config_fingerprint("gov")
    monkeypatch.setenv("FDTEXT_RRF_W_VEC", "4.0")
    fp_changed = compute_config_fingerprint("gov")
    assert fp_default != fp_changed


def test_tsv_config_falls_back_for_unregistered_domain(monkeypatch):
    """未注册垂域不得抛 KeyError——读写两侧必须同构兜底。

    回归对象：`querylib._tsv_config` 曾直接 `get_vertical(domain).tsv_config`，
    垂域未注册即抛 KeyError，把质量门 `--eval-all` 打崩（该枚举按标注集目录
    进行，不看注册表）。`embed_worker._tsv_config` 早有兜底，这是两侧分裂。
    """
    from fd_text_core.querylib import _tsv_config

    monkeypatch.delenv("FDTEXT_TSV_CONFIG", raising=False)
    assert _tsv_config("no-such-vertical") == "simple"
    monkeypatch.setenv("FDTEXT_TSV_CONFIG", "zhparser")
    assert _tsv_config("no-such-vertical") == "zhparser"
    # 已注册垂域仍取垂域配置，不被环境变量覆盖
    assert _tsv_config("papers") == "simple"


def test_builtin_verticals_have_no_runtime_switch():
    """工具面由注册表单一真源决定：内置域一律注册，不设环境开关。

    回归对象：`FDTEXT_ENABLE_GOV` 曾让同一份代码在不同部署环境产生不同
    tools/list，使 manifest 与实况静默不一致（change fix-text-core-gov-surface D1）。
    """
    assert {"papers", "screenplay", "gov"} <= set(list_verticals())


def test_eval_all_partitions_labeled_domains_by_registry():
    """有标注集但垂域未注册 → 归入「未注册」，不进跑分路径。

    回归对象：`--eval-all` 只按磁盘目录枚举，未注册域会被送进跑分并在
    `_tsv_config` 抛 KeyError 使门崩溃（退出码 1）。这里断言切分口径本身，
    不依赖数据库与嵌入通道。
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    from conformance_gate import partition_labeled_by_registry

    runnable, unregistered = partition_labeled_by_registry(
        ["gov", "papers", "screenplay"], ["papers", "screenplay"]
    )
    assert runnable == ["papers", "screenplay"]
    assert unregistered == ["gov"]

    # 全部已注册时差集为空，全部可跑
    runnable, unregistered = partition_labeled_by_registry(
        ["papers", "screenplay"], ["papers", "screenplay", "gov"]
    )
    assert runnable == ["papers", "screenplay"] and unregistered == []

    # 空标注集不产生任何域
    assert partition_labeled_by_registry([], ["papers"]) == ([], [])


def test_spool_rows_strip_html_at_ingest_boundary():
    """回归：spool 里的原始 HTML 必须在摄取边界转成正文（2026-11-08 实录）。

    cn-gov 的 spool 46 条 **100% 含 HTML**（上游 fetch_detail 返回 html_content），
    入库后 1275 个 gov 切片里 88% 是标记，政务检索只能捞出标记、向量化纯烧钱。
    本用例走真解析器（纯标准库，无外部依赖），断言标签被去掉、正文关键字保留。
    """
    import sys
    from pathlib import Path as _Path

    sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "scripts"))
    from load_news_spool import _strip_html_to_text

    html = (
        "<html><body>"
        '<div class="social-icon-wrapper"><a href="#"><img src="weibo.png"></a></div>'
        '<div id="content1"><p>各省、自治区、直辖市生态环境厅（局）：</p>'
        "<p>为加强监督管理，现就有关事项通知如下。</p>"
        "<p>一、检查范围。本次检查覆盖重点排污单位。</p></div>"
        "</body></html>"
    )
    body = _strip_html_to_text("cn-gov", html)
    assert body, "解析器可用时必须拿到正文"
    assert "重点排污单位" in body, "正文关键字必须保留"
    assert "social-icon" not in body and "weibo" not in body, "页脚/分享按钮必须被过滤"
    assert body.count("<") == 0, f"不应残留标签：{body[:80]}"

    # 干净正文原样返回（不去折腾非 HTML 内容）
    assert _strip_html_to_text("cninfo", "纯文本正文，无标签。") == "纯文本正文，无标签。"

    # 解析不出正文时返回空串 → 调用方按"缺正文"跳过，不落脏数据
    assert _strip_html_to_text("cn-gov", "<div></div>") == ""


def test_skip_source_types_parsing_and_default():
    """停向量化的开关语义：空=全嵌；给了名单才跳过；名单按逗号切并去空。"""
    import importlib
    import os

    from fd_text_core import embed_worker

    # 默认（本仓测试环境没设该变量）= 空集合 => 不跳过任何来源
    if "FDTEXT_EMBED_SKIP_SOURCE_TYPES" not in os.environ:
        assert embed_worker.SKIP_SOURCE_TYPES == frozenset()

    os.environ["FDTEXT_EMBED_SKIP_SOURCE_TYPES"] = " announcement , ,ministry "
    try:
        m = importlib.reload(embed_worker)
        assert m.SKIP_SOURCE_TYPES == frozenset({"announcement", "ministry"})
    finally:
        os.environ.pop("FDTEXT_EMBED_SKIP_SOURCE_TYPES", None)
        importlib.reload(embed_worker)



def test_papers_cat_facet_uses_array_overlap():
    """类目 facet 必须走数组包含：键名错位会让按类目过滤恒空。

    2026-11-13 生产实测：`metadata->>'cat'` 对这 60 篇全为 NULL（真键是
    `categories`），于是 `cat=cs.CL` 返回 0 篇、而语料里确有 4 篇 cs.CL。
    空集被读成"没有这类论文"比报错更坏，所以把翻译后的 SQL 与参数都钉住。
    """
    from fd_text_core.querylib import _filters_sql

    where, params = _filters_sql("papers", {"cat": ["cs.CL"]}, None)
    assert "?|" in where, f"应使用数组包含，实际 SQL: {where!r}"
    assert "->>" not in where, f"等值匹配会把数组比成字符串，实际: {where!r}"
    assert params == ["categories", ["cs.CL"]], params


def test_facet_without_mapping_stays_equality():
    """没有声明的垂域保持原语义（同名键、等值）——引擎不写死任何特例。"""
    from fd_text_core.querylib import _filters_sql

    where, params = _filters_sql("screenplay", {"period": ["modern"]}, None)
    assert "->>" in where and "?|" not in where, where
    assert params == ["period", ["modern"]]

    where, params = _filters_sql("papers", {"has_fulltext": ["true"]}, None)
    assert "?|" not in where, where
    assert params == ["has_fulltext", ["true"]]


def test_every_declared_facet_resolves_to_a_storage_path():
    """词表里的每个 facet 键都要能落到一个真实存储键上（同名或声明映射）。

    挡的是"词表加了个键但没人写这个键"——那会让过滤静默变空。真实命中由
    test_papers_cat_facet_uses_array_overlap 与生产谓词复验各自负责。
    """
    from fd_text_core.verticals import registry

    for domain in ("papers", "gov", "screenplay", "news"):
        v = registry.get(domain)
        for key in v.facets:
            meta_key, mode = (v.facet_paths or {}).get(key, (key, "eq"))
            assert meta_key and mode in {"eq", "overlap", "column"}, (domain, key, meta_key, mode)


def test_papers_cat_vocabulary_covers_the_measured_corpus():
    """词表要覆盖语料实际出现的类目，否则 cs.CV 这种一查就被拒。

    2026-11-13 实测 60 篇、43 个类目，而旧词表只有 8 个。这条不查数据库
    （单测不连库），只钉住"已知出现过的类目必须在词表里"这一小撮样本；
    全量覆盖由 docstring 里的刷新命令与语料扩容时的复核负责。
    """
    from fd_text_core.verticals import registry

    cats = registry.get("papers").facets["cat"]
    seen = {"cs.LG", "math.NA", "cs.NA", "cs.AI", "cs.CV", "stat.ML", "cs.CL",
            "q-fin.CP", "q-fin.EC", "econ.GN", "quant-ph", "eess.IV", "math.PR"}
    missing = seen - cats
    assert not missing, f"词表缺实测出现过的类目: {sorted(missing)}"


def test_papers_origin_facet_reads_the_column_not_metadata():
    """origin 的取值在**表列**上，metadata 里没有这个键。

    2026-11-13 生产实测：`metadata->>'origin'` = crawl 得 0 篇，而 `origin` 列
    = crawl 得 60 篇 —— 按 origin facet 过滤恒空。这与 cat 是同一族的两个变体
    （一个是数组键、一个是列），所以映射方式要能声明。
    """
    from fd_text_core.querylib import _filters_sql

    where, params = _filters_sql("papers", {"origin": ["crawl"]}, None)
    assert "d.origin = ANY(%s)" in where, f"应直接过滤表列，实际: {where!r}"
    assert "metadata" not in where, f"metadata 里没有 origin 键，不能走 JSONB: {where!r}"
    assert params == [["crawl"]], params


def test_column_mode_rejects_unsafe_names():
    """列名无法参数化，必须过白名单——否则 facet 名就是注入面。"""
    from fd_text_core.querylib import FacetError, _filters_sql

    class FakeVertical:
        facets = {"odd": frozenset({"x"})}
        facet_paths = {"odd": ("origin; drop table corpus_documents", "column")}

    import fd_text_core.querylib as q

    orig = q.get_vertical
    q.get_vertical = lambda domain: FakeVertical()
    try:
        import pytest
        with pytest.raises(FacetError, match="非法列名"):
            _filters_sql("papers", {"odd": ["x"]}, None)
    finally:
        q.get_vertical = orig


def test_cold_store_key_does_not_alias_versions(monkeypatch):
    """冷存对象键须按正文内容寻址：同 source_id 不同版本不得共键（否则旧版正文被覆盖）。"""
    import fd_text_core.coldstore as cold
    monkeypatch.setattr(cold, "put_block",
                        lambda domain, suffix, text: (f"{domain}/blocks/{suffix}", len(text)))
    from fd_text_core.ingest import Doc, _placement, COLD_STORE_MIN_CHARS

    def mk(body):
        return Doc(domain="papers", source="s", source_id="same", title="t",
                   content=body * (COLD_STORE_MIN_CHARS + 1))

    k1 = _placement(mk("A"))[0]
    k2 = _placement(mk("B"))[0]
    assert k1 and k2 and k1 != k2


def test_sliding_window_closes_when_target_reached():
    """target 分支须按「当前句末 e」判定收口（与 max_size 分支对称），不得慢一句。"""
    text = "12345。" * 5  # 每句 6 字
    chunks = chunk_text(text, SlidingWindow(target=10, max_size=100))
    assert chunks[0].char_end == 12  # 2 句(12字)已达标；慢一句的旧实现给 18


def test_pool_creation_failure_does_not_cache_a_closed_pool(monkeypatch):
    """建池失败不得把已关闭的池留在缓存里。

    回归：get_pool 先赋值 _pool 再 open(wait=True)；open 失败会把池关掉并
    抛 UpstreamUnavailable，但缓存仍是这个已关池 → 后续每次调用拿到
    PoolClosed（不是 UpstreamUnavailable），PG 恢复后也不重建。
    """
    from types import SimpleNamespace

    from fd_text_core import db

    class _BrokenPool:
        def __init__(self, *a, **k):
            pass

        def open(self, wait=True, timeout=10):
            raise RuntimeError("boom")

        def close(self):
            pass

    monkeypatch.setattr(db, "ConnectionPool", _BrokenPool)
    db.reset_pool()
    try:
        for _ in range(2):  # 两次都必须重建并显式报上游不可用
            with pytest.raises(db.UpstreamUnavailable):
                db.get_pool(settings=SimpleNamespace(database_url="postgresql://x"))
    finally:
        db.reset_pool()


def test_embedder_retries_transient_5xx_outside_the_short_list():
    """任何 5xx 都按瞬时故障重试（docstring: 429/5xx/超时）。

    回归：可重试判定是四元素白名单，Cloudflare 520/522/524 等真实瞬时
    5xx 被当确定错误立即失败，向量通道无谓降级。
    """
    from fd_text_core.embedding import Embedder

    calls: list[int] = []

    def post(url, payload, headers, timeout):
        calls.append(1)
        if len(calls) == 1:
            return 522, {"error": "origin down"}
        return 200, {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]}

    e = Embedder("https://x/v1", "k", "m", post=post, sleep=lambda s: None)
    r = e.embed(["hello"])
    assert len(calls) == 2, "5xx 必须退避重试"
    assert r.vectors[0] == [0.1, 0.2, 0.3, 0.4]


def test_doc_strips_nul_from_identity_columns():
    """身份列同样是 TEXT NOT NULL：NUL 必须在统一入口清掉，且清后判空。

    回归：__post_init__ 只清 content/title/metadata，domain/source/source_id
    的 NUL 会随 psycopg text 参数炸掉整批；先判空后清洗还会让 NUL-only id 通过。
    """
    from fd_text_core.ingest import Doc

    d = Doc(domain="news", source="s\x00rc", source_id="i\x00d", title="t", content="正文")
    assert (d.domain, d.source, d.source_id) == ("news", "src", "id")
    with pytest.raises(ValueError, match="不可为空"):
        Doc(domain="news", source="news-rss", source_id="\x00", title=None, content="x")
