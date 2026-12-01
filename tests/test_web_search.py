from __future__ import annotations

import unittest
from unittest.mock import patch

from backend.app.web_search import (
    _collect_product_records,
    search_product_references,
    search_web_with_status,
)


class ProductReferenceSearchTests(unittest.TestCase):
    def test_product_page_collection_honors_a_limit_of_five(self) -> None:
        results = [
            {
                "title": f"Shampoo option {index}",
                "snippet": "Official shampoo product page.",
                "url": f"https://www.unilever.com/products/shampoo-{index}",
            }
            for index in range(1, 7)
        ]
        with patch(
            "backend.app.web_search._product_page_record",
            side_effect=lambda url, timeout: {
                "name": url.rsplit("/", 1)[-1],
                "description": "Official product description.",
                "source_url": url,
                "source_type": "internet",
            },
        ) as read_product_page:
            products, failure = _collect_product_records(
                results,
                query="shampoo",
                allowed_domains=["unilever.com"],
                timeout=2,
                limit=5,
                max_price=None,
            )

        self.assertEqual(len(products), 5)
        self.assertIsNone(failure)
        self.assertEqual(read_product_page.call_count, 5)

    def test_default_search_returns_up_to_five_unique_products(self) -> None:
        results = [
            {
                "title": f"Milk product {index}",
                "snippet": "Official milk product page.",
                "url": f"https://www.winmart.vn/products/milk-{index}",
            }
            for index in range(1, 7)
        ]

        def product_page(url: str, timeout: int) -> dict[str, str]:
            index = url.rsplit("-", 1)[-1]
            name = (
                "Milk product duplicate®" if index == "2"
                else "Milk product duplicate" if index == "1"
                else f"Milk product {index}"
            )
            return {
                "name": name,
                "description": "Official milk product description.",
                "source_url": url,
                "source_name": "www.winmart.vn",
                "source_type": "internet",
            }

        with (
            patch("backend.app.web_search.settings.product_web_search_enabled", True),
            patch(
                "backend.app.web_search._product_search_results",
                return_value=results,
            ) as search,
            patch("backend.app.web_search._product_page_record", side_effect=product_page),
        ):
            products, status = search_product_references("milk")

        self.assertEqual(status, "ok")
        self.assertEqual(len(products), 5)
        self.assertEqual(len({product["name"] for product in products}), 5)
        self.assertEqual(search.call_args.args[2], 10)

    def test_web_search_passes_at_most_five_verified_product_results(self) -> None:
        product = {
            "name": "Verified product",
            "description": "Official product description.",
            "source_url": "https://www.unilever.com/products/item",
            "source_type": "internet",
        }
        with patch(
            "backend.app.web_search.search_product_references",
            return_value=([product], "ok"),
        ) as search:
            results, status = search_web_with_status(
                "product",
                limit=20,
                product_search=True,
            )

        self.assertEqual(search.call_args.kwargs["limit"], 5)
        self.assertEqual(status, "ok")
        self.assertEqual(results[0]["source_type"], "internet")

    def test_manufacturer_search_fills_short_retailer_results(self) -> None:
        retailer_results = [
            {
                "title": f"Milk retailer {index}",
                "snippet": "milk product page",
                "url": f"https://www.winmart.vn/products/milk-{index}",
            }
            for index in (1, 2)
        ]
        manufacturer_results = [
            {
                "title": f"Milk manufacturer {index}",
                "snippet": "milk product page",
                "url": f"https://www.vinamilk.com.vn/products/milk-{index}",
            }
            for index in (2, 3, 4, 5, 6)
        ]
        with (
            patch(
                "backend.app.web_search._product_search_results",
                side_effect=[retailer_results, manufacturer_results],
            ) as search,
            patch(
                "backend.app.web_search._product_page_record",
                side_effect=lambda url, timeout: {
                    "name": url.rsplit("/", 1)[-1],
                    "description": "Official milk product description.",
                    "source_url": url,
                    "source_name": url.split("/")[2],
                    "source_type": "internet",
                },
            ),
        ):
            products, status = search_product_references("milk", limit=5)

        self.assertEqual(status, "ok")
        self.assertEqual(len(products), 5)
        self.assertEqual(search.call_count, 2)
        self.assertEqual(products[0]["source_name"], "www.winmart.vn")
        self.assertTrue(any(item["source_name"] == "www.vinamilk.com.vn" for item in products))


if __name__ == "__main__":
    unittest.main()
