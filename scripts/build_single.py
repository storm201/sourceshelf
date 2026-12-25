#!/usr/bin/env python3
"""
Build step. Produces every deployable artifact in one pass:

    sourceshelf.html         single self-contained page (double-click, or host anywhere)
    dist/index.html          same page, used by the GitHub Pages deploy
    dist/data/*              multi-file assets for Pages (config, JSON, feed)
    dist/data/new-arrivals.json    public endpoint: newest apps, day by day
    dist/feed.xml            RSS feed of new arrivals
    dist/sitemap.xml         Auto-generated XML sitemap for SEO
    data/config.js           runtime Supabase config (committed default = null)

Supabase keys are injected at build time from the environment:
    SUPABASE_URL + SUPABASE_ANON_KEY   → safe to ship (read-only, RLS enforced)
Never put the service key here: it must stay in Actions secrets only.
"""

try:
    from console import safe_console
    safe_console()
except Exception:  # pragma: no cover - never fatal
    pass

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus
from xml.sax.saxutils import escape as xml_escape

DEFAULT_SITE_URL = "https://storm201.github.io/sourceshelf"


def site_url() -> str:
    return (os.environ.get("SITE_URL") or DEFAULT_SITE_URL).strip().rstrip("/")

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"

def parse_jwt_role(token: str) -> str | None:
    """Decode JWT payload to inspect the role claim without verifying signature."""
    if not token or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) < 2:
        return None
    try:
        import base64
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()).decode("utf-8", "replace"))
        return payload.get("role")
    except Exception:
        return None


# --------------------------------------------------------------------- config
def supabase_client_config() -> dict | None:
    try:
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import envcfg
        envcfg.load_dotenv()
    except Exception:
        pass

    url = (os.environ.get("SUPABASE_URL")
           or os.environ.get("NEXT_PUBLIC_SUPABASE_URL") or "").strip().rstrip("/")
    for _suffix in ("/rest/v1", "/rest", "/auth/v1", "/storage/v1"):
        if url.endswith(_suffix):
            url = url[: -len(_suffix)].rstrip("/")
    key = (os.environ.get("SUPABASE_ANON_KEY")
           or os.environ.get("NEXT_PUBLIC_SUPABASE_ANON_KEY") or "").strip()
    if not url or not key:
        return None

    role = parse_jwt_role(key)
    if role and role != "anon":
        raise RuntimeError(
            f"CRITICAL SECURITY ERROR: SUPABASE_ANON_KEY has role {role!r} "
            f"(must be 'anon'). A service_role key must NEVER be embedded into public HTML/JS!"
        )

    return {"url": url, "anonKey": key}

def write_config(cfg: dict | None) -> None:
    body = ("/* Runtime configuration, rewritten by scripts/build_single.py.\n"
            "   Committed as null so the site works offline and never 404s. */\n")
    body += ("window.__SUPABASE__ = null;\n" if not cfg
             else "window.__SUPABASE__ = " + json.dumps(cfg, separators=(",", ":")) + ";\n")
    (ROOT / "data" / "config.js").write_text(body, encoding="utf-8")


# ------------------------------------------------------------------ endpoints
def write_new_arrivals_json(payload: dict) -> Path:
    """A stable public endpoint listing what was added, newest day first."""
    meta = payload.get("meta", {})
    doc = {
        "generatedAt": meta.get("generatedAt"),
        "count": len(meta.get("newArrivals") or []),
        "days": meta.get("newArrivals") or [],
    }
    out = DIST / "data" / "new-arrivals.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    return out

def write_feed(payload: dict) -> Path | None:
    """RSS 2.0 feed — subscribe in any reader to hear about new apps."""
    meta = payload.get("meta", {})
    days = meta.get("newArrivals") or []
    if not days:
        return None
    site = site_url()
    items = []
    for g in days[:7]:
        for a in (g.get("apps") or [])[:40]:
            link = a.get("url") or f"https://github.com/{a['id']}"
            pub = f"{g['date']}T06:00:00+00:00"
            desc = a.get("description") or ""
            items.append(
                "    <item>\n"
                f"      <title>{xml_escape(a['name'])} — {xml_escape(a['category'])}</title>\n"
                f"      <link>{xml_escape(link)}</link>\n"
                f"      <guid isPermaLink=\"false\">{xml_escape(a['id'])}-{g['date']}</guid>\n"
                f"      <pubDate>{pub}</pubDate>\n"
                f"      <description>{xml_escape(desc)} (★ {a.get('stars', 0):,})</description>\n"
                "    </item>")
    gen = meta.get("generatedAt") or datetime.now(timezone.utc).isoformat()
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"><channel>\n'
        "  <title>SourceShelf — new arrivals</title>\n"
        f"  <link>{xml_escape(site or 'https://github.com')}/</link>\n"
        "  <description>Open-source apps newly discovered by the nightly crawler</description>\n"
        f"  <lastBuildDate>{gen}</lastBuildDate>\n"
        + "\n".join(items) + "\n</channel></rss>\n")
    out = DIST / "feed.xml"
    out.write_text(xml, encoding="utf-8")
    return out

def write_sitemap(meta: dict) -> Path:
    """Auto-generates sitemap.xml with homepage, new arrivals, and category views."""
    site = site_url()
    gen_date = meta.get("generatedAt", datetime.now(timezone.utc).isoformat())[:10]
    urls = [
        (f"{site}/", "daily", "1.0"),
        (f"{site}/?view=new", "daily", "0.8"),
    ]
    for cat in meta.get("categories") or []:
        urls.append((f"{site}/?cat={quote_plus(cat)}", "daily", "0.7"))

    entries = "\n".join(
        "  <url>\n"
        f"    <loc>{xml_escape(loc)}</loc>\n"
        f"    <lastmod>{gen_date}</lastmod>\n"
        f"    <changefreq>{freq}</changefreq>\n"
        f"    <priority>{prio}</priority>\n"
        "  </url>"
        for loc, freq, prio in urls
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{entries}\n"
        "</urlset>\n"
    )
    out = DIST / "sitemap.xml"
    out.write_text(xml, encoding="utf-8")
    return out


def write_robots() -> Path:
    """Generate robots.txt allowing indexing and pointing to sitemap.xml."""
    site = site_url()
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /*?q=\n"
        "Disallow: /*&q=\n\n"
        f"Sitemap: {site}/sitemap.xml\n"
    )
    out = DIST / "robots.txt"
    out.write_text(body, encoding="utf-8")
    return out

# ------------------------------------------------------------------ readme
def update_readme(meta: dict, readme_path: Path | None = None) -> bool:
    """Keep README.md catalog statistics and badges automatically updated."""
    target = readme_path or (ROOT / "README.md")
    if not target.exists():
        return False

    count = meta.get("count", 0)
    cats = len(meta.get("categories", []))
    plats = len(meta.get("platforms", []))
    downloads = meta.get("withDownloads", 0)

    count_fmt = f"{count:,}"
    downloads_fmt = f"{downloads:,}"
    count_badge = count_fmt.replace(",", "%2C")
    downloads_badge = downloads_fmt.replace(",", "%2C")

    badges = (
        f"[![Catalog Size](https://img.shields.io/badge/catalog-{count_badge}%20apps-blue?style=flat-square&logo=github)](data/apps.json)\n"
        f"[![Categories](https://img.shields.io/badge/categories-{cats}-purple?style=flat-square)](scripts/taxonomy.py)\n"
        f"[![Platforms](https://img.shields.io/badge/platforms-{plats}-success?style=flat-square)](scripts/taxonomy.py)\n"
        f"[![Direct Downloads](https://img.shields.io/badge/direct%20downloads-{downloads_badge}-orange?style=flat-square)](#direct-downloads-vs-get-app)"
    )

    stats_quote = (
        f"> **Current catalog: {count_fmt} apps · {cats} categories · {plats} platforms · {downloads_fmt} with direct\n"
        f"> download links**, crawled live from the GitHub API."
    )

    replacement_block = (
        f"<!-- CATALOG_STATS_START -->\n"
        f"{badges}\n\n"
        f"{stats_quote}\n"
        f"<!-- CATALOG_STATS_END -->"
    )

    text = target.read_text(encoding="utf-8")

    marker_rx = re.compile(
        r"<!-- CATALOG_STATS_START -->.*?<!-- CATALOG_STATS_END -->",
        re.DOTALL
    )
    if marker_rx.search(text):
        new_text = marker_rx.sub(replacement_block, text)
    else:
        old_quote_rx = re.compile(
            r">\s*\*\*Current catalog:\s*[0-9,]+\s*apps.*?crawled live from the GitHub API\.",
            re.DOTALL
        )
        if old_quote_rx.search(text):
            new_text = old_quote_rx.sub(replacement_block, text)
        else:
            return False

    new_text = re.sub(
        r'Otherwise day one would announce\s*"[0-9,]+ new apps today"',
        f'Otherwise day one would announce "{count_fmt} new apps today"',
        new_text
    )

    if new_text != text:
        target.write_text(new_text, encoding="utf-8")
        return True
    return False

# -------------------------------------------------------------------- html
def build_html() -> tuple[str, dict]:
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "assets/app.css").read_text(encoding="utf-8")
    js = (ROOT / "assets/app.js").read_text(encoding="utf-8")
    cfg = (ROOT / "data" / "config.js").read_text(encoding="utf-8")
    data = (ROOT / "data" / "apps.js").read_text(encoding="utf-8")

    payload_str = data.split("=", 1)[1].rstrip().rstrip(";")
    payload = json.loads(payload_str)
    meta = payload["meta"]
    
    count_fmt = f"{meta.get('count', 0):,}"
    html = re.sub(r'<b id="total">[^<]*</b>', f'<b id="total">{count_fmt}</b>', html)

    html = html.replace('<link rel="stylesheet" href="assets/app.css">', f"<style>\n{css}\n</style>")
    html = html.replace('<script src="data/config.js"></script>', f"<script>\n{cfg}\n</script>")
    html = html.replace('<script src="data/apps.js"></script>', f"<script>window.__SOURCESHELF__={payload_str};</script>")
    html = html.replace('<script src="assets/app.js"></script>', f"<script>\n{js}\n</script>")
    site = site_url()
    html = html.replace(DEFAULT_SITE_URL, site)
    html = html.replace("</title>", f'</title>\n<meta name="generated" content="{meta.get("generatedAt", "")}">')

    ld_json = json.dumps({
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "WebSite",
                "name": "SourceShelf",
                "url": f"{site}/",
                "potentialAction": {
                    "@type": "SearchAction",
                    "target": f"{site}/?q={{search_term_string}}",
                    "query-input": "required name=search_term_string",
                },
            },
            {
                "@type": "CollectionPage",
                "name": "SourceShelf — open-source app directory",
                "url": f"{site}/",
                "description": f"Filterable directory of {count_fmt} popular open-source apps crawled nightly from GitHub.",
            },
        ],
    }, separators=(",", ":"))
    html = html.replace("</head>", f'<script type="application/ld+json">{ld_json}</script>\n</head>')

    # Pre-render visible top apps inside #grid for crawlers and instant initial HTML; app.js hydrates on load.
    top_apps = sorted(payload.get("apps", []), key=lambda a: a.get("stars", 0), reverse=True)[:24]
    ssr_cards = []
    for app in top_apps:
        name = xml_escape(app.get("name", ""))
        desc = xml_escape(app.get("description", ""))
        url = xml_escape(app.get("url") or f"https://github.com/{app.get('id', '')}")
        cat = xml_escape(app.get("category", ""))
        stars = app.get("stars", 0)
        ssr_cards.append(
            f'<article class="card"><div class="card-head"><h3><a href="{url}" rel="noopener">{name}</a></h3>'
            f'<span class="card-stars">{stars:,}</span></div><p class="card-desc">{desc}</p>'
            f'<div class="card-foot"><span class="card-cat">{cat}</span></div></article>'
        )
    html = html.replace('<div class="grid g3" id="grid"></div>', f'<div class="grid g3" id="grid">{"".join(ssr_cards)}</div>')

    return html, meta

def check_build_secrets(targets: list[Path] | None = None) -> bool:
    """Verify built artifacts contain no service_role keys or non-anon JWTs."""
    import re
    if targets is None:
        targets = [ROOT / "sourceshelf.html"]
        if DIST.exists():
            targets.append(DIST)
    jwt_rx = re.compile(r'eyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+')
    violations = []
    for target in targets:
        if not target.exists():
            continue
        files = [target] if target.is_file() else [p for p in target.rglob("*") if p.is_file()]
        for f in files:
            if f.suffix in (".png", ".jpg", ".ico", ".nojekyll", ".xml"):
                continue
            text = f.read_text(encoding="utf-8", errors="ignore")
            if "service_role" in text and f.suffix in (".html", ".js", ".json"):
                violations.append(f"{f.name}: contains literal 'service_role'")
            for token in jwt_rx.findall(text):
                role = parse_jwt_role(token)
                if role and role != "anon":
                    violations.append(f"{f.name}: JWT has forbidden role {role!r}")
    if violations:
        import sys
        print("\n::error::POST-BUILD SECURITY CHECK FAILED:", file=sys.stderr)
        for v in violations:
            print(f"  ✗ {v}", file=sys.stderr)
        return False
    print("✓ Post-build security scan passed: zero service_role or non-anon keys detected.")
    return True

def main() -> int:
    import sys
    if "--check-secrets" in sys.argv:
        targets = [ROOT / "sourceshelf.html"]
        if DIST.exists():
            targets.append(DIST)
        return 0 if check_build_secrets(targets) else 1

    cfg = supabase_client_config()
    write_config(cfg)

    if not (ROOT / "data" / "apps.json").exists():
        print("!! data/apps.json missing — run scripts/fetch_apps.py first")
        return 1
    
    payload = json.loads((ROOT / "data" / "apps.json").read_text(encoding="utf-8"))
    meta = payload.get("meta", {})

    html, meta = build_html()
    out = ROOT / "sourceshelf.html"
    out.write_text(html, encoding="utf-8")
    kb = len(html.encode()) / 1024

    # ---- Pages artifact (self-contained page + static extras)
    if DIST.exists():
        shutil.rmtree(DIST)
    (DIST / "data").mkdir(parents=True, exist_ok=True)
    (DIST / "index.html").write_text(html, encoding="utf-8")
    (DIST / ".nojekyll").write_text("", encoding="utf-8")
    (DIST / "data" / "apps.json").write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    (DIST / "data" / "config.js").write_text((ROOT / "data" / "config.js").read_text(encoding="utf-8"))

    arrivals = write_new_arrivals_json(payload)
    feed = write_feed(payload)
    sitemap = write_sitemap(meta)
    robots = write_robots()
    readme_updated = update_readme(meta)

    # ---- report
    print(f"wrote {out.name}  ({kb:.0f} KB, {meta.get('count')} apps, "
          f"{meta.get('withDownloads', 0)} with downloads)")
    print(f"wrote dist/index.html + dist/data/apps.json")
    print(f"wrote {arrivals.relative_to(ROOT)} "
          f"({sum(len(d['apps']) for d in (meta.get('newArrivals') or []))} arrivals)")
    if feed:
        print(f"wrote {feed.relative_to(ROOT)}")
    if sitemap:
        print(f"wrote {sitemap.relative_to(ROOT)}")
    if robots:
        print(f"wrote {robots.relative_to(ROOT)}")
    if readme_updated:
        print(f"updated README.md  ({meta.get('count'):,} apps, {meta.get('withDownloads', 0):,} downloads)")
    print(f"supabase config: {'injected (' + cfg['url'] + ')' if cfg else 'none (static only)'}")
    n_new = meta.get("newToday") or 0
    print(f"new today: {n_new} · history: {meta.get('historySource', 'none')}"
          + ("" if meta.get("baseline", True) else " (baseline run)"))

    # ---- post-build secret validation
    if not check_build_secrets([out, DIST]):
        return 1

    return 0

if __name__ == "__main__":
    raise SystemExit(main())