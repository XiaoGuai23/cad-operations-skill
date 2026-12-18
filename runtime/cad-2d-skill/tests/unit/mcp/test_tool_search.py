"""Search is a view of the authorized catalog, including in compact sessions."""

import json
from urllib.parse import urlencode

import pytest

from cad_skill_core.mcp.registry import (
    DOMAIN_TOOL_GROUPS,
    TOOLS,
    list_mcp_tools,
    read_mcp_resource,
    search_mcp_tools,
)
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox


def _names(query, sandbox=None):
    return [item["name"] for item in search_mcp_tools(query, sandbox=sandbox)]


def _resource(sandbox, query):
    uri = "cad://tools/search?" + urlencode({"q": query})
    content, = read_mcp_resource(sandbox, uri)["contents"]
    assert content["mimeType"] == "application/json" and content["uri"] == uri
    result = json.loads(content["text"])
    assert result == {"query": query, "match_count": len(result["tools"]), "tools": result["tools"]}
    return result["tools"]


def test_exact_names_and_empty_query_preserve_the_catalog(tmp_path):
    full = list_mcp_tools()
    assert len(full) == len(TOOLS) == 42
    assert search_mcp_tools("  ") == full
    compact = MCPWorkspaceSandbox(tmp_path, tool_discovery_mode="compact")
    assert len(list_mcp_tools(sandbox=compact)) == 6
    assert _resource(compact, "") == full
    for item in full:
        assert search_mcp_tools(item["name"]) == [item]
        assert _resource(compact, f"  {item['name'].upper()}  ") == [item]
    assert _names("cad_generate_hvac_unknown") == []
    assert _names("cad-generate-hvac") == ["cad_generate_hvac"]


@pytest.mark.parametrize("domain,zh,en,target", [
    ("core", "核心", "core", "cad_doctor"),
    ("hvac", "暖通", "hvac", "cad_generate_hvac"),
    ("mechanical", "机械", "mechanical", "cad_generate_mechanical_2d"),
    ("3d", "三维", "3d", "cad_generate_3d"),
    ("civil", "土木", "civil", "cad_generate_civil_bridge"),
    ("electrical", "电气", "electrical", "cad_generate_electrical_sld"),
    ("environmental", "环境工程", "environmental", "cad_generate_wwtp"),
    ("revision", "修订", "revision", "cad_apply_revision_ir"),
    ("standards", "标准", "standards", "cad_learn_standard"),
])
def test_domain_aliases_follow_english_order_and_domain_filter(tmp_path, domain, zh, en, target):
    sb = MCPWorkspaceSandbox(tmp_path, domains=[domain.upper()], tool_discovery_mode="compact")
    expected = search_mcp_tools(en.upper())
    assert target in [item["name"] for item in expected]
    assert search_mcp_tools(zh) == expected
    assert _resource(sb, zh) == [t for t in expected if t["name"] in DOMAIN_TOOL_GROUPS[domain]]


@pytest.mark.parametrize("zh,en", [
    ("采暖", "hvac"), ("暖通空调", "hvac"), ("桥梁", "bridge"),
    ("路面", "pavement"), ("污水处理", "wwtp"), ("图元清单", "inventory"),
    ("暖通审图", "hvac audit"), ("HVAC 审图", "hvac audit"), ("暖通 电气", "hvac electrical"),
])
def test_synonyms_and_mixed_queries_keep_keyword_scoring(zh, en):
    assert search_mcp_tools(zh) == search_mcp_tools(en)


def test_ambiguous_queries_keep_multiple_candidates_without_execution(tmp_path):
    sb = MCPWorkspaceSandbox(tmp_path, tool_discovery_mode="compact")
    assert _names("无匹配词条", sb) == []
    assert _names("暖通", sb) == ["cad_generate_hvac", "cad_audit_hvac"]
    assert _names("暖通审图", sb)[0] == "cad_audit_hvac"
    assert _names("生成暖通", sb)[0] == "cad_generate_hvac"
    assert _names("暖通 电气", sb) == [
        "cad_generate_electrical_sld", "cad_electrical_analysis", "cad_generate_hvac", "cad_audit_hvac",
    ]
    assert not list(sb.tasks_root.glob("*"))


@pytest.mark.parametrize("config,expected", [
    ({"read_only": True}, ["cad_audit_hvac"]),
    ({"domains": ["revision"]}, []),
    ({"allowed_tools": ["cad_audit_hvac"]}, ["cad_audit_hvac"]),
    ({"allowed_tools": []}, []),
    ({"domains": ["hvac"], "allowed_tools": ["cad_generate_hvac", "cad_vector_diff"], "read_only": True}, []),
])
def test_hidden_exact_names_never_fall_back_to_visible_neighbors(tmp_path, config, expected):
    sb = MCPWorkspaceSandbox(tmp_path, tool_discovery_mode="compact", **config)
    for query in ("CAD_GENERATE_HVAC", "cad-generate-hvac"):
        assert _resource(sb, query) == []
    assert _names("暖通", sb) == _names("HvAc", sb) == expected
    visible = set(_names("", sb))
    for query in ("暖通审图", "暖通 电气", "HVAC audit", "桥梁", "三维", "机械", "核心"):
        assert {t["name"] for t in _resource(sb, query)} <= visible
    assert not list(sb.tasks_root.glob("*"))
