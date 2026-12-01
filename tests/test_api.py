from __future__ import annotations

import json
import unittest
from pathlib import Path
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFilter
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from backend.app.config import settings
from backend.app.database import SessionLocal, get_db
from backend.app.gemini_service import GeminiProviderError
from backend.app.main import _intent_codes_for_response, _sanitize_chat_response, app
from backend.app.performance import performance_metrics


class ProductApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)

    def setUp(self) -> None:
        gemini = patch("backend.app.main.answer_with_gemini", return_value=None)
        gemini.start()
        self.addCleanup(gemini.stop)

    def test_chat_response_sanitizer_cleans_visible_text_but_preserves_metadata(self) -> None:
        response = _sanitize_chat_response({
            "answer": "Thành phần sữa. NEEDS_REVIEW\nNguồn xác minh: https://example.com",
            "content_parts": [
                {"type": "text", "text": "Dữ liệu chưa thống nhất (CONFLICT)."},
                {"type": "image", "mime_type": "image/png", "data": "encoded"},
            ],
            "verification_status": "NEEDS_REVIEW",
            "products": [{
                "MaSP": 1,
                "GiaBan": 1000,
                "SoLuongTon": 4,
                "health_advice": {
                    "reason": "Dữ liệu sản phẩm chưa được xác minh. NEEDS_REVIEW",
                    "match_status": "UNVERIFIED",
                    "source_url": "https://example.com/product",
                },
            }],
            "reference_products": [{
                "name": "Sữa tham khảo",
                "age_note": "Thông tin chưa được xác minh. NEEDS_REVIEW",
                "description": "Mô tả sản phẩm. VERIFIED",
                "source_url": "https://example.com/reference",
            }],
        })

        self.assertNotIn("NEEDS_REVIEW", response["answer"])
        self.assertNotIn("Nguồn xác minh", response["answer"])
        self.assertNotIn("https://", response["answer"])
        self.assertNotIn("CONFLICT", response["content_parts"][0]["text"])
        self.assertEqual(response["content_parts"][1]["type"], "image")
        self.assertEqual(response["verification_status"], "NEEDS_REVIEW")
        self.assertEqual(response["products"][0]["GiaBan"], 1000)
        self.assertEqual(response["products"][0]["SoLuongTon"], 4)
        self.assertNotIn("NEEDS_REVIEW", response["products"][0]["health_advice"]["reason"])
        self.assertEqual(
            response["products"][0]["health_advice"]["match_status"],
            "UNVERIFIED",
        )
        self.assertEqual(
            response["products"][0]["health_advice"]["source_url"],
            "https://example.com/product",
        )
        self.assertNotIn("NEEDS_REVIEW", response["reference_products"][0]["age_note"])
        self.assertNotIn("VERIFIED", response["reference_products"][0]["description"])
        self.assertEqual(
            response["reference_products"][0]["source_url"],
            "https://example.com/reference",
        )

    def test_health_reports_whether_chat_ai_is_configured(self) -> None:
        with (
            patch("backend.app.main.gemini_api_manager.is_configured", return_value=False),
            patch(
                "backend.app.main.gemini_api_manager.health_snapshot",
                return_value={
                    "status": "not_configured",
                    "latency_ms": None,
                    "last_error": None,
                    "last_http_status": None,
                    "last_checked_at": None,
                },
            ),
            patch(
                "backend.app.main.database_health_snapshot",
                return_value={
                    "status": "not_configured",
                    "using_fallback": True,
                    "last_error": None,
                    "backend": "sqlite",
                },
            ),
        ):
            response = self.client.get("/api/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "status": "ok",
            "chat_ai_configured": False,
            "database": {
                "status": "not_configured",
                "using_fallback": True,
                "last_error": None,
                "backend": "sqlite",
            },
            "gemini": {
                "status": "not_configured",
                "latency_ms": None,
                "last_error": None,
                "last_http_status": None,
                "last_checked_at": None,
            },
        })

    def test_performance_endpoint_is_admin_protected_and_reports_latency(self) -> None:
        with patch.object(settings, "admin_api_token", "test-token"):
            unauthorized = self.client.get("/api/admin/performance")
            response = self.client.get(
                "/api/admin/performance",
                headers={"X-Admin-Token": "test-token"},
            )

        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(response.status_code, 200)
        self.assertIn("http.request", response.json()["latency"])
        self.assertIn("hit_rate", response.json()["search_normalization_cache"])

    def test_database_counts_and_categories(self) -> None:
        categories = self.client.get("/api/categories")
        self.assertEqual(categories.status_code, 200)
        self.assertEqual(len(categories.json()), 10)
        self.assertEqual(sum(item["SoLuongSanPham"] for item in categories.json()), 200)

    def test_filter_facets_return_live_database_counts_and_price_range(self) -> None:
        response = self.client.get("/api/filters")
        self.assertEqual(response.status_code, 200)
        filters = response.json()
        self.assertEqual(filters["total_products"], 200)
        self.assertLessEqual(filters["min_price"], filters["max_price"])
        self.assertEqual(sum(item["SoLuongSanPham"] for item in filters["categories"]), 200)
        self.assertTrue(filters["brands"])
        self.assertTrue(all(item["SoLuongSanPham"] > 0 for item in filters["brands"]))

    def test_detail_contains_vietnamese_description_and_image(self) -> None:
        response = self.client.get("/api/products/1")
        self.assertEqual(response.status_code, 200)
        product = response.json()
        self.assertIn("Sữa", product["TenSP"])
        self.assertTrue(product["MoTa"])
        self.assertTrue(product["Anh"])
        self.assertEqual(product["Anh"], "/api/products/1/image")
        self.assertIn("DanhMuc", product)

    def test_unresolved_product_image_uses_placeholder_not_dataset(self) -> None:
        with patch(
            "backend.app.main.get_product_by_id",
            return_value={"MaSP": 5, "Anh": "/api/products/5/image"},
        ):
            response = self.client.get("/api/products/5/image")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["x-image-source"], "placeholder")
        self.assertEqual(response.headers["content-type"], "image/svg+xml")
        self.assertEqual(response.headers["x-image-status"], "unavailable")

    def test_product_image_uses_exact_database_file(self) -> None:
        image_path = (
            Path(__file__).resolve().parents[1]
            / "backend"
            / "static"
            / "Images"
            / "Products"
            / "sua-tuoi-vinamilk-co-duong.jpg"
        )
        self.assertTrue(image_path.is_file())
        response = self.client.get("/api/products/1/image")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["x-image-source"], "product")
        self.assertEqual(response.headers["content-type"], "image/jpeg")
        self.assertEqual(response.content, image_path.read_bytes())
        self.assertEqual(response.headers["cache-control"], "public, max-age=300")

    def test_sting_and_7up_use_their_own_project_images(self) -> None:
        image_root = (
            Path(__file__).resolve().parents[1]
            / "backend"
            / "static"
            / "Images"
            / "Products"
        )
        for product_id, image_name in ((30, "sting.jpg"), (34, "7up.jpg")):
            with self.subTest(product_id=product_id):
                image_path = image_root / image_name
                self.assertTrue(image_path.is_file())
                response = self.client.get(f"/api/products/{product_id}/image")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["x-image-source"], "product")
                self.assertEqual(response.content, image_path.read_bytes())

    def test_newly_added_images_are_served_for_their_manifest_product_ids(self) -> None:
        image_root = (
            Path(__file__).resolve().parents[1]
            / "backend"
            / "static"
            / "Images"
            / "Products"
        )
        for product_id, image_name in (
            (5, "sua-dac-ong-tho.jpg"),
            (89, "canh-ga.jpg"),
            (127, "duong-phen.jpg"),
        ):
            with self.subTest(product_id=product_id):
                image_path = image_root / image_name
                self.assertTrue(image_path.is_file())
                response = self.client.get(f"/api/products/{product_id}/image")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["x-image-source"], "product")
                self.assertEqual(response.content, image_path.read_bytes())

    def test_legacy_image_filename_mismatches_resolve_to_product_images(self) -> None:
        for product_id in (121, 138, 150, 155, 200):
            with self.subTest(product_id=product_id):
                response = self.client.get(f"/api/products/{product_id}/image")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["x-image-source"], "product")
                self.assertEqual(response.headers["x-image-status"], "ok")
                self.assertIn(
                    response.headers["content-type"],
                    {"image/jpeg", "image/png"},
                )

    def test_search_name_description_and_utf8(self) -> None:
        name_search = self.client.get("/api/products/search", params={"keyword": "sữa"})
        description_search = self.client.get(
            "/api/products/search",
            params={"keyword": "tiệt trùng"},
        )
        self.assertEqual(name_search.status_code, 200)
        self.assertGreater(len(name_search.json()), 0)
        self.assertRegex(name_search.json()[0]["Anh"], r"^/api/products/\d+/image$")
        self.assertEqual(description_search.status_code, 200)
        self.assertGreater(len(description_search.json()), 0)

    def test_search_ranks_brand_terms_and_common_typos(self) -> None:
        response = self.client.get(
            "/api/products/search",
            params={"keyword": "banh soltie"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["MaSP"], 106)

        branded = self.client.get(
            "/api/products/search",
            params={"keyword": "sua vinamilk", "brand": "Vinamilk"},
        )
        self.assertEqual(branded.status_code, 200)
        self.assertGreater(len(branded.json()), 0)
        self.assertTrue(all(item["ThuongHieu"] == "Vinamilk" for item in branded.json()))

    def test_search_filters_sorting_and_offset_are_applied(self) -> None:
        response = self.client.get(
            "/api/products/search",
            params={
                "keyword": "vinamilk",
                "brand": "Vinamilk",
                "sort_by": "price",
                "order": "asc",
                "limit": 20,
            },
        )
        self.assertEqual(response.status_code, 200)
        items = response.json()
        self.assertGreaterEqual(len(items), 2)
        self.assertEqual(
            [item["GiaBan"] for item in items],
            sorted(item["GiaBan"] for item in items),
        )
        page = self.client.get(
            "/api/products/search",
            params={
                "keyword": "vinamilk",
                "brand": "Vinamilk",
                "sort_by": "price",
                "order": "asc",
                "limit": 1,
                "offset": 1,
            },
        )
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.json()[0]["MaSP"], items[1]["MaSP"])

        invalid_range = self.client.get(
            "/api/products/search",
            params={"min_price": 50000, "max_price": 10000},
        )
        self.assertEqual(invalid_range.status_code, 422)

    def test_search_supports_multiple_brands_and_out_of_stock_filter(self) -> None:
        branded = self.client.get(
            "/api/products/search",
            params=[
                ("keyword", "sua"),
                ("brands", "Vinamilk"),
                ("brands", "TH true MILK"),
            ],
        )
        self.assertEqual(branded.status_code, 200)
        self.assertTrue(branded.json())
        self.assertTrue(
            all(item["ThuongHieu"] in {"Vinamilk", "TH true MILK"} for item in branded.json())
        )

        out_of_stock = self.client.get(
            "/api/products/search",
            params={"out_of_stock_only": "true"},
        )
        self.assertEqual(out_of_stock.status_code, 200)
        self.assertTrue(all(item["SoLuongTon"] == 0 for item in out_of_stock.json()))

        conflicting_stock_filters = self.client.get(
            "/api/products/search",
            params={"in_stock_only": "true", "out_of_stock_only": "true"},
        )
        self.assertEqual(conflicting_stock_filters.status_code, 422)

    def test_chat_api_preserves_group_context_across_product_attribute_follow_ups(self) -> None:
        history_by_conversation = {}
        model_contexts = []
        db = Mock()

        def load_history(_db, conversation_id, _fallback, _first_question, _session_key):
            current_id = str(conversation_id or uuid4())
            history_by_conversation.setdefault(current_id, [])
            return current_id, list(history_by_conversation[current_id])

        def save_user(_db, conversation_id, question, _user_image=None):
            history_by_conversation[conversation_id].append(
                {"role": "user", "content": question}
            )

        def save_answer(_db, conversation_id, _question, response):
            history_by_conversation[conversation_id].append(
                {"role": "assistant", "content": response.get("answer", "")}
            )

        def fake_gemini(_db, question, history=None, **_kwargs):
            model_contexts.append((question, list(history or [])))
            return {
                "answer": "Lượng và công thức thay đổi theo nhãn hàng.",
                "products": [],
                "intent": "general",
            }

        recipe_contexts = []

        def fake_recipe(_db, question, products, history):
            recipe_contexts.append((question, list(history or [])))
            return {
                "answer": "Cá rán là lựa chọn dễ nấu.",
                "products": [],
                "recipes": [],
                "recipe_suggestions_only": True,
                "intent": "recipe_suggestion",
                "source": "gemini",
            }

        previous_override = app.dependency_overrides.get(get_db)
        app.dependency_overrides[get_db] = lambda: db
        try:
            with (
                patch("backend.app.main.load_conversation_history", side_effect=load_history),
                patch("backend.app.main.save_user_message", side_effect=save_user),
                patch("backend.app.main.save_chat_turn", side_effect=save_answer),
                patch("backend.app.main.load_recommendation_state", return_value={}),
                patch("backend.app.assistant.answer_with_gemini", side_effect=fake_gemini),
                patch(
                    "backend.app.assistant.build_recipe_consultation",
                    side_effect=fake_recipe,
                ) as recipe_builder,
                patch("backend.app.assistant.search_products") as catalog_search,
            ):
                conversation_id = None
                for question in (
                    "Thành phần của sữa ít béo?",
                    "Có bao nhiêu đường?",
                    "Loại nào ít đường hơn?",
                    "Có tốt không?",
                ):
                    payload = {"question": question, "session_key": str(uuid4())}
                    if conversation_id:
                        payload["conversation_id"] = conversation_id
                    response = self.client.post("/api/chat", json=payload)
                    self.assertEqual(response.status_code, 200)
                    body = response.json()
                    conversation_id = body["conversation_id"]
                    self.assertEqual(body["source"], "gemini")
                    self.assertNotIn("sản phẩm nào", body["answer"].lower())

                self.assertEqual(len(model_contexts), 4)
                self.assertIn("Thành phần của sữa ít béo?", [
                    item["content"] for item in model_contexts[1][1]
                ])
                self.assertIn("Có bao nhiêu đường?", [
                    item["content"] for item in model_contexts[2][1]
                ])
                self.assertIn("Loại nào ít đường hơn?", [
                    item["content"] for item in model_contexts[3][1]
                ])
                self.assertTrue(all(
                    "Thành phần của sữa ít béo?" in [item["content"] for item in history]
                    for _question, history in model_contexts[1:]
                ))

                detergent_id = str(uuid4())
                history_by_conversation[detergent_id] = [
                    {"role": "user", "content": "Nước giặt nào tốt?"},
                    {
                        "role": "assistant",
                        "content": "Có nhiều công thức dành cho từng loại vải và nhu cầu giặt.",
                    },
                ]
                detergent = self.client.post(
                    "/api/chat",
                    json={
                        "question": "Thành phần có an toàn không?",
                        "conversation_id": detergent_id,
                        "session_key": str(uuid4()),
                    },
                )
                self.assertEqual(detergent.status_code, 200)
                self.assertEqual(detergent.json()["source"], "gemini")
                self.assertIn("Nước giặt nào tốt?", [
                    item["content"] for item in model_contexts[-1][1]
                ])

                python_id = str(uuid4())
                history_by_conversation[python_id] = [
                    {"role": "user", "content": "Python là gì?"},
                    {"role": "assistant", "content": "Python là một ngôn ngữ lập trình."},
                ]
                for question in (
                    "Python khác Java như thế nào?",
                    "Cho tôi ví dụ.",
                ):
                    general = self.client.post(
                        "/api/chat",
                        json={
                            "question": question,
                            "conversation_id": python_id,
                            "session_key": str(uuid4()),
                        },
                    )
                    self.assertEqual(general.status_code, 200)
                    self.assertEqual(general.json()["intent"], "general")
                self.assertIn("Python khác Java như thế nào?", [
                    item["content"] for item in model_contexts[-1][1]
                ])

                fish_id = str(uuid4())
                fish_history = [
                    {"role": "user", "content": "Cá làm món gì ngon?"},
                    {
                        "role": "assistant",
                        "content": (
                            "Có thể làm cá rán hoặc cá kho.\n[COOKING_CONTEXT] "
                            "[{\"number\":1,\"name\":\"Cá rán\"}]"
                        ),
                    },
                ]
                history_by_conversation[fish_id] = fish_history
                for question in (
                    "Món nào dễ nấu nhất?",
                    "Cần những nguyên liệu gì?",
                ):
                    cooking = self.client.post(
                        "/api/chat",
                        json={
                            "question": question,
                            "conversation_id": fish_id,
                            "session_key": str(uuid4()),
                        },
                    )
                    self.assertEqual(cooking.status_code, 200)
                    self.assertNotIn("sản phẩm nào", cooking.json()["answer"].lower())
                self.assertEqual(recipe_builder.call_count, 2)
                self.assertTrue(all(
                    "Cá làm món gì ngon?" in [item["content"] for item in history]
                    for _question, history in recipe_contexts
                ))

                catalog_search.assert_not_called()
        finally:
            if previous_override is None:
                app.dependency_overrides.pop(get_db, None)
            else:
                app.dependency_overrides[get_db] = previous_override

    def test_chat_recent_product_context_uses_actual_sql_inventory(self) -> None:
        with (
            patch("backend.app.assistant.answer_with_gemini", return_value=None),
        ):
            response = self.client.post(
                "/api/chat",
                json={"question": "Còn hàng không?", "recent_product_ids": [8]},
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["source"], "sql")
        self.assertEqual(payload["products"][0]["MaSP"], 8)
        self.assertIn("còn", payload["answer"])

    def test_chat_stream_emits_text_deltas_and_final_result(self) -> None:
        def fake_process(_payload, _db, on_text_delta, on_conversation_created):
            on_conversation_created(str(uuid4()))
            on_text_delta("Thành phần:\n")
            on_text_delta("- Bột mì.\n- Đường.")
            return {"answer": "Thành phần:\n- Bột mì.\n- Đường.", "products": []}

        with (
            patch("backend.app.main.SessionLocal", return_value=Mock()),
            patch("backend.app.main._process_chat", side_effect=fake_process),
        ):
            response = self.client.post(
                "/api/chat/stream",
                json={"question": "Xin chào"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("text/event-stream", response.headers["content-type"])
        events = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: ")
        ]
        self.assertEqual([event["type"] for event in events], [
            "conversation",
            "delta",
            "delta",
            "result",
        ])
        self.assertEqual(events[1]["text"], "Thành phần:\n")
        self.assertEqual(events[2]["text"], "- Bột mì.\n- Đường.")
        self.assertEqual(events[-1]["data"]["answer"], "Thành phần:\n- Bột mì.\n- Đường.")
        self.assertGreaterEqual(
            performance_metrics.snapshot()["chat.stream.first_text"]["sample_count"],
            1,
        )

    def test_chat_keeps_answering_when_database_fails(self) -> None:
        db_error = OperationalError("select", {}, RuntimeError("database unavailable"))
        with (
            patch("backend.app.main._process_chat", side_effect=db_error),
            patch("backend.app.main.answer_with_gemini", return_value={
                "answer": "Sữa hạt là nhóm đồ uống làm từ các loại hạt.",
                "products": [],
                "source": "gemini",
                "intent": "general",
            }),
        ):
            response = self.client.post("/api/chat", json={"question": "Có sữa hạt không?"})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["catalog_available"])
        self.assertEqual(payload["products"], [])
        self.assertIn("Hiện mình chưa thể tra cứu", payload["answer"])
        self.assertNotIn("conversation_id", payload)

    def test_general_chat_survives_database_failure_without_product_misclassification(self) -> None:
        db_error = OperationalError("select", {}, RuntimeError("database unavailable"))
        with (
            patch("backend.app.main._process_chat", side_effect=db_error),
            patch("backend.app.main.answer_with_gemini", return_value={
                "answer": "Mạng nơ-ron học các mẫu trong dữ liệu.",
                "products": [],
                "source": "gemini",
                "intent": "general",
            }),
        ):
            response = self.client.post(
                "/api/chat", json={"question": "Giải thích mạng nơ-ron hoạt động thế nào?"}
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["intent"], "general")
        self.assertNotIn("Catalog SmartMart hiện không kết nối được", payload["answer"])
        self.assertFalse(payload["catalog_available"])

    def test_chat_stream_keeps_returning_a_result_when_database_fails(self) -> None:
        db_error = OperationalError("select", {}, RuntimeError("database unavailable"))
        with (
            patch("backend.app.main.SessionLocal", return_value=Mock()),
            patch("backend.app.main._process_chat", side_effect=db_error),
            patch("backend.app.main.answer_with_gemini", return_value={
                "answer": "Có thể cân nhắc sữa yến mạch theo nhu cầu ăn uống.",
                "products": [],
                "source": "gemini",
                "intent": "general",
            }),
        ):
            response = self.client.post("/api/chat/stream", json={"question": "Tư vấn giúp tôi sữa hạt"})

        events = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: ")
        ]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(events[-1]["type"], "result")
        self.assertFalse(events[-1]["data"]["catalog_available"])

    def test_gemini_failure_returns_retryable_chat_result_without_http_500(self) -> None:
        with patch(
            "backend.app.main.answer_question",
            side_effect=GeminiProviderError("timeout"),
        ):
            response = self.client.post(
                "/api/chat",
                json={"question": "Giải thích mạng nơ-ron hoạt động thế nào?"},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["retryable"])
        self.assertEqual(payload["source"], "gemini_unavailable")
        self.assertEqual(payload["intent"], "general")
        self.assertEqual(payload["products"], [])
        self.assertIn("Mình gặp trục trặc khi trả lời", payload["answer"])

    def test_natural_chat_and_not_found(self) -> None:
        with (
            patch("backend.app.assistant.answer_with_gemini", return_value=None),
        ):
            chat = self.client.post("/api/chat", json={"question": "sữa", "history": []})
        missing = self.client.get(
            "/api/products/search",
            params={"keyword": "san pham khong ton tai"},
        )
        self.assertEqual(chat.status_code, 200)
        self.assertGreater(len(chat.json()["products"]), 0)
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.json(), [])

    def test_current_chat_session_round_trips_long_markdown_and_structured_cards(self) -> None:
        session_key = str(uuid4())
        long_answer = "## Hướng dẫn\n\n" + ("Nội dung dài, có Markdown. " * 1200)
        recipe = {
            "RecipeName": "Canh gà",
            "Description": "Công thức đầy đủ",
            "Ingredients": [{"IngredientName": "Thịt gà", "Quantity": "300", "Unit": "g"}],
            "Instructions": [{"step_number": 1, "instruction": "Nấu chín trong 20 phút."}],
            "ImageURL": "/api/recipes/images/example",
        }
        product = {
            "MaSP": 8,
            "TenSP": "Sản phẩm kiểm thử",
            "DanhMuc": "Thực phẩm",
            "ThuongHieu": "SmartMart",
            "GiaBan": 25000,
            "SoLuongTon": 4,
            "DonViTinh": "gói",
            "Anh": "/api/products/8/image",
            "MoTa": "Đầy đủ thông tin sản phẩm",
        }
        answer_payload = {
            "answer": long_answer,
            "products": [product],
            "recipes": [recipe],
            "statistics": {"total_products": 200},
            "suggestions": ["Gợi ý tiếp theo"],
            "source": "gemini",
            "content_parts": [{"type": "text", "text": long_answer}],
        }
        follow_up_payload = {
            "answer": "Có thể đổi món này sang món chay.",
            "products": [],
            "recipes": [],
            "source": "gemini",
            "content_parts": [
                {"type": "text", "text": "Có thể đổi món này sang món chay."}
            ],
        }
        with patch(
            "backend.app.main.answer_question",
            side_effect=[answer_payload, follow_up_payload],
        ):
            response = self.client.post(
                "/api/chat",
                json={"question": "Gợi ý món ăn", "session_key": session_key},
            )
            conversation_id = response.json()["conversation_id"]
            follow_up = self.client.post(
                "/api/chat",
                json={
                    "question": "Giải thích câu trả lời trước chi tiết hơn.",
                    "conversation_id": conversation_id,
                    "session_key": session_key,
                },
            )

        self.assertEqual(response.status_code, 200)
        conversation_id = response.json()["conversation_id"]
        params = {"session_key": session_key}
        self.assertEqual(follow_up.status_code, 200)
        self.assertEqual(follow_up.json()["conversation_id"], conversation_id)
        restored = self.client.get(
            f"/api/chat/session/{conversation_id}", params=params
        )
        self.assertEqual(restored.status_code, 200)
        messages = restored.json()["messages"]
        self.assertEqual(
            [item["role"] for item in messages],
            ["user", "assistant", "user", "assistant"],
        )
        self.assertEqual(messages[1]["content"], long_answer)
        self.assertEqual(len(messages[1]["response"]["answer"]), len(long_answer))
        self.assertEqual(messages[1]["response"]["products"][0]["MoTa"], product["MoTa"])
        self.assertEqual(messages[1]["response"]["recipes"][0], recipe)
        self.assertEqual(messages[1]["response"]["content_parts"][0]["text"], long_answer)
        self.assertEqual(messages[3]["content"], follow_up_payload["answer"])
        wrong_session = self.client.get(
            f"/api/chat/session/{conversation_id}",
            params={"session_key": str(uuid4())},
        )
        self.assertEqual(wrong_session.status_code, 404)

        new_chat = self.client.post(
            "/api/chat/session",
            json={"session_key": session_key, "title": "New session"},
        )
        self.assertEqual(new_chat.status_code, 200)
        self.assertNotEqual(new_chat.json()["conversation_id"], conversation_id)
        self.assertEqual(
            self.client.get(
                f"/api/chat/session/{conversation_id}", params=params
            ).status_code,
            200,
        )

        with SessionLocal() as db:
            db.execute(
                text("DELETE FROM dbo.AI_ChatMessage WHERE ConversationId = :id"),
                {"id": conversation_id},
            )
            db.execute(
                text("DELETE FROM dbo.AI_Conversation WHERE ConversationId = :id"),
                {"id": conversation_id},
            )
            db.execute(
                text("DELETE FROM dbo.AI_Conversation WHERE ConversationId = :id"),
                {"id": new_chat.json()["conversation_id"]},
            )
            db.commit()

    def test_chat_recommendation_state_is_saved_per_conversation_after_display(self) -> None:
        first = self.client.post(
            "/api/chat",
            json={"question": "Tìm sữa Milo"},
        )
        self.assertEqual(first.status_code, 200)
        first_payload = first.json()
        self.assertTrue(first_payload["products"])
        self.assertLessEqual(len(first_payload["products"]), 3)
        self.assertTrue(first_payload["recommendation_candidate"])

        confirmation = self.client.post(
            "/api/chat/recommendations/displayed",
            json={
                "conversation_id": first_payload["conversation_id"],
                "product_ids": [
                    product["MaSP"] for product in first_payload["products"]
                ],
            },
        )
        self.assertEqual(confirmation.status_code, 200)
        self.assertTrue(confirmation.json()["hasRecommended"])

        follow_up = self.client.post(
            "/api/chat",
            json={
                "question": "Gợi ý sản phẩm phù hợp",
                "conversation_id": first_payload["conversation_id"],
                "recent_product_ids": [
                    product["MaSP"] for product in first_payload["products"]
                ],
            },
        )
        self.assertEqual(follow_up.status_code, 200)
        self.assertEqual(follow_up.json()["products"], [])

        new_chat = self.client.post(
            "/api/chat",
            json={"question": "sữa"},
        )
        self.assertEqual(new_chat.status_code, 200)
        self.assertNotEqual(
            new_chat.json()["conversation_id"],
            first_payload["conversation_id"],
        )
        self.assertTrue(new_chat.json()["products"])

    def test_chat_product_count_uses_sql_statistics_without_external_ai(self) -> None:
        with (
            patch("backend.app.assistant.answer_with_gemini", return_value=None),
        ):
            response = self.client.post(
                "/api/chat",
                json={"question": "SmartMart có bao nhiêu sản phẩm?", "history": []},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["statistics"]["total_products"], 200)

    def test_chat_product_availability_keeps_product_intent_and_skips_recipes(self) -> None:
        with patch("backend.app.assistant.build_recipe_consultation") as recipe_mock:
            response = self.client.post(
                "/api/chat",
                json={"question": "Có cánh gà không?", "history": []},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["intent"], "product_search")
        self.assertEqual(response.json()["intent_name"], "product_search")
        self.assertEqual(response.json()["intent_codes"], ["PRODUCT_SEARCH"])
        self.assertFalse(response.json().get("recipes"))
        recipe_mock.assert_not_called()

    def test_chat_endpoint_routes_general_and_product_requests_without_catalog_leakage(self) -> None:
        general_questions = [
            "Xin chào.",
            "Thủ đô Việt Nam là gì?",
            "Python là gì?",
            "Viết chương trình C++ tính tổng hai số.",
            "1 + 1 bằng bao nhiêu?",
            "Dịch câu Hello, how are you?",
            "Hãy kể một câu chuyện vui.",
            "Hôm nay tôi hơi buồn.",
            "Giải thích trí tuệ nhân tạo.",
            "So sánh HTML và CSS.",
        ]
        product_questions = [
            "Cá làm món gì ngon?",
            "Người tiểu đường nên ăn gì?",
            "Sữa dành cho người già.",
            "Nước giặt nào tốt?",
            "Dầu gội dành cho tóc khô.",
            "Bánh ăn sáng cho trẻ em.",
            "Nước uống tốt cho sức khỏe.",
            "Thực phẩm giàu protein.",
            "Hãy lên thực đơn 7 ngày.",
        ]
        recipe_response = {
            "answer": "Gợi ý công thức đã xử lý.",
            "products": [],
            "recipes": [],
            "intent": "recipe_recommendation",
        }
        gemini_response = {
            "answer": "Câu trả lời Gemini cho câu hỏi.",
            "products": [],
            "intent": "general",
            "source": "gemini",
        }
        with (
            patch("backend.app.assistant.answer_with_gemini", return_value=gemini_response) as gemini,
            patch("backend.app.assistant.search_products", return_value=[]) as catalog_search,
            patch("backend.app.assistant.search_products_by_verified_knowledge", return_value=[]),
            patch("backend.app.assistant.search_product_references", return_value=([], "unavailable")),
            patch("backend.app.assistant.search_web_with_status", return_value=([], "unavailable")),
            patch("backend.app.assistant.build_recipe_consultation", return_value=recipe_response),
        ):
            for question in general_questions:
                with self.subTest(question=question):
                    gemini.reset_mock()
                    catalog_search.reset_mock()
                    response = self.client.post("/api/chat", json={"question": question})
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.json()["answer"])
                    self.assertEqual(response.json()["intent"], "general")
                    self.assertTrue(gemini.called)
                    self.assertEqual(gemini.call_args.kwargs["intent"], "general")
                    catalog_search.assert_not_called()

            for question in product_questions:
                with self.subTest(question=question):
                    catalog_search.reset_mock()
                    response = self.client.post("/api/chat", json={"question": question})
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.json()["answer"])
                    if question not in {"Cá làm món gì ngon?", "Hãy lên thực đơn 7 ngày."}:
                        self.assertTrue(catalog_search.called)

    def test_chat_general_fallback_keeps_general_intent_when_gemini_is_unavailable(self) -> None:
        with (
            patch("backend.app.assistant.answer_with_gemini", return_value=None),
            patch("backend.app.assistant.gemini_api_manager.is_configured", return_value=False),
            patch("backend.app.assistant.search_products") as catalog_search,
        ):
            response = self.client.post("/api/chat", json={"question": "Python là gì?"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["intent"], "general")
        self.assertEqual(response.json()["intent_name"], "general")
        self.assertEqual(response.json()["intent_codes"], ["GENERAL_CHAT"])
        self.assertNotIn("không tìm thấy sản phẩm", response.json()["answer"].casefold())
        catalog_search.assert_not_called()

    def test_health_product_consultation_resumes_across_api_turns(self) -> None:
        session_key = str(uuid4())
        first = self.client.post(
            "/api/chat",
            json={"question": "Tôi bị ốm thì nên uống sữa gì?", "session_key": session_key},
        )
        self.assertEqual(first.status_code, 200)
        first_payload = first.json()
        self.assertEqual(first_payload["intent"], "health_consultation")
        self.assertEqual(first_payload["intent_codes"], ["DIET_ADVICE"])
        self.assertIsNone(first_payload["health_consultation"]["awaiting"])
        self.assertFalse(first_payload.get("recipes"))

        conversation_id = first_payload["conversation_id"]
        second = self.client.post(
            "/api/chat",
            json={
                "question": "20 tuổi",
                "conversation_id": conversation_id,
                "session_key": session_key,
            },
        )
        self.assertEqual(second.status_code, 200)
        second_payload = second.json()
        self.assertEqual(second_payload["intent"], "health_consultation")
        self.assertEqual(second_payload["health_consultation"]["age_group"], "18_59")
        self.assertIsNone(second_payload["health_consultation"]["awaiting"])

        with patch("backend.app.assistant.search_web_with_status", return_value=([], "unavailable")):
            third = self.client.post(
                "/api/chat",
                json={
                    "question": "Cảm cúm",
                    "conversation_id": conversation_id,
                    "session_key": session_key,
                },
            )
        self.assertEqual(third.status_code, 200)
        third_payload = third.json()
        self.assertEqual(third_payload["intent"], "health_consultation")
        self.assertEqual(third_payload["health_consultation"]["age_group"], "18_59")
        self.assertEqual(third_payload["health_consultation"]["condition"], "flu")
        self.assertLessEqual(len(third_payload["products"]), 5)
        self.assertFalse(third_payload.get("recipes"))

        with SessionLocal() as db:
            db.execute(
                text("DELETE FROM dbo.AI_ChatMessage WHERE ConversationId = :id"),
                {"id": conversation_id},
            )
            db.execute(
                text("DELETE FROM dbo.AI_Conversation WHERE ConversationId = :id"),
                {"id": conversation_id},
            )
            db.commit()

    def test_compound_recipe_response_keeps_each_detected_intent(self) -> None:
        codes = _intent_codes_for_response(
            "recipe_instruction",
            {"recipes": [{"RecipeName": "Cánh gà chiên"}], "products": [{"MaSP": 1}]},
        )
        self.assertEqual(
            codes,
            ["FOOD_RECIPE", "INGREDIENT_LOOKUP", "PRODUCT_SEARCH"],
        )

    def test_compound_cooking_question_returns_recipe_and_catalog_matches(self) -> None:
        product = {
            "MaSP": 81,
            "TenSP": "Cánh gà CP",
            "DanhMuc": "Thịt và thủy sản",
            "GiaBan": 72000,
            "SoLuongTon": 8,
            "DonViTinh": "kg",
        }
        recipe = {
            "RecipeName": "Cánh gà chiên nước mắm",
            "Ingredients": [
                {
                    "IngredientName": "Cánh gà",
                    "ProductID": 81,
                    "IsPrimary": True,
                }
            ],
            "Instructions": [],
        }
        with patch(
            "backend.app.assistant.build_recipe_consultation",
            return_value={
                "answer": "Đây là công thức tham khảo.",
                "products": [product],
                "recipes": [recipe],
                "intent": "recipe_recommendation",
                "source": "gemini",
            },
        ):
            response = self.client.post(
                "/api/chat",
                json={
                    "question": (
                        "Tôi muốn làm món cánh gà chiên nước mắm, "
                        "siêu thị có bán đủ nguyên liệu không?"
                    ),
                    "history": [],
                },
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["recipes"][0]["RecipeName"], recipe["RecipeName"])
        self.assertEqual(payload["products"][0]["MaSP"], 81)
        self.assertEqual(
            payload["intent_codes"],
            ["FOOD_RECIPE", "INGREDIENT_LOOKUP", "PRODUCT_SEARCH"],
        )

    def test_recipe_provider_error_is_saved_and_keeps_a_retry_action(self) -> None:
        session_key = str(uuid4())
        question = "Bò kho"
        error_payload = {
            "handled": True,
            "answer": "Gemini chưa phản hồi trong thời gian cho phép.",
            "products": [],
            "recipes": [],
            "source": "recipe_error",
            "errorCode": "timeout",
            "errorStage": "provider",
            "httpStatus": 504,
            "retryable": True,
            "suggestions": [f"Thử lại công thức: {question}"],
        }
        with patch("backend.app.main.answer_question", return_value=error_payload):
            response = self.client.post(
                "/api/chat",
                json={"question": question, "session_key": session_key},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["errorCode"], "timeout")
        self.assertEqual(payload["httpStatus"], 504)
        self.assertEqual(payload["suggestions"], error_payload["suggestions"])
        conversation_id = payload["conversation_id"]
        restored = self.client.get(
            f"/api/chat/session/{conversation_id}",
            params={"session_key": session_key},
        )
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(
            [message["role"] for message in restored.json()["messages"]],
            ["user", "assistant"],
        )
        self.assertEqual(restored.json()["messages"][0]["content"], question)
        self.assertEqual(
            restored.json()["messages"][1]["response"]["errorCode"],
            "timeout",
        )

    def test_image_search_exact_database_file_ranks_matching_product_first(self) -> None:
        image_path = (
            Path(__file__).resolve().parents[1]
            / "backend"
            / "static"
            / "Images"
            / "Products"
            / "sua-milo.jpg"
        )
        self.assertTrue(image_path.is_file())
        response = self.client.post(
            "/api/chat/search-by-image",
            files={"file": ("sua-milo.jpg", image_path.read_bytes(), "image/jpeg")},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["intent"], "image_search")
        self.assertEqual(payload["source"], "image_embedding")
        self.assertEqual(payload["products"][0]["MaSP"], 8)
        self.assertEqual(payload["products"][0]["Anh"], "/api/products/8/image")
        self.assertGreater(payload["products"][0]["similarity"], 0.99)
        self.assertNotIn("similarity_pct", payload["products"][0])

    def test_image_search_forwards_upload_and_question_to_visual_search(self) -> None:
        image_path = (
            Path(__file__).resolve().parents[1]
            / "backend"
            / "static"
            / "Images"
            / "Products"
            / "sua-milo.jpg"
        )
        question = "Sản phẩm này có đường không?"
        with patch(
            "backend.app.main.VisualSearchEngine.search",
            return_value={"products": [], "total_results": 0},
        ) as search:
            response = self.client.post(
                "/api/chat/search-by-image",
                files={"file": ("sua-milo.jpg", image_path.read_bytes(), "image/jpeg")},
                data={"message": question},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(search.call_args.kwargs["user_query"], question)
        image = search.call_args.args[1]
        self.assertIsInstance(image, Image.Image)
        self.assertGreaterEqual(min(image.size), 32)

    def test_image_search_answer_cannot_override_the_verified_catalog_matches(self) -> None:
        image_path = (
            Path(__file__).resolve().parents[1]
            / "backend"
            / "static"
            / "Images"
            / "Products"
            / "sua-milo.jpg"
        )
        catalog_match = {
            "MaSP": 67,
            "TenSP": "Cam v?ng Ai C?p",
            "DanhMuc": "Tr?i c?y",
            "GiaBan": 45000,
            "SoLuongTon": 12,
            "DonViTinh": "kg",
            "Anh": "/api/products/67/image",
            "match_type": "closest",
            "match_reason": ["kh?p lo?i qu? ???c nh?n di?n"],
        }
        with (
            patch(
                "backend.app.main.VisualSearchEngine.search",
                return_value={
                    "products": [catalog_match],
                    "total_results": 1,
                    "analysis_status": "available",
                    "observations": [{"name": "cam", "category": "tr?i c?y"}],
                },
            ),
            patch("backend.app.main.answer_with_gemini") as gemini,
        ):
            response = self.client.post(
                "/api/chat/search-by-image",
                files={"file": ("sua-milo.jpg", image_path.read_bytes(), "image/jpeg")},
                data={"message": "T?m b?ng ?nh"},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["consultation_source"], "catalog_visual_match")
        self.assertIn("Cam v?ng Ai C?p", payload["answer"])
        self.assertIn("Kh?p g?n nh?t", payload["answer"])
        self.assertNotIn("Tr?ng g?", payload["answer"])
        self.assertEqual(payload["products"][0]["MaSP"], 67)
        gemini.assert_not_called()

    def test_image_search_handles_tilted_and_multi_product_inputs(self) -> None:
        static_dir = Path(__file__).resolve().parents[1] / "backend" / "static"
        milo_path = static_dir / "Images" / "Products" / "sua-milo.jpg"
        dasani_path = static_dir / "Images" / "Products" / "dasani.jpg"

        with Image.open(milo_path) as source:
            tilted = source.convert("RGB").rotate(
                8,
                resample=Image.Resampling.BICUBIC,
                expand=True,
                fillcolor="white",
            )
        tilted_buffer = BytesIO()
        tilted.save(tilted_buffer, format="JPEG")
        tilted_response = self.client.post(
            "/api/chat/search-by-image",
            files={"file": ("tilted.jpg", tilted_buffer.getvalue(), "image/jpeg")},
        )
        self.assertEqual(tilted_response.status_code, 200)
        self.assertEqual(tilted_response.json()["products"][0]["MaSP"], 8)

        with Image.open(milo_path) as milo, Image.open(dasani_path) as dasani:
            first = milo.convert("RGB")
            second = dasani.convert("RGB")
            first.thumbnail((300, 300))
            second.thumbnail((300, 300))
            combined = Image.new("RGB", (first.width + second.width, 300), "white")
            combined.paste(first, (0, 0))
            combined.paste(second, (first.width, 0))
        combined_buffer = BytesIO()
        combined.save(combined_buffer, format="JPEG")
        combined_response = self.client.post(
            "/api/chat/search-by-image",
            files={"file": ("two-products.jpg", combined_buffer.getvalue(), "image/jpeg")},
        )
        self.assertEqual(combined_response.status_code, 200)
        product_ids = {product["MaSP"] for product in combined_response.json()["products"]}
        self.assertTrue({8, 23}.issubset(product_ids))

        busy_background = Image.new("RGB", (600, 600), "white")
        draw = ImageDraw.Draw(busy_background)
        colors = ("#d72b45", "#1976d2", "#ffc107", "#43a047")
        for y in range(0, 600, 40):
            for x in range(0, 600, 40):
                color = colors[((x // 40) + (y // 40)) % len(colors)]
                draw.rectangle((x, y, x + 39, y + 39), fill=color)
        with Image.open(milo_path) as source:
            centered_product = source.convert("RGB")
            centered_product.thumbnail((300, 300))
        busy_background.paste(
            centered_product,
            ((600 - centered_product.width) // 2, (600 - centered_product.height) // 2),
        )
        background_buffer = BytesIO()
        busy_background.save(background_buffer, format="JPEG")
        background_response = self.client.post(
            "/api/chat/search-by-image",
            files={
                "file": (
                    "complex-background.jpg",
                    background_buffer.getvalue(),
                    "image/jpeg",
                )
            },
        )
        self.assertEqual(background_response.status_code, 200)
        self.assertEqual(background_response.json()["products"][0]["MaSP"], 8)

    def test_image_search_rejects_invalid_and_oversized_images(self) -> None:
        invalid = self.client.post(
            "/api/chat/search-by-image",
            files={"file": ("invalid.jpg", b"not an image", "image/jpeg")},
        )
        oversized = self.client.post(
            "/api/chat/search-by-image",
            files={
                "file": (
                    "large.jpg",
                    b"x" * (settings.max_image_size_mb * 1024 * 1024 + 1),
                    "image/jpeg",
                )
            },
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(oversized.status_code, 413)

    def test_image_search_accepts_supported_formats_and_resizes_large_inputs(self) -> None:
        for image_format, media_type, extension in (
            ("JPEG", "image/jpeg", "jpg"),
            ("PNG", "image/png", "png"),
            ("WEBP", "image/webp", "webp"),
        ):
            with self.subTest(image_format=image_format):
                image_buffer = BytesIO()
                source_image = Image.new("RGB", (1400, 900), color="white")
                draw = ImageDraw.Draw(source_image)
                draw.rectangle((260, 100, 1140, 800), fill=(26, 129, 95))
                draw.rectangle((420, 230, 980, 670), fill="white")
                source_image.save(
                    image_buffer,
                    format=image_format,
                )
                with patch(
                    "backend.app.main.VisualSearchEngine.search",
                    return_value={
                        "matches": [],
                        "products": [],
                        "total_indexed": 0,
                        "total_images_indexed": 0,
                        "reason": "no_confident_candidates",
                    },
                ) as search:
                    response = self.client.post(
                        "/api/chat/search-by-image",
                        files={
                            "file": (
                                f"product.{extension}",
                                image_buffer.getvalue(),
                                media_type,
                            )
                        },
                    )

                self.assertEqual(response.status_code, 200)
                normalized_image = search.call_args.args[1]
                self.assertLessEqual(max(normalized_image.size), 1024)
                self.assertEqual(response.json()["products"], [])

    def test_image_search_rejects_unrelated_visual_input(self) -> None:
        image_buffer = BytesIO()
        source_image = Image.new("RGB", (1400, 900), color="white")
        draw = ImageDraw.Draw(source_image)
        draw.rectangle((260, 100, 1140, 800), fill=(26, 129, 95))
        draw.rectangle((420, 230, 980, 670), fill="white")
        source_image.save(image_buffer, format="JPEG")

        response = self.client.post(
            "/api/chat/search-by-image",
            files={"file": ("abstract.jpg", image_buffer.getvalue(), "image/jpeg")},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["products"], [])
        self.assertEqual(response.json()["reason"], "no_confident_candidates")
        self.assertEqual(
            response.json()["answer"],
            "Hiện tại tôi chưa tìm thấy sản phẩm có hình ảnh đủ tương đồng trong siêu thị. "
            "Bạn có thể thử ảnh rõ hơn hoặc nhập tên sản phẩm để tôi tìm kiếm.",
        )

    def test_image_search_rejects_too_small_and_unsupported_formats(self) -> None:
        tiny_buffer = BytesIO()
        Image.new("RGB", (16, 16)).save(tiny_buffer, format="PNG")
        tiny = self.client.post(
            "/api/chat/search-by-image",
            files={"file": ("tiny.png", tiny_buffer.getvalue(), "image/png")},
        )
        gif_buffer = BytesIO()
        Image.new("RGB", (64, 64)).save(gif_buffer, format="GIF")
        unsupported = self.client.post(
            "/api/chat/search-by-image",
            files={"file": ("unsupported.gif", gif_buffer.getvalue(), "image/gif")},
        )

        self.assertEqual(tiny.status_code, 400)
        self.assertEqual(unsupported.status_code, 415)

    def test_image_search_rejects_severely_blurred_input(self) -> None:
        image_path = (
            Path(__file__).resolve().parents[1]
            / "backend"
            / "static"
            / "Images"
            / "Products"
            / "sua-milo.jpg"
        )
        with Image.open(image_path) as source:
            blurred = source.convert("RGB").filter(ImageFilter.GaussianBlur(5))
        image_buffer = BytesIO()
        blurred.save(image_buffer, format="JPEG")

        response = self.client.post(
            "/api/chat/search-by-image",
            files={"file": ("blurred.jpg", image_buffer.getvalue(), "image/jpeg")},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("mờ", response.json()["detail"])

    def test_missing_product_returns_404(self) -> None:
        response = self.client.get("/api/products/999999")
        self.assertEqual(response.status_code, 404)

    def test_default_product_image_is_available(self) -> None:
        response = self.client.get("/api/products/default-image")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/svg+xml")
        self.assertIn(b"SmartMart", response.content)
        self.assertEqual(response.headers["x-image-status"], "placeholder")

    def test_recipe_ingredient_image_serves_only_a_validated_local_match(self) -> None:
        response = self.client.get(
            "/api/recipe-ingredient-image",
            params={"name": "Cánh gà"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/jpeg")
        self.assertEqual(response.headers["x-image-source"], "recipe-ingredient-library")
        self.assertGreater(len(response.content), 0)

        missing = self.client.get(
            "/api/recipe-ingredient-image",
            params={"name": "Nước mắm"},
        )
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.headers["x-image-source"], "placeholder")
        self.assertEqual(missing.headers["content-type"], "image/svg+xml")

    def test_recipe_ai_image_creation_endpoint_queues_generation(self) -> None:
        image_id = "a" * 32
        result = ({"image_id": image_id, "status": "generating"}, True)
        with (
            patch("backend.app.main.start_recipe_image_generation", return_value=result),
            patch("backend.app.main.run_recipe_image_generation") as run_generation,
        ):
            response = self.client.post(
                "/api/recipes/images",
                json={"name": "Hotpot", "ingredients": [{"name": "Chicken", "is_primary": True}]},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"image_id": image_id, "status": "generating"})
        run_generation.assert_called_once()

    def test_product_image_endpoint_serves_supported_file_types(self) -> None:
        expected_types = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
        }
        app.dependency_overrides[get_db] = lambda: None
        try:
            with TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                product_dir = root / "Images" / "Products"
                product_dir.mkdir(parents=True)
                with patch("backend.app.product_images.PRODUCT_IMAGE_ROOT", root):
                    for extension, media_type in expected_types.items():
                        with self.subTest(extension=extension):
                            image_buffer = BytesIO()
                            Image.new("RGB", (2, 2), color=(26, 129, 95)).save(
                                image_buffer,
                                format={
                                    ".jpg": "JPEG",
                                    ".jpeg": "JPEG",
                                    ".png": "PNG",
                                    ".webp": "WEBP",
                                }[extension],
                            )
                            image_bytes = image_buffer.getvalue()
                            (product_dir / f"photo{extension}").write_bytes(image_bytes)
                            with patch(
                                "backend.app.main.get_product_by_id",
                                return_value={
                                    "MaSP": 34,
                                    "Anh": f"Images/Products/photo{extension}",
                                },
                            ):
                                response = self.client.get("/api/products/34/image")
                            self.assertEqual(response.status_code, 200)
                            self.assertEqual(response.headers["content-type"], media_type)
                            self.assertEqual(response.content, image_bytes)
                            self.assertEqual(response.headers["x-image-status"], "ok")
                            self.assertEqual(response.headers["cache-control"], "public, max-age=300")
        finally:
            app.dependency_overrides.pop(get_db, None)

    def test_corrupt_image_file_uses_placeholder(self) -> None:
        app.dependency_overrides[get_db] = lambda: None
        try:
            with TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                product_dir = root / "Images" / "Products"
                product_dir.mkdir(parents=True)
                (product_dir / "broken.jpg").write_bytes(b"not an image")
                with (
                    patch("backend.app.product_images.PRODUCT_IMAGE_ROOT", root),
                    patch(
                        "backend.app.main.get_product_by_id",
                        return_value={"MaSP": 34, "Anh": "Images/Products/broken.jpg"},
                    ),
                ):
                    response = self.client.get("/api/products/34/image")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"], "image/svg+xml")
                self.assertEqual(response.headers["x-image-status"], "unavailable")
        finally:
            app.dependency_overrides.pop(get_db, None)

    def test_missing_or_unsafe_product_image_uses_placeholder(self) -> None:
        references = (None, "Images/Products/missing.webp", "../../outside.jpg")
        app.dependency_overrides[get_db] = lambda: None
        try:
            for reference in references:
                with self.subTest(reference=reference):
                    with patch(
                        "backend.app.main.get_product_by_id",
                        return_value={"MaSP": 34, "Anh": reference},
                    ):
                        response = self.client.get("/api/products/34/image")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["content-type"], "image/svg+xml")
                    self.assertEqual(response.headers["x-image-status"], "unavailable" if reference else "missing")

            with patch("backend.app.main.get_product_by_id", return_value=None):
                response = self.client.get("/api/products/999999/image")
            self.assertEqual(response.status_code, 404)
        finally:
            app.dependency_overrides.pop(get_db, None)


if __name__ == "__main__":
    unittest.main()
