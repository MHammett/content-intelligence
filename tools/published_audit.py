"""Audit what is LIVE on a WordPress site: does each post carry its archive links, and is it in the sitemap?

Read-only, no credentials: it uses the public REST API and sitemap.

    uv run python tools/published_audit.py https://www.mikehammett.net

Two checks per post, both of which were found missing on 2026-11-28 (nine posts with no archive link beside
most sources, and posts absent from a sitemap stuck at 2026-11-18):

1. Archive pairing: each cited address is followed by an archive copy (same rule as the publish gate,
   ``adapters/cms/citation_pairs.py``).
2. Sitemap: the post's URL is in post-sitemap.xml.

It cannot see Google Search Console. After a live publish, request indexing there by hand (URL Inspection,
paste the URL, Request Indexing), and confirm with the same box: "URL is on Google".
"""

import html
import re
import sys
from urllib.parse import urlsplit

import requests

from ci_article_review.adapters.cms import citation_pairs as cp

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def posts(site):
    out, page = [], 1
    while True:
        r = requests.get(
            f"{site}/wp-json/wp/v2/posts",
            params={
                "per_page": 100,
                "page": page,
                "_fields": "id,slug,link,date,content",
            },
            timeout=60,
        )
        if r.status_code == 400:
            break
        r.raise_for_status()
        batch = r.json()
        out += batch
        if len(batch) < 100:
            break
        page += 1
    return out


def sitemap_urls(site):
    urls = set()
    index = requests.get(f"{site}/sitemap_index.xml", timeout=60).text
    for loc in re.findall(r"<loc>([^<]+)</loc>", index):
        if "post-sitemap" in loc:
            urls |= {
                u.rstrip("/")
                for u in re.findall(
                    r"<loc>([^<]+)</loc>", requests.get(loc, timeout=60).text
                )
            }
    return urls


def main(site):
    site = site.rstrip("/")
    own = urlsplit(site).netloc
    in_sitemap = sitemap_urls(site)
    bad = 0
    print(f"{'post':58} {'sources':>7} {'unarchived':>10}  sitemap")
    for p in sorted(posts(site), key=lambda p: p["date"], reverse=True):
        # Position matters for archive.ph, so pair on the rendered text with each anchor flattened to its href.
        flat = re.sub(
            r'<a [^>]*href="([^"]+)"[^>]*>.*?</a>',
            lambda m: " " + html.unescape(m.group(1)) + " ",
            p["content"]["rendered"],
            flags=re.S,
        )
        flat = html.unescape(re.sub(r"<[^>]+>", " ", flat))
        live, _ = cp.citation_pairs(flat, [own])
        miss = cp.unpaired_citations(flat, [own])
        listed = p["link"].rstrip("/") in in_sitemap
        flag = "" if (not miss and listed) else "  <--"
        bad += bool(flag)
        print(
            f"{p['slug'][:58]:58} {len(live):>7} {len(miss):>10}  {'yes' if listed else 'NO'}{flag}"
        )
    print(f"\n{bad} post(s) need attention.")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "https://www.mikehammett.net"))
