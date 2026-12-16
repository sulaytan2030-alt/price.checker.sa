#!/usr/bin/env python3
"""
تحديث الأسعار مرة كل 24 ساعة (يُشغَّل من cron أو أي جدولة).

القاعدة لكل منتج × متجر:
  1) المتجر يسمح بالجمع الآلي (scrape=true) وملف robots.txt يسمح بالرابط -> نجلب الصفحة ونقرأ السعر.
  2) فشل الجلب أو لم يُسمح به -> نبقي آخر سعر معروف (source=fallback).
  3) المتجر لا يسمح بالجمع (إكسترا وجرير) -> نأخذ السعر من data/manual_prices.json (source=manual).

السكربت لا يحاول تجاوز أي حماية: يحترم robots.txt، ويعرّف نفسه، ويفصل بين الطلبات.
المتطلبات: Python 3.8+ فقط، بدون مكتبات خارجية.
الاستخدام:
  python3 scraper/update_prices.py            # تحديث فعلي
  python3 scraper/update_prices.py --offline  # بدون اتصال: يبني الملف من البيانات الموجودة
"""
import json
import re
import sys
import time
import urllib.error
import urllib.request
import urllib.robotparser
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
USER_AGENT = "KashifAlasaarBot/1.0 (مقارنة أسعار؛ تواصل: you@example.com)"
DELAY_SECONDS = 3
MAX_BYTES = 2_000_000

_robots_cache = {}


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def robots_allows(url):
    parts = urlparse(url)
    base = f"{parts.scheme}://{parts.netloc}"
    rp = _robots_cache.get(base)
    if rp is None:
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(base + "/robots.txt")
        try:
            rp.read()
        except Exception:
            rp = False  # تعذّر قراءة robots.txt: لا نجمع من هذا الموقع
        _robots_cache[base] = rp
    return bool(rp) and rp.can_fetch(USER_AGENT, url)


def fetch(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept-Language": "ar-SA,ar;q=0.9,en;q=0.5"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read(MAX_BYTES)
        charset = resp.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def to_number(value):
    if value is None:
        return None
    text = str(value).replace(",", "").replace("٬", "").strip()
    match = re.search(r"\d+(?:\.\d+)?", text)
    return float(match.group()) if match else None


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def extract_price(html):
    """يرجع (السعر، متوفر؟) من JSON-LD أو من وسوم meta، أو (None, None)."""
    blocks = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html, flags=re.S | re.I,
    )
    for block in blocks:
        try:
            data = json.loads(block.strip())
        except json.JSONDecodeError:
            continue
        for node in walk(data):
            kind = node.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if "Offer" in kinds or "AggregateOffer" in kinds:
                price = to_number(node.get("price") or node.get("lowPrice"))
                if price:
                    avail = str(node.get("availability", ""))
                    in_stock = None if not avail else ("InStock" in avail)
                    return price, in_stock
    meta = re.search(
        r'<meta[^>]+(?:property|name)=["\'](?:product:price:amount|og:price:amount)["\'][^>]+content=["\']([^"\']+)',
        html, flags=re.I,
    )
    if meta:
        price = to_number(meta.group(1))
        if price:
            return price, None
    return None, None


def main():
    offline = "--offline" in sys.argv
    config = load_json(DATA / "products.json", {"stores": [], "products": []})
    manual = load_json(DATA / "manual_prices.json", {"prices": {}})
    previous = load_json(DATA / "prices.json", {"products": []})
    old = {
        (p["id"], o["store"]): o
        for p in previous.get("products", [])
        for o in p.get("offers", [])
    }
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    stores = {s["id"]: s for s in config["stores"]}
    out_products = []
    fetched = failed = 0

    for product in config["products"]:
        offers = []
        for store_id, store in stores.items():
            url = product.get("urls", {}).get(store_id) or store["search_url"].format(
                q=quote(f'{product["name"]} {product.get("spec", "")}'.strip())
            )
            man = manual.get("prices", {}).get(product["id"], {}).get(store_id)
            prev = old.get((product["id"], store_id))
            offer = None

            if store["scrape"]:
                direct = product.get("urls", {}).get(store_id)
                if direct and not offline and robots_allows(direct):
                    time.sleep(DELAY_SECONDS)
                    try:
                        price, in_stock = extract_price(fetch(direct))
                        if price:
                            offer = {"price": price, "in_stock": in_stock is not False,
                                     "updated_at": now, "source": "auto"}
                            fetched += 1
                    except (urllib.error.URLError, TimeoutError, OSError) as exc:
                        print(f"! {product['id']}/{store_id}: {exc}", file=sys.stderr)
                if offer is None:
                    failed += 1
                    src = prev or man
                    if src:
                        offer = {"price": src["price"], "in_stock": src.get("in_stock", True),
                                 "updated_at": src.get("updated_at", now), "source": "fallback"}
            elif man:
                offer = {"price": man["price"], "in_stock": man.get("in_stock", True),
                         "updated_at": man.get("updated_at", now), "source": "manual"}

            if offer:
                offer.update({"store": store_id, "url": url})
                offers.append(offer)

        out_products.append({
            "id": product["id"], "name": product["name"],
            "spec": product.get("spec", ""), "category": product.get("category", ""),
            "offers": offers,
        })

    result = {
        "generated_at": now,
        "sample": bool(manual.get("_sample")),
        "stores": [
            {"id": s["id"], "name": s["name"], "mode": "auto" if s["scrape"] else "manual"}
            for s in config["stores"]
        ],
        "products": out_products,
    }
    (DATA / "prices.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"تم: {len(out_products)} منتج | جلب مباشر: {fetched} | آخر قيمة معروفة: {failed}")


if __name__ == "__main__":
    main()
