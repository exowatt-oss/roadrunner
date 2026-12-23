"""Tempo (Dagger spans) + Loki (Dagger span logs) adapter.

Dagger exports OTLP to the observability collector; pipeline steps stamp
`git.sha`, `repo`, `woodpecker.pipeline` via OTEL_RESOURCE_ATTRIBUTES.
We search Tempo with TraceQL, fetch the trace as OTLP-JSON, and normalise it
into a flat span list with Dagger's UI hints (cached / internal / passthrough /
encapsulate) decoded, so the browser can build a Dagger-Cloud-style tree.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import gzip
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from app.schemas import (
    Problem,
    Span,
    SpanEvent,
    SpanLog,
    Trace,
    TraceLogsOut,
    TraceOut,
    TraceSearchOut,
    TraceSummary,
)
from app.services.daggercall import call_args
from app.services.status import problem, snapshot
from app.upstreams.base import UpstreamError
from app.upstreams.hub import Hub
from app.util import parse_time

MAX_SPANS = 6000
MAX_LOG_LINES = 5000
SEARCH_LOOKBACK = timedelta(hours=167)  # Tempo rejects search windows > 168h (and keeps 168h)
# Loki `job` of the Dagger engine's own OTLP logs (exec output per span).
ENGINE_LOG_JOBS = ("dagger-engine",)

DAGGER = "dagger.io/"
_DROP_ATTRS = {
    "dagger.io/dag.call",
    "dagger.io/dag.call.scope",
    "dagger.io/dag.inputs",
    "dagger.io/dag.output",
    "dagger.io/effect.ids",
    "dagger.io/llm.tool.args.values",
}
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9._:/@+\-]{1,200}$")


def norm_id(value: Any) -> str | None:
    """OTLP-JSON ids arrive hex (OTLP spec) or base64 (protojson / Tempo).

    Tempo's search API trims leading zeros from trace ids (`353dba...` for
    `00353dba...`); all-hex ids of 17-31 chars are left-padded back to 32.
    (Base64 ids of real sizes are 12 or 24 chars and carry `=` padding.)
    """
    if not value or not isinstance(value, str):
        return None
    v = value.strip()
    if len(v) in (16, 32) and _HEX_RE.match(v):
        return v.lower()
    if 16 < len(v) < 32 and _HEX_RE.match(v):
        return v.lower().rjust(32, "0")
    try:
        raw = base64.b64decode(v, validate=True)
    except (binascii.Error, ValueError):
        return v.lower()
    if not raw.strip(b"\x00"):
        return None
    return raw.hex()


def attr_value(v: Any) -> Any:
    if not isinstance(v, dict):
        return v
    for k in ("stringValue", "boolValue", "doubleValue"):
        if k in v:
            return v[k]
    if "intValue" in v:
        try:
            return int(v["intValue"])
        except (TypeError, ValueError):
            return v["intValue"]
    if "arrayValue" in v:
        return [attr_value(x) for x in (v["arrayValue"] or {}).get("values", [])]
    if "kvlistValue" in v:
        return {kv.get("key"): attr_value(kv.get("value")) for kv in (v["kvlistValue"] or {}).get("values", [])}
    if "bytesValue" in v:
        return v["bytesValue"]
    return None


def attrs_to_dict(attrs: list[dict[str, Any]] | None) -> dict[str, Any]:
    return {a.get("key"): attr_value(a.get("value")) for a in attrs or [] if isinstance(a, dict) and a.get("key")}


def _truthy(v: Any) -> bool:
    return v is True or (isinstance(v, str) and v.lower() == "true") or v == 1


def _display(v: Any) -> str:
    s = v if isinstance(v, str) else json.dumps(v, default=str)
    return s if len(s) <= 300 else s[:297] + "…"


def _ns(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _status(raw: dict[str, Any] | None) -> tuple[str, str | None]:
    raw = raw or {}
    code = raw.get("code")
    msg = raw.get("message") or None
    if code in (2, "2", "STATUS_CODE_ERROR"):
        return "error", msg
    if code in (1, "1", "STATUS_CODE_OK"):
        return "ok", msg
    return "unset", msg


def _resource_spans(raw: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(raw, dict):
        return []
    if "batches" in raw:
        return raw.get("batches") or []
    if "resourceSpans" in raw:
        return raw.get("resourceSpans") or []
    trace = raw.get("trace")
    if isinstance(trace, dict):
        return trace.get("resourceSpans") or trace.get("batches") or []
    return []


def normalize_trace(raw: dict[str, Any], trace_id: str) -> Trace | None:
    """OTLP-JSON trace → flat, UI-ready span list (offsets relative to trace start)."""
    collected: list[tuple[dict[str, Any], dict[str, Any], str | None]] = []
    resource_common: dict[str, Any] | None = None
    services: list[str] = []
    for rs in _resource_spans(raw):
        res = attrs_to_dict((rs.get("resource") or {}).get("attributes"))
        svc = res.get("service.name")
        if isinstance(svc, str) and svc.startswith("unknown_service:"):
            svc = svc.removeprefix("unknown_service:")  # the engine's own spans
        if svc and svc not in services:
            services.append(str(svc))
        resource_common = (
            res if resource_common is None else {k: v for k, v in resource_common.items() if res.get(k) == v}
        )
        for ss in rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []:
            for sp in ss.get("spans") or []:
                collected.append((sp, res, svc))
    if not collected:
        return None

    starts = [_ns(sp.get("startTimeUnixNano")) for sp, _, _ in collected if _ns(sp.get("startTimeUnixNano"))]
    t0 = min(starts) if starts else 0
    t_end = max((_ns(sp.get("endTimeUnixNano")) for sp, _, _ in collected), default=t0)
    collected.sort(key=lambda c: _ns(c[0].get("startTimeUnixNano")))
    truncated = len(collected) > MAX_SPANS

    spans: list[Span] = []
    links: dict[str, list[str]] = {}
    for sp, _res, svc in collected[:MAX_SPANS]:
        a = attrs_to_dict(sp.get("attributes"))
        sid = norm_id(sp.get("spanId")) or ""
        linked = [norm_id(lk.get("spanId")) for lk in sp.get("links") or [] if isinstance(lk, dict)]
        if linked:
            links[sid] = [x for x in linked if x]
        start, end = _ns(sp.get("startTimeUnixNano")), _ns(sp.get("endTimeUnixNano"))
        status, status_msg = _status(sp.get("status"))
        shown: dict[str, str] = {}
        for k, v in a.items():
            if k in _DROP_ATTRS or v is None or len(shown) >= 40:
                continue
            shown[k] = _display(v)
        events = []
        for ev in (sp.get("events") or [])[:50]:
            events.append(
                SpanEvent(
                    name=str(ev.get("name") or "event"),
                    offset_ms=max(0.0, (_ns(ev.get("timeUnixNano")) - t0) / 1e6),
                    attributes={k: _display(v) for k, v in attrs_to_dict(ev.get("attributes")).items()},
                )
            )
        spans.append(
            Span(
                span_id=sid,
                parent_id=norm_id(sp.get("parentSpanId")),
                name=str(sp.get("name") or "span"),
                call=call_args(a.get(f"{DAGGER}dag.call")),
                service=svc,
                offset_ms=max(0.0, (start - t0) / 1e6),
                duration_ms=max(0.0, (end - start) / 1e6) if end and start else 0.0,
                status=status,  # type: ignore[arg-type]
                status_message=status_msg,
                cached=_truthy(a.get(f"{DAGGER}dag.cached")),
                internal=_truthy(a.get(f"{DAGGER}ui.internal")),
                passthrough=_truthy(a.get(f"{DAGGER}ui.passthrough")),
                encapsulate=_truthy(a.get(f"{DAGGER}ui.encapsulate")),
                encapsulated=_truthy(a.get(f"{DAGGER}ui.encapsulated")),
                canceled=_truthy(a.get(f"{DAGGER}dag.canceled")),
                message=(str(a[f"{DAGGER}ui.message"]) if a.get(f"{DAGGER}ui.message") else None),
                attributes=shown,
                events=events,
            )
        )
    _resolve_effects(spans, links)
    return Trace(
        trace_id=trace_id,
        start=datetime.fromtimestamp(t0 / 1e9, tz=UTC) if t0 else datetime.now(UTC),
        duration_ms=max(0.0, (t_end - t0) / 1e6),
        services=services,
        resource={k: _display(v) for k, v in (resource_common or {}).items()},
        spans=spans,
        truncated=truncated,
    )


# Calls whose deferred evaluation *is* the work (a container process running).
_EFFECT_CALLS = (".withExec", ".asService", ".up", ".terminal")


def _resolve_effects(spans: list[Span], links: dict[str, list[str]]) -> None:
    """Fold Dagger's lazy execution back onto the call that defined it.

    A `Container.withExec` call span is recorded instantly (`dag.pending`);
    when something later forces it, the engine opens a passthrough span
    ("resume withExec") that *links* to the call and covers the real work.
    Dagger's UI shows that work on the call's row, so do the same: an exec
    call's bar moves to when it actually ran, it adopts the resume span's
    children and carries its failure. Other lazy calls (withDirectory,
    withoutMount, ...) only adopt children and failures; their resume spans
    mostly measure waiting on an upstream exec, which would just repeat the
    exec's bar. The passthrough spans then have no children and drop out of
    the tree on their own.
    """
    if not links:
        return
    by_id = {s.span_id: s for s in spans}
    resumes: dict[str, list[Span]] = {}
    for sid, targets in links.items():
        src = by_id.get(sid)
        if src is None or not src.passthrough:
            continue
        target = next((t for t in targets if t in by_id and t != sid), None)
        if target is not None:
            resumes.setdefault(target, []).append(src)
    if not resumes:
        return
    adopt: dict[str, str] = {}
    for tid, srcs in resumes.items():
        target = by_id[tid]
        if target.name.endswith(_EFFECT_CALLS):
            start = min(s.offset_ms for s in srcs)
            end = max(s.offset_ms + s.duration_ms for s in srcs)
            target.offset_ms, target.duration_ms = start, end - start
            target.cached = False
        failed = next((s for s in srcs if s.status == "error"), None)
        if failed and target.status != "error":
            target.status, target.status_message = "error", failed.status_message
        for s in srcs:
            adopt[s.span_id] = tid
    for s in spans:
        new_parent = adopt.get(s.parent_id or "")
        if new_parent and new_parent != s.span_id:
            s.parent_id = new_parent


def _q(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


# Resource attributes pulled back with every search hit, so results can be
# matched to a pipeline without fetching whole traces.
_SELECT = " | select(resource.woodpecker.pipeline, resource.service.name)"
_PLACEHOLDER_ROOT = "<root span not yet received>"


def build_traceql(sha: str | None, repo: str | None, services: list[str]) -> str:
    """TraceQL selector. Unscoped `.attr` matches span *or* resource attributes."""
    conds: list[str] = []
    if sha:
        conds.append(f'.git.sha = "{_q(sha)}"')
    if repo:
        short = repo.split("/")[-1]
        opts = {repo, short}
        conds.append("(" + " || ".join(f'.repo = "{_q(o)}"' for o in sorted(opts)) + ")")
    if not conds and services:
        conds.append("(" + " || ".join(f'resource.service.name = "{_q(s)}"' for s in services) + ")")
    return "{ " + " && ".join(conds) + " }" if conds else "{ }"


def _hit_attrs(t: dict[str, Any]) -> dict[str, Any]:
    """Selected attributes of a search hit (first value wins)."""
    out: dict[str, Any] = {}
    for ss in t.get("spanSets") or ([t["spanSet"]] if t.get("spanSet") else []):
        for sp in (ss or {}).get("spans") or []:
            for kv in sp.get("attributes") or []:
                if isinstance(kv, dict) and kv.get("key") and kv["key"] not in out:
                    out[kv["key"]] = attr_value(kv.get("value"))
    return out


def _summaries(raw: Any) -> list[TraceSummary]:
    traces = []
    for t in (raw or {}).get("traces") or []:
        tid = norm_id(t.get("traceID") or t.get("traceId"))
        if not tid:
            continue
        span_count = None
        for ss in t.get("spanSets") or ([t["spanSet"]] if t.get("spanSet") else []):
            if isinstance(ss, dict) and ss.get("matched") is not None:
                span_count = max(span_count or 0, int(ss.get("matched") or 0))
        attrs = _hit_attrs(t)
        root = t.get("rootTraceName")
        service = t.get("rootServiceName")
        if root == _PLACEHOLDER_ROOT or service == _PLACEHOLDER_ROOT:
            root, service = None, None
        pipeline = attrs.get("woodpecker.pipeline")
        traces.append(
            TraceSummary(
                trace_id=tid,
                root_name=root,
                service=service or attrs.get("service.name"),
                pipeline=str(pipeline) if pipeline not in (None, "") else None,
                start=parse_time(t.get("startTimeUnixNano")),
                duration_ms=(float(t["durationMs"]) if t.get("durationMs") is not None else None),
                span_count=span_count,
            )
        )
    return traces


def pick_for_pipeline(traces: list[TraceSummary], pipeline: int | None) -> list[TraceSummary]:
    """Traces of exactly this Woodpecker pipeline.

    Several pipelines often build the same commit (a push and a manual re-run,
    a PR and its merge), so the commit alone is ambiguous. Prefer traces
    stamped with this pipeline number; otherwise keep only traces that carry
    no pipeline number at all (other producers), never another pipeline's.
    """
    if pipeline is None:
        return traces
    want = str(pipeline)
    exact = [t for t in traces if t.pipeline == want]
    return exact or [t for t in traces if t.pipeline is None]


async def search_traces(
    hub: Hub,
    sha: str | None = None,
    repo: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 20,
    pipeline: int | None = None,
) -> TraceSearchOut:
    up = hub.tempo
    now = datetime.now(UTC)
    start = since or (now - SEARCH_LOOKBACK)
    end = until or now
    start = max(start, now - SEARCH_LOOKBACK)
    if end <= start:
        end = start + timedelta(minutes=1)
    q = build_traceql(sha, repo, hub.settings.service_names)
    window = {"limit": limit, "start": int(start.timestamp()), "end": int(end.timestamp()) + 1}
    try:
        raw = await up.get_json("/api/search", {"q": q + _SELECT, **window})
        if sha and repo and not (raw or {}).get("traces"):
            # Producers that only stamp git.sha (no `repo`) still match by commit.
            q = build_traceql(sha, None, hub.settings.service_names)
            raw = await up.get_json("/api/search", {"q": q + _SELECT, **window})
    except UpstreamError as exc:
        kept = await _snap_summaries(hub, pipeline, repo)
        if kept:
            return TraceSearchOut(upstream=snapshot(up, detail=exc.detail), query=q, traces=kept)
        return TraceSearchOut(upstream=snapshot(up, detail=exc.detail), problem=problem(exc), query=q)
    traces = pick_for_pipeline(_summaries(raw), pipeline)
    if not traces and pipeline is not None:
        # Tempo forgot the run (it does, long before its retention): use the collector's snapshots.
        traces = await _snap_summaries(hub, pipeline, repo)
    epoch = datetime.min.replace(tzinfo=UTC)
    traces.sort(key=lambda t: t.start or epoch, reverse=True)
    if pipeline is not None:
        q = q[:-2] + f' && .woodpecker.pipeline = "{pipeline}" }}'
    return TraceSearchOut(upstream=snapshot(up), query=q, traces=traces)


async def get_trace(hub: Hub, trace_id: str, live: bool = False) -> TraceOut:
    up = hub.tempo
    tid = norm_id(trace_id) or trace_id
    if not re.fullmatch(r"[0-9a-f]{16,32}", tid):
        return TraceOut(
            upstream=snapshot(up),
            problem=Problem(upstream="tempo", reason="invalid", detail="Not a trace id."),
        )
    try:
        raw = await up.get_json(f"/api/traces/{tid}", ttl=2 if live else 60)
    except UpstreamError as exc:
        kept = await _snap_trace(hub, tid)
        if kept is not None:
            return TraceOut(upstream=snapshot(up), trace=kept)
        if exc.status_code == 404:
            return TraceOut(
                upstream=snapshot(up),
                problem=Problem(upstream="tempo", reason="http", detail="Trace not found (yet)."),
            )
        return TraceOut(upstream=snapshot(up, detail=exc.detail), problem=problem(exc))
    return TraceOut(upstream=snapshot(up), trace=normalize_trace(raw, tid))


# ----------------------------------------------------------------- collector snapshots (app DB)


def _snap_store(hub: Hub):
    from app.routers.analytics import _maybe_store

    return _maybe_store(hub.settings)


async def _snap_summaries(hub: Hub, pipeline: int | None, repo: str | None) -> list[TraceSummary]:
    store = _snap_store(hub)
    if store is None or pipeline is None:
        return []
    try:
        rows = await asyncio.to_thread(store.snaps_for, str(pipeline), repo)
    except Exception:  # noqa: BLE001, a fallback must never turn into an error
        return []
    return [
        TraceSummary(
            trace_id=r["trace_id"],
            root_name=r.get("root"),
            service=r.get("service"),
            pipeline=r.get("pipeline"),
            start=r.get("started"),
            duration_ms=r.get("duration_ms"),
            span_count=r.get("span_count"),
        )
        for r in rows
    ]


async def _snap_trace(hub: Hub, tid: str) -> Trace | None:
    store = _snap_store(hub)
    if store is None:
        return None
    try:
        data = await asyncio.to_thread(store.get_snap, tid)
        return Trace.model_validate_json(gzip.decompress(data)) if data else None
    except Exception:  # noqa: BLE001
        return None


def _parse_log_line(line: str) -> tuple[str, str | None, str | None]:
    """Legacy collector `loki` exporter writes JSON lines: body/traceid/spanid/attributes."""
    text, span, stream, _keep = _parse_log_record(line)
    return text, span, stream


def _parse_log_record(line: str) -> tuple[str, str | None, str | None, bool]:
    """(text, span id, stream, keep). Dagger marks duplicate "verbose" copies
    (e.g. a `stdout` call echoing its result) and emits empty EOF markers per
    stream; its own UI hides both, and so do we."""
    try:
        obj = json.loads(line)
    except ValueError:
        return line, None, None, True
    if not isinstance(obj, dict):
        return line, None, None, True
    body = obj.get("body")
    if isinstance(body, dict):  # {"stringValue": ...}
        body = attr_value(body)
    text = body if isinstance(body, str) else (json.dumps(body) if body is not None else "")
    attrs = obj.get("attributes") or {}
    stream = None
    keep = True
    if isinstance(attrs, dict):
        s = attrs.get("stdio.stream")
        stream = {1: "stdout", 2: "stderr", "1": "stdout", "2": "stderr"}.get(s, str(s) if s else None)
        if _truthy(attrs.get(f"{DAGGER}logs.verbose")) or (_truthy(attrs.get("stdio.eof")) and not text):
            keep = False
    span = norm_id(obj.get("spanid") or obj.get("span_id") or obj.get("spanId"))
    return text, span, stream, keep


def _lines(text: str) -> list[str]:
    """Split a log record into display lines (a trailing newline ends the last line)."""
    parts = text.replace("\r\n", "\n").split("\n")
    if len(parts) > 1 and parts[-1] == "":
        parts.pop()
    return parts


async def trace_logs(
    hub: Hub, trace_id: str, start: datetime, end: datetime, span_id: str | None = None
) -> TraceLogsOut:
    up = hub.loki
    tid = norm_id(trace_id) or ""
    if not re.fullmatch(r"[0-9a-f]{16,32}", tid):
        return TraceLogsOut(upstream=snapshot(up))
    lo = start - timedelta(minutes=1)
    hi = end + timedelta(minutes=10)
    services = [s for s in hub.settings.service_names if _SAFE_VALUE.match(s)]
    # The collector's `loki` exporter labels streams job=<service.name> and
    # writes JSON lines carrying traceid/spanid; fall back to every OTLP stream.
    # Per-operation output (exec stdout/stderr) is exported by the *engine*
    # under its own service name, attributed to the call's span id.
    queries = []
    jobs = [*services, *(j for j in ENGINE_LOG_JOBS if j not in services)]
    if jobs:
        alt = "|".join(re.escape(s) for s in jobs)
        queries.append(f'{{job=~`{alt}`}} |= "{tid}"')
    queries.append(f'{{exporter="OTLP"}} |= "{tid}"')
    results: list[dict[str, Any]] = []
    try:
        for q in queries:
            raw = await up.get_json(
                "/loki/api/v1/query_range",
                {
                    "query": q,
                    "start": int(lo.timestamp() * 1e9),
                    "end": int(hi.timestamp() * 1e9),
                    "limit": MAX_LOG_LINES,
                    "direction": "forward",
                },
                ttl=5,
            )
            results = ((raw or {}).get("data") or {}).get("result") or []
            if results:
                break
    except UpstreamError as exc:
        return TraceLogsOut(upstream=snapshot(up, detail=exc.detail), problem=problem(exc))

    t0 = start.timestamp() * 1e9
    rows: list[tuple[int, SpanLog]] = []
    seen: set[tuple[int, str | None, str]] = set()
    for stream in results:
        meta = stream.get("stream") or {}
        for ts, line in stream.get("values") or []:
            text, span, std, keep = _parse_log_record(line)
            if not keep:
                continue
            span = span or norm_id(meta.get("span_id"))
            if span_id and span != span_id:
                continue
            ts_i = _ns(ts)
            if (ts_i, span, text) in seen:
                continue
            seen.add((ts_i, span, text))
            offset = max(0.0, (ts_i - t0) / 1e6)
            # Records are raw writes: one may hold many lines, or half of one.
            for piece in _lines(text):
                rows.append((ts_i, SpanLog(span_id=span, offset_ms=offset, stream=std, text=piece)))
    rows.sort(key=lambda r: r[0])
    return TraceLogsOut(
        upstream=snapshot(up), logs=[r for _, r in rows][:MAX_LOG_LINES], truncated=len(rows) >= MAX_LOG_LINES
    )
