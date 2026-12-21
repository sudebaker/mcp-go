#!/usr/bin/env python3
"""Datetime tool: IANA time zones are valid inputs, `local` and `utc` still are.

Regression: the schema only allowed `local|utc`, so `Europe/Madrid` was rejected
before the tool ran, even though the machine is set to that zone.
"""

import importlib.util
import io
import json
import os
import sys

import pytest
import yaml

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("datetime_main", os.path.join(_HERE, "main.py"))
main = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(main)

CONFIG = os.path.join(_HERE, "..", "..", "configs", "config.yaml")


def run(arguments: dict) -> dict:
    """Drive main() the way the server does: one JSON request in, one out."""

    payload = json.dumps({"request_id": "t", "arguments": arguments})
    out = io.StringIO()
    old_in, old_out = sys.stdin, sys.stdout
    sys.stdin, sys.stdout = io.StringIO(payload), out
    try:
        main.main()
    finally:
        sys.stdin, sys.stdout = old_in, old_out
    return json.loads(out.getvalue().strip().splitlines()[-1])


def test_an_iana_timezone_is_accepted():
    result = run({"timezone": "Europe/Madrid", "format": "iso"})

    assert result["success"] is True, result
    assert result["structured_content"]["timezone"] == "Europe/Madrid"
    value = result["structured_content"]["datetime"]
    assert value.endswith(("+01:00", "+02:00")), value


@pytest.mark.parametrize("tz", ["local", "utc"])
def test_local_and_utc_still_work(tz):
    result = run({"timezone": tz, "format": "iso"})

    assert result["success"] is True, result
    assert result["structured_content"]["timezone"] == tz
    if tz == "utc":
        assert result["structured_content"]["datetime"].endswith("+00:00")


def test_an_unknown_timezone_is_still_rejected():
    result = run({"timezone": "Mars/Olympus"})

    assert result["success"] is False
    assert result["error"]["code"] == "INVALID_TIMEZONE"


def test_both_schemas_allow_iana_timezones():
    """The server validates against these before the tool runs, so both must open up."""

    with open(os.path.join(_HERE, "tool.yaml"), encoding="utf-8") as handle:
        tool_schema = yaml.safe_load(handle)["input_schema"]["properties"]["timezone"]
    with open(CONFIG, encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    entry = next(tool for tool in config["tools"] if tool["name"] == "datetime")
    config_schema = entry["input_schema"]["properties"]["timezone"]

    for schema in (tool_schema, config_schema):
        assert "enum" not in schema or "Europe/Madrid" in schema["enum"], schema
