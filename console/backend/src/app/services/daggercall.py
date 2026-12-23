"""Decode Dagger's `dagger.io/dag.call` span attribute into a short label.

The attribute is a base64 protobuf ``callpbv1.Call`` (dagql/call/callpbv1):

    Call     { 1 receiverDigest, 2 type, 3 field, 4 repeated Argument args, ... }
    Argument { 1 name, 2 Literal value }
    Literal  { oneof: 1 callDigest, 2 null, 3 bool, 4 enum, 5 int, 6 float,
               7 string, 8 List, 9 Object }
    List     { 1 repeated Literal }
    Object   { 1 repeated Argument }

Only enough is decoded to show a span's arguments the way Dagger's own UI
does (``withExec ["npm", "ci"]``). Anything unexpected returns ``None``, the
label is cosmetic and must never break trace rendering. Values of
secret-looking env vars are masked (real secrets are Secret objects and never
appear as literals, but a careless `withEnvVariable` shouldn't leak here).
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import struct

MAX_LABEL = 240
MAX_STRING = 96
_SECRETISH = re.compile(r"(TOKEN|SECRET|PASSW|PRIVATE|CREDENTIAL|API_?KEY|ACCESS_?KEY|AUTH)", re.I)
# Arguments Dagger adds for its own bookkeeping; never interesting to a human.
_SKIP_ARGS = {"execMD", "moduleContext", "experimentalPrivilegedNesting", "fromSessionScope"}


class _Bad(Exception):
    pass


def _varint(b: bytes, i: int) -> tuple[int, int]:
    shift = 0
    out = 0
    while True:
        if i >= len(b) or shift > 63:
            raise _Bad
        c = b[i]
        i += 1
        out |= (c & 0x7F) << shift
        shift += 7
        if c < 0x80:
            return out, i


def _fields(b: bytes) -> list[tuple[int, int, int | bytes]]:
    out: list[tuple[int, int, int | bytes]] = []
    i = 0
    while i < len(b):
        key, i = _varint(b, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            v, i = _varint(b, i)
            out.append((num, wire, v))
        elif wire == 2:
            n, i = _varint(b, i)
            if i + n > len(b):
                raise _Bad
            out.append((num, wire, b[i : i + n]))
            i += n
        elif wire == 1:
            out.append((num, wire, b[i : i + 8]))
            i += 8
        elif wire == 5:
            out.append((num, wire, b[i : i + 4]))
            i += 4
        else:
            raise _Bad
    return out


def _text(v: int | bytes) -> str:
    if not isinstance(v, bytes):
        raise _Bad
    return v.decode("utf-8", "replace")


def _literal(b: bytes, depth: int = 0) -> str | None:
    """Render one Literal; None for things not worth showing (object ids)."""
    if depth > 4:
        return "…"
    for num, wire, v in _fields(b):
        if num == 1:  # callDigest: a reference to another object (a Directory, a Secret…)
            return None
        if num == 2:
            return "null"
        if num == 3:
            return "true" if v else "false"
        if num == 4:
            return _text(v)
        if num == 5 and isinstance(v, int):
            return str(v - (1 << 64) if v >= 1 << 63 else v)
        if num == 6 and isinstance(v, bytes) and len(v) == 8:
            return f"{struct.unpack('<d', v)[0]:g}"
        if num == 7:
            text = _text(v)
            if len(text) > MAX_STRING:
                text = text[: MAX_STRING - 1] + "…"
            return json.dumps(text, ensure_ascii=False)
        if num == 8 and isinstance(v, bytes):
            items = [_literal(x, depth + 1) for n, w, x in _fields(v) if n == 1 and isinstance(x, bytes)]
            return "[" + ", ".join(x if x is not None else "…" for x in items) + "]"
        if num == 9:
            return "{…}"
    return None


def call_args(value: object) -> str | None:
    """Arguments of a Dagger call, rendered compactly.

    `["npm", "ci"]` for withExec, `"node:22"` for from, `name: "CI", value: "1"`
    for withEnvVariable. None when there are no displayable arguments.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        raw = base64.b64decode(value, validate=True)
        args: list[tuple[str, str]] = []
        for num, wire, v in _fields(raw):
            if num == 4 and wire == 2 and isinstance(v, bytes):
                name, lit = None, None
                for an, aw, av in _fields(v):
                    if an == 1 and aw == 2:
                        name = _text(av)
                    elif an == 2 and aw == 2 and isinstance(av, bytes):
                        lit = _literal(av)
                if name and lit is not None and name not in _SKIP_ARGS:
                    args.append((name, lit))
    except (_Bad, binascii.Error, ValueError, UnicodeError, struct.error):
        return None
    if not args:
        return None
    named = dict(args)
    if "value" in named and _SECRETISH.search(named.get("name", "")):
        args = [(k, '"•••"' if k == "value" else v) for k, v in args]
    label = args[0][1] if len(args) == 1 else ", ".join(f"{k}: {v}" for k, v in args)
    return label if len(label) <= MAX_LABEL else label[: MAX_LABEL - 1] + "…"
