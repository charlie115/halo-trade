#!/usr/bin/env python3
"""How many different values the page's CSS uses, per property family. The design plan's yardstick:
fewer, named values read as one system. Usage: python3 scripts/css_metrics.py [web/src/app.css]

A value written through a custom property (`var(--x)`) counts once, as the property's name, so a
file that uses its tokens scores low. Declarations inside the token blocks (:root and themes) are
not counted: they define the scale, they do not use it."""
from __future__ import annotations

import re
import sys
from collections import Counter
from pathlib import Path

FAMILIES = {
    "font-size": ("font-size",),
    "font-weight": ("font-weight",),
    "line-height": ("line-height",),
    "letter-spacing": ("letter-spacing",),
    "spacing": ("margin", "margin-top", "margin-right", "margin-bottom", "margin-left", "margin-inline", "margin-block",
                "padding", "padding-top", "padding-right", "padding-bottom", "padding-left", "padding-inline", "padding-block",
                "gap", "row-gap", "column-gap"),
    "border-radius": ("border-radius",),
    "box-shadow": ("box-shadow",),
}
COLOR = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)")


def blocks(css: str):
    """(selector, body) for each rule, outermost-at-rule wrappers flattened."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        yield match.group(1).strip(), match.group(2)


def is_token_block(selector: str) -> bool:
    return selector.startswith(":root") or selector.startswith("@font-face")


def values(prop: str, value: str) -> list[str]:
    value = value.strip().removesuffix("!important").strip()
    if prop in ("box-shadow", "font-weight", "line-height", "letter-spacing", "font-size", "border-radius"):
        return [value]
    # Spacing shorthands: each length on its own.
    return [part for part in re.findall(r"var\([^)]*\)|calc\([^)]*\)|clamp\([^)]*\)|-?[\d.]+(?:rem|px|em|%|vw|vh)?|auto", value) if part not in ("0", "auto")]


def main(path: str) -> None:
    css = Path(path).read_text()
    counts = {family: Counter() for family in FAMILIES}
    literals = Counter()
    for selector, body in blocks(css):
        if is_token_block(selector):
            continue
        for decl in body.split(";"):
            if ":" not in decl:
                continue
            prop, value = (part.strip() for part in decl.split(":", 1))
            for family, props in FAMILIES.items():
                if prop in props:
                    counts[family].update(values(prop, value))
            if not prop.startswith("--") and "url(" not in value:
                literals.update(COLOR.findall(value))
    width = max(len(f) for f in FAMILIES)
    for family, counter in counts.items():
        print(f"{family:<{width}}  {len(counter):>3} distinct  {sum(counter.values()):>4} uses")
    print(f"{'colour literals':<{width}}  {len(literals):>3} distinct  {sum(literals.values()):>4} uses (outside :root)")
    if "-v" in sys.argv:
        for family, counter in counts.items():
            print(f"\n{family}: " + ", ".join(f"{v} ({n})" for v, n in counter.most_common()))
        print("\ncolour literals: " + ", ".join(f"{v} ({n})" for v, n in literals.most_common()))


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "-v"]
    main(args[0] if args else "web/src/app.css")
