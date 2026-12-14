"""Build standalone copies of the two Blackout Atlas pages for GitHub Pages.

The artifact sources (atlas.html, live.html) are page fragments: the claude.ai
host wraps them in a document skeleton and they link to each other by artifact
URL. This script adds the skeleton and rewrites those links to relative ones,
writing docs/index.html (measured results) and docs/live.html (simulation).

    python3 simulations/datacenter/viz/build_pages.py
"""
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
DOCS = ROOT / "docs"

REPORT_URL = "https://claude.ai/artifact/Ffe4EqJ8eHGfHDgLAHPytK"
LIVE_URL = "https://claude.ai/artifact/4MoakoX9tAU97fzrXqFk16"

HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<style>body{margin:0}[hidden]{display:none!important}img{max-width:100%}</style>
"""


def build(src: str, dst: str) -> None:
    text = (HERE / src).read_text(encoding="utf-8")
    text = text.replace(REPORT_URL, "index.html").replace(LIVE_URL, "live.html")
    if text.lstrip().lower().startswith("<!doctype"):
        page = text  # already a complete document
    else:
        # Everything up to the first <style> block belongs in <head>; the rest is body.
        cut = text.index("</style>") + len("</style>")
        page = HEAD + text[:cut] + "\n</head>\n<body>\n" + text[cut:] + "\n</body>\n</html>\n"
    (DOCS / dst).write_text(page, encoding="utf-8")
    print(f"wrote {DOCS / dst}")


if __name__ == "__main__":
    DOCS.mkdir(exist_ok=True)
    build("atlas.html", "index.html")
    build("live.html", "live.html")
