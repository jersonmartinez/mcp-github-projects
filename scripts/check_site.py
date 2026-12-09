#!/usr/bin/env python3
"""Static checks for the GitHub Pages site and the MCP Registry manifest.

Standard library only. Run from the repository root:

    python3 scripts/check_site.py

Checks: site HTML and SVG are well-formed, local links and assets resolve, each
page declares ``lang`` and a title, images have ``alt`` text, English and
Spanish pages expose the same section ids, ``server.json`` is valid JSON with
the required fields and its OCI tag matches its version, and the manifest
version is not ahead of ``core/version.py``.
"""
from __future__ import annotations

import json
import re
import sys
import xml.dom.minidom
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
PAGES = [SITE / "index.html", SITE / "es" / "index.html"]


class _Page(HTMLParser):
    """Collect ids, local references, image alt text and basic metadata."""

    def __init__(self) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.refs: list[str] = []
        self.missing_alt: list[str] = []
        self.lang = ""
        self.title = False
        self.has_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if "id" in a:
            self.ids.add(a["id"])
        if tag == "html":
            self.lang = a.get("lang", "")
        if tag == "title":
            self.title = True
        if tag == "img" and not a.get("alt"):
            self.missing_alt.append(a.get("src", "?"))
        for key in ("href", "src"):
            if key in a:
                self.refs.append(a[key])

    def handle_data(self, data: str) -> None:
        if self.title and data.strip():
            self.has_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.title = False


def check_pages(errors: list[str]) -> None:
    """Validate both language pages and compare their section structure."""
    section_ids: dict[str, set[str]] = {}
    for page in PAGES:
        rel = page.relative_to(ROOT)
        if not page.is_file():
            errors.append(f"{rel}: missing")
            continue
        p = _Page()
        p.feed(page.read_text(encoding="utf-8"))
        if not p.lang:
            errors.append(f"{rel}: <html> has no lang")
        if not p.has_title:
            errors.append(f"{rel}: empty <title>")
        errors.extend(f"{rel}: image without alt: {s}" for s in p.missing_alt)
        for ref in p.refs:
            if re.match(r"^(https?:|mailto:|#|$)", ref):
                continue
            target = (page.parent / ref.split("#")[0]).resolve()
            if target.is_dir():
                target = target / "index.html"
            if not target.is_file():
                errors.append(f"{rel}: broken local reference {ref}")
        for ref in p.refs:
            if ref.startswith("#") and len(ref) > 1 and ref[1:] not in p.ids:
                errors.append(f"{rel}: anchor {ref} has no target id")
        section_ids[str(rel)] = p.ids
    if len(section_ids) == 2:
        a, b = section_ids.values()
        if a != b:
            errors.append(f"EN/ES section ids differ: {sorted(a ^ b)}")


def check_svgs(errors: list[str]) -> None:
    """Every SVG is well-formed and carries a title for assistive technology."""
    for svg in sorted(SITE.rglob("*.svg")):
        try:
            doc = xml.dom.minidom.parse(str(svg))  # nosec B318 - repository-owned SVG files, not untrusted input
        except Exception as exc:  # noqa: BLE001 - report any parse failure
            errors.append(f"{svg.relative_to(ROOT)}: {exc}")
            continue
        if not doc.getElementsByTagName("title"):
            errors.append(f"{svg.relative_to(ROOT)}: no <title>")


def check_manifest(errors: list[str]) -> None:
    """Validate ``server.json`` without inventing capabilities."""
    path = ROOT / "server.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        errors.append(f"server.json: {exc}")
        return
    for key in ("$schema", "name", "description", "version", "packages"):
        if key not in data:
            errors.append(f"server.json: missing {key}")
    if not re.fullmatch(r"io\.github\.[\w.-]+/[\w.-]+", data.get("name", "")):
        errors.append("server.json: name must look like io.github.<owner>/<repo>")
    for pkg in data.get("packages", []):
        ident = pkg.get("identifier", "")
        if pkg.get("registryType") == "oci" and not ident.endswith(":" + data.get("version", "?")):
            errors.append(f"server.json: OCI tag in {ident} must equal version")
        for env in pkg.get("environmentVariables", []):
            if re.search(r"TOKEN|SECRET|PASSWORD|KEY", env.get("name", "")) and not env.get("isSecret"):
                errors.append(f"server.json: {env['name']} must set isSecret")
            if "value" in env:
                errors.append(f"server.json: {env['name']} must not embed a value")
    code = re.search(r'VERSION\s*=\s*"([^"]+)"', (ROOT / "core" / "version.py").read_text())
    if code:
        to_t = lambda v: tuple(int(x) for x in v.split("."))  # noqa: E731
        if to_t(data.get("version", "0.0.0")) > to_t(code.group(1)):
            errors.append("server.json version is ahead of core/version.py")
        elif data.get("version") != code.group(1):
            print(f"note: server.json ({data.get('version')}) is behind core/version.py "
                  f"({code.group(1)}); bump it before publishing to the registry")


def main() -> int:
    """Run all checks and return a process exit code."""
    errors: list[str] = []
    check_pages(errors)
    check_svgs(errors)
    check_manifest(errors)
    for e in errors:
        print("ERROR:", e)
    print("site/registry checks:", "FAILED" if errors else "OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
