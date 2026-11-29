"""Builds the public policy pages from the app's assets/legal/legal.json.

    python build_legal_site.py

Writes static/legal/<page>.html and static/legal/index.html. The payments
server serves them at /legal/..., so the same text appears in the app and on
the web (Play Console, App Store Connect and Razorpay ask for these URLs).
Run it again after editing legal.json (for example to add business details).
"""

import html
import json
import re
from pathlib import Path

HERE = Path(__file__).parent
# In this repo legal.json sits next to the script (copied from the app).
SRC = HERE / "legal.json" if (HERE / "legal.json").exists() else HERE.parent / "assets" / "legal" / "legal.json"
OUT = HERE / "static" / "legal"

STYLE = """
:root{--bg:#fbf8f6;--fg:#1d1714;--muted:#6b5f58;--line:#eadfd8;--accent:#e2431a}
@media (prefers-color-scheme:dark){:root{--bg:#0d0a09;--fg:#f7f0eb;--muted:#a99b93;--line:#332823;--accent:#ff6b35}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:720px;margin:0 auto;padding:32px 16px 64px}
a{color:var(--accent)}
.brand{font-weight:800;font-size:20px;color:var(--accent);text-decoration:none}
nav{display:flex;flex-wrap:wrap;gap:6px 14px;margin:12px 0 28px;font-size:14px}
h1{font-size:30px;line-height:1.2;margin:0 0 4px}
h2{font-size:19px;margin:28px 0 8px}
.muted{color:var(--muted);font-size:14px}
li{margin:6px 0}
footer{margin-top:48px;padding-top:16px;border-top:1px solid var(--line);font-size:14px;color:var(--muted)}
"""


def fill(text: str, biz: dict) -> str:
    return re.sub(r"\{\{(\w+)\}\}", lambda m: biz.get(m[1], m[0]), text)


def page_html(page: dict, pages: list, biz: dict) -> str:
    e = lambda s: html.escape(fill(s, biz))
    nav = " ".join(f'<a href="{p["id"]}.html">{html.escape(p["title"])}</a>' for p in pages)
    body = []
    for sec in page["sections"]:
        if sec.get("h"):
            body.append(f"<h2>{e(sec['h'])}</h2>")
        body += [f"<p>{e(p)}</p>" for p in sec.get("p", [])]
        if sec.get("list"):
            body.append("<ul>" + "".join(f"<li>{e(i)}</li>" for i in sec["list"]) + "</ul>")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(page['title'])} · {html.escape(biz['APP'])}</title>
<style>{STYLE}</style></head>
<body><main>
<a class="brand" href="index.html">{html.escape(biz['APP'])}</a>
<nav>{nav}</nav>
<h1>{html.escape(page['title'])}</h1>
<p class="muted">Last updated {html.escape(biz['UPDATED'])}</p>
{''.join(body)}
<footer>{e('{{BUSINESS_NAME}} · {{ADDRESS}} · GSTIN {{GSTIN}} · {{SUPPORT_EMAIL}}')}</footer>
</main></body></html>
"""


def index_html(pages: list, biz: dict) -> str:
    items = "".join(f'<li><a href="{p["id"]}.html">{html.escape(p["title"])}</a></li>' for p in pages)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(biz['APP'])} policies</title>
<style>{STYLE}</style></head>
<body><main>
<a class="brand" href="index.html">{html.escape(biz['APP'])}</a>
<h1>Policies and support</h1>
<p class="muted">One recording. A Reel and a YouTube video.</p>
<ul>{items}</ul>
<footer>{html.escape(fill('{{BUSINESS_NAME}} · {{ADDRESS}} · GSTIN {{GSTIN}} · {{SUPPORT_EMAIL}}', biz))}</footer>
</main></body></html>
"""


def build() -> list[str]:
    data = json.loads(SRC.read_text(encoding="utf-8"))
    biz, pages = data["business"], data["pages"]
    OUT.mkdir(parents=True, exist_ok=True)
    for p in pages:
        (OUT / f"{p['id']}.html").write_text(page_html(p, pages, biz), encoding="utf-8")
    (OUT / "index.html").write_text(index_html(pages, biz), encoding="utf-8")
    missing = sorted({v for v in biz.values() if v.startswith("[")})
    return missing


if __name__ == "__main__":
    missing = build()
    print(f"Wrote {OUT}")
    if missing:
        print("Still to fill in legal.json → business:", ", ".join(missing))
