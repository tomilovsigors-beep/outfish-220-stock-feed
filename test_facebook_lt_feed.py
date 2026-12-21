import copy
import csv
import io
import os
import time
import unittest

os.environ["LT_FEED_BACKGROUND"] = "0"
import app as service
import facebook_lt_feed as feed

PRODUCT = {
    "id": "gid://shopify/Product/1", "title": "Hiking Boots", "handle": "boots",
    "vendor": "Humtto", "productType": "Boots", "tags": [], "category": None,
    "featuredMedia": {"preview": {"image": {"url": "https://cdn/x.jpg"}}},
    "translations": [
        {"key": "title", "value": "Žygio batai, SKU 123"},
        {"key": "body_html", "value": "<p>Batai &amp; kojinės</p>"},
        {"key": "handle", "value": "zygio-batai"},
    ],
    "variants": {"nodes": [{
        "id": "gid://shopify/ProductVariant/11", "availableForSale": True,
        "price": "80.00", "compareAtPrice": "100.00",
        "selectedOptions": [{"name": "Size", "value": "42"}], "media": {"nodes": []},
    }]},
}


def product(**changes):
    p = copy.deepcopy(PRODUCT)
    p.update(changes)
    return p


class FacebookLtFeedTest(unittest.TestCase):
    def setUp(self):
        feed._state.update(csv=None, ts=0, products=0, error=None)
        self._iter = feed.iter_products

    def tearDown(self):
        feed.iter_products = self._iter

    def test_row(self):
        row = feed.product_rows(product())[0]
        self.assertEqual(row["title"], "Žygio batai")
        self.assertEqual(row["description"], "Batai & kojinės")
        self.assertEqual((row["price"], row["sale_price"]), ("100.00 EUR", "80.00 EUR"))
        self.assertEqual(row["custom_label_0"], "sale")
        self.assertEqual(row["link"], "https://outfish.lt/products/zygio-batai?variant=11")

    def test_exclusions(self):
        for p in (
            product(translations=[]),
            product(tags=["bookeasy"]),
            product(title="Tent Rental Naturehike"),
            product(title='Gift Card "Klasika"'),
            product(title="Folding Knife Opinel No. 08"),
            product(featuredMedia=None),
            product(id="gid://shopify/Product/9316137599314"),
        ):
            self.assertEqual(feed.product_rows(p), [])

    def test_endpoint_before_and_after_refresh(self):
        client = service.app.test_client()
        self.assertEqual(client.get("/facebook-lt.csv").status_code, 503)
        feed.iter_products = lambda url, token: iter([product()])
        self.assertTrue(feed.refresh("u", None))
        r = client.get("/facebook-lt.csv")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(list(csv.DictReader(io.StringIO(r.data.decode())))), 1)

    def test_bad_rebuild_keeps_last_good_feed(self):
        feed._state.update(csv=b"good", ts=time.time(), products=100)
        feed.iter_products = lambda url, token: iter([product()])
        self.assertFalse(feed.refresh("u", None))
        self.assertEqual(feed._state["csv"], b"good")

    def test_stale_feed_is_not_served(self):
        feed._state.update(csv=b"old", ts=time.time() - feed.MAX_AGE_SECONDS - 1, products=1)
        self.assertEqual(service.app.test_client().get("/facebook-lt.csv").status_code, 503)


if __name__ == "__main__":
    unittest.main()
