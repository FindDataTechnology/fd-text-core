"""KG 车道查询工具族的挂载层（kg-lane-delivery-v1 D4）。

只做转发与契约适配，查询逻辑零新写——全部转发 `kg_lane/query.py` 的既有
查询面（search_facts / walk / 时点过滤 / related / citing / overruled_by）。六件适配：

1. **group_id 路由**：`domain` 参数 -> 垂域 KG 配置声明的图名
   （`kg_lane/config.py` 注册表 + `kg_lane/verticals/*.kg.json`）。
   「每次后端调用显式带 group_id」的纪律由 KGLaneQuery 维持，挂载层只选图名。
2. **provenance 契约**：每条事实补 `source`/`stable_id`/`as_of` 三元组
   （对齐 `provenance.py` 引擎契约）+ `valid_at`/`invalid_at` 时效标注。
   三元组从图内 episode 节点解析（name=episode_id 是稳定标识、created_at
   是索引时点）；解析不出的事实不伪造溯源，进 `degraded` 如实披露。
3. **图缺失显式报错**：FalkorDB 对不存在的图名不报错只返空集——转发前
   先 `graph_ready()` 验图，缺失时返回结构化错误（NOT_FOUND + 缺失依赖
   说明），绝不返回空集冒充「无事实」。

不设运行时开关：KG 工具族随服务常驻 tools/list（工具面单一真源原则，
同 verticals/registry 的设计）；图库未配置/不可达时工具如实报
UPSTREAM_UNAVAILABLE，而不是从工具面上消失。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

KG_DOMAINS_HINT = "已配置垂域图见 fd_text_core/kg_lane/verticals/*.kg.json"


def _parse_as_of(as_of: str) -> datetime:
    """解析 ISO8601 时间；裸日期按 UTC 解释（与图内 aware 时效字段可直接比较）。"""
    at = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at


def _limit_error(limit: int, _err):
    if not isinstance(limit, int) or limit < 1:
        return _err("KG_INPUT_INVALID", f"limit 必须为 >= 1 的整数，收到 {limit!r}")
    return None


def _ok(payload: dict) -> dict:
    """与 server._ok 同构（挂载层不 import server，避免环）。"""
    return {"ok": True, **payload}


def load_shipped_verticals() -> list[str]:
    """把随仓 KG 垂域配置装进 kg_lane 配置注册表（幂等，replace 语义）。

    server 模块可能被反复 import（测试收集、多进程 fork），register 的
    「拒重复」语义会炸，故统一走 replace——重复加载结果不变。
    """
    from pathlib import Path

    from .kg_lane import config as kg_cfg

    root = Path(kg_cfg.__file__).parent / "verticals"
    loaded: list[str] = []
    for p in sorted(root.glob("*.kg.json")):
        cfg = kg_cfg.load(p)
        kg_cfg.replace(cfg)
        loaded.append(cfg.name)
    return loaded


#: 查询后端装配口。默认从环境装配 FalkorDB 后端；装配不出（graphiti 未安装、
#: 图库不可达）返回 None，由工具层如实报 UPSTREAM_UNAVAILABLE。测试注入 fake
#: 后端时 monkeypatch 本属性（返回值只需满足 query.QueryBackend 协议）。
_backend_factory: Any = None  # 延迟到首次调用时绑定默认实现
_factory_error: str = ""


def _default_backend_factory():
    """默认装配：只读查询后端。

    **嵌入凭据是必需的**：事实检索要先把查询语句嵌入，graphiti 的 `search()`
    走 `embedder.create()`。不接嵌入通道时 graphiti 会急切构造 `OpenAIEmbedder()`
    并要求 `OPENAI_API_KEY`，装配直接失败——「只读=不需要凭据」是错的。
    LLM 凭据仍然不需要：查询路径不调 LLM，给一个调用即报错的桩即可。
    """
    global _factory_error
    try:
        from graphiti_core import Graphiti
        from graphiti_core.driver.falkordb_driver import FalkorDriver

        from .kg_lane.lane import parse_uri
        from .kg_lane.query import GraphitiQueryBackend
    except ModuleNotFoundError as exc:
        _factory_error = f"graphiti 未安装（{exc}）——查询后端不可用"
        return None
    uri = (os.environ.get("LEXKG_FALKORDB_URI") or "").strip() or "bolt://127.0.0.1:6889"
    host, port = parse_uri(uri)
    try:
        # cross_encoder 必须显式给 noop——graphiti 构造期会急切装配官方
        # reranker 并要求 OPENAI_API_KEY（试点教训，见 lane.build_graphiti）。
        from .kg_lane import embedding as emb_mod
        from .kg_lane.lane import _NoopCrossEncoder

        embed_base = (os.environ.get("LEXKG_EMBED_BASE_URL") or "").strip()
        embed_key = (os.environ.get("LEXKG_EMBED_API_KEY") or "").strip()
        if not (embed_base and embed_key):
            _factory_error = (
                "查询面需要嵌入通道：缺 LEXKG_EMBED_BASE_URL / LEXKG_EMBED_API_KEY"
                "（事实检索要嵌入查询语句）"
            )
            return None
        embedder = emb_mod.build_embedder(emb_mod.EmbeddingSettings(
            base_url=embed_base,
            api_key=embed_key,
            model=(os.environ.get("LEXKG_EMBED_MODEL") or "").strip() or emb_mod.DEFAULT_MODEL,
            dim=int(os.environ.get("LEXKG_EMBED_DIM") or emb_mod.DEFAULT_DIM),
            provider_only=(os.environ.get("LEXKG_EMBED_PROVIDER_ONLY") or "").strip(),
        ))

        creds = {}
        if (os.environ.get("LEXKG_FALKORDB_USERNAME") or "").strip():
            creds["username"] = os.environ["LEXKG_FALKORDB_USERNAME"].strip()
        if (os.environ.get("LEXKG_FALKORDB_PASSWORD") or "").strip():
            creds["password"] = os.environ["LEXKG_FALKORDB_PASSWORD"].strip()
        graphiti = Graphiti(graph_driver=FalkorDriver(host=host, port=port, **creds),
                            llm_client=_read_only_llm_stub(), embedder=embedder,
                            cross_encoder=_NoopCrossEncoder())
        return GraphitiQueryBackend(graphiti)
    except Exception as exc:  # noqa: BLE001 - 装配失败必须降级为显式错误，不崩服务
        _factory_error = f"图库后端装配失败：{type(exc).__name__}: {exc}"
        return None


def _read_only_llm_stub():
    """查询面用的空 LLM：任何抽取调用都立刻报错。

    为什么必须有：graphiti 0.31.1 的 `Graphiti.__init__` 在 `llm_client=None` 时
    **急切构造** `OpenAIClient()`（要求 OPENAI_API_KEY），并不会「用到才解析」。
    查询路径不调 LLM（隔离不变量：挂载层零 LLM 抽取），故给一个继承官方基类、
    `_generate_response` 直接抛错的桩：既满足构造期 `set_tracer` 等协议，
    又能在真的被调用时立刻暴露，而不是静默走外部模型。
    """
    from graphiti_core.llm_client.client import LLMClient

    class _ReadOnlyLLMStub(LLMClient):
        async def _generate_response(self, *args, **kwargs):
            raise RuntimeError(
                "KG 查询面不调用 LLM：这是一次不该发生的抽取调用"
                "（只读后端只做检索；若在查询路径触发，说明 graphiti 的调用图变了）"
            )

    return _ReadOnlyLLMStub(config=None)


def _backend_or_error(_err):
    """取后端；取不到时返回 (None, 结构化错误)。"""
    factory = _backend_factory or _default_backend_factory
    try:
        backend = factory()
    except Exception as exc:  # noqa: BLE001 - 连接失败等：显式报上游不可用
        return None, _err(
            "UPSTREAM_UNAVAILABLE",
            f"KG 图库后端不可用：{type(exc).__name__}: {exc}",
        )
    if backend is None:
        return None, _err(
            "UPSTREAM_UNAVAILABLE",
            f"KG 图库后端未装配（{_factory_error or 'LEXKG_FALKORDB_URI 未配置或 graphiti 缺失'}）；"
            f"{KG_DOMAINS_HINT}",
        )
    return backend, None


def _resolve_vertical(domain: str, _err):
    """domain -> (group_id, walk 阈值)；未注册垂域返回结构化错误（点名可选集）。"""
    from .kg_lane import config as kg_cfg

    try:
        cfg = kg_cfg.get(domain)
    except kg_cfg.ConfigError as exc:
        return None, None, _err(
            "NOT_FOUND",
            f"未注册 KG 垂域: {domain}（{exc}）；"
            f"可选={kg_cfg.list_verticals() or '（无，先提交 *.kg.json 配置）'}",
        )
    return cfg.group_id or cfg.name, cfg.walk_super_edge_threshold, None


def _build_query(backend, group_id: str, super_edge_threshold: int):
    from .kg_lane.query import KGLaneQuery

    try:
        fanout = int(os.environ.get("LEXKG_FANOUT_CAP") or 200)
    except ValueError:
        fanout = 200
    return KGLaneQuery(backend, group_id=group_id, fanout_cap=fanout,
                       super_edge_threshold=super_edge_threshold)


def _triplet(entry: dict[str, Any] | None) -> dict[str, str] | None:
    """对齐引擎 provenance 契约：三元组齐备才有效（缺一项即 None，不伪造）。"""
    if not entry:
        return None
    out = {
        "source": str(entry.get("source") or ""),
        "stable_id": str(entry.get("stable_id") or ""),
        "as_of": str(entry.get("as_of") or ""),
    }
    if not all(out.values()):
        return None
    return out


async def _decorate_facts(views: list, query_surface, domain: str,
                          degraded: list[str]) -> list[dict[str, Any]]:
    """FactView -> 事实 dict：补 provenance 三元组，保留时效标注。

    episode 节点解析：name=episode_id（稳定标识）、source_description=采集源、
    created_at=索引时点。车道侧语料索引（corpus_index）若在挂载层可得会优先，
    这里拿不到（批跑器持有），故全部从图内 episode 节点解析——图是入图事实的
    亲历者，不靠外部索引也不至于伪造。
    """
    need = sorted({u for v in views for u in v.episode_ids})
    episodes: dict[str, dict[str, Any]] = {}
    if need:
        try:
            episodes = await query_surface.backend.get_episodes(
                need, group_id=query_surface.group_ids[0])
        except Exception as exc:  # noqa: BLE001 - 溯源解析失败不阻断事实返回，进 degraded
            degraded.append(f"provenance: episode 解析失败 {type(exc).__name__}: {exc}")
    out: list[dict[str, Any]] = []
    for v in views:
        d = v.to_dict()  # 已含 fact/relation/subject/object 与 valid_at/invalid_at/expired_at
        provs: list[dict[str, str]] = []
        for p in d.get("provenance") or []:
            t = _triplet(p)
            if t and t not in provs:
                provs.append(t)
        for uuid in v.episode_ids:
            ep = episodes.get(uuid) or {}
            created = ep.get("created_at")
            t = _triplet({
                "source": ep.get("source_description") or f"kg-lane:{domain}",
                "stable_id": ep.get("name") or uuid,
                "as_of": created.isoformat() if isinstance(created, datetime)
                else (str(created) if created else ""),
            })
            if t and t not in provs:
                provs.append(t)
        d["provenance"] = provs
        if not provs:
            degraded.append(
                f"provenance: fact {v.fact[:30]!r} 无可解析溯源（episodes={v.episode_ids}）")
        out.append(d)
    return out


def register_kg_tools(mcp_instance, _err) -> None:
    """在引擎单 MCP 服务上挂载 KG 查询工具族（server.py 唯一调用点）。"""
    from .annotations import annotations_for

    load_shipped_verticals()

    async def _surface(domain: str, _err):
        """公共前置：路由 + 验图。返回 (query_surface, group_id, error)。"""
        group_id, threshold, err_res = _resolve_vertical(domain, _err)
        if err_res is not None:
            return None, None, err_res
        backend, err_res = _backend_or_error(_err)
        if err_res is not None:
            return None, None, err_res
        surface = _build_query(backend, group_id, threshold)
        # FalkorDB 空图陷阱：不存在的图名不报错只返空集，必须先验图存在性
        try:
            ready = await surface.graph_ready()
        except Exception as exc:  # noqa: BLE001 - 验图本身连不上：上游不可用
            return None, None, _err("UPSTREAM_UNAVAILABLE",
                                    f"KG 图库不可达（验图失败）：{type(exc).__name__}: {exc}")
        if not ready:
            return None, None, _err(
                "NOT_FOUND",
                f"垂域 {domain} 的图不存在或未建图（group_id={group_id}）——"
                f"缺失依赖：FalkorDB 图库中无该图（FalkorDB 对不存在的图名只返空集不报错，"
                f"故查询前显式验证）。请先以该垂域配置跑 KG 车道建图"
                f"（scripts/kg_lane_run.py --vertical {domain}）；{KG_DOMAINS_HINT}",
                missing_graph=group_id, vertical=domain,
            )
        return surface, group_id, None

    async def _run(coro):
        """执行查询并把上游故障映射成结构化错误。

        为什么必须：嵌入网关/图库故障会以裸异常抛给调用方（实测嵌入网关 502
        直接变成 MCP 工具异常），调用方拿不到错误码，也分不清「没命中」与
        「上游挂了」——这两件事对消费方是完全不同的处置。
        """
        try:
            return await coro, None
        except Exception as exc:  # noqa: BLE001 - 上游故障统一降级为显式错误
            return None, _err(
                "UPSTREAM_UNAVAILABLE",
                f"KG 查询失败（上游不可用）：{type(exc).__name__}: {exc}",
            )

    @mcp_instance.tool(
        name="kg_search_facts",
        description="KG 车道：按自然语言查询事实（实体/关系检索），每条带 provenance 与时效标注",
        annotations=annotations_for("kg_search_facts"),
    )
    async def kg_search_facts(domain: str, query: str, limit: int = 10) -> dict:
        surface, group_id, err_res = await _surface(domain, _err)
        if err_res is not None:
            return err_res
        facts, err_res = await _run(surface.search_facts(query, limit=limit))
        if err_res is not None:
            return err_res
        degraded: list[str] = []
        rows, err_res = await _run(_decorate_facts(facts, surface, domain, degraded))
        if err_res is not None:
            return err_res
        return _ok({"domain": domain, "graph": group_id, "facts": rows,
                    "count": len(rows), "degraded": degraded})

    @mcp_instance.tool(
        name="kg_walk",
        description="KG 车道：从起始实体多跳游走（扇出受限、超级边抑制），收集沿途事实",
        annotations=annotations_for("kg_walk"),
    )
    async def kg_walk(domain: str, start: str, max_hops: int = 2,
                      relation_types: list[str] | None = None) -> dict:
        surface, group_id, err_res = await _surface(domain, _err)
        if err_res is not None:
            return err_res
        facts, err_res = await _run(surface.walk(
            start, max_hops=max_hops,
            relation_types=tuple(relation_types) if relation_types else None,
        ))
        if err_res is not None:
            return err_res
        degraded: list[str] = []
        rows, err_res = await _run(_decorate_facts(facts, surface, domain, degraded))
        if err_res is not None:
            return err_res
        return _ok({
            "domain": domain, "graph": group_id, "facts": rows, "count": len(rows),
            "degraded": degraded,
            # 超级边抑制必须如实披露（不静默丢弃），供调用方定向补查
            "suppressed_relations": [
                {"relation": t, "degree": c} for t, c in surface.last_suppressed
            ],
        })

    @mcp_instance.tool(
        name="kg_facts_as_of",
        description="KG 车道：时点过滤查询——只返回 as_of 时刻为真的事实（valid_at<=as_of<invalid_at）",
        annotations=annotations_for("kg_facts_as_of"),
    )
    async def kg_facts_as_of(domain: str, query: str, as_of: str,
                             limit: int = 10) -> dict:
        surface, group_id, err_res = await _surface(domain, _err)
        if err_res is not None:
            return err_res
        try:
            at = _parse_as_of(as_of)
        except ValueError:
            return _err(
                "KG_INPUT_INVALID",
                f"as_of 不是合法 ISO8601 时间: {as_of!r}（示例：2024-06-01 或 2024-06-01T00:00:00+08:00）",
            )
        facts, err_res = await _run(surface.search_facts(query, limit=limit, as_of=at))
        if err_res is not None:
            return err_res
        degraded: list[str] = []
        rows, err_res = await _run(_decorate_facts(facts, surface, domain, degraded))
        if err_res is not None:
            return err_res
        return _ok({"domain": domain, "graph": group_id, "as_of": at.isoformat(),
                    "facts": rows, "count": len(rows), "degraded": degraded})

    @mcp_instance.tool(
        name="kg_related",
        description="KG 车道：实体直接关系查询——返回与该实体直接相连的事实（出边+入边），可按 as_of 过滤时效",
        annotations=annotations_for("kg_related"),
    )
    async def kg_related(domain: str, entity: str, as_of: str | None = None,
                         limit: int = 20) -> dict:
        surface, group_id, err_res = await _surface(domain, _err)
        if err_res is not None:
            return err_res
        err_res = _limit_error(limit, _err)
        if err_res is not None:
            return err_res
        at: datetime | None = None
        if as_of is not None:
            try:
                at = _parse_as_of(as_of)
            except ValueError:
                return _err(
                    "KG_INPUT_INVALID",
                    f"as_of 不是合法 ISO8601 时间: {as_of!r}（示例：2024-06-01 或 2024-06-01T00:00:00+08:00）",
                )
        facts, err_res = await _run(surface.related(entity, as_of=at, limit=limit))
        if err_res is not None:
            return err_res
        degraded: list[str] = []
        rows, err_res = await _run(_decorate_facts(facts, surface, domain, degraded))
        if err_res is not None:
            return err_res
        return _ok({"domain": domain, "graph": group_id, "entity": entity,
                    "as_of": at.isoformat() if at else None,
                    "facts": rows, "count": len(rows), "degraded": degraded})

    @mcp_instance.tool(
        name="kg_citing",
        description="KG 车道：谁引用了该实体——以该实体为被引对象且关系/事实含引用语义（适用/依据/援引/CITES等）的事实",
        annotations=annotations_for("kg_citing"),
    )
    async def kg_citing(domain: str, entity: str, as_of: str | None = None,
                        limit: int = 20) -> dict:
        surface, group_id, err_res = await _surface(domain, _err)
        if err_res is not None:
            return err_res
        err_res = _limit_error(limit, _err)
        if err_res is not None:
            return err_res
        at: datetime | None = None
        if as_of is not None:
            try:
                at = _parse_as_of(as_of)
            except ValueError:
                return _err(
                    "KG_INPUT_INVALID",
                    f"as_of 不是合法 ISO8601 时间: {as_of!r}（示例：2024-06-01 或 2024-06-01T00:00:00+08:00）",
                )
        facts, err_res = await _run(surface.citing(entity, as_of=at, limit=limit))
        if err_res is not None:
            return err_res
        degraded: list[str] = []
        rows, err_res = await _run(_decorate_facts(facts, surface, domain, degraded))
        if err_res is not None:
            return err_res
        return _ok({"domain": domain, "graph": group_id, "entity": entity,
                    "as_of": at.isoformat() if at else None,
                    "facts": rows, "count": len(rows), "degraded": degraded})

    @mcp_instance.tool(
        name="kg_overruled_by",
        description="KG 车道：该实体被谁推翻/废止/取代——关系/事实含推翻语义，或边带失效窗口（invalid_at/expired_at）",
        annotations=annotations_for("kg_overruled_by"),
    )
    async def kg_overruled_by(domain: str, entity: str, limit: int = 20) -> dict:
        surface, group_id, err_res = await _surface(domain, _err)
        if err_res is not None:
            return err_res
        err_res = _limit_error(limit, _err)
        if err_res is not None:
            return err_res
        facts, err_res = await _run(surface.overruled_by(entity, limit=limit))
        if err_res is not None:
            return err_res
        degraded: list[str] = []
        rows, err_res = await _run(_decorate_facts(facts, surface, domain, degraded))
        if err_res is not None:
            return err_res
        return _ok({"domain": domain, "graph": group_id, "entity": entity,
                    "facts": rows, "count": len(rows), "degraded": degraded})
