"""Discovery must stay stable across Pydantic schema generators."""

from copy import deepcopy

import pytest

from cad_skill_core.mcp.registry import _compact_json_schema


@pytest.mark.parametrize("nullable", [False, True])
def test_open_mapping_compacts_identically_with_or_without_explicit_true(nullable):
    def schema(mapping):
        value = {"anyOf": [mapping, {"type": "null"}]} if nullable else mapping
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "spec": value,
                "overrides": {"type": "array", "items": mapping},
                "counts": {"type": "object", "additionalProperties": {"type": "integer"}},
            },
            "required": ["overrides"],
        }

    plain = schema({"type": "object"})
    explicit = schema({"type": "object", "additionalProperties": True})
    before = deepcopy(explicit)
    actual = _compact_json_schema(explicit)
    assert actual == _compact_json_schema(plain)
    assert explicit == before
    assert actual["additionalProperties"] is False
    assert actual["required"] == ["overrides"]
    assert actual["properties"]["counts"]["additionalProperties"] == {"type": "integer"}


def test_compaction_retains_explicit_allowance_when_unevaluated_keys_are_restricted():
    # An explicit assertion can change which properties count as evaluated.
    value = {"type": "object", "additionalProperties": True, "unevaluatedProperties": False}
    assert _compact_json_schema(value) == value
