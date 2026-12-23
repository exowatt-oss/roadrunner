"""Pure parsing: OTLP-JSON, Prometheus histograms, Loki lines."""

from __future__ import annotations

import base64
from datetime import UTC, datetime

from app.services.traces import _parse_log_line, build_traceql, norm_id, normalize_trace
from app.util import histogram_quantile, parse_time, quantile


def test_parse_time_variants() -> None:
    assert parse_time("2026-10-05T12:00:00Z") == datetime(2026, 10, 5, 12, tzinfo=UTC)
    assert parse_time("2026-10-05T12:00:00.123456789Z").microsecond == 123456
    assert parse_time(1_780_000_000) == datetime.fromtimestamp(1_780_000_000, UTC)
    assert parse_time(1_780_000_000_000) == datetime.fromtimestamp(1_780_000_000, UTC)
    assert parse_time(0) is None
    assert parse_time("0001-01-01T00:00:00Z") is None


def test_quantiles() -> None:
    assert quantile([], 0.5) is None
    assert quantile([10, 20, 30], 0.5) == 20
    assert histogram_quantile(0.5, [(10, 0), (20, 50), (30, 100), (float("inf"), 100)]) == 20


def test_norm_id_hex_and_base64() -> None:
    hexid = "0af7651916cd43dd8448eb211c80319c"
    assert norm_id(hexid) == hexid
    assert norm_id(base64.b64encode(bytes.fromhex(hexid)).decode()) == hexid
    assert norm_id(base64.b64encode(bytes(8)).decode()) is None  # all-zero parent = root
    assert norm_id("") is None


def _span(sid: str, parent: str, name: str, start: int, end: int, attrs=None, status=None) -> dict:
    return {
        "spanId": base64.b64encode(bytes.fromhex(sid)).decode(),
        "parentSpanId": base64.b64encode(bytes.fromhex(parent)).decode() if parent else "",
        "name": name,
        "startTimeUnixNano": str(start),
        "endTimeUnixNano": str(end),
        "attributes": attrs or [],
        "status": status or {},
    }


def test_normalize_trace_dagger_hints() -> None:
    t0 = 1_780_000_000_000_000_000
    raw = {
        "batches": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "dagger-woodpecker"}},
                        {"key": "git.sha", "value": {"stringValue": "abc123"}},
                    ]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            _span("00000000000000a1", "", "dagger call ci", t0, t0 + 10_000_000_000),
                            _span(
                                "00000000000000a2",
                                "00000000000000a1",
                                "exec npm ci",
                                t0 + 1_000_000_000,
                                t0 + 2_000_000_000,
                                [{"key": "dagger.io/dag.cached", "value": {"boolValue": True}}],
                            ),
                            _span(
                                "00000000000000a3",
                                "00000000000000a1",
                                "exec npm test",
                                t0 + 2_000_000_000,
                                t0 + 9_000_000_000,
                                [
                                    {"key": "dagger.io/dag.call", "value": {"stringValue": "big"}},
                                    {"key": "dagger.io/ui.internal", "value": {"boolValue": "true"}},
                                ],
                                {"code": "STATUS_CODE_ERROR", "message": "exit 1"},
                            ),
                        ]
                    }
                ],
            }
        ]
    }
    tr = normalize_trace(raw, "t")
    assert tr is not None
    assert tr.duration_ms == 10_000
    assert tr.resource["git.sha"] == "abc123"
    by = {s.name: s for s in tr.spans}
    assert by["dagger call ci"].parent_id is None
    assert by["exec npm ci"].cached and by["exec npm ci"].offset_ms == 1000
    assert by["exec npm test"].status == "error" and by["exec npm test"].internal
    assert "dagger.io/dag.call" not in by["exec npm test"].attributes  # bulky call payload dropped


def test_traceql_escapes_and_fallback() -> None:
    q = build_traceql("deadbeef", "acme-apps/web-app", ["dagger-woodpecker"])
    assert q == '{ .git.sha = "deadbeef" && (.repo = "acme-apps/web-app" || .repo = "web-app") }'
    assert build_traceql(None, None, ["a"]) == '{ (resource.service.name = "a") }'
    assert '\\"' in build_traceql('x"y', None, [])


def test_loki_json_line() -> None:
    text, span, stream = _parse_log_line(
        '{"body":"hello","traceid":"0af7651916cd43dd8448eb211c80319c","spanid":"00f067aa0ba902b7",'
        '"attributes":{"stdio.stream":2}}'
    )
    assert (text, span, stream) == ("hello", "00f067aa0ba902b7", "stderr")
    assert _parse_log_line("plain text") == ("plain text", None, None)
