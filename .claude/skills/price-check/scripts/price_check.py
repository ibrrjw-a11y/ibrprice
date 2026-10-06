"""Extract a product's price from a URL with Scrapling.

Usage:
    python price_check.py URL [--mode http|dynamic|stealthy] [--selector CSS] [--history CSV]

Tries structured data first (JSON-LD Product/Offer, price meta tags, microdata),
then the given CSS selector with Scrapling's adaptive relocation. Prints one JSON object.
"""

import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

STORAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "adaptive.db")
PRICE_META = [
    'meta[property="product:price:amount"]::attr(content)',
    'meta[property="og:price:amount"]::attr(content)',
    'meta[itemprop="price"]::attr(content)',
    '[itemprop="price"]::attr(content)',
    '[itemprop="price"]::text',
]
CURRENCY_META = [
    'meta[property="product:price:currency"]::attr(content)',
    'meta[property="og:price:currency"]::attr(content)',
    'meta[itemprop="priceCurrency"]::attr(content)',
]


def to_number(value):
    """'₩12,900' / '12.900,00' / 12900 -> 12900.0 (None if no digits)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = re.sub(r"[^\d.,]", "", str(value))
    if not text:
        return None
    if "," in text and "." in text:
        # Whichever separator comes last is the decimal one
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        head, _, tail = text.rpartition(",")
        text = f"{head.replace(',', '')}.{tail}" if len(tail) in (1, 2) else text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def iter_jsonld_nodes(data):
    if isinstance(data, list):
        for item in data:
            yield from iter_jsonld_nodes(item)
    elif isinstance(data, dict):
        yield data
        for key in ("@graph", "mainEntity", "itemListElement", "item"):
            if key in data:
                yield from iter_jsonld_nodes(data[key])


def is_type(node, name):
    types = node.get("@type")
    return name in (types if isinstance(types, list) else [types])


def from_jsonld(page):
    for raw in page.css('script[type="application/ld+json"]::text').getall():
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for node in iter_jsonld_nodes(data):
            if not (is_type(node, "Product") or is_type(node, "ProductGroup")):
                continue
            offers = node.get("offers") or {}
            offers = offers if isinstance(offers, list) else [offers]
            for offer in offers:
                price = offer.get("price", offer.get("lowPrice"))
                if price is None and isinstance(offer.get("priceSpecification"), dict):
                    price = offer["priceSpecification"].get("price")
                if to_number(price) is not None:
                    availability = str(offer.get("availability", "")).rsplit("/", 1)[-1] or None
                    return {
                        "name": node.get("name"),
                        "price": to_number(price),
                        "currency": offer.get("priceCurrency"),
                        "availability": availability,
                        "source": "json-ld",
                    }
    return None


def from_meta(page):
    for query in PRICE_META:
        price = to_number(page.css(query).get())
        if price is not None:
            currency = next((c for c in (page.css(q).get() for q in CURRENCY_META) if c), None)
            name = page.css('meta[property="og:title"]::attr(content)').get() or page.css("title::text").get()
            return {"name": name, "price": price, "currency": currency, "availability": None, "source": "meta"}
    return None


def from_selector(page, selector, url):
    from scrapling.parser import Selector

    domain = urlparse(url).netloc
    adaptive_page = Selector(
        page.html_content,
        url=url,
        adaptive=True,
        storage_args={"storage_file": os.path.abspath(STORAGE_FILE), "url": domain},
    )
    found = adaptive_page.css(selector, auto_save=True) or adaptive_page.css(selector, adaptive=True)
    if not found:
        return None
    text = found[0].get_all_text(strip=True)
    price = to_number(text)
    if price is None:
        return None
    name = page.css('meta[property="og:title"]::attr(content)').get() or page.css("title::text").get()
    return {"name": name, "price": price, "currency": None, "availability": None, "source": f"selector:{selector}", "raw": text}


def fetch(url, mode):
    if mode == "http":
        from scrapling.fetchers import Fetcher

        return Fetcher.get(url, impersonate="chrome", stealthy_headers=True, timeout=30)
    if mode == "dynamic":
        from scrapling.fetchers import DynamicFetcher

        return DynamicFetcher.fetch(url, headless=True, network_idle=True, block_ads=True)
    from scrapling.fetchers import StealthyFetcher

    return StealthyFetcher.fetch(url, headless=True, network_idle=True, solve_cloudflare=True, block_ads=True)


def append_history(path, row):
    exists = os.path.exists(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fields = ["checked_at", "url", "name", "price", "currency", "availability", "source"]
    with open(path, "a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if not exists:
            writer.writeheader()
        writer.writerow(row)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url")
    parser.add_argument("--mode", choices=["http", "dynamic", "stealthy"], default="http")
    parser.add_argument("--selector", help="CSS selector for the price element (used when structured data is missing)")
    parser.add_argument("--history", help="Append the result to this CSV file")
    parser.add_argument("--html-file", help=argparse.SUPPRESS)  # offline testing: parse a local file instead of fetching
    args = parser.parse_args()

    if args.html_file:
        from scrapling.parser import Selector

        with open(args.html_file, encoding="utf-8") as fh:
            page, status = Selector(fh.read(), url=args.url), 200
    else:
        try:
            page = fetch(args.url, args.mode)
        except Exception as exc:  # noqa: BLE001 - report every fetch failure as JSON
            print(json.dumps({"url": args.url, "ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
            return 1
        status = page.status

    result = from_jsonld(page) or from_meta(page)
    if result is None and args.selector:
        result = from_selector(page, args.selector, args.url)

    output = {
        "url": args.url,
        "ok": result is not None,
        "status": status,
        "mode": args.mode,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **(result or {"error": "price not found; retry with --selector or a browser --mode"}),
    }
    if result is not None and args.history:
        append_history(args.history, output)
    print(json.dumps(output, ensure_ascii=False))
    return 0 if result is not None else 2


if __name__ == "__main__":
    sys.exit(main())
