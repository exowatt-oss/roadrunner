"""Dagger-specific trace handling: call args, lazy-exec effects, pipeline matching, span logs."""

from __future__ import annotations

import base64
import json

from app.schemas import TraceSummary
from app.services.daggercall import call_args
from app.services.pipelines import pr_info
from app.services.traces import (
    _parse_log_record,
    _summaries,
    norm_id,
    normalize_trace,
    pick_for_pipeline,
)


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _ld(num: int, payload: bytes) -> bytes:
    return _varint((num << 3) | 2) + _varint(len(payload)) + payload


def _str_lit(s: str) -> bytes:
    return _ld(7, s.encode())


def _arg(name: str, literal: bytes) -> bytes:
    return _ld(4, _ld(1, name.encode()) + _ld(2, literal))


def _call(field: str, *args: bytes) -> str:
    return base64.b64encode(_ld(3, field.encode()) + b"".join(args)).decode()


def test_call_args_decodes_dagger_call_proto() -> None:
    exec_args = _ld(8, b"".join(_ld(1, _str_lit(x)) for x in ["npm", "ci"]))
    assert call_args(_call("withExec", _arg("args", exec_args))) == '["npm", "ci"]'
    assert call_args(_call("from", _arg("address", _str_lit("node:22")))) == '"node:22"'
    env = _call("withEnvVariable", _arg("name", _str_lit("CI")), _arg("value", _str_lit("true")))
    assert call_args(env) == 'name: "CI", value: "true"'
    # object references (callDigest) and Dagger bookkeeping args are not shown
    ref = _call("withDirectory", _arg("path", _str_lit("/src")), _arg("source", _ld(1, b"xxh3:abc")))
    assert call_args(ref) == '"/src"'
    assert call_args(_call("sync")) is None


def test_call_args_masks_secretish_env_values_and_survives_garbage() -> None:
    env = _call("withEnvVariable", _arg("name", _str_lit("NPM_TOKEN")), _arg("value", _str_lit("hunter2")))
    out = call_args(env)
    assert out is not None and "hunter2" not in out and "•••" in out
    assert call_args("not base64!!") is None
    assert call_args(base64.b64encode(b"\xff\xff\xff").decode()) is None
    assert call_args(None) is None


def test_norm_id_pads_tempo_trimmed_trace_ids() -> None:
    full = "00353dba42feb1ebeabae52a6609408b"
    assert norm_id(full.lstrip("0")) == full


def _b64(hexid: str) -> str:
    return base64.b64encode(bytes.fromhex(hexid)).decode()


def _sp(sid: str, parent: str | None, name: str, start_s: float, end_s: float, attrs=None, links=None, status=None):
    t0 = 1_780_000_000_000_000_000
    out = {
        "spanId": _b64(sid),
        "parentSpanId": _b64(parent) if parent else "",
        "name": name,
        "startTimeUnixNano": str(int(t0 + start_s * 1e9)),
        "endTimeUnixNano": str(int(t0 + end_s * 1e9)),
        "attributes": attrs or [],
        "status": status or {},
    }
    if links:
        out["links"] = [{"traceId": _b64("ab" * 16), "spanId": _b64(x)} for x in links]
    return out


def test_resumed_exec_lands_on_its_call_span() -> None:
    passthrough = [{"key": "dagger.io/ui.passthrough", "value": {"boolValue": True}}]
    pending = [{"key": "dagger.io/dag.pending", "value": {"boolValue": True}}]
    raw = {
        "batches": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "dagger-woodpecker"}}]},
                "scopeSpans": [
                    {
                        "spans": [
                            _sp("00000000000000a1", None, "Ci.ci", 0, 30),
                            _sp("00000000000000a2", "00000000000000a1", "Container.withExec", 1, 1.01, pending),
                            _sp(
                                "00000000000000a3",
                                "00000000000000a1",
                                "resume withExec",
                                10,
                                25,
                                passthrough,
                                links=["00000000000000a2"],
                                status={"code": "STATUS_CODE_ERROR", "message": "exit code 1"},
                            ),
                            _sp("00000000000000a4", "00000000000000a3", "exec npm test", 10, 25),
                        ]
                    }
                ],
            }
        ]
    }
    tr = normalize_trace(raw, "t")
    assert tr is not None
    by = {s.name: s for s in tr.spans}
    call = by["Container.withExec"]
    assert call.offset_ms == 10_000 and call.duration_ms == 15_000  # moved to when it actually ran
    assert call.status == "error" and call.status_message == "exit code 1"
    assert by["exec npm test"].parent_id == call.span_id  # adopted


def _hit(tid: str, pipeline: str | None, root: str = "ci --src=.") -> dict:
    attrs = [{"key": "service.name", "value": {"stringValue": "dagger-woodpecker"}}]
    if pipeline:
        attrs.append({"key": "woodpecker.pipeline", "value": {"stringValue": pipeline}})
    return {
        "traceID": tid,
        "rootServiceName": "dagger-woodpecker",
        "rootTraceName": root,
        "startTimeUnixNano": "1780000000000000000",
        "durationMs": 1000,
        "spanSet": {"spans": [{"attributes": attrs}], "matched": 3},
    }


def test_pipeline_matching_never_shows_another_pipelines_trace() -> None:
    raw = {"traces": [_hit("a" * 32, "11"), _hit("b" * 32, "12"), _hit("c" * 32, None)]}
    traces = _summaries(raw)
    assert [t.pipeline for t in traces] == ["11", "12", None]
    assert [t.trace_id[0] for t in pick_for_pipeline(traces, 12)] == ["b"]
    # no trace stamped with #14 yet → only unstamped producers, never #11/#12
    assert [t.trace_id[0] for t in pick_for_pipeline(traces, 14)] == ["c"]
    assert len(pick_for_pipeline(traces, None)) == 3


def test_placeholder_root_is_not_shown_as_a_name() -> None:
    raw = {"traces": [_hit("d" * 32, "12", root="<root span not yet received>")]}
    raw["traces"][0]["rootServiceName"] = "<root span not yet received>"
    (t,) = _summaries(raw)
    assert t.root_name is None and t.service == "dagger-woodpecker"
    assert isinstance(t, TraceSummary)


def test_engine_log_records_drop_verbose_and_eof() -> None:
    line = {"body": "ok\n", "spanid": "078fcaff81c5cbf6", "attributes": {"stdio.stream": 1}}
    verbose = {**line, "attributes": {"stdio.stream": 1, "dagger.io/logs.verbose": True}}
    eof = {"body": "", "spanid": "078fcaff81c5cbf6", "attributes": {"stdio.eof": True, "stdio.stream": 2}}
    assert _parse_log_record(json.dumps(line)) == ("ok\n", "078fcaff81c5cbf6", "stdout", True)
    assert _parse_log_record(json.dumps(verbose))[3] is False
    assert _parse_log_record(json.dumps(eof))[3] is False


def test_pr_info_from_woodpecker_v3_fields() -> None:
    pr = {"event": "pull_request", "ref": "refs/pull/96/merge", "refspec": "dependabot/x:main", "branch": "main"}
    assert pr_info(pr) == (96, "dependabot/x")
    assert pr_info({"event": "push", "ref": "refs/heads/main", "refspec": ""}) == (None, None)


def test_log_records_split_into_display_lines() -> None:
    from app.services.traces import _lines

    assert _lines("\n> app test\n> vitest run\n\n") == ["", "> app test", "> vitest run", ""]
    assert _lines("no newline") == ["no newline"]
    assert _lines("\n") == [""]
