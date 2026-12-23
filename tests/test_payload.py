"""Unit tests for payload building."""

from __future__ import annotations

from gitea_mcp.prepare import build_payload


class TestBuildPayload:
    def test_drops_none(self):
        locals_dict = {"a": 1, "b": None, "c": 3}
        assert build_payload(locals_dict) == {"a": 1, "c": 3}

    def test_exclude(self):
        locals_dict = {"owner": "alice", "repo": "x", "title": "y"}
        out = build_payload(locals_dict, exclude=("owner", "repo"))
        assert out == {"title": "y"}

    def test_rename(self):
        locals_dict = {"status_types": ["open"], "page": 1}
        out = build_payload(locals_dict, rename={"status_types": "status-types"})
        assert out == {"status-types": ["open"], "page": 1}
