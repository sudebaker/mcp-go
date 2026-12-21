#!/usr/bin/env python3
"""SearXNG tool: `d|w|m|y` are accepted as aliases of `day|week|month|year`.

Regression: the schema (and the param builder) only knew the canonical names, so a
call with `time_range: "d"` was rejected while `"day"` worked.
"""

import importlib.util
import os

import pytest
import yaml

_HERE = os.path.dirname(os.path.abspath(__file__))
sys_path_added = False
if os.path.dirname(_HERE) not in os.sys.path:
    os.sys.path.insert(0, os.path.dirname(_HERE))
    sys_path_added = True

_spec = importlib.util.spec_from_file_location("searxng_main", os.path.join(_HERE, "main.py"))
main = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(main)

CONFIG = os.path.join(_HERE, "..", "..", "configs", "config.yaml")


class FakeResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return {"results": []}


def captured_params(monkeypatch, time_range):
    seen = {}

    def fake_get(url, params=None, **kwargs):
        seen.update(params or {})
        return FakeResponse()

    monkeypatch.setattr(main.requests, "get", fake_get)
    monkeypatch.setattr(main, "SEARXNG_URL", "http://searxng:8080")
    main.searxng_search("query", time_range=time_range)
    return seen


@pytest.mark.parametrize("alias, canonical",
                         [("d", "day"), ("w", "week"), ("m", "month"), ("y", "year")])
def test_aliases_reach_searxng_as_the_canonical_name(monkeypatch, alias, canonical):
    assert captured_params(monkeypatch, alias).get("time_range") == canonical


@pytest.mark.parametrize("canonical", ["day", "week", "month", "year"])
def test_the_canonical_names_keep_working(monkeypatch, canonical):
    assert captured_params(monkeypatch, canonical).get("time_range") == canonical


def test_both_schemas_accept_the_aliases():
    with open(os.path.join(_HERE, "tool.yaml"), encoding="utf-8") as handle:
        tool_schema = yaml.safe_load(handle)["input_schema"]["properties"]["time_range"]
    with open(CONFIG, encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    entry = next(tool for tool in config["tools"] if tool["name"] == "searxng_search")
    config_schema = entry["input_schema"]["properties"]["time_range"]

    for schema in (tool_schema, config_schema):
        assert "enum" not in schema or "d" in schema["enum"], schema
