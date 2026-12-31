#!/usr/bin/env python3
"""Check llm-atlas book/ chapters, assets, SVGs, links, and index parity.

  python3 tools/check_book.py --all
  python3 tools/check_book.py book/80-dl-framework-internals.md

Settings live in book.json at repository root.
"""

from __future__ import annotations

import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOOK = ROOT / "book"
FIGURES = ROOT / "figures"
CONFIG = ROOT / "book.json"

DEFAULTS = {
    "index_stage": "总览",
    "index_assets": "",
    "min_cjk": 2500,
    "banned_phrases": [],
    "require_colab": False,
    "allow_legacy_jpg": False,
}
META_KEYS = {"title", "repo", "github_user", "author", "description"}

PREFIX = ""
INDEX_STAGE = DEFAULTS["index_stage"]
INDEX_ASSETS = DEFAULTS["index_assets"]
STAGES: set[str] = set()
LIMITS = dict(DEFAULTS)
BANNED_PHRASES: list[str] = []
HEADING = re.compile(r"^$")

FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
INLINE_MATH = re.compile(r"\$`[^`\n]+`\$")
CODE_SPAN = re.compile(r"(`+)(?:.+?)\1")
FIG = re.compile(r"!\[([^\]]*)\]\((assets/[^)\s]+)\)")
FIG_SPEC_PATH = re.compile(r"^assets/([^/]+)/fig-(\d+)\.svg$")
MD_LINK = re.compile(
    r"(?<!!)\[(?:[^\[\]]|\[[^\]]*\])*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)"
)
SVG_OPEN_TAG = re.compile(r"<svg\b[^>]*>", re.DOTALL)
CJK_RE = re.compile(r"[一-鿿]")
FOOTER_INDEX = re.compile(r"\[目录\]\((\./)?README\.md\)")
HOME_PATH = re.compile(
    r"(?<![A-Za-z0-9._~:/-])(?:/Users/[^/\s\"'`<>]+|/home/[A-Za-z0-9._-]+)"
)
BANNED_INTERNAL = [
    "bytedance.net",
    "byted.org",
    "larkoffice.com",
    "feishu.cn",
]


def configure(cfg: dict) -> None:
    """Apply a book.json dict."""
    global PREFIX, INDEX_STAGE, INDEX_ASSETS, STAGES, LIMITS, BANNED_PHRASES, HEADING
    missing = [k for k in ("prefix", "stages") if not cfg.get(k)]
    if missing:
        raise ValueError(f"book.json is missing {missing}")
    unknown = set(cfg) - set(DEFAULTS) - META_KEYS - {"prefix", "stages"}
    if unknown:
        raise ValueError(f"book.json has unknown keys {sorted(unknown)}")
    PREFIX = cfg["prefix"]
    STAGES = set(cfg["stages"])
    LIMITS = {**DEFAULTS, **{k: cfg[k] for k in DEFAULTS if k in cfg}}
    INDEX_STAGE = LIMITS["index_stage"]
    INDEX_ASSETS = LIMITS["index_assets"]
    BANNED_PHRASES = list(LIMITS["banned_phrases"])
    HEADING = re.compile(rf"^# {re.escape(PREFIX)}-(\d{{2}})｜([^｜]+)｜(.+)$")


def strip_code(text: str) -> str:
    """Blank out fenced code blocks while preserving line numbers."""
    out, fenced = [], None
    for line in text.splitlines():
        m = FENCE.match(line)
        if fenced:
            if m and m.group(1)[0] == fenced[0] and len(m.group(1)) >= len(fenced):
                fenced = None
            out.append("")
            continue
        if m:
            fenced = m.group(1)
            out.append("")
            continue
        out.append(line)
    return "\n".join(out)


def _allowed_asset_suffixes() -> set[str]:
    if LIMITS["allow_legacy_jpg"]:
        return {".svg", ".jpg", ".jpeg", ".png"}
    return {".svg"}


def check_svg_file(svg_path: Path) -> list[str]:
    """Verify an SVG parses as valid XML and declares font-family."""
    errors: list[str] = []
    rel = svg_path.relative_to(BOOK).as_posix()
    try:
        raw = svg_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"SVG {rel} cannot be read as UTF-8: {exc}"]
    try:
        ET.fromstring(raw)
    except ET.ParseError as exc:
        errors.append(f"SVG {rel} is invalid XML: {exc}")
    open_tag = SVG_OPEN_TAG.search(raw)
    if not open_tag or "font-family=" not in open_tag.group(0):
        errors.append(f"SVG {rel} missing font-family= in <svg> open tag")
    return errors


def figure_checks(
    prose: str, asset_folder: str | None = None
) -> tuple[list[str], list[str]]:
    """Check Markdown figure refs, SVG quality, spec title parity, and local orphans."""
    errors: list[str] = []
    used: list[str] = []
    checked_svgs: set[str] = set()
    allowed = _allowed_asset_suffixes()

    for alt, src in FIG.findall(prose):
        used.append(src)
        if not alt.strip():
            errors.append(f"figure {src} has no alt text")
        suffix = Path(src).suffix.lower()
        if suffix not in allowed:
            errors.append(f"figure {src} has disallowed extension {suffix!r}")
        target = BOOK / src
        if not target.is_file():
            errors.append(f"figure {src} does not exist")
            continue
        if suffix == ".svg" and src not in checked_svgs:
            checked_svgs.add(src)
            errors += check_svg_file(target)
        fm = FIG_SPEC_PATH.match(src)
        if fm and FIGURES.is_dir():
            spec = FIGURES / fm.group(1) / f"{fm.group(2)}.json"
            if spec.is_file():
                data = json.loads(spec.read_text(encoding="utf-8"))
                if data.get("title") and data["title"] != alt:
                    errors.append(
                        f"figure {src} alt {alt!r} != spec title {data['title']!r}"
                    )

    if asset_folder:
        folder = BOOK / "assets" / asset_folder
        if folder.is_dir():
            used_set = set(used)
            for f in sorted(folder.rglob("*")):
                if not f.is_file():
                    continue
                rel = f.relative_to(BOOK).as_posix()
                if f.suffix.lower() not in allowed:
                    errors.append(f"disallowed asset {rel}")
                elif f.suffix.lower() == ".svg" and rel not in checked_svgs:
                    checked_svgs.add(rel)
                    errors += check_svg_file(f)
                if rel not in used_set:
                    errors.append(f"orphan asset {rel} is not referenced")
    return errors, used


def link_checks(prose: str) -> list[str]:
    """Verify relative .md links inside book/ and ../<path> links inside repo root."""
    errors: list[str] = []
    root_resolved = ROOT.resolve()
    for line in prose.splitlines():
        clean = INLINE_MATH.sub(" ", line)
        clean = CODE_SPAN.sub(" ", clean)
        for raw in MD_LINK.findall(clean):
            target = raw[1:-1] if raw.startswith("<") and raw.endswith(">") else raw
            target = target.split("#", 1)[0]
            if not target or target.startswith(
                ("http://", "https://", "mailto:", "tel:")
            ):
                continue
            if target.startswith("../"):
                resolved = (BOOK / target).resolve()
                try:
                    resolved.relative_to(root_resolved)
                except ValueError:
                    errors.append(f"link {target!r} escapes repository root")
                    continue
                if not resolved.exists():
                    errors.append(f"link {target!r} does not resolve")
            elif target.endswith(".md"):
                resolved = (BOOK / target).resolve()
                if not resolved.is_file():
                    errors.append(f"link to {target} does not resolve")
    return errors


def hygiene_checks(text: str, prose: str) -> list[str]:
    """Check banned internal domains, boilerplate phrases, and home paths."""
    errors: list[str] = []
    low = prose.lower()
    for term in BANNED_INTERNAL:
        for hit in re.finditer(re.escape(term.lower()), low):
            ctx = prose[max(0, hit.start() - 15) : hit.end() + 15]
            errors.append(f"banned term {hit.group(0)!r} near: {ctx!r}")
    for phrase in BANNED_PHRASES:
        for hit in re.finditer(re.escape(phrase), prose):
            ctx = prose[max(0, hit.start() - 15) : hit.end() + 15]
            errors.append(f"banned boilerplate {hit.group(0)!r} near: {ctx!r}")
    for hit in HOME_PATH.finditer(text):
        errors.append(f"absolute home path {hit.group(0)!r}")
    return errors


def check_article(path: Path) -> list[str]:
    """Run all checks on a numbered book/NN-*.md file."""
    errors: list[str] = []
    text = path.read_text(encoding="utf-8")
    prose = strip_code(text)
    lines = text.splitlines()

    m = HEADING.match(lines[0]) if lines else None
    if not m:
        errors.append(f'first line must be "# {PREFIX}-NN｜stage｜title"')
    else:
        if m.group(1) != path.name[:2]:
            errors.append(
                f"heading number {PREFIX}-{m.group(1)} does not match file name"
            )
        if m.group(2) not in STAGES:
            errors.append(f"unknown stage {m.group(2)!r}; one of {sorted(STAGES)}")

    fig_errors, _ = figure_checks(prose, asset_folder=path.stem)
    errors += fig_errors
    errors += link_checks(prose)

    tail = "\n".join(lines[-5:])
    if not FOOTER_INDEX.search(tail):
        errors.append("footer must link [目录](./README.md)")

    cjk = len(CJK_RE.findall(text))
    if cjk < LIMITS["min_cjk"]:
        errors.append(f"{cjk} CJK characters, need at least {LIMITS['min_cjk']}")

    errors += hygiene_checks(text, prose)
    return errors


def check_index(path: Path, chapters: list[Path] | None = None) -> list[str]:
    """Run overview checks on book/README.md, including chapter coverage."""
    errors: list[str] = []
    text = path.read_text(encoding="utf-8")
    prose = strip_code(text)
    lines = text.splitlines()

    m = HEADING.match(lines[0]) if lines else None
    if not m or m.group(1) != "00" or m.group(2) != INDEX_STAGE:
        errors.append(f'first line must be "# {PREFIX}-00｜{INDEX_STAGE}｜title"')

    fig_errors, _ = figure_checks(prose, asset_folder=INDEX_ASSETS or None)
    errors += fig_errors
    errors += link_checks(prose)
    errors += hygiene_checks(text, prose)

    if chapters is not None:
        linked = set(re.findall(r"\(\./([0-9]{2}-[^)\s#]+\.md)\)", prose))
        for ch in chapters:
            if ch.name not in linked:
                errors.append(f"index missing link to chapter ./{ch.name}")
    return errors


def check_repo_parity(chapters: list[Path], index_path: Path) -> list[str]:
    """Check repo-wide asset quality and zero orphan assets."""
    errors: list[str] = []
    allowed = _allowed_asset_suffixes()
    used_assets: set[str] = set()
    for p in list(chapters) + ([index_path] if index_path.is_file() else []):
        prose = strip_code(p.read_text(encoding="utf-8"))
        for _, src in FIG.findall(prose):
            used_assets.add(src)

    assets_root = BOOK / "assets"
    if assets_root.is_dir():
        for f in sorted(assets_root.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(BOOK).as_posix()
            if f.suffix.lower() not in allowed:
                errors.append(f"disallowed asset {rel}")
            elif f.suffix.lower() == ".svg":
                errors += check_svg_file(f)
            if rel not in used_assets:
                errors.append(f"orphan asset {rel} is not referenced")
    return errors


def main(argv: list[str]) -> int:
    configure(json.loads(CONFIG.read_text(encoding="utf-8")))
    all_mode = "--all" in argv
    args = [a for a in argv if a != "--all"]
    chapters = sorted(BOOK.glob("[0-9][0-9]-*.md"))
    index_path = BOOK / "README.md"

    targets = (
        chapters + ([index_path] if index_path.is_file() else [])
        if all_mode or not args
        else [Path(a) for a in args]
    )

    passed = 0
    total = 0
    for t in targets:
        total += 1
        rel = t.relative_to(ROOT).as_posix() if t.is_absolute() else t.as_posix()
        errs = (
            check_index(t, chapters=chapters if all_mode else None)
            if t.name == "README.md"
            else check_article(t)
        )
        if errs:
            print(f"FAIL {rel}")
            for e in errs:
                print(f"  ERROR {e}")
        else:
            passed += 1
            print(f"OK   {rel}")

    if all_mode:
        total += 1
        pe = check_repo_parity(chapters, index_path)
        if pe:
            print("FAIL repo-parity")
            for e in pe:
                print(f"  ERROR {e}")
        else:
            passed += 1
            print("OK   repo-parity")

    print(f"{passed}/{total} checks pass")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
