"""畸形 facet 取值应报 FacetError（结构化错误），不得抛 TypeError。

回归：client 在 MCP 边界可发任意 JSON，facet 取值若为 dict/嵌套数组，
`one in frozenset` 会抛 TypeError 逃逸成非结构化内部错误，违反
`_validate_facets` 的「未知 facet 名或取值 -> FacetError」契约与结构化错误约定。
"""
from __future__ import annotations

import pytest

from fd_text_core.querylib import FacetError, _validate_facets
from fd_text_core.verticals.registry import load_verticals


def test_dict_facet_value_is_facet_error():
    load_verticals()
    with pytest.raises(FacetError):
        _validate_facets("papers", {"cat": {"eq": "cs.CL"}})


def test_nested_list_facet_value_is_facet_error():
    load_verticals()
    with pytest.raises(FacetError):
        _validate_facets("papers", {"cat": [["cs.CL"]]})


def test_valid_value_still_accepted():
    load_verticals()
    assert _validate_facets("papers", {"cat": "cs.CL"}) == {"cat": ["cs.CL"]}
