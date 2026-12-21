"""Lithuanian product feed for a Meta (Facebook/Instagram) catalog.

GET /facebook-lt.csv serves the last good feed from memory. A background thread
rebuilds it from Shopify, so web requests (and /availability, which the theme
calls) never wait for the full catalog read.

Only ACTIVE products with a Lithuanian title and description are included, so
newly translated products appear by themselves on the next rebuild.
Requires the read_translations scope on the Shopify app.
"""
import csv
import html
import io
import os
import re
import threading
import time

import requests
from flask import Response

LT_STORE_URL = os.environ.get("LT_STORE_URL", "https://outfish.lt").rstrip("/")
REFRESH_SECONDS = int(os.environ.get("LT_FEED_REFRESH_SECONDS", "10800"))
RETRY_SECONDS = 600
# An older feed is not served: Meta would advertise sold-out items and old prices.
MAX_AGE_SECONDS = int(os.environ.get("LT_FEED_MAX_AGE_SECONDS", "86400"))
# A rebuild that loses more than half of the products is treated as a failure.
MIN_KEEP_RATIO = 0.5

FIELDS = [
    "id", "item_group_id", "title", "description", "availability", "condition",
    "price", "sale_price", "link", "image_link", "brand", "size",
    "product_type", "custom_label_0", "custom_label_1",
]

# Active products whose data is still being checked (kayak size, poncho brand,
# coffee maker description). Extra ids: LT_FEED_HOLD_IDS="123,456".
HOLD_IDS = {"9316137599314", "8931792060754", "10176989167954"} | {
    x.strip() for x in os.environ.get("LT_FEED_HOLD_IDS", "").split(",") if x.strip()
}
RENTAL_TAGS = {"bookeasy", "rent", "tent rental", "tents for rent"}
RENTAL_RE = re.compile(r"\brental\b", re.I)
GIFT_RE = re.compile(r"gift card", re.I)
BLADE_RE = re.compile(
    r"\b(knife|knives|knive|axe|hatchet|machete|saw|blade|multitool|multi-tool|"
    r"scissors|pepper spray|slingshot|corkscrew)\b", re.I)
# Not blades: a wrench key ring and sporks that mention "knife".
BLADE_OK_RE = re.compile(r"NOKKEL|BRANN|Spork")
SKU_RE = re.compile(r"\s*[–—,-]\s*SKU\s*[\w-]+")

QUERY = """
query LtFeed($after: String) {
  products(first: 50, after: $after, query: "status:active", sortKey: ID) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id title handle vendor productType tags
      category { fullName }
      featuredMedia { preview { image { url } } }
      translations(locale: "lt") { key value }
      variants(first: 100) {
        nodes {
          id availableForSale price compareAtPrice
          selectedOptions { name value }
          media(first: 1) { nodes { preview { image { url } } } }
        }
      }
    }
  }
}
"""

_state = {"csv": None, "ts": 0, "products": 0, "error": None}


def _text(value):
    value = re.sub(r"<(script|style).*?</\1>", " ", value or "", flags=re.S | re.I)
    value = html.unescape(re.sub(r"<[^>]+>", " ", value))
    return re.sub(r"\s+", " ", value).strip()


def _image(media):
    return (((media or {}).get("preview") or {}).get("image") or {}).get("url")


def product_rows(product):
    """Feed rows (one per variant) for a product, or [] if it is excluded."""
    pid = product["id"].split("/")[-1]
    lt = {t["key"]: t["value"] for t in product.get("translations") or [] if t.get("value")}
    english = f"{product['title']} {product.get('productType') or ''}"
    category = (product.get("category") or {}).get("fullName") or ""
    tags = {t.lower() for t in product.get("tags") or []}
    image = _image(product.get("featuredMedia"))

    if not lt.get("title") or not lt.get("body_html") or not image or pid in HOLD_IDS:
        return []
    if RENTAL_RE.search(english) or tags & RENTAL_TAGS or GIFT_RE.search(english):
        return []
    if not BLADE_OK_RE.search(english) and (BLADE_RE.search(english) or BLADE_RE.search(category)):
        return []

    title = SKU_RE.sub("", lt["title"])[:200]
    description = _text(lt.get("meta_description") or lt["body_html"])[:5000] or title
    handle = lt.get("handle") or product["handle"]

    rows = []
    for v in product["variants"]["nodes"]:
        vid = v["id"].split("/")[-1]
        price = float(v["price"] or 0)
        compare = float(v["compareAtPrice"] or 0)
        if price <= 0:
            continue
        sale = compare > price
        media = (v.get("media") or {}).get("nodes") or [None]
        size = next((o["value"] for o in v["selectedOptions"]
                     if o["name"].lower() in ("size", "size jacket/pants")), "")
        rows.append({
            "id": vid,
            "item_group_id": pid,
            "title": title,
            "description": description,
            "availability": "in stock" if v["availableForSale"] else "out of stock",
            "condition": "new",
            "price": f"{compare if sale else price:.2f} EUR",
            "sale_price": f"{price:.2f} EUR" if sale else "",
            "link": f"{LT_STORE_URL}/products/{handle}?variant={vid}",
            "image_link": _image(media[0]) or image,
            "brand": product["vendor"],
            "size": "" if size == "Default Title" else size,
            "product_type": lt.get("product_type", ""),
            "custom_label_0": "sale" if sale else "regular",
            "custom_label_1": ("under20" if price < 20 else "20-50" if price < 50
                               else "50-100" if price < 100 else "100plus"),
        })
    return rows


def iter_products(url, get_token):
    after = None
    while True:
        for attempt in range(6):
            r = requests.post(
                url, timeout=60,
                headers={"X-Shopify-Access-Token": get_token()},
                json={"query": QUERY, "variables": {"after": after}})
            throttled = r.status_code == 429
            if not throttled:
                r.raise_for_status()
                body = r.json()
                errors = body.get("errors") or []
                throttled = "THROTTLED" in str(errors)
                if errors and not throttled:
                    raise RuntimeError(errors)
            if not throttled:
                break
            time.sleep(2 * (attempt + 1))
        else:
            raise RuntimeError("Shopify kept throttling the feed query")
        page = body["data"]["products"]
        yield from page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return
        after = page["pageInfo"]["endCursor"]


def build_csv(products):
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=FIELDS)
    writer.writeheader()
    count = 0
    for product in products:
        rows = product_rows(product)
        writer.writerows(rows)
        count += bool(rows)
    return out.getvalue().encode("utf-8"), count


def refresh(url, get_token):
    """Rebuild the feed. On any problem the last good feed is kept."""
    try:
        data, count = build_csv(iter_products(url, get_token))
        if count == 0 or count < _state["products"] * MIN_KEEP_RATIO:
            raise RuntimeError(f"only {count} products, previous feed had {_state['products']}")
        _state.update(csv=data, ts=time.time(), products=count, error=None)
        print(f"LT feed: {count} products", flush=True)
        return True
    except Exception as e:
        _state["error"] = type(e).__name__
        print(f"LT feed failed: {type(e).__name__} {e}", flush=True)
        return False


def _loop(url, get_token):
    while True:
        time.sleep(REFRESH_SECONDS if refresh(url, get_token) else RETRY_SECONDS)


def register(app, url, get_token):
    @app.get("/facebook-lt.csv")
    def facebook_lt_feed():
        if not _state["csv"] or time.time() - _state["ts"] > MAX_AGE_SECONDS:
            # Meta keeps its current items when a scheduled fetch fails.
            return Response("Feed is not ready yet\n", status=503,
                            mimetype="text/plain", headers={"Retry-After": "300"})
        return Response(_state["csv"], mimetype="text/csv")

    if os.environ.get("LT_FEED_BACKGROUND", "1") == "1":
        threading.Thread(target=_loop, args=(url, get_token), daemon=True).start()
