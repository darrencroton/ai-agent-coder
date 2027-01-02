#!/usr/bin/env python3
"""Make, check, preview and publish a web page that follows work done by agents.

`<slug>/dashboard.json` is the only source of a page: nothing here reads logs, plans or anything else.
SKILL.md lists the commands and exit codes, and references/data.md the fields.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import difflib
import hashlib
import html
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows: no lock, so keep to one publisher at a time
    fcntl = None

SKILL = Path(__file__).resolve().parent.parent
GENERATOR = "agent dashboard skill"
DATA_FILE = "dashboard.json"

EXIT_FIX = 1
EXIT_STOP = 2
EXIT_NOT_LIVE = 3
MIN_SAMPLE = 3  # fewer finished cases than this is not enough to estimate from
MAX_FIGURE_BYTES = 5_000_000


class Stop(Exception):
    """Ends the command with messages that say what is wrong and what to do."""

    def __init__(self, messages: str | list[str], code: int = EXIT_STOP):
        self.messages = [messages] if isinstance(messages, str) else messages
        self.code = code
        super().__init__("\n".join(self.messages))


# --- The shape of the data file ------------------------------------------------


@dataclass(frozen=True)
class Text:
    limit: int = 2000


@dataclass(frozen=True)
class Choice:
    options: tuple[str, ...]


@dataclass(frozen=True)
class When:
    """A moment with its time zone; `day` also allows a date with no time."""

    day: bool = False


@dataclass(frozen=True)
class Number:
    whole: bool = False


@dataclass(frozen=True)
class Pattern:
    regex: str
    expected: str


@dataclass(frozen=True)
class Shape:
    required: dict[str, Any]
    optional: dict[str, Any]


@dataclass(frozen=True)
class Many:
    item: Any


MOMENT = When()
DAY = When(day=True)
URL = Pattern(r"https://[^\s<>\"']+", "a public web address starting https://")
LINKS = Many(Shape({"label": Text(120), "url": URL}, {}))
ID = Pattern(r"[a-z0-9][a-z0-9-]{0,39}", "a short name in lower-case letters, digits and hyphens")
SECTIONS = (
    "success parts finish team resources results decisions ideas figures problems links"  # what may be left out
).split()

ESTIMATE = Shape(
    {"earliest": DAY, "latest": DAY, "basis": Text(300), "sample": Number(whole=True), "made_at": DAY},
    {"earlier": Many(Shape({"earliest": DAY, "latest": DAY, "made_at": DAY, "why_changed": Text(300)}, {}))},
)
PART = Shape(
    {
        "id": ID,
        "title": Text(120),
        "status": Choice(("planned", "working", "waiting", "blocked", "done", "dropped")),
    },
    {
        "summary": Text(1200),
        "by": Many(Shape({"role": Text(80), "model": Text(80)}, {})),
        "checked": Text(400),
        "started": DAY,
        "finished": DAY,
        "estimate": ESTIMATE,
        "links": LINKS,
    },
)
DASHBOARD = Shape(
    {
        "schema": Choice(("1",)),
        "title": Text(90),
        "purpose": Text(240),
        "state": Choice(("planned", "working", "waiting", "paused", "blocked", "finished", "stopped")),
        "now": Text(700),
        "updated_at": MOMENT,
        "updates": Many(Shape({"at": MOMENT, "text": Text(2000)}, {"title": Text(120)})),
    },
    {
        "next_update_by": MOMENT,
        "waiting_on": Many(Shape({"who": Text(80), "what": Text(400)}, {"since": DAY})),
        "why": Text(2000),
        "success": Many(
            Shape(
                {"what": Text(300), "status": Choice(("not yet", "met", "partly met", "missed"))},
                {"how_checked": Text(300), "note": Text(400)},
            )
        ),
        "out_of_scope": Many(Text(300)),
        "parts": Many(PART),
        "total_changes": Many(
            Shape({"at": DAY, "from": Number(whole=True), "to": Number(whole=True), "why": Text(300)}, {})
        ),
        "finish": ESTIMATE,
        "results": Many(
            Shape(
                {"finding": Text(300), "at": DAY},
                {"detail": Text(2000), "how_sure": Text(300), "figure": Text(120), "links": LINKS},
            )
        ),
        "decisions": Many(
            Shape({"decision": Text(300), "why": Text(1200), "at": DAY}, {"by": Text(80), "links": LINKS})
        ),
        "ideas": Many(
            Shape(
                {"idea": Text(300), "status": Choice(("open", "being tried", "adopted", "set aside"))},
                {"detail": Text(1200)},
            )
        ),
        "figures": Many(Shape({"file": Text(120), "alt": Text(600), "caption": Text(600)}, {"at": DAY})),
        "team": Many(Shape({"role": Text(80), "model": Text(80), "does": Text(300)}, {})),
        "resources": Many(
            Shape(
                {
                    "label": Text(80),
                    "used": Number(),
                    "unit": Text(40),
                    "covers": Text(300),
                    "how_known": Choice(("measured", "estimated")),
                    "as_of": DAY,
                },
                {"limit": Number()},
            )
        ),
        "problems": Many(
            Shape(
                {"problem": Text(300), "status": Choice(("open", "fixed", "accepted")), "at": DAY},
                {"detail": Text(1200)},
            )
        ),
        "terms": Many(Shape({"term": Text(60), "meaning": Text(400)}, {})),
        "held": Many(Shape({"what": Text(120), "why": Text(300)}, {"until": Text(200)})),
        "visibility": Shape({"leave_out": Many(Choice(tuple(SECTIONS))), "note": Text(300)}, {}),
        "links": LINKS,
        "kept_by": Shape({"role": Text(80), "model": Text(80)}, {}),
    },
)
SITE = Shape({"title": Text(90), "url": URL}, {"intro": Text(400)})


def parse_when(value: str) -> datetime | None:
    """A time with a zone, or a date (taken as the start of that day, UTC)."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if is_day(value):
        return parsed.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else None


def is_day(value: str) -> bool:
    return re.fullmatch(r"\d{4}-\d\d-\d\d", value) is not None


def shape_errors(value: Any, kind: Any, where: str) -> list[str]:
    """Every way in which `value` is not what the field at `where` expects."""
    match kind:
        case Shape(required, optional):
            if not isinstance(value, dict):
                return [f"{where}: expected an object with {listed(required)}, found {described(value)}"]
            known = required | optional
            errors = []
            for name in value:
                if name not in known:
                    close = difflib.get_close_matches(name, known, n=1)
                    hint = f" Did you mean `{close[0]}`?" if close else ""
                    errors.append(f"{join(where, name)}: unknown field.{hint} This place accepts {listed(known)}")
            for name in required:
                if name not in value:
                    errors.append(f"{join(where, name)}: missing. Add it: {expectation(required[name])}")
            for name, item in value.items():
                if name in known:
                    errors += shape_errors(item, known[name], join(where, name))
            return errors
        case Many(item):
            if not isinstance(value, list):
                return [f"{where}: expected a list [...], found {described(value)}"]
            return [e for i, entry in enumerate(value) for e in shape_errors(entry, item, f"{where}[{i}]")]
        case Text(limit):
            if isinstance(value, str) and value.strip():
                if len(value) > limit:
                    return [f"{where}: {len(value)} characters, and the limit is {limit}. Shorten it"]
                if bad := [c for c in value if unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\t"]:
                    return [f"{where}: contains the control character {bad[0]!r}. Remove it"]
                return []
        case Choice(options):
            if str(value) in options and not isinstance(value, bool):
                return []
        case Pattern(regex, _):
            if isinstance(value, str) and re.fullmatch(regex, value):
                return []
        case Number(whole):
            ok = isinstance(value, int) or (isinstance(value, float) and not whole and value < float("inf"))
            if ok and not isinstance(value, bool) and value >= 0:
                return []
        case When(day):
            if isinstance(value, str) and parse_when(value) and (day or not is_day(value)):
                return []
    return [f"{where}: expected {expectation(kind)}, found {described(value)}"]


def expectation(kind: Any) -> str:
    match kind:
        case Text(limit):
            return f"text of 1 to {limit} characters"
        case Choice(options):
            return "one of " + ", ".join(f'"{o}"' for o in options)
        case Pattern(_, expected):
            return expected
        case Number(whole):
            return "a whole number, not negative" if whole else "a number, not negative and without quotes or a unit"
        case When(day):
            moment = 'a time with its zone, such as "2030-05-01T14:00:00+01:00"'
            return f'a date such as "2030-05-01", or {moment}' if day else moment
        case Many(item):
            return f"a list; each entry is {expectation(item)}"
        case Shape(required, _):
            return f"an object with {listed(required)}"
    raise AssertionError(kind)


def join(where: str, name: str) -> str:
    return f"{where}.{name}" if where else name


def listed(names: Any) -> str:
    return ", ".join(f"`{n}`" for n in names)


def described(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 60 else text[:57] + "..."


def sense_errors(data: dict, now: datetime) -> list[str]:
    """What the fields say about one another, once each has the right shape."""
    errors = []
    when = parse_when
    parts = data.get("parts", [])
    updated = when(data["updated_at"])
    if updated > now + timedelta(minutes=5):
        errors.append("updated_at: this is in the future. Give the time of the latest change")
    if not data["updates"]:
        errors.append("updates: empty. Add the first update, with `at` and `text`")
    seen: set[datetime] = set()
    for i, update in enumerate(data["updates"]):
        at = when(update["at"])
        if at in seen:
            errors.append(f"updates[{i}].at: another update has this time. Each needs its own; it is their identity")
        if at > updated:
            errors.append(f"updates[{i}].at: later than updated_at. Set updated_at to the latest update's time")
        seen.add(at)
    if data["state"] in ("finished", "stopped"):
        if "next_update_by" in data:
            errors.append(f'next_update_by: the state is "{data["state"]}", so remove this field')
    elif "next_update_by" not in data:
        errors.append("next_update_by: missing. Say when the next update will come, even if there is no news by then")
    elif when(data["next_update_by"]) <= updated:
        errors.append("next_update_by: must be later than updated_at")
    if data["state"] == "waiting" and not data.get("waiting_on"):
        errors.append('waiting_on: missing. The state is "waiting", so say who is waited on, and for what')
    if data["state"] == "planned" and any(p["status"] in ("working", "done") for p in parts):
        errors.append('state: "planned", but a part is under way or done. Set the state to "working"')
    ids = [p["id"] for p in parts]
    for i, part in enumerate(parts):
        where = f"parts[{i}] ({part['id']})"
        if part["id"] in ids[:i]:
            errors.append(f"{where}.id: used twice. Give each part its own id")
        if part["status"] == "done":
            for name, need in (
                ("by", "who did it: a role and a model"),
                ("checked", 'how it was checked; "Not checked" is an answer'),
                ("finished", "when it was finished"),
            ):
                if not part.get(name):
                    errors.append(f"{where}.{name}: missing. A finished part says {need}")
        elif "finished" in part:
            errors.append(f'{where}.finished: the status is "{part["status"]}". Remove this, or set the status to done')
        if "started" in part and "finished" in part:
            if bounds(part["started"], part["finished"])[0] > bounds(part["finished"], part["started"])[1]:
                errors.append(f"{where}.finished: earlier than started")
    estimates = [(f"parts[{i}].estimate", p["estimate"]) for i, p in enumerate(parts) if "estimate" in p]
    estimates += [("finish", data["finish"])] if "finish" in data else []
    for where, estimate in estimates:
        for path, one in [(where, estimate)] + [
            (f"{where}.earlier[{i}]", e) for i, e in enumerate(estimate.get("earlier", []))
        ]:
            if bounds(one["earliest"], one["latest"])[0] > bounds(one["latest"], one["earliest"])[1]:
                errors.append(f"{path}: `earliest` is after `latest`. Swap them")
    changes = data.get("total_changes", [])
    total = len(counted(parts))
    if changes and changes[-1]["to"] != total:
        errors.append(
            f"total_changes: the last entry ends at {changes[-1]['to']}, but there are {total} parts (not counting "
            "dropped ones). Add an entry that says when the number changed and why"
        )
    files = [f["file"] for f in data.get("figures", [])]
    for i, name in enumerate(files):
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*\.(png|jpe?g|svg|webp)", name):
            errors.append(
                f"figures[{i}].file: expected a plain file name such as rainfall.png, in lower case, ending in .png, "
                ".jpg, .jpeg, .svg or .webp, with the file in the dashboard's figures folder"
            )
        if name in files[:i]:
            errors.append(f"figures[{i}].file: listed twice. Keep one entry for each file")
    for i, result in enumerate(data.get("results", [])):
        if "figure" in result and result["figure"] not in files:
            errors.append(f"results[{i}].figure: no entry in `figures` has the file {described(result['figure'])}")
    terms = [t["term"].casefold() for t in data.get("terms", [])]
    errors += [f"terms[{i}].term: defined twice. Keep one" for i, t in enumerate(terms) if t in terms[:i]]
    for name in data.get("visibility", {}).get("leave_out", []):
        if data.get(name) or (name == "links" and any("links[" in where for where, _ in strings(data))):
            errors.append(
                f"{name}: the user asked for this section to be left out (visibility.leave_out). Take it out of this "
                "file, which is public, and keep it somewhere private"
            )
    return errors


def counted(parts: list[dict]) -> list[dict]:
    return [p for p in parts if p["status"] != "dropped"]


def bounds(value: str, other: str | None = None) -> tuple[datetime, datetime]:
    """The first and last moment that a time can mean. A date is a whole day, in the zone of the
    time that it is compared with, if that has one."""
    if not is_day(value):
        return parse_when(value), parse_when(value)
    zone = parse_when(other).tzinfo if other else UTC
    start = datetime.fromisoformat(value).replace(tzinfo=zone)
    return start, start + timedelta(days=1, microseconds=-1)


def no_repeats(pairs: list[tuple[str, Any]]) -> dict:
    found: dict[str, Any] = {}
    for name, value in pairs:
        if name in found:
            raise Stop(f'the field "{name}" appears twice in one object. Keep one of them', EXIT_FIX)
        found[name] = value
    return found


def parse_json(text: str, name: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=no_repeats)
    except json.JSONDecodeError as error:
        raise Stop(
            f"{name}, line {error.lineno}, column {error.colno}: not valid JSON ({error.msg}). Common causes: a missing "
            'or extra comma, or a " inside text, which must be written \\"',
            EXIT_FIX,
        ) from error
    except Stop as error:
        raise Stop(f"{name}: {error.messages[0]}", EXIT_FIX) from error


def validate(data: Any, now: datetime) -> None:
    errors = shape_errors(data, DASHBOARD, "") or sense_errors(data, now)
    if errors:
        raise Stop(errors, EXIT_FIX)


def advice(data: dict, now: datetime) -> list[str]:
    """Worth a look, but no reason to refuse."""
    notes = []
    for where, text in strings(data):
        if re.search(r"\*\*\w|\]\(http|^#+ |`", text, re.M):
            notes.append(f"{where}: looks like Markdown, which the page shows as typed. Use plain sentences")
    for i, part in enumerate(data.get("parts", [])):
        if part["status"] not in ("done", "dropped") and "estimate" in part:
            if bounds(part["estimate"]["latest"])[1] < now:
                notes.append(f"parts[{i}] ({part['id']}).estimate: this has passed. Revise it and say why")
    if "next_update_by" in data and parse_when(data["next_update_by"]) <= now:
        notes.append("next_update_by: this has passed, so the page tells its readers that it may be out of date")
    return notes


def strings(value: Any, where: str = "") -> Iterator[tuple[str, str]]:
    """Every piece of text in the data, with the place it came from."""
    if isinstance(value, dict):
        for name, item in value.items():
            yield from strings(item, join(where, name))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from strings(item, f"{where}[{i}]")
    elif isinstance(value, str):
        yield where, value


# --- Figures ---------------------------------------------------------------------

PNG_KEEP = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"sBIT", b"bKGD", b"pHYs"}
PNG_KEEP |= {b"acTL", b"fcTL", b"fdAT"}  # animation
WEBP_KEEP = {b"VP8 ", b"VP8L", b"VP8X", b"ALPH"}  # codespell:ignore alph
SVG_NS = "http://www.w3.org/2000/svg"
XLINK = "http://www.w3.org/1999/xlink"
XML_NS = "http://www.w3.org/XML/1998/namespace"
SVG_TAGS = set(
    """svg g defs symbol use switch path rect circle ellipse line polyline polygon text tspan textPath title desc style
    clipPath mask pattern marker linearGradient radialGradient stop image filter feBlend feColorMatrix
    feComponentTransfer feComposite feConvolveMatrix feDiffuseLighting feDisplacementMap feDistantLight feDropShadow
    feFlood feFuncA feFuncB feFuncG feFuncR feGaussianBlur feMerge feMergeNode feMorphology feOffset fePointLight
    feSpecularLighting feSpotLight feTile feTurbulence""".split()
)


def clean_figure(content: bytes, name: str) -> bytes:
    """The same picture without hidden information, or a Stop that says why it cannot be used.

    Cleaning a clean figure changes nothing, which is how `publish` recognises one.
    """
    if len(content) > MAX_FIGURE_BYTES:
        raise Stop(
            f"{name}: {len(content) / 1e6:.1f} MB. Save it smaller than {MAX_FIGURE_BYTES // 10**6} MB", EXIT_FIX
        )
    cleaners: dict[str, Callable[[bytes], bytes]] = {
        "png": clean_png,
        "jpg": clean_jpeg,
        "jpeg": clean_jpeg,
        "webp": clean_webp,
        "svg": clean_svg,
    }
    kind = name.rsplit(".", 1)[-1].lower()
    if kind not in cleaners:
        raise Stop(f"{name}: not a PNG, JPEG, SVG or WebP file. Save the figure as one of these", EXIT_FIX)
    try:
        return cleaners[kind](content)
    except (ValueError, struct.error, IndexError) as error:
        raise Stop(f"{name}: {error}. Save the figure again from the program that made it", EXIT_FIX) from error


def clean_png(content: bytes) -> bytes:
    if not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("this is not a PNG file, whatever its name says")
    out, at, kind = [content[:8]], 8, b""
    while kind != b"IEND":
        (size,) = struct.unpack(">I", content[at : at + 4])
        kind, end = content[at + 4 : at + 8], at + 12 + size
        if zlib.crc32(content[at + 4 : end - 4]) != struct.unpack(">I", content[end - 4 : end])[0]:
            raise ValueError("the PNG file is damaged")
        if kind in PNG_KEEP:
            out.append(content[at:end])
        elif not kind[0] & 0x20:  # an upper-case first letter means that the picture needs it
            raise ValueError(f"the PNG file has a part of an unknown kind ({kind.decode('latin-1')})")
        at = end
    return b"".join(out)


def clean_jpeg(content: bytes) -> bytes:
    if not content.startswith(b"\xff\xd8"):
        raise ValueError("this is not a JPEG file, whatever its name says")
    out, at = [b"\xff\xd8"], 2
    while True:
        if content[at] != 0xFF:
            raise ValueError("the JPEG file is damaged")
        marker = content[at + 1]
        if marker == 0xFF:  # padding
            at += 1
            continue
        if marker == 0xD9:
            return b"".join(out) + b"\xff\xd9"
        (size,) = struct.unpack(">H", content[at + 2 : at + 4])
        end = at + 2 + size
        if size < 2 or end > len(content):
            raise ValueError("the JPEG file is damaged")
        segment = content[at:end]
        if marker == 0xE0 and segment[4:9] == b"JFIF\0":
            out.append(b"\xff\xe0\x00\x10" + segment[4:16] + b"\0\0")  # without its thumbnail
        elif marker == 0xEE and segment[4:9] == b"Adobe":
            out.append(segment)  # says how the colours are stored
        elif marker == 0xE1 and segment[4:10] == b"Exif\0\0" and exif_orientation(segment[10:]) != 1:
            raise ValueError("the picture needs its hidden information to be the right way up. Rotate it and save it")
        elif not (0xE0 <= marker <= 0xEF or marker == 0xFE):
            out.append(segment)
        at = end
        if marker == 0xDA:  # the picture itself, up to the next real marker
            start = at
            while not (content[at] == 0xFF and content[at + 1] != 0 and not 0xD0 <= content[at + 1] <= 0xD7):
                at += 1
            out.append(content[start:at])


def exif_orientation(tiff: bytes) -> int:
    order = "<" if tiff[:2] == b"II" else ">"
    (start,) = struct.unpack(order + "I", tiff[4:8])
    (count,) = struct.unpack(order + "H", tiff[start : start + 2])
    for i in range(count):
        entry = tiff[start + 2 + 12 * i :][:12]
        if struct.unpack(order + "H", entry[:2])[0] == 0x0112:
            return struct.unpack(order + "H", entry[8:10])[0]
    return 1


def clean_webp(content: bytes) -> bytes:
    if content[:4] != b"RIFF" or content[8:12] != b"WEBP":
        raise ValueError("this is not a WebP file, whatever its name says")
    out, at, stop = [], 12, 8 + struct.unpack("<I", content[4:8])[0]
    if stop > len(content):
        raise ValueError("the WebP file is damaged")
    while at < stop:
        kind = content[at : at + 4]
        (size,) = struct.unpack("<I", content[at + 4 : at + 8])
        end = at + 8 + size
        if end > stop:
            raise ValueError("the WebP file is damaged")
        body = content[at + 8 : end]
        if kind in (b"ANIM", b"ANMF"):
            raise ValueError("a moving WebP picture cannot be cleaned of hidden information. Use a still one")
        if kind in WEBP_KEEP:
            if kind == b"VP8X":
                body = bytes([body[0] & 0x10]) + body[1:]  # keep the transparency flag only
            out.append(kind + struct.pack("<I", size) + body + b"\0" * (size % 2))
        at = end + size % 2
    picture = b"WEBP" + b"".join(out)
    return b"RIFF" + struct.pack("<I", len(picture)) + picture


def clean_svg(content: bytes) -> bytes:
    text = content.decode("utf-8-sig")
    if "<!ENTITY" in text or re.search(r"<!DOCTYPE[^>]*\[", text):
        raise ValueError("the SVG file defines its own entities, which are not allowed")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise ValueError(f"the SVG file is not valid ({error})") from error
    if root.tag != f"{{{SVG_NS}}}svg":
        raise ValueError("this is not an SVG file, whatever its name says")
    clean_svg_element(root)
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK)
    return (ET.tostring(root, encoding="unicode").strip() + "\n").encode()


def clean_svg_element(element: ET.Element) -> None:
    for child in list(element):
        space, _, tag = child.tag[1:].rpartition("}") if child.tag[0] == "{" else ("", "", child.tag)
        if space != SVG_NS or tag == "metadata":
            if (child.tail or "").strip():
                raise ValueError("the SVG file mixes its text with the notes of the program that made it")
            element.remove(child)
        elif tag not in SVG_TAGS:
            raise ValueError(
                f"the SVG file contains <{tag}>. Scripts, links, animation and web content are not allowed"
            )
        else:
            clean_svg_element(child)
    if element.tag == f"{{{SVG_NS}}}style":
        check_css(element.text or "")
    for name, value in list(element.attrib.items()):
        space, _, plain = name[1:].rpartition("}") if name[0] == "{" else ("", "", name)
        if space not in ("", XLINK, XML_NS):
            del element.attrib[name]
        elif plain.lower().startswith("on"):
            raise ValueError(f"the SVG file contains a script (the attribute {plain})")
        elif plain == "href":
            element.attrib[name] = clean_reference(value.strip())
        elif plain in ("base", "src"):
            raise ValueError(f"the SVG file refers to something outside itself (the attribute {plain})")
        elif plain == "style" or "url" in value.lower() or "\\" in value:
            check_css(value)


def clean_reference(value: str) -> str:
    if value.startswith("#"):
        return value
    if found := re.fullmatch(r"data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=\s]+)", value):
        kind, body = found.groups()
        picture = clean_figure(base64.b64decode(body), f"the picture inside.{kind}")
        return f"data:image/{kind};base64,{base64.b64encode(picture).decode()}"
    raise ValueError("the SVG file refers to something outside itself. Put everything it needs inside it")


def check_css(css: str) -> None:
    rest = re.sub(r"url\(\s*([\"']?)#[^)\"'\s]+\1\s*\)", "", css)
    if re.search(r"url\s*\(|@import|image-set|src\s*\(|//|\\|expression", rest, re.I):
        raise ValueError("the SVG file's styles refer to something outside the file, or hide what they refer to")


# --- The safety gate -------------------------------------------------------------

# Names the kind of leak and never the text, because reports end up in logs.
LEAKS: list[tuple[str, re.Pattern]] = [
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    (
        "a credential",
        re.compile(
            r"""\b(?:AKIA|ASIA)[0-9A-Z]{16}\b | \bgh[pousr]_[A-Za-z0-9]{30,} | \bgithub_pat_\w{30,}
            | \bglpat-[\w-]{20,} | \bxox[abeoprs]-[\w-]{10,} | \bsk-[A-Za-z0-9_-]{20,} | \b[sr]k_live_\w{16,}
            | \bAIza[\w-]{35} | \bhf_[A-Za-z0-9]{30,} | \bnpm_[A-Za-z0-9]{36} | \bpypi-[\w-]{50,}
            | \beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]+ | \b\d{8,10}:AA[\w-]{32,}
            | hooks\.slack\.com/services/\w | discord(?:app)?\.com/api/webhooks/\d""",
            re.X,
        ),
    ),
    (
        "a credential",
        re.compile(
            r"""(?i)\b(?:api[ _-]?key|access[ _-]?key|client[ _-]?secret|secret|token|passw(?:or)?d|passphrase)\b
            ["']?\s*(?:[:=]|\bis\b)\s*["']?(?=[^\s"']*\d)(?=[^\s"']*[a-z])[^\s"']{8,}""",
            re.X,
        ),
    ),
    ("a credential", re.compile(r"(?i)\bbearer\s+(?=\S*\d)[\w.~+/-]{20,}")),
    ("a web address with a password in it", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@<>\"']+:[^\s/@<>\"']+@", re.I)),
    (
        "an email address",
        re.compile(
            r"""(?<![\w.+-])(?!(?:no-?reply|git)@)[\w.+-]+@(?!users\.noreply\.github\.com\b)
            (?!example\.(?:com|org|net)\b)(?:[\w-]+\.)+(?!example\b|invalid\b)[a-z]{2,}\b""",
            re.X | re.I,
        ),
    ),
    (
        "a private file path",
        re.compile(
            r"""(?<![\w.])(?:/(?:Users|home|Volumes|root|mnt|media|scratch|private/(?:var|tmp|etc)|var/folders)/[\w.~-]+
            | ~/[\w.-]+ | file://) | \b[A-Za-z]:\\+[\w.]+ | (?:^|[\s"'(=])/(?:[\w.-]+/){2,}[\w.-]+""",
            re.X,
        ),
    ),
    (
        "a private network address",
        re.compile(
            r"""(?<![\d.])(?:10\.\d{1,3}|127\.\d{1,3}|169\.254|192\.168|172\.(?:1[6-9]|2\d|3[01])
            |100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}(?![\d.]*\d) | \blocalhost:\d+
            | (?<![\w:])f(?:e80|[cd][0-9a-f]{2}):(?:[0-9a-f]{0,4}:){1,6}[0-9a-f]{0,4}""",
            re.X | re.I,
        ),
    ),
    (
        "a private host name",
        re.compile(
            r"\b[\w-]+\.(?:local|internal|lan|corp|intranet|localdomain|home\.arpa)\b(?![\w(]|\.\w)"
            r"|\b[a-z_][\w-]*@(?:[\w-]+:|[a-z][\w-]*\d\b)",
            re.I,
        ),
    ),
]
PHONE = re.compile(
    r"(?<![\w.+])(?:\+\d(?:[ ()-]{0,2}\d){8,13}|\(0?\d{2,4}\) ?\d{3,4}[ -]\d{3,4}|0\d{3} \d{3} \d{3})(?!\d)"
)


@dataclass
class Gate:
    """What must not be published: the shapes above, and exact terms, each with what to call it."""

    terms: list[tuple[str, str]]
    source: str

    def leaks(self, text: str, prose: bool = True) -> list[str]:
        found = [kind for kind, pattern in LEAKS if pattern.search(text)]
        if prose and PHONE.search(text):
            found.append("a telephone number")
        plain = f" {normalised(text)} "
        return list(dict.fromkeys(found + [called for term, called in self.terms if f" {term} " in plain]))


def normalised(text: str) -> str:
    """Lower case, with everything but letters and digits as single spaces, so that
    `Blue Heron`, `blue-heron` and `BLUE_HERON` are one term."""
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))


def load_gate(clone: Clone) -> Gate:
    """This computer's name and home folder, and the user's private list."""
    terms = [(normalised(str(Path.home())), "this computer's own home folder")]
    host = socket.gethostname().split(".")[0]
    if len(host) >= 5 and re.search(r"[\d-]", host):  # otherwise it may be an ordinary word
        terms.append((normalised(host), "this computer's own host name"))
    path = clone.path.with_name(f"{clone.path.name}-private-terms.txt")
    if not path.is_file():
        return Gate(terms, f"no private list at {path.name} beside the clone")
    listed_terms = [
        (term, f"line {number} of the private list")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if not line.lstrip().startswith("#") and (term := normalised(line))
    ]
    return Gate(terms + listed_terms, f"private list: {plural(len(listed_terms), 'term')}")


def scan_file(name: str, content: bytes, gate: Gate) -> list[str]:
    """Where a file to be published holds something that must not be."""
    found = [f"the file name {described(name)}: {kind}" for kind in gate.leaks(name, prose=False)]
    suffix = name.rsplit(".", 1)[-1]
    if suffix in ("png", "jpg", "jpeg", "webp"):
        return found  # pixels: cleaned of everything else, and nothing here can read them
    text = content.decode("utf-8", "replace")
    if suffix == "json":
        places = list(strings(parse_json(text, name)))
    else:
        if suffix == "svg":
            text = re.sub(r"data:image/[a-z]+;base64,[^\"']+", "", text)
            words = list(ET.fromstring(text).itertext())  # joined both ways: one label can be drawn in pieces
            found += [f"{name}, its text: {k}" for k in gate.leaks(" ".join(words) + "\n" + "".join(words))]
        places = [(f"line {i}", html.unescape(line)) for i, line in enumerate(text.splitlines(), 1)]
    for where, value in places:
        found += [f"{name}, {where}: {kind}" for kind in gate.leaks(value, prose=suffix == "json")]
    return found


def refuse_leaks(found: list[str], gate: Gate) -> None:
    if found:
        raise Stop(
            list(dict.fromkeys(found))
            + [
                "Nothing was published. Each line names a place and what it seems to hold; the text itself is not "
                "repeated here. Reword it, without the detail. A false alarm is also reworded: this check has no "
                f"off switch ({gate.source})"
            ],
            EXIT_FIX,
        )


# --- The page ----------------------------------------------------------------------

STATE_WORDS = {
    "planned": ("Not started yet", "planned"),
    "working": ("Work is under way", "working"),
    "waiting": ("Waiting for someone", "waiting"),
    "paused": ("Paused", "waiting"),
    "blocked": ("Blocked", "blocked"),
    "finished": ("Finished", "done"),
    "stopped": ("Stopped", "dropped"),
}
PART_WORDS = {
    "done": "Done",
    "working": "Under way",
    "waiting": "Waiting",
    "blocked": "Blocked",
    "planned": "To come",
    "dropped": "Dropped",
}
ICONS = {  # shapes differ, so that colour is never the only sign
    "done": '<circle cx="8" cy="8" r="7" class="f"/><path d="M4.6 8.3l2.3 2.3 4.5-4.9" class="k"/>',
    "working": '<circle cx="8" cy="8" r="6" class="s"/><path d="M8 2a6 6 0 0 1 0 12z" class="f"/>',
    "waiting": '<circle cx="8" cy="8" r="6" class="s"/><path d="M6.2 5.4v5.2M9.8 5.4v5.2" class="s"/>',
    "blocked": '<rect x="1.5" y="1.5" width="13" height="13" rx="2" class="f"/><path d="M4.5 8h7" class="k"/>',
    "planned": '<circle cx="8" cy="8" r="6" class="s"/>',
    "dropped": '<circle cx="8" cy="8" r="6" class="s"/><path d="M5.5 5.5l5 5M10.5 5.5l-5 5" class="s"/>',
}
SUCCESS_ICONS = {"met": "done", "partly met": "working", "missed": "blocked", "not yet": "planned"}
IDEA_ICONS = {"adopted": "done", "being tried": "working", "set aside": "dropped", "open": "planned"}
PROBLEM_ICONS = {"fixed": "done", "accepted": "waiting", "open": "blocked"}
MONTHS = "January February March April May June July August September October November December".split()


def esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


def icon(kind: str) -> str:
    return f'<svg class="icon {kind}" viewBox="0 0 16 16" aria-hidden="true">{ICONS[kind]}</svg>'


def label(kind: str, words: str) -> str:
    return f'<span class="label {kind}">{icon(kind)}{esc(words)}</span>'


def day_words(value: str) -> str:
    at = datetime.fromisoformat(value)
    return f"{at.day} {MONTHS[at.month - 1]} {at.year}"


def iso(value: str) -> str:
    """The one spelling of a time that every browser reads, whatever the data file uses."""
    return value if is_day(value) else datetime.fromisoformat(value).astimezone(UTC).isoformat()


def when_html(value: str) -> str:
    """The time as written, which the page's script turns into the reader's own."""
    if is_day(value):
        return f'<time datetime="{value}">{day_words(value)}</time>'
    at = datetime.fromisoformat(value)
    zone = at.strftime("%z")
    zone = "UTC" if zone.strip("+-0") == "" else f"UTC{zone[:3]}:{zone[3:5]}"
    return f'<time datetime="{iso(value)}" data-moment>{day_words(value)}, {at:%H:%M} ({zone})</time>'


def span_html(first: str, last: str) -> str:
    """Two days as one range, `5 to 7 May 2030`, or two times in full."""
    if not (is_day(first) and is_day(last)):
        return f"{when_html(first)} to {when_html(last)}"
    a, b = datetime.fromisoformat(first), datetime.fromisoformat(last)
    if a.date() == b.date():
        return day_words(first)
    start = str(a.day)
    if (a.year, a.month) != (b.year, b.month):
        start += f" {MONTHS[a.month - 1]}" + (f" {a.year}" if a.year != b.year else "")
    return f"{start} to {day_words(last)}"


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def amount(value: float, unit: str) -> str:
    money = re.search(r"[$€£¥]|\b(dollars?|euros?|pounds?|USD|EUR|GBP|AUD)\b", unit)
    text = f"{value:,}"
    return text + "0" if money and re.search(r"\.\d$", text) else text


class Page:
    """Builds the HTML of one dashboard from its data and nothing else."""

    def __init__(self, data: dict):
        self.data = data
        self.terms = {t["term"].casefold(): (i, t) for i, t in enumerate(data.get("terms", []))}
        names = sorted((re.escape(t["term"]) for t in data.get("terms", [])), key=len, reverse=True)
        self.term_pattern = re.compile(rf"(?<!\w)({'|'.join(names)})(s?)(?!\w)", re.I) if names else None
        self.linked: set[str] = set()

    def text(self, value: str) -> str:
        """Escaped text, with the first use of each term in a section linked to its meaning."""
        if not self.term_pattern:
            return esc(value)
        out, at = [], 0
        for found in self.term_pattern.finditer(value):
            key = found[1].casefold()
            if key in self.linked:
                continue
            self.linked.add(key)
            number, term = self.terms[key]
            out.append(esc(value[at : found.start()]))
            out.append(f'<a class="term" href="#term-{number}" title="{esc(term["meaning"])}">{esc(found[0])}</a>')
            at = found.end()
        return "".join(out) + esc(value[at:])

    def sentence(self, value: str) -> str:
        """Text that others follow on the same line."""
        return self.text(value if value.rstrip()[-1] in ".!?…”)" else value.rstrip() + ".")

    def prose(self, value: str, css: str = "") -> str:
        css = f' class="{css}"' if css else ""
        return "".join(f"<p{css}>{self.text(p.strip())}</p>" for p in re.split(r"\n\s*\n", value) if p.strip())

    def links(self, item: dict) -> str:
        if not item.get("links"):
            return ""
        found = (f'<a href="{esc(k["url"])}" rel="noopener">{esc(k["label"])}</a>' for k in item["links"])
        return f'<p class="links">{" · ".join(found)}</p>'

    def figure(self, entry: dict) -> str:
        source = f"figures/{esc(entry['file'])}"
        when = f' <span class="meta">{when_html(entry["at"])}</span>' if "at" in entry else ""
        return (
            f'<figure><a href="{source}"><img src="{source}" alt="{esc(entry["alt"])}" loading="lazy"></a>'
            f"<figcaption>{self.text(entry['caption'])}{when}</figcaption></figure>"
        )

    def estimate(self, one: dict, done_at: str | None = None) -> str:
        """A range and what it rests on, or that there is too little to give one."""
        if done_at:
            if one["sample"] < MIN_SAMPLE:
                return ""
            first, last = one["earliest"], one["latest"]
            if bounds(done_at, last)[0] > bounds(last, done_at)[1]:
                how = "later than"
            else:
                how = "earlier than" if bounds(done_at, first)[1] < bounds(first, done_at)[0] else "within"
            return f'<p class="meta">Finished {how} the estimate, which was {span_html(first, last)}.</p>'
        if one["sample"] < MIN_SAMPLE:
            cases = f"only {plural(one['sample'], 'similar case')}" if one["sample"] else "no similar cases"
            return (
                f'<p class="meta"><strong>No estimate yet.</strong> There is too little to go on: {cases} so far. '
                f"{self.sentence(one['basis'])}</p>"
            )
        text = (
            f'<p class="estimate" data-latest="{iso(one["latest"])}"><strong>Likely to finish '
            f"{span_html(one['earliest'], one['latest'])}.</strong> "
            f'<span class="meta">From {plural(one["sample"], "similar case")}: {self.sentence(one["basis"])} '
            f"Estimated {when_html(one['made_at'])}.</span></p>"
        )
        for old in one.get("earlier", []):
            text += (
                f'<p class="meta">Before that, the estimate of {when_html(old["made_at"])} was '
                f"{span_html(old['earliest'], old['latest'])}. It changed because: {self.sentence(old['why_changed'])}</p>"
            )
        return text

    # The sections, in the order in which they are read.

    def waiting(self) -> str:
        items = [
            f"<li><strong>{esc(w['who'])}</strong>: {self.sentence(w['what'])}"
            + (f' <span class="meta">Since {when_html(w["since"])}.</span>' if "since" in w else "")
            + "</li>"
            for w in self.data.get("waiting_on", [])
        ]
        if not items:
            return ""
        return f'<div class="waiting-on"><h2>{icon("waiting")}Waiting for</h2><ul>{"".join(items)}</ul></div>'

    def why(self) -> str:
        body = self.prose(self.data.get("why", ""))
        success = [
            f"<li>{label(SUCCESS_ICONS[s['status']], s['status'].capitalize())}<div><p>{self.text(s['what'])}</p>"
            + (f'<p class="meta">How it is checked: {self.text(s["how_checked"])}</p>' if "how_checked" in s else "")
            + (self.prose(s["note"], "meta") if "note" in s else "")
            + "</div></li>"
            for s in self.data.get("success", [])
        ]
        if success:
            body += f'<h3>It will have succeeded if</h3><ul class="labelled">{"".join(success)}</ul>'
        if outside := self.data.get("out_of_scope"):
            body += f"<h3>Not part of this work</h3><ul>{''.join(f'<li>{self.text(o)}</li>' for o in outside)}</ul>"
        return body

    def parts(self) -> str:
        parts = self.data.get("parts", [])
        body = ""
        if parts:
            dropped = len(parts) - len(counted(parts))
            extra = f" {plural(dropped, 'more part')} {'was' if dropped == 1 else 'were'} dropped." if dropped else ""
            body += f'<p class="lead">{count_words(parts)}.{extra}</p>'
        for change in self.data.get("total_changes", []):
            body += (
                f'<p class="meta">The number of parts went from {change["from"]} to {change["to"]} on '
                f"{when_html(change['at'])}: {self.sentence(change['why'])}</p>"
            )
        if self.data["state"] not in ("finished", "stopped"):
            if "finish" in self.data:
                body += f"<h3>The whole work</h3>{self.estimate(self.data['finish'])}"
            elif parts and "finish" not in self.data.get("visibility", {}).get("leave_out", []):
                body += '<p class="meta">When the whole work will finish: no estimate yet.</p>'
        if parts:
            body += f'<ol class="route">{"".join(self.part(p) for p in parts)}</ol>'
        return body

    def part(self, part: dict) -> str:
        status = part["status"]
        facts = []
        if part.get("by"):
            facts.append(("Done by" if status == "done" else "Who", " and ".join(who(b) for b in part["by"])))
        if "checked" in part:
            facts.append(("Checked", self.text(part["checked"])))
        if "finished" in part:
            facts.append(("Finished", when_html(part["finished"]) + taken(part)))
        elif "started" in part:
            facts.append(("Started", when_html(part["started"])))
        rows = "".join(f"<div><dt>{name}</dt><dd>{value}</dd></div>" for name, value in facts)
        body = self.prose(part.get("summary", "")) + (f'<dl class="facts">{rows}</dl>' if rows else "")
        if "estimate" in part and status != "dropped":
            body += self.estimate(part["estimate"], part.get("finished"))
        elif status == "working":
            body += '<p class="meta">When it will finish: no estimate yet.</p>'
        return (
            f'<li class="{status}">{icon(status)}<h3>{esc(part["title"])} <span class="word">{PART_WORDS[status]}'
            f"</span></h3>{body}{self.links(part)}</li>"
        )

    def results(self) -> str:
        figures = {f["file"]: f for f in self.data.get("figures", [])}
        entries = [
            f'<article><h3>{self.text(r["finding"])}</h3><p class="meta">{when_html(r["at"])}</p>'
            + self.prose(r.get("detail", ""))
            + (f"<p><strong>How sure:</strong> {self.text(r['how_sure'])}</p>" if "how_sure" in r else "")
            + (self.figure(figures[r["figure"]]) if "figure" in r else "")
            + f"{self.links(r)}</article>"
            for r in newest(self.data.get("results", []))
        ]
        return folded(entries, "{}", "earlier result")

    def figures(self) -> str:
        shown = {r.get("figure") for r in self.data.get("results", [])}
        return "".join(self.figure(f) for f in newest(self.data.get("figures", [])) if f["file"] not in shown)

    def decisions(self) -> str:
        entries = [
            f'<article><h3>{self.text(d["decision"])}</h3><p class="meta">{when_html(d["at"])}'
            + (f", by {esc(d['by'])}" if "by" in d else "")
            + f"</p>{self.prose(d['why'])}{self.links(d)}</article>"
            for d in newest(self.data.get("decisions", []))
        ]
        return folded(entries, "{}", "earlier decision")

    def ideas(self) -> str:
        items = [
            f"<li>{label(IDEA_ICONS[i['status']], i['status'].capitalize())}<div><p>{self.text(i['idea'])}</p>"
            f"{self.prose(i.get('detail', ''), 'meta')}</div></li>"
            for i in self.data.get("ideas", [])
        ]
        return f'<ul class="labelled">{"".join(items)}</ul>' if items else ""

    def problems(self) -> str:
        items = [
            f"<li>{label(PROBLEM_ICONS[p['status']], p['status'].capitalize())}<div><p>{self.text(p['problem'])} "
            f'<span class="meta">{when_html(p["at"])}</span></p>{self.prose(p.get("detail", ""), "meta")}</div></li>'
            for p in newest(self.data.get("problems", []))
        ]
        return folded(items, '<ul class="labelled">{}</ul>', "earlier problem")

    def team(self) -> str:
        items = [
            f'<li><p class="member">{who(m)}</p><p>{self.text(m["does"])}</p></li>' for m in self.data.get("team", [])
        ]
        return f'<ul class="team">{"".join(items)}</ul>' if items else ""

    def resources(self) -> str:
        items = []
        for r in self.data.get("resources", []):
            used, unit = amount(r["used"], r["unit"]), esc(r["unit"])
            line, bar = f"<strong>{used}</strong> {unit}; no limit is set", ""
            if "limit" in r:
                line = f"<strong>{used}</strong> of {amount(r['limit'], r['unit'])} {unit}"
                if r["used"] > r["limit"]:
                    line += " — <strong>over the limit</strong>"
                share = min(100, round(100 * r["used"] / r["limit"])) if r["limit"] else 100
                css = "bar over" if r["used"] > r["limit"] else "bar"
                bar = f'<div class="{css}" aria-hidden="true"><i style="width:{share}%"></i></div>'
            items.append(
                f'<li><h3>{esc(r["label"])}</h3><p>{line}</p>{bar}<p class="meta">{r["how_known"].capitalize()}, as of '
                f"{when_html(r['as_of'])}. Covers: {self.sentence(r['covers'])}</p></li>"
            )
        return f'<ul class="resources">{"".join(items)}</ul>' if items else ""

    def history(self) -> str:
        entries = [
            f"<li>{when_html(u['at'])}<div>"
            + (f"<h3>{self.text(u['title'])}</h3>" if "title" in u else "")
            + f"{self.prose(u['text'])}</div></li>"
            for u in newest(self.data["updates"])
        ]
        return folded(entries, '<ol class="history">{}</ol>', "earlier update")

    def words(self) -> str:
        items = [
            f'<div id="term-{i}"><dt>{esc(t["term"])}</dt><dd>{esc(t["meaning"])}</dd></div>'
            for i, t in enumerate(self.data.get("terms", []))
        ]
        return f'<dl class="terms">{"".join(items)}</dl>' if items else ""

    def about(self) -> str:
        keeper = f" It is kept by {who(self.data['kept_by'])}." if "kept_by" in self.data else ""
        body = (
            f"<p>This page follows work that is done with the help of AI agents, which also write the page.{keeper} "
            "They update it when something worth telling happens, not continuously, and they can make mistakes.</p>"
        )
        held = [
            f"<li><strong>{esc(h['what'])}.</strong> {self.sentence(h['why'])}"
            + (f" Held until: {self.sentence(h['until'])}" if "until" in h else "")
            + "</li>"
            for h in self.data.get("held", [])
        ]
        if held:
            body += f"<h3>Held back for now</h3><ul>{''.join(held)}</ul>"
        if visibility := self.data.get("visibility"):
            if names := [HEADINGS[s] for s in visibility["leave_out"]]:
                body += (
                    f"<h3>Left out by choice</h3><p>{esc(', '.join(names))}. {self.sentence(visibility['note'])}</p>"
                )
            else:
                body += f"<h3>Left out by choice</h3>{self.prose(visibility['note'])}"
        body += (
            "<p>Passwords, contact details, private file locations and other people’s personal details are never "
            "shown.</p>"
        )
        if self.data.get("links"):
            body += f"<h3>Elsewhere</h3>{self.links(self.data)}"
        return body + '<p id="zones"></p>'

    def html(self, version: str) -> str:
        data = self.data
        words, kind = STATE_WORDS[data["state"]]
        parts = data.get("parts", [])
        count = f'<span class="count">{count_words(parts)}</span>' if parts else ""
        finish = data.get("finish")
        if finish and finish["sample"] >= MIN_SAMPLE and "next_update_by" in data:
            span = span_html(finish["earliest"], finish["latest"])
            count += f'<span data-latest="{iso(finish["latest"])}">Likely to finish {span}.</span>'
        due = (
            f'<span id="due" data-due="{iso(data["next_update_by"])}">The next update is promised by '
            f'{when_html(data["next_update_by"])}<span class="no-script">; after that, this page may be out of date'
            "</span>.</span>"
            if "next_update_by" in data
            else "No more updates are promised."
        )
        now = self.prose(data["now"]) + self.waiting()
        sections = []
        order = "why parts results figures decisions ideas problems team resources history words about"
        for name in order.split():
            self.linked = set()
            if body := getattr(self, name)():
                sections.append((name, body))
        menu = "".join(f'<li><a href="#{name}">{HEADINGS[name]}</a></li>' for name, _ in sections)
        body = f"""<header class="top">
<p class="kind"><a href="../index.html">Dashboards</a></p>
<h1>{esc(data["title"])}</h1>
<p class="purpose">{esc(data["purpose"])}</p>
<p class="state" id="state">{label(kind, words)}{count}</p>
<p class="fresh" id="fresh"><span id="updated">Updated {when_html(data["updated_at"])}.</span> {due}</p>
</header>
<main>
<section id="now"><h2 id="now-heading">Right now</h2><div>{now}</div></section>
<nav aria-label="On this page"><ul>{menu}</ul></nav>
{"".join(f'<section id="{n}"><h2>{HEADINGS[n]}</h2><div>{b}</div></section>' for n, b in sections)}
</main>"""
        return document(data["title"], data["purpose"], version, body)


HEADINGS = {
    "why": "Why",
    "success": "What success means",
    "parts": "The parts",
    "finish": "Estimated finish",
    "results": "Results",
    "figures": "Figures",
    "decisions": "Decisions",
    "ideas": "Ideas",
    "problems": "Problems",
    "team": "Who does it",
    "resources": "What it uses",
    "history": "History",
    "words": "Words used here",
    "links": "Links",
    "about": "About this page",
}


def folded(entries: list[str], wrap: str, noun: str) -> str:
    """The first eight, and the rest behind one line that opens them: a long campaign stays readable."""
    first, rest = entries[:8], entries[8:]
    body = wrap.replace("{}", "".join(first)) if first else ""
    if rest:
        body += f"<details><summary>{plural(len(rest), noun)}</summary>{wrap.replace('{}', ''.join(rest))}</details>"
    return body


def who(one: dict) -> str:
    return f'{esc(one["role"])} <span class="model">({esc(one["model"])})</span>'


def taken(part: dict) -> str:
    """How long a part took, when both ends are known to the minute or both to the day."""
    if "started" not in part or is_day(part["started"]) != is_day(part["finished"]):
        return ""
    spent = parse_when(part["finished"]) - parse_when(part["started"])
    if is_day(part["started"]):
        return f", over {plural(spent.days + 1, 'day')}"
    minutes = round(spent.total_seconds() / 60)
    if minutes < 120:
        return f", after {plural(minutes, 'minute')}"
    return f", after {plural(round(minutes / 60), 'hour')}" if minutes < 2880 else f", after {spent.days} days"


def count_words(parts: list[dict]) -> str:
    total = counted(parts)
    return f"{sum(p['status'] == 'done' for p in total)} of {plural(len(total), 'part')} done"


def newest(items: list[dict]) -> list[dict]:
    """Newest first; of two on the same day, the one written later in the file."""
    oldest = datetime.min.replace(tzinfo=UTC)
    return sorted(reversed(items), key=lambda i: parse_when(i["at"]) if "at" in i else oldest, reverse=True)


def document(title: str, description: str, version: str, body: str) -> str:
    css = (SKILL / "assets" / "page.css").read_text(encoding="utf-8")
    script = (SKILL / "assets" / "page.js").read_text(encoding="utf-8")
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    policy = (
        f"default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; script-src 'sha256-{digest}'; "
        "base-uri 'none'; form-action 'none'"
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{policy}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="referrer" content="no-referrer">
<meta name="generator" content="{GENERATOR}">
<meta name="dashboard-version" content="{version}">
<meta name="description" content="{esc(description)}">
<title>{esc(title)}</title>
<style>
{css}</style>
</head>
<body>
{body}
<script>{script}</script>
</body>
</html>
"""


def first_words(text: str, limit: int = 70) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1].rsplit(" ", 1)[0] + "…"


def index_html(site: dict, projects: dict[str, dict]) -> str:
    """The front page: every published dashboard, the most recently updated first."""
    items = []
    for slug, data in sorted(projects.items(), key=lambda p: parse_when(p[1]["updated_at"]), reverse=True):
        words, kind = STATE_WORDS[data["state"]]
        parts = data.get("parts", [])
        count = f'<span class="count">{count_words(parts)}</span>' if parts else ""
        due = f' data-due="{iso(data["next_update_by"])}"' if "next_update_by" in data else ""
        items.append(
            f'<li><h2><a href="{esc(slug)}/index.html">{esc(data["title"])}</a></h2><p>{esc(data["purpose"])}</p>'
            f'<p class="state">{label(kind, words)}{count}</p>'
            f'<p class="meta"{due}>Updated {when_html(data["updated_at"])}.</p></li>'
        )
    intro = site.get("intro", "Each page follows one piece of work that AI agents are doing, and says how it is going.")
    body = (
        f'<header class="top"><h1>{esc(site["title"])}</h1><p class="purpose">{esc(intro)}</p></header>\n'
        f'<main><ul class="projects">{"".join(items)}</ul><p id="zones" class="meta"></p></main>'
    )
    return document(site["title"], intro, hashlib.sha256(body.encode()).hexdigest()[:16], body)


# --- The clone of the dashboards repository ------------------------------------------


@dataclass
class Clone:
    """A local clone. What git ignores in it, the previews and the approvals, is never published."""

    path: Path

    @classmethod
    def find(cls, given: str | None) -> Clone:
        start = Path(given or os.environ.get("DASHBOARD_REPO") or ".").expanduser()
        if not start.is_dir():
            raise Stop("--repo: no such folder. Give the folder of your clone of the dashboards repository")
        done = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
        )
        if done.returncode:
            raise Stop(
                "this folder is not a git clone. Give your clone of the dashboards repository with --repo, or set "
                "DASHBOARD_REPO. If you have none, references/publishing.md says how to make one"
            )
        return cls(Path(done.stdout.strip()))

    def git(
        self, *args: str, ok: tuple[int, ...] = (0,), index: Path | None = None, given: bytes = b""
    ) -> subprocess.CompletedProcess:
        environment = os.environ | {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
        if index:
            environment["GIT_INDEX_FILE"] = str(index)
        command = ["git", "-C", str(self.path), "-c", "core.quotePath=false", *args]
        try:
            done = subprocess.run(command, input=given, capture_output=True, env=environment, timeout=180)
        except subprocess.TimeoutExpired as error:
            raise Stop(f"git {args[0]} did not finish in three minutes. Check the network, then try again") from error
        if done.returncode not in ok:
            said = (done.stderr or done.stdout).decode("utf-8", "replace").strip()
            raise Stop(f"git {args[0]} failed: {said}")
        return done

    def out(self, *args: str, **options: Any) -> str:
        return self.git(*args, **options).stdout.decode("utf-8", "replace").strip()

    def show(self, ref: str, name: str) -> bytes | None:
        """A file as it is in a commit, or None."""
        done = self.git("show", f"{ref}:{name}", ok=(0, 128))
        return None if done.returncode else done.stdout

    def approvals(self) -> dict:
        path = self.path / "approvals.json"
        return parse_json(path.read_text(encoding="utf-8"), path.name) if path.exists() else {}

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """One command that changes something at a time."""
        if not fcntl:
            yield
            return
        folder = os.open(self.path, os.O_RDONLY)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        except BlockingIOError as error:
            raise Stop("another dashboard command is running on this clone. Try again when it ends") from error
        finally:
            os.close(folder)

    def data_path(self, slug: str) -> Path:
        if not re.fullmatch(ID.regex, slug) or slug == "preview":
            raise Stop(f"the name {described(slug)} will not do: expected {ID.expected}, and not preview")
        return self.path / slug / DATA_FILE

    def load(self, slug: str) -> dict:
        path = self.data_path(slug)
        if not path.exists():
            have = [p.parent.name for p in sorted(self.path.glob(f"*/{DATA_FILE}"))]
            raise Stop(f"there is no dashboard called {slug} here. There is: {', '.join(have) or 'none yet; use new'}")
        return parse_json(path.read_text(encoding="utf-8"), f"{slug}/{DATA_FILE}")

    def site(self) -> dict:
        path = self.path / "site.json"
        if not path.exists():
            raise Stop("site.json is missing from the clone. The command new makes it")
        site = parse_json(path.read_text(encoding="utf-8"), "site.json")
        if errors := shape_errors(site, SITE, ""):
            raise Stop([f"site.json, {e}" for e in errors], EXIT_FIX)
        return site | {"url": site["url"].rstrip("/") + "/"}

    def remote(self) -> str:
        """Every address that a push goes to, which need not be the one that is fetched from."""
        return self.out("remote", "get-url", "--push", "--all", "origin", ok=(0, 2, 128))

    def branch(self) -> str:
        name = self.git("symbolic-ref", "--short", "HEAD", ok=(0, 128)).stdout.decode().strip()
        if not name:
            raise Stop("the clone is not on a branch. Check out the branch that GitHub Pages publishes, usually main")
        return name

    def has(self, ref: str) -> bool:
        return self.git("rev-parse", "--verify", "--quiet", ref, ok=(0, 1, 128)).returncode == 0

    def ignored(self) -> bytes:
        """The .gitignore that keeps previews and approvals out of git, with whatever else it holds."""
        path = self.path / ".gitignore"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        lines += [line for line in ("/preview/", "/approvals.json") if line not in lines]
        return ("\n".join(lines) + "\n").encode()


def write(path: Path, content: bytes) -> None:
    """Whole or not at all."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".new-")
    with os.fdopen(handle, "wb") as file:
        file.write(content)
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)


def save(clone: Clone, slug: str, data: dict) -> None:
    write(clone.data_path(slug), (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode())


def guess_url(remote: str) -> str:
    """Where GitHub Pages will serve a repository, unless it has a domain of its own."""
    found = re.search(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", remote, re.M)
    if not found:
        raise Stop("cannot tell the page's address from the clone's remote. Give it with --url https://...")
    owner, name = found.groups()
    return f"https://{owner.lower()}.github.io/" + ("" if name.lower() == f"{owner.lower()}.github.io" else f"{name}/")


# --- Building what will be published -------------------------------------------------


def published(clone: Clone) -> dict[str, dict]:
    """Every dashboard that has been committed. One that is only in the folder is not for the front page."""
    found = {}
    for name in clone.out("ls-tree", "-r", "--name-only", "HEAD", ok=(0, 128)).splitlines():
        if re.fullmatch(rf"{ID.regex}/{re.escape(DATA_FILE)}", name):
            with contextlib.suppress(Stop):
                data = parse_json((clone.show("HEAD", name) or b"").decode("utf-8", "replace"), name)
                if not shape_errors(data, DASHBOARD, ""):
                    found[name.split("/")[0]] = data
    return found


def build(clone: Clone, slug: str, gate: Gate, now: datetime) -> tuple[dict[str, bytes], dict]:
    """Every file to be published, validated, drawn and scanned, and the data behind the page."""
    site, data = clone.site(), clone.load(slug)
    validate(data, now)
    source = clone.data_path(slug).read_bytes()
    figures, problems = {}, []
    for entry in data.get("figures", []):
        path = clone.path / slug / "figures" / entry["file"]
        if not path.is_file():
            problems.append(f"figures/{entry['file']}: no such file. Add it with the command figure")
            continue
        content = path.read_bytes()
        try:
            if clean_figure(content, entry["file"]) != content:
                problems.append(f"{entry['file']}: holds hidden information. Add it with the command figure")
        except Stop as error:
            problems += error.messages
        figures[f"{slug}/figures/{entry['file']}"] = content
    if problems:
        raise Stop(problems, EXIT_FIX)
    seed = [source, *figures.values(), *(p.read_bytes() for p in sorted((SKILL / "assets").iterdir()))]
    version = hashlib.sha256(b"\0".join(seed + [Path(__file__).read_bytes()])).hexdigest()[:16]
    files = {
        f"{slug}/{DATA_FILE}": source,
        **figures,
        f"{slug}/index.html": Page(data).html(version).encode(),
        "index.html": index_html(site, published(clone) | {slug: data}).encode(),
        "site.json": (clone.path / "site.json").read_bytes(),
        ".nojekyll": b"",
        ".gitignore": clone.ignored(),
    }
    for name, content in files.items():  # the data first: its fields name the place better than lines of the page do
        refuse_leaks(scan_file(name, content, gate), gate)
    return files, data


def history_errors(old: dict, new: dict, slug: str) -> list[str]:
    """What the page has already said stays said."""
    errors = []
    kept = {parse_when(u["at"]) for u in new["updates"]}
    for update in old["updates"]:
        if parse_when(update["at"]) not in kept:
            errors.append(
                f"{slug}, updates: the published update of {update['at']} is gone. History stays on the page: put it "
                "back, and add a new update that corrects it. If it must not be read, replace its text and keep its time"
            )
    before, after = len(counted(old.get("parts", []))), len(counted(new.get("parts", [])))
    was, steps = ([(c["from"], c["to"]) for c in data.get("total_changes", [])] for data in (old, new))
    added = steps[len(was) :]
    told = added[0][0] == before and added[-1][1] == after if added else before == after
    if (before or was) and not (told and steps[: len(was)] == was):
        errors.append(
            f"{slug}, total_changes: the page said {plural(before, 'part')} and would now say {after}. Keep the entries "
            f'that are published, and add one with `at`, "from": {before}, "to": {after} and `why`, so that readers '
            "are not misled by the count"
        )
    return errors


# --- Publishing ------------------------------------------------------------------------


def approval_terms(clone: Clone, data: dict) -> dict:
    """What the user said yes to: these visibility rules, at this address."""
    return {"visibility": data.get("visibility"), "remote": clone.remote()}


def require_approval(clone: Clone, slug: str, data: dict) -> None:
    given = clone.approvals().get(slug)
    if not given:
        raise Stop(
            f"{slug} has not been approved yet, so nothing was published. Run preview, show the page to the user, and "
            "when they say yes, run approve"
        )
    if given["terms"] != approval_terms(clone, data):
        raise Stop(
            f"what {slug} may show, or where it is published, has changed since the user approved it. Show them a new "
            "preview, and run approve when they say yes"
        )


def take_in_remote(clone: Clone, branch: str) -> None:
    """Fast-forward to what others have pushed, or stop: anything else is for the user to settle."""
    remote = f"origin/{branch}"
    clone.git("fetch", "--quiet", "--prune", "origin")
    known = clone.has(remote)
    if clone.has("HEAD") and (waiting := clone.out("log", "--format=%h %s", f"{remote}..HEAD" if known else "HEAD")):
        raise Stop(
            ["the clone holds commits that are not on the remote, and publishing would push them too:"]
            + waiting.splitlines()
            + ["Nothing was published. Show these to the user, who decides whether to push them or to remove them"]
        )
    if known:
        try:
            clone.git("merge", "--quiet", "--ff-only", remote)
        except Stop as error:
            raise Stop(
                "someone else has published a change to files that are also changed here. Nothing was touched. Look at "
                f"both (git diff HEAD {remote}), put the other change into this copy, and keep to one publisher for "
                f"each dashboard. {error}"
            ) from error


def send(clone: Clone, slug: str, files: dict[str, bytes], message: str, gate: Gate) -> bool:
    """Commit exactly these files, which have been scanned, and push once. False if nothing has changed.

    The commit is made from their content, in an index of its own, so neither what else is staged nor
    a file that changes meanwhile can get in. If it does not go out now, it is undone: a commit left
    behind could go out later, with something that has been withdrawn since.
    """
    before = clone.out("rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1))
    with tempfile.TemporaryDirectory() as folder:
        index = Path(folder) / "index"
        old = set()
        if before:
            clone.git("read-tree", before, index=index)
            old = set(clone.out("ls-files", f"{slug}/figures", index=index).splitlines()) - set(files)
        for name in old:
            clone.git("update-index", "--force-remove", name, index=index)
        for name, content in files.items():
            blob = clone.out("hash-object", "-w", "--stdin", given=content)
            clone.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", index=index)
        tree = clone.out("write-tree", index=index)
        if before and tree == clone.out("rev-parse", "HEAD^{tree}"):
            return False
        try:
            clone.git("commit", "--quiet", "-m", message, index=index)
            check_commit(clone, tree, gate)
            clone.git("push", "--quiet", "origin", f"HEAD:refs/heads/{clone.branch()}")
        except BaseException as error:
            clone.git("update-ref", *(["HEAD", before] if before else ["-d", "HEAD"]))
            if isinstance(error, Stop):
                error.messages.append("The commit was undone here, and its changes are still in the files")
            raise
    for name, content in files.items():
        if name.endswith("index.html") or name.startswith("."):  # the rest was read from the folder
            write(clone.path / name, content)
    clone.git("reset", "--quiet", "--", *files, *old)
    return True


def check_commit(clone: Clone, tree: str, gate: Gate) -> None:
    """Git and its hooks add to a commit: its people, and perhaps more."""
    if kinds := gate.leaks(clone.out("show", "-s", "--format=%an <%ae>%n%cn <%ce>", "HEAD")):
        raise Stop(
            [f"the commit's author: {kind}" for kind in kinds]
            + [
                "A commit's author is public. In this clone, set a public name and GitHub's no-reply address: git config "
                "user.email ID+NAME@users.noreply.github.com (GitHub shows yours under Settings, Emails)"
            ],
            EXIT_FIX,
        )
    refuse_leaks([f"the commit message: {kind}" for kind in gate.leaks(clone.out("show", "-s", "--format=%B"))], gate)
    if clone.out("rev-parse", "HEAD^{tree}") != tree:
        raise Stop("a git hook changed the files after they were scanned, so they were not pushed. Turn that hook off")


def publish(clone: Clone, slug: str, now: datetime) -> None:
    gate = load_gate(clone)
    if not clone.remote():
        raise Stop("the clone has no remote called origin. references/publishing.md says how to connect it")
    if clone.remote() != clone.out("remote", "get-url", "--all", "origin"):
        raise Stop(
            "origin pushes to a different address, or to several. Give it one: git remote set-url origin ADDRESS"
        )
    take_in_remote(clone, clone.branch())
    files, data = build(clone, slug, gate, now)
    require_approval(clone, slug, data)
    if "next_update_by" in data and parse_when(data["next_update_by"]) <= now:
        raise Stop("next_update_by: this has passed. Say when the next update will come", EXIT_FIX)
    before = published(clone).get(slug)
    if before and (errors := history_errors(before, data, slug)):
        raise Stop(errors, EXIT_FIX)
    latest = newest(data["updates"])[0]
    if not send(clone, slug, files, f"{slug}: {latest.get('title') or first_words(latest['text'])}", gate):
        print("Nothing has changed since the last push.")


def fetch(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "dashboard", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=20) as answer:
        return answer.read(5_000_000).decode("utf-8", "replace")


def wait_for_live(url: str, version: str, patience: float) -> str | None:
    """None once the live page is the new version; otherwise what was seen instead."""
    end = time.monotonic() + patience
    while True:
        try:
            page = fetch(f"{url}?v={version}-{int(time.time())}")
            if f'name="dashboard-version" content="{version}"' in page:
                return None
            seen = "the live page is still the earlier version"
        except urllib.error.HTTPError as error:
            seen = f"the live address answers with error {error.code}"
            if error.code == 404:
                seen += ". If this is the first push, check that Pages is on (repository Settings, Pages)"
        except (urllib.error.URLError, OSError) as error:
            seen = f"the live address could not be reached ({error})"
        if time.monotonic() + 10 > end:
            return seen
        time.sleep(10)


def report_live(clone: Clone, slug: str, version: str, patience: float) -> None:
    url = f"{clone.site()['url']}{slug}/"
    if seen := wait_for_live(url, version, patience):
        raise Stop(
            f"pushed, but not seen at {url} yet: {seen}. GitHub can take ten minutes. Run live in a while, and until it "
            "succeeds say that the update is pushed, not that it is published",
            EXIT_NOT_LIVE,
        )
    print(f"Published, and seen live: {url}")


# --- Commands --------------------------------------------------------------------------


def stamp(now: datetime) -> str:
    return now.astimezone().isoformat(timespec="seconds")


def parse_next(value: str, now: datetime) -> str:
    """`12h`, `3d`, or a time with its zone."""
    if found := re.fullmatch(r"(\d{1,3})\s*([mhd])", value):
        unit = {"m": "minutes", "h": "hours", "d": "days"}[found[2]]
        return stamp(now + timedelta(**{unit: int(found[1])}))
    if is_day(value) or not parse_when(value):
        raise Stop(f"--next-update {value}: expected 12h, 3d, or {expectation(MOMENT)}")
    return value


def command_new(clone: Clone, args: argparse.Namespace, now: datetime) -> None:
    path = clone.data_path(args.slug)
    if path.exists():
        raise Stop(f"{args.slug} already exists. Change it with update, or choose another name")
    site = clone.path / "site.json"
    usual = re.compile(r"(README|LICENSE|CNAME|\.nojekyll|\.git\w+)", re.I)
    if not site.exists():
        if any(not usual.match(name) for name in clone.out("ls-files").splitlines()):
            raise Stop(
                "this repository already holds something else. Dashboards need a public repository of their own, so "
                "that nothing else is published with them. Give its clone with --repo (references/publishing.md)"
            )
        name = clone.out("config", "user.name", ok=(0, 1)).split()
        title = f"{name[0]}'s Campaign Dashboard" if name else "Campaign Dashboard"
        details = {"title": title, "url": args.url or guess_url(clone.remote())}
        if errors := shape_errors(details, SITE, ""):
            raise Stop(errors)
        write(site, (json.dumps(details, indent=2, ensure_ascii=False) + "\n").encode())
    data = {
        "schema": 1,
        "title": args.title,
        "purpose": args.purpose,
        "state": "working",
        "now": args.now or "The work has begun.",
        "updated_at": stamp(now),
        "next_update_by": parse_next(args.next_update, now),
        "updates": [{"at": stamp(now), "title": "This page was started", "text": "The work has begun."}],
    }
    validate(data, now)
    write(clone.path / ".gitignore", clone.ignored())
    save(clone, args.slug, data)
    print(f"Made {path}\nFill it in (references/data.md lists the fields), then run preview.")


def command_update(clone: Clone, args: argparse.Namespace, now: datetime) -> None:
    data = clone.load(args.slug)
    if errors := shape_errors(data, DASHBOARD, ""):  # how the fields agree is checked after the change
        raise Stop(errors, EXIT_FIX)
    moment = max([now, *(parse_when(u["at"]) + timedelta(seconds=1) for u in data["updates"])])
    at = stamp(moment)  # never the same as an earlier update's, because the time is its identity
    update = {"at": at} | ({"title": args.title} if args.title else {}) | {"text": args.text}
    data["updates"].append(update)
    data["updated_at"] = at
    if args.now:
        data["now"] = args.now
    if args.state:
        if data["state"] == "waiting" != args.state and not args.waiting_on and data.pop("waiting_on", None):
            print("Took out waiting_on, because the work is no longer waiting.")
        data["state"] = args.state
    if args.waiting_on == "nobody":
        data.pop("waiting_on", None)
    elif args.waiting_on:
        person, colon, what = args.waiting_on.partition(":")
        if not colon:
            raise Stop('--waiting-on: expected "who: what", such as "the owner: choose a title", or "nobody"')
        data["waiting_on"] = [{"who": person.strip(), "what": what.strip(), "since": at}]
    if data["state"] in ("finished", "stopped"):
        data.pop("next_update_by", None)
    elif args.next_update:
        data["next_update_by"] = parse_next(args.next_update, now)
    elif "next_update_by" not in data or parse_when(data["next_update_by"]) <= now:
        raise Stop("--next-update: the last promise has passed, so say when the next update will come: 12h, or 3d")
    if args.part:
        change_part(data, args, at)
    elif args.by or args.checked or args.why:
        raise Stop("--by, --checked and --why belong to a part. Say which with --part ID=STATUS")
    validate(data, now)
    save(clone, args.slug, data)
    print(f"Saved in {args.slug}/{DATA_FILE}.")


def change_part(data: dict, args: argparse.Namespace, at: str) -> None:
    name, _, status = args.part.partition("=")
    part = next((p for p in data.get("parts", []) if p["id"] == name), None)
    if not part or not status:
        have = ", ".join(p["id"] for p in data.get("parts", [])) or "none yet"
        raise Stop(f"--part {args.part}: expected ID=STATUS, where ID is one of: {have}")
    changes = data.get("total_changes", [])
    before = changes[-1]["to"] if changes else len(counted(data["parts"]))
    part["status"] = status
    after = len(counted(data["parts"]))
    if after != before:
        if not args.why:
            raise Stop(f"this changes the number of parts from {before} to {after}. Say why, for the page, with --why")
        data["total_changes"] = [*changes, {"at": at, "from": before, "to": after, "why": args.why}]
    if status in ("working", "done"):
        part.setdefault("started" if status == "working" else "finished", at)
    if status != "done":
        part.pop("finished", None)
    if args.by:
        role, comma, model = args.by.rpartition(",")
        if not comma:
            raise Stop('--by: expected "role, model", such as "analyst, Example Large 2"')
        part["by"] = [{"role": role.strip(), "model": model.strip()}]
    if args.checked:
        part["checked"] = args.checked


def command_figure(clone: Clone, args: argparse.Namespace, now: datetime) -> None:
    data = clone.load(args.slug)
    validate(data, now)
    source = Path(args.file).expanduser()
    if not source.is_file():
        raise Stop("figure: no such file")
    name = (args.name or re.sub(r"[^a-z0-9._-]+", "-", source.name.lower())).lstrip("-._")
    clean = clean_figure(source.read_bytes(), name)
    entry = {"file": name, "alt": args.alt, "caption": args.caption, "at": now.astimezone().date().isoformat()}
    figures = data.setdefault("figures", [])
    same = [i for i, f in enumerate(figures) if f["file"] == name]
    if same:
        figures[same[0]] = entry
    else:
        figures.append(entry)
    validate(data, now)
    write(clone.path / args.slug / "figures" / name, clean)
    save(clone, args.slug, data)
    print(f"{'Replaced' if same else 'Added'} figures/{name}, without any hidden information.")


def command_check(clone: Clone, args: argparse.Namespace, now: datetime) -> dict[str, bytes]:
    gate = load_gate(clone)
    files, data = build(clone, args.slug, gate, now)
    for line in advice(data, now):
        print(f"Worth a look: {line}")
    print(f"{args.slug} is valid, and the scan found nothing that it knows to look for ({gate.source}).")
    return files


def command_preview(clone: Clone, args: argparse.Namespace, now: datetime) -> None:
    for name, content in command_check(clone, args, now).items():
        write(clone.path / "preview" / name, content)
    print(f"Preview: {(clone.path / 'preview' / args.slug / 'index.html').as_uri()}")


def command_approve(clone: Clone, args: argparse.Namespace, now: datetime) -> None:
    data = clone.load(args.slug)
    seen = clone.path / "preview" / args.slug / DATA_FILE
    if not seen.exists() or seen.read_bytes() != clone.data_path(args.slug).read_bytes():
        raise Stop("this version has not been previewed. Run preview, and show the user that page")
    entry = {"at": stamp(now), "said": args.said, "terms": approval_terms(clone, data)}
    write(clone.path / "approvals.json", json.dumps(clone.approvals() | {args.slug: entry}, indent=2).encode())
    print(f"Recorded. {args.slug} can be published, and updates to it need no new approval.")


def command_publish(clone: Clone, args: argparse.Namespace, now: datetime) -> None:
    publish(clone, args.slug, now)


def command_live(clone: Clone, args: argparse.Namespace, now: datetime) -> None:
    page = clone.show(f"origin/{clone.branch()}", f"{args.slug}/index.html")
    found = re.search(rb'name="dashboard-version" content="(\w+)"', page or b"")
    if not found:
        raise Stop(f"{args.slug} has not been pushed yet. Use publish")
    report_live(clone, args.slug, found[1].decode(), args.wait)


def parser() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("slug", metavar="NAME", help="the dashboard's short name, which is also its folder and address")
    shared.add_argument("--repo", help="your clone of the dashboards repository (or DASHBOARD_REPO, or this folder)")
    waits = argparse.ArgumentParser(add_help=False)
    waits.add_argument("--wait", type=float, default=90, metavar="SECONDS", help="how long to look for it live")
    top = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    commands = top.add_subparsers(dest="command", required=True)

    one = commands.add_parser("new", parents=[shared], help="start a dashboard")
    one.add_argument("--title", required=True)
    one.add_argument(
        "--purpose", required=True, help="one plain sentence: what the work is, for someone who knows nothing of it"
    )
    one.add_argument("--next-update", required=True, help="when the next update is promised: 12h, 3d, or a time")
    one.add_argument("--now", help="what is happening now, in two or three sentences")
    one.add_argument("--url", help="the site's address, when it cannot be told from the GitHub remote")

    one = commands.add_parser("update", parents=[shared, waits], help="add a dated update")
    one.add_argument("text", help="what happened, for the page's history")
    one.add_argument("--title", help="a few words above it")
    one.add_argument("--now", help="replaces what is happening now")
    one.add_argument("--state", choices=STATE_WORDS)
    one.add_argument("--next-update", help="when the next update is promised: 12h, 3d, or a time")
    one.add_argument("--waiting-on", metavar="'WHO: WHAT'", help="or nobody")
    one.add_argument("--part", metavar="ID=STATUS", help=f"one part's new status: {', '.join(PART_WORDS)}")
    one.add_argument("--by", metavar="'ROLE, MODEL'", help="who did that part")
    one.add_argument("--checked", help="how that part was checked")
    one.add_argument("--why", help="why the number of parts changes, when a part is dropped or comes back")
    one.add_argument("--publish", action="store_true", help="then publish")

    one = commands.add_parser("figure", parents=[shared], help="clean a picture and add it")
    one.add_argument("file")
    one.add_argument("--alt", required=True, help="what the picture shows, for someone who cannot see it")
    one.add_argument("--caption", required=True, help="what the reader should take from it")
    one.add_argument("--name", help="the file's public name; the same name replaces a figure")

    commands.add_parser("check", parents=[shared], help="validate and scan, and write nothing")
    commands.add_parser("preview", parents=[shared], help="write the page to the preview folder, to be looked at")
    one = commands.add_parser("approve", parents=[shared], help="record the user's yes to the preview")
    one.add_argument("--said", required=True, help="the user's own words")
    commands.add_parser("publish", parents=[shared, waits], help="check, commit, push, and look for it live")
    commands.add_parser("live", parents=[shared, waits], help="look for the pushed version on the live page")
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    now = datetime.now(UTC)
    try:
        clone = Clone.find(args.repo)
        command = globals()[f"command_{args.command}"]
        if args.command in ("check", "live"):
            command(clone, args, now)
            return 0
        with clone.lock():
            command(clone, args, now)
            if args.command == "update" and args.publish:
                command_publish(clone, args, datetime.now(UTC))
        if args.command == "publish" or (args.command == "update" and args.publish):
            command_live(clone, args, now)  # without the lock, because it can take a while
    except Stop as stop:
        for message in stop.messages:
            print(f"- {message}" if len(stop.messages) > 1 else message, file=sys.stderr)
        return stop.code
    return 0


if __name__ == "__main__":
    sys.exit(main())
