import csv
import io
import os
import time
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree as ET

import requests
from flask import Flask, Response

import facebook_lt_feed

app = Flask(__name__)

SHOPIFY_STORE = os.environ.get("SHOPIFY_STORE", "153ac6-2.myshopify.com").strip()
SHOPIFY_CLIENT_ID = os.environ.get("SHOPIFY_CLIENT_ID", "").strip()
SHOPIFY_CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "").strip()
SHOPIFY_API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-07").strip()
MAIN_LOCATION_ID = os.environ.get(
    "SHOPIFY_MAIN_LOCATION_ID", "gid://shopify/Location/84891861330"
).strip()
LOWA_LOCATION_ID = os.environ.get(
    "SHOPIFY_LOWA_LOCATION_ID", "gid://shopify/Location/107817075026"
).strip()
FJORD_LOCATION_ID = os.environ.get(
    "SHOPIFY_FJORD_LOCATION_ID", "gid://shopify/Location/107805770066"
).strip()
GEDIMINAS_LOCATION_ID = os.environ.get(
    "SHOPIFY_GEDIMINAS_LOCATION_ID", "gid://shopify/Location/128849346898"
).strip()
ALPINUS_LOCATION_ID = os.environ.get(
    "SHOPIFY_ALPINUS_LOCATION_ID", "gid://shopify/Location/129870004562"
).strip()
LOWA_LT_LOCATION_ID = os.environ.get(
    "SHOPIFY_LOWA_LT_LOCATION_ID", "gid://shopify/Location/130436727122"
).strip()
FEED_CSV = os.environ.get("FEED_CSV", os.path.join(os.path.dirname(__file__), "sia_fhm.csv"))
CACHE_SECONDS = int(os.environ.get("CACHE_SECONDS", "300"))

_cache = {"ts": 0, "variants": None}
_token_cache = {"token": None, "expires_at": 0}

QUERY = """
query VariantsForOutfish($after: String, $mainId: ID!, $lowaId: ID!, $fjordId: ID!, $gediminasId: ID!, $alpinusId: ID!, $lowaLtId: ID!) {
  productVariants(first: 250, after: $after) {
    nodes {
      id
      sku
      product { status }
      inventoryItem {
        main: inventoryLevel(locationId: $mainId) {
          quantities(names: ["available"]) { quantity }
        }
        lowa: inventoryLevel(locationId: $lowaId) {
          quantities(names: ["available"]) { quantity }
        }
        fjord: inventoryLevel(locationId: $fjordId) {
          quantities(names: ["available"]) { quantity }
        }
        gediminas: inventoryLevel(locationId: $gediminasId) {
          quantities(names: ["available"]) { quantity }
        }
        alpinus: inventoryLevel(locationId: $alpinusId) {
          quantities(names: ["available"]) { quantity }
        }
        lowa_lt: inventoryLevel(locationId: $lowaLtId) {
          quantities(names: ["available"]) { quantity }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""


def _num(value):
    try:
        return int(Decimal(str(value or 0)))
    except (InvalidOperation, ValueError):
        return 0


def _price(value):
    value = str(value or "").strip()
    if not value:
        return ""
    try:
        d = Decimal(value.replace(",", "."))
        return format(d, "f")
    except InvalidOperation:
        return value


def load_feed_rows():
    rows = []
    with open(FEED_CSV, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for raw in reader:
            row = {str(k).strip(): ("" if v is None else str(v).strip()) for k, v in raw.items()}
            sku = row.get("sku", "")
            ean = row.get("gtin", "")
            before = _price(row.get("(1) price before discount", ""))
            after = _price(row.get("(2) price after discount", "")) or before
            hours = row.get("collectionhours", "").strip() or "72"
            if sku and ean and before:
                rows.append({
                    "sku": sku,
                    "ean": ean,
                    "before": before,
                    "after": after,
                    "hours": hours,
                })
    return rows


def get_shopify_access_token():
    now = time.time()
    cached = _token_cache.get("token")
    # Refresh five minutes before Shopify says the token expires.
    if cached and now < _token_cache.get("expires_at", 0) - 300:
        return cached

    if not SHOPIFY_CLIENT_ID or not SHOPIFY_CLIENT_SECRET:
        raise RuntimeError("SHOPIFY_CLIENT_ID / SHOPIFY_CLIENT_SECRET are not configured")

    token_url = f"https://{SHOPIFY_STORE}/admin/oauth/access_token"
    r = requests.post(
        token_url,
        data={
            "grant_type": "client_credentials",
            "client_id": SHOPIFY_CLIENT_ID,
            "client_secret": SHOPIFY_CLIENT_SECRET,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=30,
    )
    r.raise_for_status()
    body = r.json()
    token = (body.get("access_token") or "").strip()
    if not token:
        raise RuntimeError("Shopify did not return an access token")

    expires_in = int(body.get("expires_in") or 86399)
    _token_cache["token"] = token
    _token_cache["expires_at"] = now + expires_in
    return token


def fetch_shopify_variants():
    now = time.time()
    if _cache["variants"] is not None and now - _cache["ts"] < CACHE_SECONDS:
        return _cache["variants"]

    access_token = get_shopify_access_token()
    url = f"https://{SHOPIFY_STORE}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    headers = {
        "X-Shopify-Access-Token": access_token,
        "Content-Type": "application/json",
    }

    by_sku = defaultdict(list)
    after = None
    while True:
        payload = {
            "query": QUERY,
            "variables": {
                "after": after,
                "mainId": MAIN_LOCATION_ID,
                "lowaId": LOWA_LOCATION_ID,
                "fjordId": FJORD_LOCATION_ID,
                "gediminasId": GEDIMINAS_LOCATION_ID,
                "alpinusId": ALPINUS_LOCATION_ID,
                "lowaLtId": LOWA_LT_LOCATION_ID,
            },
        }
        r = requests.post(url, headers=headers, json=payload, timeout=30)
        r.raise_for_status()
        body = r.json()
        if body.get("errors"):
            raise RuntimeError(body["errors"])
        conn = body["data"]["productVariants"]
        for node in conn["nodes"]:
            sku = (node.get("sku") or "").strip()
            if not sku:
                continue
            status = (node.get("product") or {}).get("status", "")
            inventory_item = node.get("inventoryItem") or {}

            def qty(alias):
                level = inventory_item.get(alias) or {}
                quantities = level.get("quantities") or []
                return _num(quantities[0].get("quantity", 0) if quantities else 0)

            by_sku[sku].append({
                "id": node.get("id"),
                "status": status,
                "available": qty("main"),
                "main": qty("main"),
                "lowa": qty("lowa"),
                "fjord": qty("fjord"),
                "gediminas": qty("gediminas"),
                "alpinus": qty("alpinus"),
                "lowa_lt": qty("lowa_lt"),
            })
        if not conn["pageInfo"]["hasNextPage"]:
            break
        after = conn["pageInfo"]["endCursor"]

    _cache["variants"] = by_sku
    _cache["ts"] = now
    return by_sku


def resolve_stock(feed_sku, variants_by_sku):
    lookup = feed_sku
    matches = variants_by_sku.get(lookup, [])
    if not matches and feed_sku.endswith("-OneSize"):
        lookup = feed_sku[:-8]
        matches = variants_by_sku.get(lookup, [])

    if not matches:
        return 0

    active = [x for x in matches if str(x["status"]).upper() == "ACTIVE"]
    if len(active) == 1:
        chosen = active[0]
    elif len(matches) == 1:
        chosen = matches[0]
    else:
        # Ambiguous duplicate SKU: fail safe to zero to prevent overselling.
        return 0

    if str(chosen["status"]).upper() != "ACTIVE":
        return 0
    return max(0, _num(chosen["available"]))


def resolve_variant(feed_sku, variants_by_sku):
    lookup = (feed_sku or "").strip()
    matches = variants_by_sku.get(lookup, [])

    if not matches and lookup.endswith("-OneSize"):
        lookup = lookup[:-8]
        matches = variants_by_sku.get(lookup, [])

    if not matches:
        return None

    active = [x for x in matches if str(x["status"]).upper() == "ACTIVE"]
    if len(active) == 1:
        return active[0]

    if len(matches) == 1 and str(matches[0]["status"]).upper() == "ACTIVE":
        return matches[0]

    return None


def storefront_availability(sku, variants_by_sku):
    variant = resolve_variant(sku, variants_by_sku)

    if not variant:
        return {"status": "unavailable", "hours": None, "source": None, "stock": 0}

    main = max(0, _num(variant.get("main")))
    lowa = max(0, _num(variant.get("lowa")))
    fjord = max(0, _num(variant.get("fjord")))
    gediminas = max(0, _num(variant.get("gediminas")))
    alpinus = max(0, _num(variant.get("alpinus")))
    lowa_lt = max(0, _num(variant.get("lowa_lt")))

    if main > 0:
        return {"status": "store", "hours": 24, "source": "store", "stock": main}

    if lowa > 0:
        return {"status": "lowa", "hours": 48, "source": "lowa", "stock": lowa}

    if fjord > 0:
        return {"status": "fjord", "hours": 72, "source": "fjord", "stock": fjord}

    if gediminas > 0:
        # The published theme already maps "fjord" to the approved 3–5 day
        # promise in all three languages. Keep that response contract while
        # preserving the actual inventory source separately.
        return {"status": "fjord", "hours": 72, "source": "gediminas", "stock": gediminas}

    if alpinus > 0:
        # Alpinus supplier stock has its own Shopify location for internal
        # clarity, but customers get the same 3–5 day promise as Fjord Nansen.
        return {"status": "fjord", "hours": 72, "source": "alpinus", "stock": alpinus}

    if lowa_lt > 0:
        # LOWA stock held in the supplier's Lithuanian warehouse: it has to be
        # transferred to Riga first, so the storefront promises 10-14 business days.
        return {"status": "lowa_lt", "hours": 336, "source": "lowa_lt", "stock": lowa_lt}

    return {"status": "unavailable", "hours": None, "source": None, "stock": 0}


def build_xml(variants_by_sku):
    root = ET.Element("products")
    for row in load_feed_rows():
        p = ET.SubElement(root, "product")
        ET.SubElement(p, "sku").text = row["sku"]
        ET.SubElement(p, "ean").text = row["ean"]
        ET.SubElement(p, "price-before-discount").text = row["before"]
        ET.SubElement(p, "price-after-discount").text = row["after"]
        ET.SubElement(p, "stock").text = str(resolve_stock(row["sku"], variants_by_sku))
        ET.SubElement(p, "collectionhours").text = row["hours"]
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


@app.get("/")
def index():
    return "Outfish 220.lv stock/price feed is running. Use /220-stock.xml\n", 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.get("/220-stock.xml")
def feed():
    try:
        variants = fetch_shopify_variants()
        xml = build_xml(variants)
        return Response(xml, status=200, mimetype="application/xml")
    except Exception as e:
        # Never return a partial/invalid feed to the marketplace.
        return Response(f"Feed generation error: {e}\n", status=503, mimetype="text/plain")


@app.get("/availability")
def availability():
    from flask import request, jsonify

    sku = (request.args.get("sku") or "").strip()
    if not sku:
        response = jsonify({"error": "sku is required"})
        response.status_code = 400
    else:
        try:
            variants = fetch_shopify_variants()
            result = storefront_availability(sku, variants)
            result["sku"] = sku
            response = jsonify(result)
        except Exception as e:
            response = jsonify({"error": str(e)})
            response.status_code = 503

    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Cache-Control"] = "public, max-age=60"
    return response


@app.get("/health")
def health():
    return {"ok": True}, 200


@app.get("/inventory-export.json")
def inventory_export():
    from flask import jsonify
    try:
        variants = fetch_shopify_variants()
        rows = []
        for sku, matches in variants.items():
            for item in matches:
                rows.append({
                    "sku": sku,
                    "id": item.get("id"),
                    "status": item.get("status"),
                    "available": max(0, _num(item.get("available"))),
                    "main": max(0, _num(item.get("main"))),
                    "lowa": max(0, _num(item.get("lowa"))),
                    "fjord": max(0, _num(item.get("fjord"))),
                    "lowa_lt": max(0, _num(item.get("lowa_lt"))),
                })
        return jsonify({"count": len(rows), "variants": rows})
    except Exception as e:
        response = jsonify({"error": str(e)})
        response.status_code = 503
        return response


# One-shot read-only inventory export to Render logs for controlled Master sync.
def _maybe_export_master_stock_once():
    if os.environ.get("RUN_MASTER_STOCK_EXPORT", "").strip() != "1":
        return
    try:
        variants = fetch_shopify_variants()
        rows = []
        for sku in sorted(variants):
            for item in variants[sku]:
                rows.append({
                    "sku": sku,
                    "status": item.get("status"),
                    "available": max(0, _num(item.get("available"))),
                    "main": max(0, _num(item.get("main"))),
                    "lowa": max(0, _num(item.get("lowa"))),
                    "fjord": max(0, _num(item.get("fjord"))),
                    "lowa_lt": max(0, _num(item.get("lowa_lt"))),
                })
        chunk_size = 200
        total = (len(rows) + chunk_size - 1) // chunk_size
        for i in range(total):
            chunk = rows[i*chunk_size:(i+1)*chunk_size]
            print("MASTER_STOCK_EXPORT_CHUNK " + str(i+1) + "/" + str(total) + " " + __import__("json").dumps(chunk, separators=(",", ":")), flush=True)
        print("MASTER_STOCK_EXPORT_DONE " + str(len(rows)), flush=True)
    except Exception as e:
        print("MASTER_STOCK_EXPORT_FAILED " + type(e).__name__ + " " + str(e), flush=True)

try:
    _maybe_export_master_stock_once()
except Exception:
    pass


# Lithuanian Meta catalog feed: /facebook-lt.csv
facebook_lt_feed.register(
    app,
    f"https://{SHOPIFY_STORE}/admin/api/{SHOPIFY_API_VERSION}/graphql.json",
    get_shopify_access_token,
)
