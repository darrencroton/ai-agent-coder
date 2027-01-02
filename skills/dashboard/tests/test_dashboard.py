"""The dashboard skill's one script, as an agent uses it: files and git only, no network.

Publishing is tested through the commands, against a bare repository in a temporary directory.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import zlib
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))

import dashboard  # noqa: E402

NOW = datetime(2030, 5, 14, 15, 0, tzinfo=UTC)
OPEN_GATE = dashboard.Gate([], "no private list")
ENVIRONMENT = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Example",
    "GIT_AUTHOR_EMAIL": "1+example@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "Example",
    "GIT_COMMITTER_EMAIL": "1+example@users.noreply.github.com",
}


def example() -> dict:
    return json.loads((SKILL / "example" / "dashboard.json").read_text(encoding="utf-8"))


def smallest() -> dict:
    return {
        "schema": 1,
        "title": "A small thing",
        "purpose": "Doing one small thing.",
        "state": "working",
        "now": "It has begun.",
        "updated_at": "2030-05-14T14:00:00+00:00",
        "next_update_by": "2030-05-15T14:00:00+00:00",
        "updates": [{"at": "2030-05-14T14:00:00+00:00", "text": "It began."}],
    }


PART = {"id": "a", "title": "A", "status": "working"}
DONE = PART | {"status": "done", "by": [{"role": "writer", "model": "Example 2"}], "checked": "Read twice."}


def problems(data: dict) -> str:
    try:
        dashboard.validate(data, NOW)
    except dashboard.Stop as stop:
        return "\n".join(stop.messages)
    return ""


def page(data: dict) -> str:
    return dashboard.Page(data).html()


class Validation(unittest.TestCase):
    def test_the_smallest_file_and_the_example_are_valid(self):
        self.assertEqual(problems(smallest()), "")
        self.assertEqual(problems(example()), "")

    def test_the_example_uses_every_field(self):
        shapes, seen = {}, {}

        def visit(value, kind):
            match kind:
                case dashboard.Shape(required, optional):
                    shapes[id(kind)] = required | optional
                    seen.setdefault(id(kind), set()).update(value)
                    for name, item in value.items():
                        visit(item, shapes[id(kind)][name])
                case dashboard.Many(item):
                    for entry in value:
                        visit(entry, item)

        visit(example(), dashboard.DASHBOARD)
        for key, fields in shapes.items():
            self.assertEqual(set(fields) - seen[key], set())

    def test_errors_say_where_and_what_was_expected(self):
        cases = [
            ({"purpos": "x"}, "purpos: unknown field. Did you mean `purpose`?"),
            ({"title": ""}, "title: expected text of 1 to 90 characters"),
            ({"purpose": "x" * 241}, "purpose: 241 characters, and the limit is 240"),
            ({"state": "busy"}, 'state: expected one of "planned"'),
            ({"updated_at": "2030-05-14"}, "updated_at: expected a time with its zone"),
            ({"updated_at": "2030-05-14T14:00:00"}, "updated_at: expected a time with its zone"),
            ({"updated_at": "2031-01-01T00:00:00Z"}, "updated_at: this is in the future"),
            ({"next_update_by": "2030-05-14T13:00:00Z"}, "next_update_by: must be later"),
            ({"state": "finished"}, "next_update_by: the state is"),
            ({"state": "waiting"}, "waiting_on: missing"),
            ({"state": "planned", "parts": [PART]}, 'Set the state to "working"'),
            ({"parts": [DONE | {"started": "2030-05-11", "finished": "2030-05-10"}]}, "finished: earlier than started"),
            ({"parts": {}}, "parts: expected a list"),
            ({"parts": [{"id": "a", "title": "A"}]}, "parts[0].status: missing"),
            ({"parts": [{"id": "a", "title": "A", "status": "done"}]}, "parts[0] (a).checked: missing"),
            ({"links": [{"label": "x", "url": "javascript:alert(1)"}]}, "links[0].url: expected a public web address"),
            ({"figures": [{"file": "../x.png", "alt": "a", "caption": "b"}]}, "figures[0].file: expected a plain file"),
            ({"results": [{"finding": "x", "at": "2030-05-01", "figure": "no.png"}]}, "results[0].figure: no entry"),
            ({"resources": [{"label": "x", "used": "9"}]}, "resources[0].used: expected a number"),
            ({"updates": []}, "updates: empty"),
            ({"updates": smallest()["updates"] * 2}, "another update has this time"),
            ({"total_changes": [{"at": "2030-05-01", "from": 1, "to": 2, "why": "x"}]}, "total_changes: the last"),
        ]
        for change, expected in cases:
            with self.subTest(expected):
                self.assertIn(expected, problems(smallest() | change))

    def test_all_errors_are_reported_together(self):
        self.assertEqual(len(problems(smallest() | {"title": 1, "state": "busy", "extra": "x"}).splitlines()), 3)

    def test_a_section_the_user_wants_left_out_is_refused(self):
        rule = {"visibility": {"leave_out": ["results"], "note": "Until the owner releases them."}}
        self.assertEqual(problems(smallest() | rule), "")
        found = problems(smallest() | rule | {"results": [{"finding": "x", "at": "2030-05-01"}]})
        self.assertIn("results: the user asked for this section to be left out", found)
        self.assertIn("Results. Until the owner releases them.", page(smallest() | rule))
        links = {"links": [{"label": "x", "url": "https://example.org/"}]}
        rule = {"visibility": {"leave_out": ["links"], "note": "For now."}}
        for field, entry in (
            ("parts", PART),
            ("results", {"finding": "x", "at": "2030-05-01"}),
            ("decisions", {"decision": "x", "why": "y", "at": "2030-05-01"}),
        ):
            self.assertEqual(problems(smallest() | rule | {field: [entry]}), "")
            self.assertIn("links: the user asked", problems(smallest() | rule | {field: [entry | links]}))

    def test_broken_json_names_the_line(self):
        for text, expected in (('{\n"a": 1\n"b": 2}', "line 3"), ('{"a": 1, "a": 2}', '"a" appears twice')):
            with self.assertRaises(dashboard.Stop) as caught:
                dashboard.parse_json(text, "dashboard.json")
            self.assertIn(expected, str(caught.exception))


class Tags(HTMLParser):
    def __init__(self, text: str):
        super().__init__()
        self.found: list[tuple[str, dict]] = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.found.append((tag, dict(attrs)))


class Rendering(unittest.TestCase):
    def test_hostile_text_is_never_markup(self):
        hostile = "</p></script><img src=x onerror=alert(1)>\"'><script>alert(1)</script>"

        def poison(value, key=""):
            if isinstance(value, dict):
                return {k: poison(v, k) for k, v in value.items()}
            if isinstance(value, list):
                return [poison(v, key) for v in value]
            fixed = key in ("status", "state", "id", "file", "figure", "url", "how_known", "leave_out")
            if not isinstance(value, str) or fixed or dashboard.parse_when(value):
                return value
            return hostile + value

        clean, data = example(), poison(example())
        site = {"title": hostile, "url": "https://example.org/", "intro": hostile}
        outputs = (
            (page(clean), page(data)),
            (dashboard.index_html({"title": "x", "url": "x"}, {"a": clean}), dashboard.index_html(site, {"a": data})),
        )
        for good, bad in outputs:
            good_tags, tags = Tags(good).found, Tags(bad).found
            self.assertEqual(sum(t == "script" for t, _ in tags), 1)
            self.assertEqual(sum(t == "img" for t, _ in tags), sum(t == "img" for t, _ in good_tags))
            self.assertFalse([a for _, a in tags if any(name.startswith("on") for name in a)])

    def test_empty_sections_vanish(self):
        text = page(smallest())
        for absent in ("results", "figures", "resources", "words", "problems", "parts"):
            self.assertNotIn(f'id="{absent}"', text)
        for present in ("now", "history", "about"):
            self.assertIn(f'id="{present}"', text)

    def test_the_first_screen_answers_the_three_questions_without_a_script(self):
        top = page(example()).split("<nav")[0]
        for expected in (
            "Comparing twelve low-cost",
            "Work is under way",
            "4 of 9 parts done",
            "An <a",
            "Updated <time",
            "14 May 2030, 15:20 (UTC+01:00)",
            "15 May 2030, 18:00 (UTC+01:00)",
            "The garden volunteers",
        ):
            self.assertIn(expected, top)
        self.assertNotIn("%", top.split("<body>")[1])

    def test_an_estimate_needs_something_behind_it(self):
        one = {"earliest": "2030-05-16", "latest": "2030-05-18", "basis": "x.", "made_at": "2030-05-14"}
        self.assertIn("Likely to finish 16 to 18 May 2030.", page(smallest() | {"finish": one | {"sample": 3}}))
        few = page(smallest() | {"finish": one | {"sample": 2}})
        self.assertIn("No estimate yet.", few)
        self.assertNotIn("18 May", few)

    def test_changes_to_the_total_and_to_estimates_are_said(self):
        text = page(example())
        self.assertIn("The number of parts went from 8 to 9", text)
        self.assertIn("It changed because: the wind test was added.", text)
        self.assertIn("Finished within the estimate", text)

    def test_an_estimate_is_judged_by_the_time(self):
        for earliest, latest, finished, how in (
            ("2030-05-10T09:00:00Z", "2030-05-10T10:00:00Z", "2030-05-10T17:00:00Z", "later than"),
            ("2030-05-10T09:00:00Z", "2030-05-10T10:00:00Z", "2030-05-10T08:00:00Z", "earlier than"),
            ("2030-05-10T09:00:00Z", "2030-05-10T10:00:00Z", "2030-05-10", "within"),
            ("2030-05-09", "2030-05-10", "2030-05-10T23:30:00-05:00", "within"),
            ("2030-05-09", "2030-05-10", "2030-05-11T00:30:00+10:00", "later than"),
            ("2030-05-09", "2030-05-10", "2030-05-08", "earlier than"),
        ):
            estimate = {"earliest": earliest, "latest": latest, "basis": "x", "sample": 3, "made_at": "2030-05-01"}
            data = smallest() | {"parts": [DONE | {"finished": finished, "estimate": estimate}]}
            with self.subTest(finished):
                self.assertEqual(problems(data), "")
                self.assertIn(f"Finished {how} the estimate", page(data))

    def test_terms_link_to_their_meaning_once_in_a_section(self):
        data = smallest() | {"why": "A gauge. Two gauges. Gauged.", "terms": [{"term": "gauge", "meaning": "A tube."}]}
        why = page(data).split('<section id="why">')[1].split("</section>")[0]
        self.assertEqual(why.count('href="#term-0"'), 1)
        self.assertIn('<div id="term-0"><dt>gauge</dt><dd>A tube.</dd>', page(data))

    def test_held_material_is_said_to_be_held(self):
        text = page(example())
        self.assertIn("Held back for now", text)
        self.assertIn("the test would prove nothing", text)

    def test_a_long_history_folds_and_keeps_everything(self):
        start = datetime(2030, 1, 1, tzinfo=UTC)
        updates = [{"at": (start + timedelta(days=i)).isoformat(), "text": f"Note {i}."} for i in range(30)]
        text = page(smallest() | {"updates": updates})
        self.assertIn("22 earlier updates", text)
        self.assertTrue(all(f"Note {i}." in text for i in range(30)))

    def test_nothing_is_fetched_from_anywhere_else(self):
        text = page(example())
        self.assertIn("default-src 'none'", text)
        for tag, attributes in Tags(text).found:
            if tag in ("script", "img", "iframe"):
                self.assertFalse(attributes.get("src", "").startswith(("http", "//")))
            self.assertNotEqual((tag, attributes.get("rel")), ("link", "stylesheet"))
        self.assertNotRegex((SKILL / "assets" / "page.css").read_text(), r"url\(|@import")

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_page_knows_when_it_is_out_of_date(self):
        script = (SKILL / "assets" / "page.js").read_text(encoding="utf-8")
        due = re.search(r'data-due="(.*?)"', page(smallest() | {"next_update_by": "20300515T180000+0100"}))[1]
        script += f"const due = {json.dumps(due)}, at = Date.parse('2030-05-15T18:00:00+01:00');"
        script += """
        console.log(JSON.stringify([isLate(due, at - 1), isLate(due, at + 1), span(60000), span(7200000), span(3e8)]));
        """
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(done.stdout), [False, True, "1 minute", "2 hours", "3 days"])


# Put together here so that no file in this repository holds anything shaped like a real secret.
LEAKS = {
    "a credential": [
        "gh" + "p_" + "a1B2" * 9,
        "AK" + "IA" + "ABCDEFGH12345678",
        "sk" + "-" + "ant-" + "x9" * 15,
        "the api key is Zx81" + "kk20pq",
        "password: " + "hunter2" + "hunter2",
        "password: " + "Ax7</2B!q",
        "Bearer " + "abc123" * 5,
        "db_" + "password = " + "tr0ub4dor" + "horse",
        "GITHUB_" + "TOKEN=" + "abcdEFGH" + "ijkl1234",
        "AWS_SECRET_" + "ACCESS_KEY: '" + "Ab1" * 12 + "'",
        "export ADS_DEV_" + "KEY=" + "zyxwvuts",
        "APP__" + "TOKEN=" + "abcdefgh",
        "DB_" + "PASSPHRASE='" + "four blue moons'",
        "password: " + '"red sky 42"',
    ],
    "a private key": ["-----BEGIN OPENSSH " + "PRIVATE KEY-----"],
    "a web address with a password in it": ["https://me:pw" + "@git.example.org/x"],
    "an email address": ["write to ada@" + "lovelace.org"],
    "a telephone number": ["call +44 20 7946" + " 0958", "0412 345" + " 678"],
    "a private file path": [
        "/Users/" + "ada/x",
        "in /home/" + "ada",
        "C:\\Users" + "\\ada",
        "~/" + "notes",
        "see /opt/a/b",
    ],
    "a private network address": ["at 192.168" + ".1.20", "10.0.0" + ".7", "localhost" + ":8080"],
    "a private host name": ["on gpu-box" + ".local", "ada@" + "node17"],
}
HARMLESS = [
    "It used 12,500,000 tokens, and the token limit is 20000000.",
    "The password is required, and the secret is simple.",
    "Version 10.4.2 took 192 hours and 168 minutes.",
    "See https://example.org/home/docs/guide and https://github.com/example/repo.",
    "Commit 3f786850e387550fdab836ed7e6dc881de23001b is the one.",
    "precision@5 and and/or and 1/2/3 and a local test",
    "Between 2030-05-14T15:20:00+01:00 and 2030-05-15.",
    "git@github.com:example/dashboards.git by 1+example@users.noreply.github.com",
    "MAX_TOKENS=64000, TOKEN_BUDGET=200000000 and token_count=12345678a each node.",
    "The run_key is 3f786850e387, and cost_per_token=$0.000003 is the price.",
    "GITHUB_TOKEN=$GITHUB_TOKEN, API_KEY=<your-key-here> and 'DB_PASSWORD': \"${DB_PASSWORD}\" are references.",
]


class Safety(unittest.TestCase):
    def test_each_kind_of_leak_is_caught_and_not_repeated(self):
        for kind, texts in LEAKS.items():
            for text in texts:
                with self.subTest(kind):
                    data = smallest() | {"why": f"We saw {text} there."}
                    found = dashboard.scan_file("a/dashboard.json", json.dumps(data).encode(), OPEN_GATE)
                    self.assertIn(f"a/dashboard.json, why: {kind}", found)
                    if kind != "a telephone number":  # looked for in the data only: a page is full of numbers
                        found = dashboard.scan_file("a/index.html", page(data).encode(), OPEN_GATE)
                        self.assertIn(kind, " ".join(found))

    def test_ordinary_writing_passes(self):
        for text in HARMLESS:
            with self.subTest(text):
                self.assertEqual(OPEN_GATE.leaks(text), [])

    def test_leaks_are_found_however_they_are_written(self):
        address = "ada@" + "lovelace.org"
        escaped = "".join(f"\\u{ord(c):04x}" for c in address)
        self.assertTrue(dashboard.scan_file("a/dashboard.json", f'{{"now": "{escaped}"}}'.encode(), OPEN_GATE))
        self.assertTrue(dashboard.scan_file("index.html", address.replace("@", "&#64;").encode(), OPEN_GATE))
        drawing = f'<svg xmlns="{dashboard.SVG_NS}"><text>ada@<tspan>lovelace.org</tspan></text></svg>'
        self.assertTrue(dashboard.scan_file("a/figures/x.svg", drawing.encode(), OPEN_GATE))
        self.assertTrue(dashboard.scan_file(f"a/figures/{address}.png", b"", OPEN_GATE))

    def test_the_private_list_ignores_how_a_term_is_written(self):
        gate = dashboard.Gate([("blue heron", "line 3 of the private list")], "")
        for text in ("the blue heron plan", "BLUE-HERON", "blue_heron.csv", "Blue\nHeron"):
            self.assertEqual(gate.leaks(text), ["line 3 of the private list"])
        self.assertEqual(gate.leaks("blue herons, and a heron"), [])


def chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def png(*extra: bytes) -> bytes:
    head = chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 0, 0, 0, 0))
    data = chunk(b"IDAT", zlib.compress(b"\0\x10\x20\0\x30\x40"))
    return b"\x89PNG\r\n\x1a\n" + head + b"".join(extra) + data + chunk(b"IEND", b"")


def jpeg(*extra: bytes) -> bytes:
    jfif = b"\xff\xe0\x00\x10JFIF\0\x01\x01\0\0\x01\0\x01\0\0"
    return b"\xff\xd8" + jfif + b"".join(extra) + b"\xff\xda\x00\x04\x01\x02abc\xff\x00de\xff\xd0fg\xff\xd9"


def segment(marker: int, body: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(body) + 2) + body


def exif(orientation: int) -> bytes:
    entry = struct.pack("<HHIHH", 0x0112, 3, 1, orientation, 0)
    return segment(0xE1, b"Exif\0\0II*\0\x08\0\0\0\x01\0" + entry + b"\0\0\0\0secret place")


def webp(*chunks: tuple[bytes, bytes]) -> bytes:
    body = b"".join(k + struct.pack("<I", len(b)) + b + b"\0" * (len(b) % 2) for k, b in chunks)
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


def svg(inside: str, attributes: str = "") -> bytes:
    return f'<svg xmlns="{dashboard.SVG_NS}" xmlns:xlink="{dashboard.XLINK}" {attributes}>{inside}</svg>'.encode()


class Figures(unittest.TestCase):
    def test_hidden_information_is_removed(self):
        cases = {
            "a.png": (png(chunk(b"tEXt", b"Author\0secret place"), chunk(b"eXIf", b"secret")), png()),
            "a.jpg": (jpeg(exif(1), segment(0xFE, b"secret")) + b"secret", jpeg()),
            "a.webp": (
                webp((b"VP8X", b"\x1c" + b"\0" * 9), (b"VP8L", b"abc"), (b"EXIF", b"secret"), (b"XMP ", b"secret")),
                webp((b"VP8X", b"\x10" + b"\0" * 9), (b"VP8L", b"abc")),
            ),
        }
        for name, (dirty, clean) in cases.items():
            with self.subTest(name):
                self.assertEqual(dashboard.clean_figure(dirty, name), clean)
                self.assertEqual(dashboard.clean_figure(clean, name), clean)

    def test_what_cannot_be_cleaned_is_refused(self):
        cases = [
            ("a.jpg", jpeg(exif(6)), "right way up"),
            ("a.jpg", png(), "not a JPEG"),
            ("a.png", png()[:-20], "Save the figure again"),
            ("a.png", png().replace(b"IDAT", b"IDAt"), "damaged"),
            ("a.webp", webp((b"ANMF", b"abcd")), "moving WebP"),
            ("a.gif", b"GIF89a", "not a PNG, JPEG, SVG or WebP"),
        ]
        for name, content, expected in cases:
            with self.subTest(expected), self.assertRaises(dashboard.Stop) as caught:
                dashboard.clean_figure(content, name)
            self.assertIn(expected, str(caught.exception))

    def test_an_svg_that_could_run_or_fetch_something_is_refused(self):
        cases = [
            "<script>alert(1)</script>",
            '<rect onclick="alert(1)"/>',
            "<foreignObject/>",
            '<a href="https://example.org"><text>x</text></a>',
            '<image href="https://example.org/x.png"/>',
            '<image xlink:href="file:///etc/x"/>',
            '<image href="data:image/svg+xml;base64,AAAA"/>',
            '<use href="other.svg#a"/>',
            "<style>@import 'x.css';</style>",
            "<style>rect{fill:url(https://example.org/x)}</style>",
            "<style>rect{fill:\\75rl(x)}</style>",
            '<rect fill="url(//example.org/x#a)"/>',
            '<animate attributeName="href" to="javascript:alert(1)"/>',
        ]
        for inside in cases:
            with self.subTest(inside), self.assertRaises(dashboard.Stop):
                dashboard.clean_figure(svg(inside), "a.svg")
        for text in (b'<!DOCTYPE svg [<!ENTITY a "b">]>' + svg(""), b"<html/>", b"<svg"):
            with self.subTest(text), self.assertRaises(dashboard.Stop):
                dashboard.clean_figure(text, "a.svg")

    def test_an_svg_from_a_plotting_program_is_cleaned(self):
        drawing = (
            b'<?xml version="1.0"?><!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/x.dtd">'
            + svg(
                "<!-- made by ada --><metadata><x>ada</x></metadata><s:view s:file='ada'/>"
                '<defs><path id="a" d="M0 0"/><clipPath id="c"/></defs><style>*{stroke-linejoin:round}</style>'
                '<use xlink:href="#a" clip-path="url(#c)" style="fill: url(\'#a\')" s:note="ada"/>',
                'xmlns:s="http://example.org/editor" s:docname="ada.svg"',
            )
        )
        clean = dashboard.clean_figure(drawing, "a.svg")
        self.assertNotIn(b"ada", clean)
        self.assertIn(b'clip-path="url(#c)"', clean)
        self.assertEqual(dashboard.clean_figure(clean, "a.svg"), clean)

    def test_a_picture_inside_an_svg_is_cleaned_too(self):
        import base64

        dirty = png(chunk(b"tEXt", b"Author\0ada"))
        inside = f'<image href="data:image/png;base64,{base64.b64encode(dirty).decode()}"/>'
        clean = dashboard.clean_figure(svg(inside), "a.svg")
        self.assertIn(base64.b64encode(png()), clean)
        self.assertEqual(dashboard.clean_figure(clean, "a.svg"), clean)

    def test_the_example_figures_are_clean(self):
        for path in (SKILL / "example" / "figures").iterdir():
            self.assertEqual(dashboard.clean_figure(path.read_bytes(), path.name), path.read_bytes())


class Publishing(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="dashboard-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.remote = self.root / "remote.git"
        self.live = True
        for patch in (mock.patch.dict(os.environ, ENVIRONMENT), mock.patch.object(dashboard, "fetch", self.fetch)):
            patch.start()
            self.addCleanup(patch.stop)
        self.git(self.root, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.clone = self.new_clone("clone")

    def git(self, where: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=where, capture_output=True, text=True, check=True).stdout.strip()

    def new_clone(self, name: str) -> Path:
        self.git(self.root, "clone", "-q", str(self.remote), name)
        return self.root / name

    def hook(self, where: Path, name: str, script: str) -> Path:
        path = where / "hooks" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def fetch(self, url: str) -> str:
        if not self.live:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        name = url.removeprefix("https://example.github.io/dashboards/")
        self.assertTrue(name.endswith("dashboard.json"), "GitHub would keep the answer to an address that readers use")
        return subprocess.run(
            ["git", "show", f"main:{name}"], cwd=self.remote, capture_output=True, check=True
        ).stdout.decode()

    def sent(self, name: str) -> str:
        return self.git(self.remote, "show", f"main:{name}")

    def sent_files(self) -> list[str]:
        return self.git(self.remote, "ls-tree", "-r", "--name-only", "main").splitlines()

    def run_it(self, *args: str, code: int = 0, clone: Path | None = None) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = dashboard.main([*args, "--repo", str(clone or self.clone)])
        self.assertEqual(result, code, out.getvalue())
        return out.getvalue()

    def start(self, slug: str = "small", clone: Path | None = None) -> None:
        details = ["--title", f"The {slug} thing", "--purpose", "Doing one thing.", "--next-update", "1d"]
        self.run_it("new", slug, *details, "--url", "https://example.github.io/dashboards/", clone=clone)
        self.approve(slug, clone)

    def approve(self, slug: str = "small", clone: Path | None = None) -> None:
        self.run_it("preview", slug, clone=clone)
        self.run_it("approve", slug, "--said", "Yes, publish it.", clone=clone)

    def publish(self, slug: str = "small", code: int = 0, clone: Path | None = None) -> str:
        return self.run_it("publish", slug, "--wait", "0", code=code, clone=clone)

    def data(self, slug: str = "small") -> dict:
        return json.loads((self.clone / slug / "dashboard.json").read_text(encoding="utf-8"))

    def change(self, slug: str = "small", **fields) -> None:
        text = json.dumps(self.data(slug) | fields)
        (self.clone / slug / "dashboard.json").write_text(text, encoding="utf-8")

    def test_from_nothing_to_a_published_page(self):
        self.start()
        self.change(now="Changed since the preview.")
        self.assertIn("has not been previewed", self.run_it("approve", "small", "--said", "yes", code=2))
        (self.clone / "approvals.json").unlink()
        self.assertIn("has not been approved yet", self.publish(code=2))
        self.approve()
        (self.clone / "small" / "private-notes.txt").write_text("not for anyone", encoding="utf-8")
        self.assertIn("seen live", self.publish())
        named = [".gitignore", ".nojekyll", "index.html", "site.json", "small/dashboard.json", "small/index.html"]
        self.assertEqual(self.sent_files(), named)
        self.assertIn("Work is under way", self.sent("small/index.html"))
        self.assertIn("Nothing has changed", self.publish())
        self.run_it("update", "small", "It works.", "--now", "Testing.", "--publish", "--wait", "0")
        self.assertIn("It works.", self.sent("small/index.html"))
        self.assertEqual(self.git(self.remote, "log", "-1", "--format=%s", "main"), "small: It works.")
        self.assertEqual(self.git(self.clone, "status", "--porcelain"), "?? small/private-notes.txt")

    def test_previews_and_approvals_stay_out_of_git_in_every_clone(self):
        self.start()
        self.publish()
        other = self.new_clone("other")
        self.approve(clone=other)
        self.assertTrue((other / "preview" / "small" / "index.html").exists())
        self.assertEqual(self.git(other, "status", "--porcelain"), "")

    def test_the_front_page_is_named_after_the_user(self):
        for name, title in (("Ada Example", "Ada's Campaign Dashboard"), ("", "Campaign Dashboard")):
            clone = self.new_clone(f"clone-{len(name)}")
            self.git(clone, "config", "user.name", name)
            self.start(clone=clone)
            self.assertEqual(json.loads((clone / "site.json").read_text(encoding="utf-8"))["title"], title)

    def test_the_private_list_beside_the_clone_is_used_by_every_command(self):
        self.start()
        (self.root / "clone-private-terms.txt").write_text("# people\n\nBlue Heron\n", encoding="utf-8")
        self.assertIn("private list: 1 term", self.run_it("check", "small"))
        self.change(now="We met the blue-heron team.")
        for command in ("check", "preview", "publish"):
            out = self.run_it(command, "small", code=1)
            self.assertIn("now: line 3 of the private list", out)
            self.assertNotIn("heron", out.lower())

    def test_pushed_is_not_called_published_until_it_is_seen(self):
        self.start()
        self.live = False
        self.assertIn("pushed, but not seen at", self.publish(code=3))
        self.live = True
        self.assertIn("seen live", self.run_it("live", "small"))

    def test_new_rules_or_a_new_address_need_a_new_yes(self):
        self.start()
        self.change(visibility={"leave_out": [], "note": "Show more."})
        self.assertIn("has changed since the user approved", self.publish(code=2))
        self.approve()
        self.git(self.root, "init", "-q", "--bare", "-b", "main", "elsewhere.git")
        elsewhere = str(self.root / "elsewhere.git")
        self.git(self.clone, "remote", "set-url", "--push", "origin", elsewhere)
        self.assertIn("pushes to a different address", self.publish(code=2))
        self.git(self.clone, "remote", "set-url", "origin", elsewhere)
        self.git(self.clone, "remote", "set-url", "--push", "origin", elsewhere)
        self.assertIn("where it is published, has changed", self.publish(code=2))

    def test_an_empty_new_address_does_not_get_the_old_history(self):
        self.start()
        self.publish()
        self.git(self.root, "init", "-q", "--bare", "-b", "main", "elsewhere.git")
        self.git(self.clone, "remote", "set-url", "origin", str(self.root / "elsewhere.git"))
        self.approve()
        self.assertIn("commits that are not on the remote", self.publish(code=2))

    def test_a_leak_stops_everything(self):
        self.start()
        for field in ("now", "title"):
            before = self.data()[field]
            self.change(**{field: "Ask ada@" + "lovelace.org"})
            self.assertIn(f"{field}: an email address", self.publish(code=1))
            self.change(**{field: before})
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_EMAIL": "ada@" + "lovelace.org"}):
            self.assertIn("the commit's author: an email address", self.publish(code=1))
        site = self.clone / "site.json"  # not made from the data file, so only a scan of every file sees it
        before = site.read_text(encoding="utf-8")
        site.write_text(json.dumps(json.loads(before) | {"title": "Ask ada@" + "lovelace.org"}), encoding="utf-8")
        self.assertIn("an email address", self.publish(code=1))
        site.write_text(before, encoding="utf-8")
        self.assertEqual(self.git(self.remote, "branch"), "")
        self.publish()

    def test_a_commit_made_by_hand_is_not_pushed_along(self):
        self.start()
        self.publish()
        (self.clone / "small" / "notes.txt").write_text("x", encoding="utf-8")
        self.git(self.clone, "add", ".")
        self.git(self.clone, "commit", "-qm", "by hand")
        self.run_it("update", "small", "More.")
        out = self.publish(code=2)
        self.assertIn("by hand", out)
        self.assertIn("the user, who decides", out)
        self.assertNotIn("small/notes.txt", self.sent_files())

    def test_what_is_withdrawn_after_a_failed_push_never_goes_out(self):
        self.start()
        self.start("second")
        for published_before in (False, True):
            refusal = self.hook(self.remote, "pre-receive", "exit 1")
            self.change(results=[{"finding": "The secret result.", "at": "2030-01-01"}])
            out = self.publish(code=2)
            self.assertIn("git push failed", out)
            self.assertIn("The commit was undone", out)
            self.assertIn("The secret result.", str(self.data()["results"]))
            self.change(results=[], now=f"Withdrawn {published_before}.")
            refusal.unlink()
            self.publish("second" if published_before else "small")
            self.assertEqual(self.git(self.remote, "log", "-Ssecret result", "--format=%h", "main"), "")

    def test_a_hook_that_refuses_can_be_satisfied(self):
        self.start()
        hook = self.hook(self.clone / ".git", "pre-commit", "exit 1")
        self.assertIn("git commit failed", self.publish(code=2))
        hook.unlink()
        self.publish()

    def test_a_hook_cannot_add_what_was_not_scanned(self):
        self.start()
        self.hook(self.clone / ".git", "pre-commit", "echo x > extra.txt; git add extra.txt")
        self.assertIn("a git hook changed the files", self.publish(code=2))
        self.assertEqual(self.git(self.remote, "branch"), "")

    def test_what_else_is_staged_stays_staged(self):
        self.start()
        self.publish()
        (self.clone / "notes.txt").write_text("x", encoding="utf-8")
        self.git(self.clone, "add", "notes.txt")
        self.run_it("update", "small", "More.")
        self.publish()
        self.assertNotIn("notes.txt", self.sent_files())
        self.assertEqual(self.git(self.clone, "status", "--porcelain"), "A  notes.txt")

    def test_figures_must_be_clean_and_leave_with_their_entry(self):
        self.start()
        source = self.root / "My Plot.PNG"
        source.write_bytes(png(chunk(b"tEXt", b"Author\0ada")))
        out = self.run_it("figure", "small", str(source), "--alt", "a", "--caption", "b")
        self.assertNotIn("bytes", out)
        self.assertIn("T", self.data()["figures"][0]["at"], "a date alone does not place it among the updates")
        stored = self.clone / "small" / "figures" / "my-plot.png"
        self.assertEqual(stored.read_bytes(), png())
        self.publish()
        self.assertIn("small/figures/my-plot.png", self.sent_files())
        shutil.copy(source, stored)
        self.assertIn("holds hidden information", self.run_it("check", "small", code=1))
        stored.unlink()
        self.assertIn("no such file", self.run_it("check", "small", code=1))
        self.change(figures=[])
        self.publish()
        self.assertNotIn("small/figures/my-plot.png", self.sent_files())

    def test_history_and_the_total_cannot_change_silently(self):
        self.start()
        self.change(parts=[PART])
        self.publish()
        self.run_it("update", "small", "A second update.")
        updates = self.data()["updates"]
        self.change(updates=updates[1:])
        self.assertIn("History stays on the page", self.publish(code=1))
        self.change(updates=updates, parts=[PART, PART | {"id": "b"}])
        self.assertIn("the page said 1 part and would now say 2", self.publish(code=1))
        self.change(total_changes=[{"at": "2030-01-01", "from": 1, "to": 2, "why": "B was needed."}])
        self.publish()
        self.change(parts=[PART, PART | {"id": "b", "status": "dropped"}], total_changes=[])
        self.assertIn("the page said 2 parts and would now say 1", self.publish(code=1))

    def test_the_total_is_guarded_from_zero_too(self):
        self.start()
        self.change(parts=[PART])
        self.publish()
        self.run_it("update", "small", "No A.", "--part", "a=dropped", "--why", "A was not needed.")
        self.publish()
        self.change(parts=[PART], total_changes=[])
        self.assertIn("the page said 0 parts and would now say 1", self.publish(code=1))

    def test_a_time_is_rendered_as_browsers_read_it(self):
        for odd in ("20271231T120000Z", "2027-12-31T12:00:00+01:00:30"):
            self.assertRegex(dashboard.iso(odd), r"^2027-12-31T\d\d:\d\d:\d\d\+00:00$")

    def test_a_part_is_dropped_in_one_step(self):
        self.start()
        self.change(parts=[PART, PART | {"id": "b"}])
        self.publish()
        self.assertIn("with --why", self.run_it("update", "small", "No B.", "--part", "b=dropped", code=2))
        self.run_it("update", "small", "No B.", "--part", "b=dropped", "--why", "B was not needed.")
        self.publish()
        self.assertIn("went from 2 to 1", self.sent("small/index.html"))

    def test_a_remote_that_has_moved_on_is_taken_in(self):
        self.start()
        self.publish()
        other = self.new_clone("other")
        self.start("second", clone=other)
        self.publish("second", clone=other)
        self.approve(clone=other)
        self.run_it("update", "small", "From the other.", clone=other)
        self.publish(clone=other)
        self.publish()  # nothing was changed here, so the other's update is simply taken in
        self.assertEqual(self.data()["updates"][-1]["text"], "From the other.")
        self.run_it("update", "small", "Afterwards.")
        self.publish()
        front = self.sent("index.html")
        self.assertTrue("The small thing" in front and "The second thing" in front)

    def test_an_empty_clone_takes_in_what_was_published_meanwhile(self):
        late = self.new_clone("late")
        self.start()
        self.publish()
        dashboard.take_in_remote(dashboard.Clone(late), "main")
        self.assertEqual(self.git(late, "status", "--porcelain"), "")
        self.assertTrue((late / "small" / "index.html").exists())

    def test_two_publishers_of_one_dashboard_stop(self):
        self.start()
        self.publish()
        other = self.new_clone("other")
        self.approve(clone=other)
        self.run_it("update", "small", "From the other.", "--publish", "--wait", "0", clone=other)
        self.run_it("update", "small", "From here.")
        mine = self.data()
        self.assertIn("small/dashboard.json", self.publish(code=2))
        self.assertEqual(self.data(), mine)
        self.assertNotIn("From here.", self.sent("small/index.html"))

    def test_an_unpublished_dashboard_is_not_on_the_front_page(self):
        self.start()
        self.start("second")
        self.publish()
        self.assertNotIn("second", self.sent("index.html"))

    def test_a_repository_that_holds_something_else_is_refused(self):
        (self.clone / "program.py").write_text("x = 1\n", encoding="utf-8")
        self.git(self.clone, "add", "program.py")
        out = self.run_it("new", "small", "--title", "x", "--purpose", "y", "--next-update", "1d", code=2)
        self.assertIn("already holds something else", out)

    def test_update_changes_a_part_and_refuses_what_would_not_be_valid(self):
        self.start()
        self.change(parts=[PART])
        before = self.data()
        self.assertIn("checked: missing", self.run_it("update", "small", "Done.", "--part", "a=done", code=1))
        self.assertIn("one of: a", self.run_it("update", "small", "Done.", "--part", "b=done", code=2))
        self.assertEqual(self.data(), before)
        who = ["--by", "writer, Example Large 2", "--checked", "Read twice."]
        self.run_it("update", "small", "Done.", "--part", "a=done", *who)
        part = self.data()["parts"][0]
        self.assertEqual(part["by"], [{"role": "writer", "model": "Example Large 2"}])
        self.assertIn("finished", part)
        self.run_it("update", "small", "Stuck.", "--state", "waiting", "--waiting-on", "the owner: choose a name")
        self.run_it("update", "small", "Chosen.", "--state", "finished")
        self.assertFalse({"waiting_on", "next_update_by"} & set(self.data()))

    def test_the_address_comes_from_the_remote(self):
        for remote, url in (
            ("git@github.com:Ada/progress.git", "https://ada.github.io/progress/"),
            ("https://github.com/ada/ada.github.io", "https://ada.github.io/"),
        ):
            self.assertEqual(dashboard.guess_url(remote), url)


if __name__ == "__main__":
    unittest.main()
