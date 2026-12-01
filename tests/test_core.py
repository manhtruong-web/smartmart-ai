from __future__ import annotations

import json
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

from google.genai import types

from backend.app.assistant import (
    HEALTH_CONTEXT_MARKER,
    _infer_question_domain,
    _answer_health_consultation,
    _health_context_for_turn,
    _health_catalog_candidates,
    _health_product_match_status,
    _health_reference_evidence_matches,
    _health_reference_products,
    _health_product_is_age_eligible,
    _health_product_is_category_eligible,
    _health_product_is_condition_eligible,
    _health_product_is_preference_eligible,
    _health_target_explicitly_mismatches_age,
    _health_target_matches_age,
    _is_explicit_additional_request,
    _product_advice_constraints_match,
    _recipe_shopping_response,
    _resolve_follow_up,
    _supplement_product_reference_cards,
    answer_question,
    detect_intent,
)
from backend.app.config import settings
from backend.app.gemini_service import GeminiProviderError, answer_with_gemini, _dispatch_tool
from backend.app.products import (
    _product_relevance,
    get_low_stock_products,
    get_products_by_ids,
    get_product_statistics,
    search_products,
)
from backend.app.recipe_service import is_recipe_question


class IntentTests(unittest.TestCase):
    def test_vietnamese_and_unaccented_queries(self) -> None:
        self.assertEqual(detect_intent("Xin chào").kind, "greeting")
        self.assertEqual(detect_intent("Toi muon mua sua").keyword, "sua")
        self.assertEqual(detect_intent("Co sua tuoi khong?").kind, "availability")
        self.assertTrue(detect_intent("Co sua tuoi khong?").in_stock_only)
        self.assertEqual(detect_intent("Gia sua bao nhieu?").kind, "price")
        self.assertEqual(detect_intent("Toi co 100 nghin nen mua gi?").max_price, Decimal("100000"))
        self.assertEqual(detect_intent("rau").category, "vegetable")
        self.assertEqual(detect_intent("trái cây").category, "fruit")

    def test_store_assistant_intents_take_precedence_over_food_topic(self) -> None:
        self.assertEqual(
            detect_intent("Thịt bò có chất dinh dưỡng gì?").kind,
            "food_knowledge",
        )
        self.assertEqual(detect_intent("Cách bảo quản thịt bò?").kind, "food_storage")
        self.assertEqual(detect_intent("Sản phẩm nào đang giảm giá?").kind, "promotion_search")
        self.assertEqual(detect_intent("So sánh hai loại dầu ăn").kind, "comparison")
        self.assertEqual(detect_intent("Lên thực đơn 3 ngày cho gia đình").kind, "meal_planning")

    def test_food_storage_selection_and_product_information_are_separate(self) -> None:
        expected = {
            "Cách bảo quản thịt bò?": "food_storage",
            "Thịt bò để tủ lạnh được bao lâu?": "food_storage",
            "Thịt bò có nên rửa trước khi cấp đông không?": "food_storage",
            "Cách bảo quản cá tươi?": "food_storage",
            "Tôm bảo quản ngăn đông như nào?": "food_storage",
            "Rau cải để được lâu không?": "food_storage",
            "Cách chọn cam ngọt?": "food_selection",
            "Xoài có vị gì?": "food_taste",
            "Cam có ngọt không?": "food_taste",
            "Thịt bò phần nào mềm?": "food_knowledge",
            "Sữa này có đường không?": "product_information",
            "Sản phẩm thịt bò CP bảo quản thế nào?": "product_information",
            "Thịt bò làm món gì ngon?": "recipe_suggestion",
            "Có thịt lợn không?": "availability",
            "Cách làm bò kho?": "recipe_instruction",
        }
        for question, expected_kind in expected.items():
            with self.subTest(question=question):
                self.assertEqual(detect_intent(question).kind, expected_kind)

    def test_generic_ingredient_requests_use_recipe_consultation(self) -> None:
        questions = (
            "T\u00f4i mu\u1ed1n \u0103n c\u00e1",
            "T\u00f4i mu\u1ed1n \u0103n th\u1ecbt d\u00ea",
        )
        for question in questions:
            with self.subTest(question=question):
                expected = {"answer": "Recipe response", "products": [], "recipes": []}
                with (
                    patch(
                        "backend.app.assistant.build_recipe_consultation",
                        return_value=expected,
                    ) as recipe_consultation,
                    patch(
                        "backend.app.assistant.answer_with_gemini",
                        side_effect=AssertionError("recipe request must not use general chat"),
                    ),
                ):
                    result = answer_question(Mock(), question)

                self.assertEqual(result["answer"], "Recipe response")
                recipe_consultation.assert_called_once()

    def test_recipe_and_catalog_question_keeps_all_required_intents(self) -> None:
        intent = detect_intent(
            "Tôi muốn nấu bò kho, siêu thị có bán đủ nguyên liệu không?"
        )
        self.assertEqual(intent.kind, "recipe_instruction")
        self.assertEqual(intent.additional_intents, ("ingredient_lookup", "product_search"))

    def test_requested_product_and_recipe_intent_matrix(self) -> None:
        expected = {
            "Có cánh gà không?": "product_search",
            "Có thịt bò không?": "product_search",
            "Tìm thịt gà": "product_search",
            "Cánh gà giá bao nhiêu?": "product_information",
            "Cánh gà có chất dinh dưỡng gì?": "food_knowledge",
            "Có cánh gà thì nấu món gì?": "recipe_suggestion",
            "Gợi ý 5 món từ cánh gà": "recipe_suggestion",
            "Cách làm cánh gà chiên nước mắm": "recipe_instruction",
            "Hướng dẫn làm gà rang muối": "recipe_instruction",
        }
        for question, intent_name in expected.items():
            with self.subTest(question=question):
                self.assertEqual(detect_intent(question).intent_name, intent_name)

    def test_recent_product_and_food_intents_keep_their_routes(self) -> None:
        self.assertEqual(detect_intent("Có ngô ngọt không?").kind, "availability")
        for question in ("Tôi muốn ăn lẩu", "Tôi muốn ăn súp", "Tôi muốn ăn canh"):
            with self.subTest(question=question):
                self.assertEqual(detect_intent(question).kind, "recipe_suggestion")
        self.assertEqual(detect_intent("Tôi muốn nấu súp bí đỏ").kind, "recipe_instruction")
        self.assertEqual(detect_intent("Trẻ 2 tuổi nên ăn gì?").kind, "health_consultation")

    def test_english_and_comparison_queries(self) -> None:
        self.assertEqual(detect_intent("Show me milk products").category, "milk")
        self.assertEqual(detect_intent("Find similar products").kind, "recommendation")
        self.assertEqual(detect_intent("Có thể chế biến món gì?").kind, "recipe_suggestion")
        self.assertEqual(detect_intent("Tìm khoai lang").kind, "search")
        self.assertEqual(detect_intent("So sanh sua va nuoc ep").kind, "comparison")
        self.assertEqual(
            detect_intent("Sự khác nhau giữa RAM và SSD").kind,
            "search",
        )
        self.assertEqual(
            detect_intent("Giải phương trình bậc hai x^2 - 5x + 6 = 0").kind,
            "search",
        )
        for question in (
            "Thủ đô Việt Nam là gì?",
            "Python là gì?",
            "So sánh HTML và CSS",
            "1 + 1 bằng bao nhiêu?",
        ):
            with self.subTest(question=question):
                self.assertEqual(_infer_question_domain(question), "general")

    def test_product_advice_and_nonfood_questions_use_distinct_routes(self) -> None:
        expected = {
            "Sữa dành cho người già": "health_consultation",
            "Sữa dành cho người tiểu đường": "health_consultation",
            "Nước giặt nào tốt?": "recommendation",
            "Dầu gội dành cho tóc khô": "recommendation",
            "Bánh ăn sáng cho trẻ em": "recommendation",
            "Nước uống tốt cho sức khỏe": "recommendation",
            "Thực phẩm giàu protein": "health_consultation",
        }
        for question, kind in expected.items():
            with self.subTest(question=question):
                self.assertEqual(detect_intent(question).kind, kind)
                if kind == "recommendation":
                    self.assertFalse(is_recipe_question(question))

    def test_food_taste_and_food_knowledge_do_not_become_product_searches(self) -> None:
        questions = {
            "Cam có ngọt không?": "food_taste",
            "Cam có vị gì?": "food_taste",
            "Thịt bò có dai không?": "food_taste",
            "Dưa hấu có nhiều nước không?": "food_taste",
            "Xoài nào ngọt?": "food_taste",
            "Cách chọn bơ ngon?": "food_selection",
            "Nên chọn loại cam nào để ép nước?": "food_selection",
        }
        for question, expected_kind in questions.items():
            with self.subTest(question=question):
                self.assertEqual(detect_intent(question).kind, expected_kind)

        taste = detect_intent("Cam chua hay ngọt?")
        self.assertEqual(taste.kind, "food_taste")
        self.assertEqual(taste.keyword, "cam")
        self.assertEqual(taste.category, "fruit")
        self.assertEqual(detect_intent("Cà chua").category, "vegetable")
        self.assertEqual(detect_intent("Cá basa").category, "fish")
        self.assertEqual(detect_intent("Nước cam").category, "juice")

    def test_coffee_is_not_filtered_as_fish(self) -> None:
        coffee = detect_intent("Có cà phê không?")
        self.assertEqual(coffee.kind, "availability")
        self.assertNotEqual(coffee.category, "fish")
        self.assertEqual(detect_intent("Có cá basa không?").category, "fish")

    def test_product_attribute_questions_reuse_the_referenced_product(self) -> None:
        question = "Sữa này có đường không?"
        intent = detect_intent(question)
        self.assertEqual(intent.kind, "product_information")
        self.assertIsNone(intent.keyword)

        resolved = _resolve_follow_up(
            question,
            [{"role": "user", "content": "Tìm sữa Vinamilk"}],
            intent,
        )
        self.assertEqual(resolved.category, "milk")
        self.assertEqual(resolved.keyword, "sua vinamilk")
        self.assertEqual(
            detect_intent("Nước ép này bao nhiêu ml?").kind,
            "product_information",
        )
        self.assertEqual(
            detect_intent("Dầu ăn này dùng chiên được không?").kind,
            "product_information",
        )

    def test_sugar_negation_is_preserved_in_search_keyword(self) -> None:
        self.assertEqual(
            detect_intent("Tìm sữa không đường").keyword,
            "sua khong duong",
        )
        self.assertEqual(
            detect_intent("Có sữa không?").keyword,
            "sua",
        )

    def test_follow_up_questions_are_not_misclassified_as_product_keywords(self) -> None:
        cheaper = detect_intent("Có loại nào rẻ hơn không?")
        availability = detect_intent("Còn hàng không?")
        self.assertEqual(cheaper.kind, "price")
        self.assertIsNone(cheaper.keyword)
        self.assertEqual(availability.kind, "availability")
        self.assertIsNone(availability.keyword)

        resolved = _resolve_follow_up(
            "Có loại nào rẻ hơn không?",
            [{"role": "user", "content": "Tìm sữa Vinamilk"}],
            cheaper,
        )
        self.assertEqual(resolved.category, "milk")
        self.assertEqual(resolved.keyword, "sua vinamilk")


class HealthConsultationTests(unittest.TestCase):
    @staticmethod
    def verified_product(
        name: str,
        target_users: str,
        *,
        ingredients: str | None = None,
        nutrition: str | None = None,
        uses: str | None = None,
        category: str = "Sữa và chế phẩm từ sữa",
        stock: int = 5,
    ) -> dict:
        verified = {"target_users": {"value": target_users}}
        if ingredients is not None:
            verified["ingredients"] = {"value": ingredients}
        if nutrition is not None:
            verified["nutrition"] = {"value": nutrition}
        if uses is not None:
            verified["uses"] = {"value": uses}
        return {
            "MaSP": 901,
            "TenSP": name,
            "DanhMuc": category,
            "ThuongHieu": "Test Brand",
            "GiaBan": 100000,
            "SoLuongTon": stock,
            "product_knowledge": {"verified_fields": verified},
        }

    def test_health_product_advice_is_not_a_recipe_request(self) -> None:
        question = "Tôi bị ốm thì nên uống sữa gì?"
        self.assertEqual(detect_intent(question).kind, "health_consultation")
        self.assertFalse(is_recipe_question(question))
        self.assertEqual(
            detect_intent("Người bị đau họng nên mua gì?").kind,
            "health_consultation",
        )
        self.assertEqual(
            detect_intent("Ốm thì uống sữa gì?").kind,
            "health_consultation",
        )
        self.assertEqual(
            detect_intent("Có sữa dành cho người bị ốm không?").kind,
            "health_consultation",
        )
        self.assertEqual(
            detect_intent("Cach nau chao ga cho nguoi om?").kind,
            "recipe_instruction",
        )

    def test_child_milk_prompts_use_health_flow_and_clean_catalog_keyword(self) -> None:
        questions = (
            "Sữa dành cho trẻ từ 24 tháng",
            "Bé 2 tuổi uống sữa gì?",
            "Sữa dành cho trẻ nhỏ",
            "Có sữa nào phù hợp cho bé 2 tuổi không?",
            "Tư vấn sữa cho trẻ đang biếng ăn",
            "Sữa nào có trong SmartMart dành cho trẻ 2 tuổi?",
        )
        for question in questions:
            with self.subTest(question=question):
                intent = detect_intent(question)
                context = _health_context_for_turn(question, None)
                self.assertEqual(intent.kind, "health_consultation")
                self.assertEqual(intent.keyword, "sua")
                self.assertEqual(context["product_category"], "milk")
                self.assertEqual(context["product_query"], "sua")

        age_context = _health_context_for_turn(questions[0], None)
        self.assertEqual(age_context["age_group"], "1_5")
        self.assertEqual(age_context["age_years"], 2)
        self.assertEqual(age_context["age_months"], 24)
        self.assertEqual(age_context["awaiting"], None)
        self.assertEqual(_health_context_for_turn(questions[2], None)["awaiting"], "age")
        self.assertTrue(_health_context_for_turn(questions[5], None)["catalog_only"])
        symptom_context = _health_context_for_turn(questions[4], None)
        self.assertEqual(symptom_context["condition"], "unspecified_illness")
        self.assertEqual(symptom_context["awaiting"], "age")

        unknown_age = _health_context_for_turn(questions[2], None)
        age_reply = _health_context_for_turn(
            "24 tháng",
            [{
                "role": "assistant",
                "content": HEALTH_CONTEXT_MARKER + " " + json.dumps(unknown_age),
            }],
        )
        self.assertEqual(age_reply["age_months"], 24)
        self.assertEqual(age_reply["age_years"], 2)

    def test_child_milk_catalog_search_uses_clean_generic_keyword(self) -> None:
        context = _health_context_for_turn("Sữa dành cho trẻ từ 24 tháng", None)
        with (
            patch("backend.app.assistant.search_products", return_value=[]) as search,
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[]),
        ):
            candidates, available = _health_catalog_candidates(Mock(), context)

        self.assertEqual(candidates, [])
        self.assertTrue(available)
        self.assertEqual(search.call_args.kwargs["keyword"], "sua")
        self.assertEqual(search.call_args.kwargs["category"], "milk")

    def test_month_based_target_evidence_matches_toddler_age_without_overmatching(self) -> None:
        context = {"age_group": "1_5", "age_years": 2, "age_months": 24}
        product = self.verified_product(
            "Sữa hạt óc chó 1L",
            "Trẻ em từ 1 tuổi trở lên",
            ingredients="Dịch hạt óc chó, yến mạch và sữa bò.",
        )
        self.assertEqual(_health_product_match_status(product, context), "MATCHED")
        self.assertTrue(_health_target_matches_age("from 24 months", "1_5", 2, 24))
        self.assertFalse(_health_target_matches_age("from 36 months", "1_5", 2, 24))
        self.assertTrue(_health_target_explicitly_mismatches_age(
            "0 to 12 months",
            context,
        ))
        draft_only = {
            "TenSP": "Sữa cho trẻ",
            "product_knowledge": {
                "approved_fields": {
                    "target_users": {"value": "Trẻ em từ 1 tuổi trở lên"},
                }
            },
        }
        self.assertEqual(_health_product_match_status(draft_only, context), "UNVERIFIED")

    def test_advisory_age_data_can_surface_catalog_items_without_claiming_verified_fit(self) -> None:
        context = _health_context_for_turn("Sữa cho người già", None)
        product = {
            "MaSP": 93101,
            "TenSP": "Sữa dinh dưỡng người cao tuổi",
            "DanhMuc": "milk",
            "SoLuongTon": 4,
            "product_knowledge": {
                "verified_fields": {},
                "advisory_fields": {
                    "target_users": {
                        "conflict": False,
                        "values": [{
                            "value": "Dành cho người cao tuổi",
                            "identity_match": True,
                        }],
                    }
                },
            },
        }
        with (
            patch("backend.app.assistant._health_catalog_candidates", return_value=([product], True)),
            patch("backend.app.assistant._health_reference_products", return_value=([], "no_results")),
        ):
            result = _answer_health_consultation(Mock(), context)

        self.assertEqual(result["products"][0]["MaSP"], 93101)
        self.assertEqual(
            result["products"][0]["health_advice"]["match_status"],
            "UNVERIFIED",
        )
        self.assertIn("được gợi ý cho nhóm tuổi", result["answer"])
        self.assertNotIn("xác minh", result["answer"].lower())

        mismatch = {
            **product,
            "product_knowledge": {
                "verified_fields": {},
                "advisory_fields": {
                    "target_users": {
                        "conflict": False,
                        "values": [{
                            "value": "Dành cho trẻ dưới 1 tuổi",
                            "identity_match": True,
                        }],
                    }
                },
            },
        }
        self.assertEqual(_health_product_match_status(mismatch, context), "NOT_MATCHED")

    def test_health_consultation_uses_internal_fallback_when_gemini_is_unavailable(self) -> None:
        context = {
            "condition": "diabetes",
            "age_group": "18_59",
            "product_category": "milk",
            "product_query": "sua",
            "concern": "sua cho nguoi tieu duong",
        }
        for error_kind in ("quota_exhausted", "server_error", "deadline_exceeded"):
            with self.subTest(error_kind=error_kind):
                with (
                    patch(
                        "backend.app.assistant._health_catalog_candidates",
                        return_value=([], True),
                    ),
                    patch(
                        "backend.app.assistant._health_reference_products",
                        return_value=([], "no_results"),
                    ),
                    patch(
                        "backend.app.assistant.answer_with_gemini",
                        side_effect=GeminiProviderError(error_kind),
                    ),
                ):
                    result = _answer_health_consultation(Mock(), context)

                self.assertEqual(result["source"], "internal_fallback")
                self.assertIn("carbohydrate", result["answer"])
                self.assertIn("tổng đường", result["answer"])

    def test_child_milk_no_catalog_match_gives_specific_follow_up_and_external_search(self) -> None:
        context = _health_context_for_turn("Bé 2 tuổi uống sữa gì?", None)
        with (
            patch("backend.app.assistant._health_catalog_candidates", return_value=([], True)) as catalog,
            patch("backend.app.assistant._health_reference_products", return_value=([], "no_results")) as external,
            patch(
                "backend.app.assistant.answer_with_gemini",
                side_effect=AssertionError("must not invent child-milk product advice"),
            ),
        ):
            result = _answer_health_consultation(Mock(), context)

        catalog.assert_called_once()
        external.assert_called_once()
        self.assertEqual(result["products"], [])
        self.assertEqual(result["reference_products"], [])
        self.assertIn("độ tuổi", result["answer"])
        self.assertIn("sữa công thức", result["answer"])

    def test_smartmart_only_child_milk_query_never_returns_external_products(self) -> None:
        context = _health_context_for_turn(
            "Sữa nào có trong SmartMart dành cho trẻ 2 tuổi?",
            None,
        )
        with (
            patch("backend.app.assistant._health_catalog_candidates", return_value=([], True)) as catalog,
            patch(
                "backend.app.assistant._health_reference_products",
                side_effect=AssertionError("SmartMart-only requests must not search external products"),
            ) as external,
        ):
            result = _answer_health_consultation(Mock(), context)

        catalog.assert_called_once()
        external.assert_not_called()
        self.assertEqual(result["products"], [])
        self.assertEqual(result["reference_products"], [])
        self.assertEqual(result["reference_search_status"], "catalog_only")
        self.assertIn("độ tuổi", result["answer"])

    def test_health_consultation_does_not_ask_unneeded_age_or_symptom_questions(self) -> None:
        context = _health_context_for_turn("Tôi bị ốm thì nên uống sữa gì?", None)
        self.assertEqual(context["product_category"], "milk")
        self.assertEqual(context["condition"], "unspecified_illness")
        self.assertIsNone(context["age_group"])
        self.assertIsNone(context["awaiting"])

    def test_health_reference_search_filters_official_source_and_age_evidence(self) -> None:
        results = [
            {
                "title": "Sure Prevent Gold – sữa cho người cao tuổi",
                "snippet": "Vinamilk giới thiệu sản phẩm dinh dưỡng cho người từ 60 tuổi trở lên.",
                "url": "https://www.vinamilk.com.vn/products/sure-prevent-gold",
            },
            {
                "title": "Sữa công thức cho trẻ sơ sinh",
                "snippet": "Dành cho trẻ 0 đến 12 tháng.",
                "url": "https://www.vinamilk.com.vn/products/infant-formula",
            },
            {
                "title": "Sữa dinh dưỡng người cao tuổi giá tốt",
                "snippet": "Bán bởi một cửa hàng trực tuyến không phải hãng sản xuất.",
                "url": "https://shop.example.vn/senior-milk",
            },
        ]
        with patch("backend.app.assistant.search_web_with_status", return_value=(results, "ok")) as search:
            references, status = _health_reference_products(
                {"age_years": 65, "age_group": "60_plus", "product_category": "milk"},
                [],
            )
        self.assertEqual(status, "verified")
        self.assertEqual([item["name"] for item in references], [results[0]["title"]])
        self.assertEqual(references[0]["source_name"], "www.vinamilk.com.vn")
        self.assertEqual(search.call_args.kwargs["limit"], 5)

    def test_health_consultation_without_catalog_products_returns_references(self) -> None:
        context = {
            "age_years": 65,
            "age_group": "60_plus",
            "condition": "unspecified_illness",
            "product_category": "milk",
            "product_query": "sua",
            "concern": "nguoi cao tuoi can sua dinh duong",
        }
        with (
            patch("backend.app.assistant.search_products", return_value=[]),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[]),
            patch("backend.app.assistant.search_web_with_status", return_value=([
                {
                    "title": "Sữa bột cho người lớn tuổi Sure Gold pha sẵn",
                    "snippet": "Vinamilk: sản phẩm sữa cho người từ 60 tuổi trở lên.",
                    "url": "https://www.vinamilk.com.vn/products/sure-prevent-gold",
                    "brand": "Sure",
                    "image_url": "https://cdn.example.vn/sure-gold.png",
                    "price": "832239",
                    "currency": "VND",
                },
                {
                    "title": "Sữa Anlene cho người trên 60 tuổi",
                    "snippet": "Anlene là sản phẩm sữa dành cho người cao tuổi từ 60 tuổi.",
                    "url": "https://www.anlene.com/vn/vi/products/senior-milk",
                },
            ], "ok")),
        ):
            result = _answer_health_consultation(Mock(), context)
        self.assertEqual(result["products"], [])
        self.assertEqual(len(result["reference_products"]), 2)
        self.assertTrue(all(item["kind"] == "external_product" for item in result["reference_products"]))
        self.assertEqual(result["reference_products"][0]["brand"], "Sure")
        self.assertEqual(result["reference_products"][0]["image_url"], "https://cdn.example.vn/sure-gold.png")
        self.assertNotIn("price", result["reference_products"][0])

    def test_child_milk_consultation_only_asks_for_safety_critical_age(self) -> None:
        question = "Tre em bi om nen uong sua gi?"
        initial = _health_context_for_turn(question, None)
        self.assertEqual(initial["age_group"], "child_unknown")
        self.assertEqual(initial["awaiting"], "age")
        age_context = _health_context_for_turn(
            "3 tuoi",
            [{
                "role": "assistant",
                "content": HEALTH_CONTEXT_MARKER + " " + json.dumps(initial),
            }],
        )
        self.assertEqual(age_context["age_group"], "1_5")
        self.assertIsNone(age_context["awaiting"])
        self.assertFalse(age_context["allergy_declared"])

    def test_under_one_honey_is_never_age_eligible(self) -> None:
        product = {
            "TenSP": "Mat ong nguyen chat",
            "product_knowledge": {
                "verified_fields": {
                    "target_users": {"value": "Dành cho trẻ từ sơ sinh"},
                    "ingredients": {"value": "Mật ong"},
                }
            },
        }
        self.assertFalse(_health_product_is_age_eligible(
            product,
            {"age_group": "under_1", "age_months": 6},
        ))

    def test_age_matching_requires_confirmed_target_for_each_group(self) -> None:
        senior_request = {"age_group": "60_plus", "age_years": 70}
        adult_request = {"age_group": "18_59", "age_years": 35}
        child_request = {"age_group": "1_5", "age_years": 2}
        senior_milk = self.verified_product("Senior milk", "Adults aged 60 years and older")
        adult_milk = self.verified_product("Adult milk", "Adults aged 18 to 59")
        infant_milk = self.verified_product("Infant milk", "Children 0 to 12 months")
        unknown_milk = self.verified_product("Unknown milk", "")

        self.assertTrue(_health_product_is_age_eligible(senior_milk, senior_request))
        self.assertFalse(_health_product_is_age_eligible(adult_milk, senior_request))
        self.assertTrue(_health_product_is_age_eligible(adult_milk, adult_request))
        self.assertFalse(_health_product_is_age_eligible(infant_milk, child_request))
        self.assertFalse(_health_product_is_age_eligible(unknown_milk, senior_request))

    def test_exact_toddler_and_infant_age_ranges_match_verified_labels(self) -> None:
        toddler = self.verified_product("Toddler milk", "Children aged 1 to 3 years")
        infant = self.verified_product("Infant milk", "Children 0 to 12 months")

        self.assertTrue(_health_product_is_age_eligible(
            toddler,
            {"age_group": "1_5", "age_years": 2, "age_months": 24},
        ))
        self.assertTrue(_health_product_is_age_eligible(
            infant,
            {"age_group": "under_1", "age_months": 4},
        ))
        self.assertFalse(_health_product_is_age_eligible(
            infant,
            {"age_group": "1_5", "age_years": 1, "age_months": 12},
        ))

    def test_catalog_fit_status_separates_match_unverified_and_mismatch(self) -> None:
        context = {"age_group": "60_plus", "age_years": 70, "product_category": "milk"}
        matched = self.verified_product("Senior milk", "danh cho nguoi cao tuoi tu 60 tuoi")
        unverified = self.verified_product("Unknown milk", "")
        wrong_audience = self.verified_product("Toddler milk", "Children aged 1 to 3 years")

        self.assertEqual(_health_product_match_status(matched, context), "MATCHED")
        self.assertEqual(_health_product_match_status(unverified, context), "UNVERIFIED")
        self.assertEqual(_health_product_match_status(wrong_audience, context), "NOT_MATCHED")

    def test_unverified_catalog_item_can_be_verified_from_official_manufacturer(self) -> None:
        product = self.verified_product(
            "Ensure Gold 850 g", "", category="Sá»¯a vÃ  cháº¿ pháº©m tá»« sá»¯a",
        )
        product["ThuongHieu"] = "Abbott"
        context = {
            "age_group": "60_plus", "age_years": 70, "product_category": "milk",
            "product_query": "sua", "concern": "sua cho nguoi cao tuoi",
        }
        official_match = {
            "title": "Ensure Gold 850 g senior nutrition",
            "snippet": "Abbott Ensure Gold is nutritional formula for adults aged 60 years and older.",
            "url": "https://www.abbott.com/products/ensure-gold.html",
        }
        external_match = {
            "title": "Anlene Gold milk for senior adults",
            "snippet": "Anlene Gold is a nutritional milk for people aged 60 years and older.",
            "url": "https://www.anlene.com/products/gold.html",
        }
        with (
            patch("backend.app.assistant.search_products", return_value=[product]),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[product]),
            patch(
                "backend.app.assistant.search_web_with_status",
                side_effect=[([official_match], "ok"), ([external_match], "ok")],
            ),
        ):
            result = _answer_health_consultation(Mock(), context)

        self.assertEqual([item["MaSP"] for item in result["products"]], [901])
        self.assertEqual(result["products"][0]["health_advice"]["match_status"], "MATCHED")
        self.assertEqual(result["products"][0]["health_advice"]["source_name"], "www.abbott.com")
        self.assertEqual([item["name"] for item in result["reference_products"]], [external_match["title"]])

    def test_diabetes_filter_requires_target_label_and_verified_macro_values(self) -> None:
        context = {"condition": "diabetes"}
        valid = self.verified_product(
            "Formula for diabetes",
            "Dành cho người bị tiểu đường",
            ingredients="Protein, dầu thực vật",
            nutrition="Carbohydrate: 25 g; đường: 4 g",
        )
        unverified_macros = self.verified_product(
            "Low sugar formula",
            "Dành cho người bị tiểu đường",
            ingredients="Protein, dầu thực vật",
            nutrition="Ít đường",
        )
        wrong_target = self.verified_product(
            "Low sugar adult milk",
            "Dành cho người trưởng thành",
            ingredients="Protein, dầu thực vật",
            nutrition="Carbohydrate: 25 g; đường: 4 g",
        )

        self.assertTrue(_health_product_is_condition_eligible(valid, context))
        self.assertFalse(_health_product_is_condition_eligible(unverified_macros, context))
        self.assertFalse(_health_product_is_condition_eligible(wrong_target, context))

    def test_vegan_filter_requires_verified_ingredients_and_excludes_animal_foods(self) -> None:
        context = {"dietary_preference": "vegan"}
        plant_product = self.verified_product(
            "Rau củ đông lạnh", "Phù hợp mọi lứa tuổi", ingredients="Cà rốt, súp lơ, dầu thực vật",
            category="Rau củ",
        )
        dairy_product = self.verified_product(
            "Bột dinh dưỡng", "Phù hợp mọi lứa tuổi", ingredients="Yến mạch, whey",
        )
        no_ingredients = self.verified_product("Thực phẩm khô", "Phù hợp mọi lứa tuổi")

        self.assertTrue(_health_product_is_preference_eligible(plant_product, context))
        self.assertFalse(_health_product_is_preference_eligible(dairy_product, context))
        self.assertFalse(_health_product_is_preference_eligible(no_ingredients, context))

    def test_vegetarian_request_does_not_force_a_preference_follow_up(self) -> None:
        first = _health_context_for_turn("Gợi ý thực phẩm cho người ăn chay", None)
        self.assertEqual(first["dietary_preference"], "vegetarian_unspecified")
        self.assertIsNone(first["awaiting"])
        second = _health_context_for_turn("Gợi ý thực phẩm cho người ăn chay thuần", None)
        self.assertEqual(second["dietary_preference"], "vegan")
        self.assertIsNone(second["awaiting"])

    def test_senior_milk_request_does_not_force_diet_or_disease_details(self) -> None:
        question = "Sữa dành cho người già"
        first = _health_context_for_turn(question, None)
        self.assertIsNone(first["awaiting"])
        self.assertEqual(first["age_group"], "60_plus")
        self.assertEqual(first["product_category"], "milk")
        self.assertEqual(detect_intent(question).kind, "health_consultation")
        self.assertTrue(_health_reference_evidence_matches(
            "sua bot danh cho nguoi lon tuoi",
            first,
        ))
        self.assertFalse(_health_reference_evidence_matches(
            "sua danh cho nguoi lon tuoi",
            {"age_group": "18_59", "product_category": "milk"},
        ))

    def test_new_target_replaces_pending_health_target(self) -> None:
        pending = _health_context_for_turn("Tôi bị ốm nên uống sữa gì?", None)
        updated = _health_context_for_turn(
            "Sữa cho trẻ 2 tuổi",
            [{"role": "assistant", "content": HEALTH_CONTEXT_MARKER + " " + json.dumps(pending)}],
        )
        self.assertEqual(updated["age_group"], "1_5")
        self.assertEqual(updated["age_years"], 2)
        self.assertEqual(updated["concern"], "Sữa cho trẻ 2 tuổi")

    def test_newborn_milk_asks_month_age_before_catalog_lookup(self) -> None:
        context = _health_context_for_turn("Sữa cho trẻ sơ sinh", None)
        self.assertEqual(context["age_group"], "under_1")
        self.assertEqual(context["awaiting"], "age_detail")

    def test_complementary_food_under_six_months_is_not_recommended(self) -> None:
        context = {
            "age_group": "under_1", "age_months": 4, "product_category": "complementary_food",
        }
        result = _answer_health_consultation(Mock(), context)
        self.assertEqual(result["products"], [])
        self.assertIn("dưới 6 tháng", result["answer"])

    def test_eligible_out_of_stock_product_is_not_removed_before_fit_check(self) -> None:
        product = self.verified_product(
            "Senior milk", "Dành cho người cao tuổi từ 60 tuổi", stock=0,
        )
        context = {
            "age_group": "60_plus", "age_years": 70, "product_category": "milk",
            "product_query": "sua", "concern": "sua cho nguoi cao tuoi",
        }
        with (
            patch("backend.app.assistant.search_products", return_value=[product]),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[product]),
            patch("backend.app.assistant.search_web_with_status", return_value=([], "unavailable")),
        ):
            result = _answer_health_consultation(Mock(), context)
        self.assertEqual([item["MaSP"] for item in result["products"]], [901])
        self.assertEqual(result["products"][0]["SoLuongTon"], 0)

    def test_database_with_one_match_is_supplemented_only_by_verified_references(self) -> None:
        product = self.verified_product("Senior milk", "Dành cho người cao tuổi từ 60 tuổi")
        results = [{
            "title": "Sure Prevent Gold sữa cho người cao tuổi",
            "snippet": "Vinamilk giới thiệu dòng dinh dưỡng cho người từ 60 tuổi.",
            "url": "https://www.vinamilk.com.vn/products/sure-prevent-gold",
        }]
        context = {"age_group": "60_plus", "age_years": 70, "product_category": "milk", "product_query": "sua"}
        with (
            patch("backend.app.assistant.search_products", return_value=[product]),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[product]),
            patch("backend.app.assistant.search_web_with_status", return_value=(results, "ok")),
        ):
            result = _answer_health_consultation(Mock(), context)
        self.assertEqual(len(result["products"]), 1)
        self.assertEqual(len(result["reference_products"]), 1)

    def test_three_verified_catalog_products_are_supplemented_to_five(self) -> None:
        products = [
            self.verified_product(
                f"Senior milk {index}",
                "danh cho nguoi cao tuoi tu 60 tuoi",
            )
            for index in range(3)
        ]
        for index, product in enumerate(products, start=1):
            product["MaSP"] = index
        context = {
            "age_group": "60_plus", "age_years": 70, "product_category": "milk",
            "product_query": "sua", "concern": "sua cho nguoi cao tuoi",
        }
        with (
            patch("backend.app.assistant.search_products", return_value=products),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=products),
            patch("backend.app.assistant.search_web_with_status", return_value=([
                {
                    "title": "Sure Prevent Gold cho người cao tuổi",
                    "snippet": "Vinamilk: dành cho người từ 60 tuổi trở lên.",
                    "url": "https://www.vinamilk.com.vn/products/sure-prevent-gold",
                },
                {
                    "title": "Anlene Gold 5X cho người trên 60 tuổi",
                    "snippet": "Anlene: sữa dành cho người từ 60 tuổi.",
                    "url": "https://www.anlene.com/vn/vi/products/senior-milk",
                },
            ], "ok")) as web_search,
        ):
            result = _answer_health_consultation(Mock(), context)

        self.assertEqual([item["MaSP"] for item in result["products"]], [1, 2, 3])
        self.assertEqual(result["catalog_match_status_counts"]["MATCHED"], 3)
        self.assertEqual(len(result["reference_products"]), 2)
        self.assertEqual(web_search.call_args.kwargs["limit"], 5)

    def test_four_catalog_products_can_still_return_five_external_references(self) -> None:
        products = [
            self.verified_product(
                f"Senior milk {index}",
                "Dành cho người cao tuổi từ 60 tuổi",
            )
            for index in range(1, 5)
        ]
        for index, product in enumerate(products, start=1):
            product["MaSP"] = index
        external_results = [
            {
                "title": f"Sữa dinh dưỡng Senior Brand {index} cho người từ 60 tuổi",
                "snippet": "Sữa dành cho người cao tuổi.",
                "url": f"https://www.vinamilk.com.vn/products/senior-{index}",
            }
            for index in range(1, 6)
        ]
        context = {
            "age_group": "60_plus",
            "age_years": 70,
            "product_category": "milk",
            "product_query": "sua",
            "concern": "sua cho nguoi cao tuoi",
        }
        with (
            patch("backend.app.assistant.search_products", return_value=products),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=products),
            patch(
                "backend.app.assistant.search_web_with_status",
                return_value=(external_results, "ok"),
            ) as web_search,
        ):
            result = _answer_health_consultation(Mock(), context)

        self.assertEqual(len(result["products"]), 4)
        self.assertEqual(len(result["reference_products"]), 5)
        self.assertEqual(web_search.call_args.kwargs["limit"], 5)
        self.assertTrue(all("MaSP" not in item for item in result["reference_products"]))

    def test_unverified_external_search_returns_no_names_and_explains_limit(self) -> None:
        unrelated = [{
            "title": "Sữa người cao tuổi trên sàn bán lẻ",
            "snippet": "Sản phẩm được bán trực tuyến.",
            "url": "https://shop.example.vn/senior-milk",
        }]
        context = {"age_group": "60_plus", "age_years": 70, "product_category": "milk", "product_query": "sua"}
        with (
            patch("backend.app.assistant.search_products", return_value=[]),
            patch("backend.app.assistant.search_web_with_status", return_value=(unrelated, "ok")),
            patch("backend.app.assistant.answer_with_gemini", return_value=None),
        ):
            result = _answer_health_consultation(Mock(), context)
        self.assertEqual(result["reference_products"], [])
        self.assertEqual(result["reference_search_status"], "unverified")
        self.assertIn("chưa tìm thấy thông tin phù hợp", result["answer"])

    def test_external_search_failure_is_reported_without_fabricated_products(self) -> None:
        context = {"age_group": "60_plus", "age_years": 70, "product_category": "milk", "product_query": "sua"}
        with (
            patch("backend.app.assistant.search_products", return_value=[]),
            patch("backend.app.assistant.search_web_with_status", return_value=([], "unavailable")),
            patch("backend.app.assistant.answer_with_gemini", return_value=None),
        ):
            result = _answer_health_consultation(Mock(), context)
        self.assertEqual(result["reference_products"], [])
        self.assertEqual(result["reference_search_status"], "unavailable")
        self.assertIn("chưa thể tìm thêm sản phẩm tham khảo", result["answer"])


    def test_external_search_with_no_results_is_reported_without_empty_catalog_group(self) -> None:
        context = {
            "age_group": "60_plus", "age_years": 70, "product_category": "milk",
            "product_query": "sua", "concern": "sua cho nguoi cao tuoi",
        }
        with (
            patch("backend.app.assistant.search_products", return_value=[]),
            patch("backend.app.assistant.search_web_with_status", return_value=([], "no_results")),
            patch("backend.app.assistant.answer_with_gemini", return_value=None),
        ):
            result = _answer_health_consultation(Mock(), context)

        self.assertEqual(result["products"], [])
        self.assertEqual(result["reference_products"], [])
        self.assertEqual(result["reference_search_status"], "no_results")

class ExternalProductReferenceTests(unittest.TestCase):
    @staticmethod
    def reference(name: str, description: str, index: int, category: str = "Sữa dinh dưỡng") -> dict:
        return {
            "name": name,
            "description": description,
            "category": category,
            "audience": "Người cao tuổi" if "cao tuổi" in description else None,
            "source_name": "www.unilever.com",
            "source_url": f"https://www.unilever.com/products/reference-{index}",
            "source_type": "internet",
        }

    def test_external_references_are_not_capped_by_catalog_count(self) -> None:
        records = [
            self.reference(
                f"Sữa dinh dưỡng Senior {index}",
                "Sữa dinh dưỡng dành cho người cao tuổi từ 60 tuổi.",
                index,
            )
            for index in range(1, 6)
        ]
        catalog = [{"TenSP": f"Sản phẩm SmartMart {index}"} for index in range(1, 5)]
        with patch(
            "backend.app.assistant.search_product_references",
            return_value=(records, "ok"),
        ) as search:
            references, status = _supplement_product_reference_cards(
                "Sữa dành cho người cao tuổi",
                catalog,
            )

        self.assertEqual(status, "verified")
        self.assertEqual(search.call_args.kwargs["limit"], 5)
        self.assertEqual(len(references), 5)
        self.assertTrue(all(item["kind"] == "external_product" for item in references))
        self.assertTrue(all("MaSP" not in item for item in references))

    def test_reference_supplement_returns_three_or_zero_actual_matches(self) -> None:
        matches = [
            self.reference(
                f"Sữa dinh dưỡng Senior {index}",
                "Sữa dinh dưỡng dành cho người cao tuổi.",
                index,
            )
            for index in range(1, 4)
        ]
        with patch(
            "backend.app.assistant.search_product_references",
            return_value=(matches, "ok"),
        ):
            references, status = _supplement_product_reference_cards(
                "Sữa dành cho người cao tuổi",
                [],
            )
        self.assertEqual(status, "verified")
        self.assertEqual(len(references), 3)

        with patch(
            "backend.app.assistant.search_product_references",
            return_value=([], "no_results"),
        ):
            references, status = _supplement_product_reference_cards(
                "Sữa dành cho người cao tuổi",
                [],
            )
        self.assertEqual(references, [])
        self.assertEqual(status, "no_results")

    def test_duplicate_and_wrong_audience_references_are_removed(self) -> None:
        records = [
            self.reference(
                "Sữa dinh dưỡng Senior Gold",
                "Sữa dinh dưỡng dành cho người cao tuổi từ 60 tuổi.",
                1,
            ),
            self.reference(
                "Sữa dinh dưỡng Senior Gold",
                "Sữa dinh dưỡng dành cho người cao tuổi từ 60 tuổi.",
                2,
            ),
            self.reference(
                "Sữa tươi nguyên kem",
                "Sữa tươi dùng hàng ngày cho cả gia đình.",
                3,
            ),
        ]
        with patch(
            "backend.app.assistant.search_product_references",
            return_value=(records, "ok"),
        ):
            references, _ = _supplement_product_reference_cards(
                "Sữa dành cho người cao tuổi",
                [],
            )

        self.assertEqual([item["name"] for item in references], ["Sữa dinh dưỡng Senior Gold"])

    def test_product_reference_categories_exclude_unrelated_results(self) -> None:
        cases = (
            (
                "Dầu ăn tốt cho gia đình",
                [
                    self.reference(
                        "Dầu đậu nành",
                        "Dầu thực vật dùng nấu ăn.",
                        1,
                        category="Dầu ăn",
                    ),
                    self.reference(
                        "Nước uống vitamin",
                        "Đồ uống có bổ sung vitamin.",
                        2,
                        category="Đồ uống",
                    ),
                ],
                "Dầu đậu nành",
            ),
            (
                "Các loại bánh ăn sáng",
                [
                    self.reference(
                        "Bánh quy ngũ cốc",
                        "Bánh quy dùng cho bữa sáng.",
                        3,
                        category="Bánh quy ăn sáng",
                    ),
                    self.reference(
                        "Bánh quy ăn nhẹ",
                        "Bánh quy giòn dùng ăn vặt.",
                        4,
                        category="Bánh quy",
                    ),
                ],
                "Bánh quy ngũ cốc",
            ),
            (
                "Nước uống bổ sung vitamin",
                [
                    self.reference(
                        "Nước vitamin",
                        "Nước uống bổ sung vitamin C.",
                        5,
                        category="Đồ uống bổ sung vitamin",
                    ),
                    self.reference(
                        "Viên vitamin C",
                        "Thực phẩm bổ sung vitamin C dạng viên.",
                        6,
                        category="Thực phẩm bổ sung",
                    ),
                ],
                "Nước vitamin",
            ),
        )
        for query, records, expected_name in cases:
            with self.subTest(query=query), patch(
                "backend.app.assistant.search_product_references",
                return_value=(records, "ok"),
            ):
                references, _ = _supplement_product_reference_cards(query, [])
            self.assertEqual([item["name"] for item in references], [expected_name])


class ChatRoutingScenarioTests(unittest.TestCase):
    GENERAL_QUESTIONS = (
        "Thủ đô Nhật Bản là thành phố nào? Trả lời ngắn gọn.",
        "What is the capital of Japan?",
        "Vì sao bầu trời có màu xanh?",
        "Why is the sky blue?",
        "Giải thích sự khác nhau giữa RAM và SSD.",
        "Explain how RAM differs from SSD.",
        "Giải phương trình bậc hai x^2 - 5x + 6 = 0.",
        "Solve the equation x^2 - 5x + 6 = 0.",
        "Python là gì?",
        "What is an algorithm?",
        "Tại sao nước sôi ở 100 độ C?",
        "How does photosynthesis work?",
        "Viết hàm Python sắp xếp danh sách.",
        "Write a Python function to sort a list.",
        "Dịch câu hello sang tiếng Việt.",
        "Translate hello into Vietnamese.",
        "Tính 25 nhân 4.",
        "Calculate 25 times 4.",
        "Tóm tắt định luật Newton thứ hai.",
        "Summarize Newton's second law.",
        "Viết bài thơ ngắn về mùa thu.",
        "Write a short poem about autumn.",
        "What causes a rainbow?",
        "Giá trị của số Pi là bao nhiêu?",
        "How do I debug a loop in Python?",
    )
    PRODUCT_QUESTIONS = (
        "Tìm sữa Vinamilk",
        "Cửa hàng có sữa không?",
        "Tìm sản phẩm nước cam",
        "Sữa giá bao nhiêu?",
        "Giá sữa Vinamilk là bao nhiêu?",
        "Còn hàng sữa tươi không?",
        "Kiểm tra tồn kho sữa",
        "Tìm trái cây",
        "Tìm rau củ",
        "Tìm thịt bò",
        "Cửa hàng có cá hồi không?",
        "Tìm nước ép cam",
        "Tìm bánh kẹo",
        "Tìm sản phẩm trà xanh",
        "Tìm sản phẩm dưới 50 nghìn",
        "Có sữa nào dưới 30 nghìn?",
        "So sánh sữa và nước ép",
        "Show me milk products",
        "Do you sell vegetables?",
        "Find apples",
        "Check the stock of rice",
        "What is the price of milk?",
        "How much is this product?",
        "Is this item in stock?",
        "Tìm sản phẩm mã 123",
    )

    def test_50_general_and_product_questions_are_classified(self) -> None:
        self.assertEqual(len(self.GENERAL_QUESTIONS) + len(self.PRODUCT_QUESTIONS), 50)
        for question in self.GENERAL_QUESTIONS:
            with self.subTest(question=question):
                self.assertEqual(_infer_question_domain(question), "general")
        for question in self.PRODUCT_QUESTIONS:
            with self.subTest(question=question):
                self.assertEqual(_infer_question_domain(question), "shopping")

    def test_product_availability_does_not_call_recipe_generation(self) -> None:
        catalog_product = {
            "MaSP": 41,
            "TenSP": "Cánh gà CP",
            "DanhMuc": "Thịt và thủy sản",
            "GiaBan": Decimal("72000"),
            "SoLuongTon": 8,
            "ThuongHieu": "CP",
        }
        with (
            patch("backend.app.assistant.get_products_by_ids", return_value=[]),
            patch("backend.app.assistant.gemini_api_manager.is_configured", return_value=False),
            patch("backend.app.assistant.answer_with_gemini", return_value=None),
            patch("backend.app.assistant.search_products", return_value=[catalog_product]),
            patch("backend.app.assistant.build_recipe_consultation") as recipe_mock,
        ):
            result = answer_question(Mock(), "Có cánh gà không?")

        self.assertEqual(result["products"], [catalog_product])
        self.assertFalse(result.get("recipes"))
        recipe_mock.assert_not_called()

    def test_new_product_question_is_not_answered_from_unrelated_recent_items(self) -> None:
        chicken = {
            "MaSP": 89,
            "TenSP": "Cánh gà",
            "DanhMuc": "Thịt và thủy sản",
            "GiaBan": Decimal("98000"),
            "SoLuongTon": 16,
        }
        unrelated_milk = {
            "MaSP": 8,
            "TenSP": "Sữa cacao Milo",
            "DanhMuc": "Sữa và chế phẩm",
            "GiaBan": Decimal("9000"),
            "SoLuongTon": 80,
        }
        with (
            patch("backend.app.assistant.get_products_by_ids", return_value=[unrelated_milk]),
            patch("backend.app.assistant.search_products", return_value=[chicken]) as search,
            patch("backend.app.assistant.answer_with_gemini", side_effect=AssertionError("SQL search should answer")),
        ):
            result = answer_question(
                Mock(), "Có cánh gà không?", recent_product_ids=[8],
            )

        self.assertEqual(result["products"], [chicken])
        self.assertEqual(search.call_args.kwargs["keyword"], "canh ga")

    def test_general_question_with_answer_request_uses_gemini_not_catalog(self) -> None:
        question = self.GENERAL_QUESTIONS[0]
        gemini_response = {
            "answer": "Thủ đô Nhật Bản là Tokyo.",
            "products": [],
            "source": "gemini",
        }
        with (
            patch(
                "backend.app.assistant.answer_with_gemini",
                return_value=gemini_response,
            ) as answer_with_gemini_mock,
            patch("backend.app.assistant.search_products") as search_products_mock,
        ):
            result = answer_question(Mock(), question)

        self.assertEqual(result["intent"], "general")
        self.assertEqual(result["source"], "gemini")
        answer_with_gemini_mock.assert_called_once()
        search_products_mock.assert_not_called()

    def test_unclassified_question_is_given_to_gemini_without_catalog_prequery(self) -> None:
        question = "Giải thích trí tuệ nhân tạo bằng ví dụ đơn giản."
        gemini_response = {
            "answer": "Gemini trả lời kiến thức chung.",
            "products": [],
            "intent": "general",
            "source": "gemini",
        }
        with (
            patch("backend.app.assistant.answer_with_gemini", return_value=gemini_response) as gemini,
            patch("backend.app.assistant.search_products") as catalog_search,
        ):
            result = answer_question(Mock(), question)

        self.assertEqual(result["answer"], gemini_response["answer"])
        self.assertEqual(gemini.call_args.kwargs["intent"], "general")
        self.assertTrue(gemini.call_args.kwargs["enable_tools"])
        catalog_search.assert_not_called()

    def test_senior_product_recommendations_require_verified_audience_fit(self) -> None:
        generic_external = {
            "name": "Sữa tươi nguyên kem",
            "description": "Sữa tươi tiệt trùng dùng hàng ngày.",
            "source_url": "https://www.bachhoaxanh.com/sua-tuoi",
        }
        senior_external = {
            "name": "Sữa dinh dưỡng",
            "description": "Công bố dành cho người lớn tuổi từ 50 tuổi.",
            "source_url": "https://www.manufacturer.example/senior-milk",
        }
        senior_catalog = {
            "product_knowledge": {
                "verified_fields": {
                    "target_users": {"value": "Người cao tuổi"},
                },
            },
        }

        self.assertFalse(_product_advice_constraints_match(
            generic_external,
            "Sữa dành cho người cao tuổi",
            catalog_item=False,
        ))
        self.assertTrue(_product_advice_constraints_match(
            senior_external,
            "Sữa dành cho người cao tuổi",
            catalog_item=False,
        ))
        self.assertTrue(_product_advice_constraints_match(
            senior_catalog,
            "Sữa dành cho người cao tuổi",
            catalog_item=True,
        ))

    def test_catalog_and_official_references_fill_up_to_five_product_cards(self) -> None:
        catalog = [
            {
                "MaSP": index,
                "TenSP": f"Dầu gội SmartMart {index}",
                "DanhMuc": "Hóa mỹ phẩm",
                "GiaBan": 50000,
                "SoLuongTon": 3,
                "product_knowledge": {
                    "verified_fields": {
                        "uses": {"value": "Dành cho tóc khô"},
                    },
                },
            }
            for index in range(1, 4)
        ]
        catalog.append({
            "MaSP": 4,
            "TenSP": "Dầu gội cho tóc dầu SmartMart",
            "DanhMuc": "Hóa mỹ phẩm",
            "GiaBan": 50000,
            "SoLuongTon": 3,
            "product_knowledge": {
                "verified_fields": {
                    "uses": {"value": "Dành cho tóc dầu"},
                },
            },
        })
        references = [
            {
                "name": "Dầu gội tóc khô Brand A",
                "description": "Nhà sản xuất công bố dành cho tóc khô.",
                "source_url": "https://www.unilever.com/product/shampoo-a",
                "source_name": "www.unilever.com",
                "source_type": "internet",
                "kind": "external_product",
                "image_url": "https://www.unilever.com/image/a.jpg",
            },
            {
                "name": "Dầu gội tóc khô Brand B",
                "description": "Sản phẩm chăm sóc tóc khô.",
                "source_url": "https://www.pg.com/product/shampoo-b",
                "source_name": "www.pg.com",
                "source_type": "internet",
                "kind": "external_product",
            },
            {
                "name": "Dầu gội tóc dầu Brand C",
                "description": "Nhà sản xuất công bố dành cho tóc dầu.",
                "source_url": "https://www.pg.com/product/shampoo-c",
                "source_name": "www.pg.com",
                "source_type": "internet",
                "kind": "external_product",
            },
        ]
        with (
            patch("backend.app.assistant.search_products", return_value=catalog) as search,
            patch("backend.app.assistant.search_product_references", return_value=(references, "ok")) as web_search,
        ):
            result = answer_question(Mock(), "Dầu gội dành cho tóc khô")

        self.assertEqual(search.call_args.kwargs["limit"], 5)
        self.assertEqual(web_search.call_args.kwargs["limit"], 5)
        self.assertEqual(len(result["products"]), 3)
        self.assertNotIn("Dầu gội cho tóc dầu SmartMart", [item["TenSP"] for item in result["products"]])
        self.assertEqual(len(result["products"]) + len(result["reference_products"]), 5)
        self.assertTrue(all(item["kind"] == "external_product" for item in result["reference_products"]))
        self.assertTrue(all(item["source_type"] == "internet" for item in result["reference_products"]))
        self.assertNotIn("Dầu gội tóc dầu Brand C", [item["name"] for item in result["reference_products"]])

    def test_product_search_failure_still_gets_grounded_gemini_guidance(self) -> None:
        with (
            patch("backend.app.assistant.search_products", return_value=[]),
            patch("backend.app.assistant.search_products_by_verified_knowledge", return_value=[]),
            patch("backend.app.assistant.search_product_references", return_value=([], "unavailable")),
            patch("backend.app.assistant.answer_with_gemini", return_value={
                "answer": "Để chọn nước giặt, hãy xem hướng dẫn sử dụng và nhu cầu giặt.",
                "products": [],
            }) as gemini,
        ):
            result = answer_question(Mock(), "Nước giặt nào tốt?")

        self.assertEqual(result["source"], "gemini")
        self.assertEqual(result["products"], [])
        self.assertEqual(result["reference_products"], [])
        self.assertEqual(result["reference_search_status"], "unavailable")
        self.assertIn("không giải thích quy trình nội bộ", gemini.call_args.args[1])
        self.assertNotIn("không xác minh được", gemini.call_args.args[1])

    def test_follow_up_recommendation_is_suppressed_until_user_requests_more(self) -> None:
        with (
            patch("backend.app.assistant.search_products") as search_products_mock,
            patch(
                "backend.app.assistant.answer_with_gemini",
                side_effect=AssertionError("automatic follow-up must not search for products"),
            ),
        ):
            result = answer_question(
                Mock(),
                "Gợi ý sản phẩm phù hợp",
                recommendation_state={
                    "hasRecommended": True,
                    "recommendedProductIds": [8],
                },
            )

        self.assertEqual(result["products"], [])
        self.assertIn("đã gợi ý", result["answer"])
        search_products_mock.assert_not_called()

    def test_additional_product_requests_are_explicit(self) -> None:
        self.assertTrue(_is_explicit_additional_request("Xem thêm sản phẩm"))
        self.assertTrue(_is_explicit_additional_request("So sánh hai sản phẩm"))
        self.assertTrue(_is_explicit_additional_request("Có lựa chọn tương tự không?"))
        self.assertFalse(_is_explicit_additional_request("Cách bảo quản sản phẩm này?"))
        resolved = _resolve_follow_up(
            "Xem thêm",
            [{"role": "user", "content": "Tìm sữa Milo"}],
            detect_intent("Xem thêm"),
        )
        self.assertEqual(resolved.keyword, "sua milo")


class ProductQueryTests(unittest.TestCase):
    def test_vietnamese_classifiers_and_synonyms_match_catalog_names(self) -> None:
        pork = {
            "TenSP": "Thịt heo ba chỉ",
            "DanhMuc": "Thịt và thủy sản",
        }
        orange = {"TenSP": "Cam vàng", "DanhMuc": "Trái cây"}
        soft_drink = {"TenSP": "Coca-Cola", "DanhMuc": "Nước giải khát"}

        self.assertGreater(_product_relevance(pork, "thịt lợn")[0], 0)
        self.assertGreater(_product_relevance(orange, "quả cam")[0], 0)
        self.assertGreater(_product_relevance(soft_drink, "nước ngọt")[0], 0)

    def test_batch_product_lookup_uses_one_query_and_preserves_requested_order(self) -> None:
        db = Mock()
        db.execute.return_value.mappings.return_value.all.return_value = [
            {"MaSP": 2, "TenSP": "Sản phẩm 2"},
            {"MaSP": 1, "TenSP": "Sản phẩm 1"},
        ]

        products = get_products_by_ids(db, [1, 2, 1, 0, True])

        self.assertEqual([product["MaSP"] for product in products], [1, 2])
        db.execute.assert_called_once()
        query, params = db.execute.call_args.args
        self.assertIn("sp.MaSP IN (:product_id_0, :product_id_1)", str(query))
        self.assertEqual(params, {"product_id_0": 1, "product_id_1": 2})

    def test_exact_milk_search_excludes_other_products_in_dairy_category(self) -> None:
        milk = {
            "MaSP": 2,
            "TenSP": "Sữa tươi Vinamilk 1L",
            "DanhMuc": "Sữa và chế phẩm",
            "ThuongHieu": "Vinamilk",
            "MoTa": "",
        }
        butter = {
            "MaSP": 9,
            "TenSP": "Bơ lạt Anchor 200g",
            "DanhMuc": "Sữa và chế phẩm",
            "ThuongHieu": "Anchor",
            "MoTa": "",
        }

        self.assertGreater(_product_relevance(milk, "sua")[0], 0)
        self.assertEqual(_product_relevance(butter, "sua")[0], 0)

    def test_generic_chicken_search_does_not_match_eggs(self) -> None:
        chicken = {
            "TenSP": "Cánh gà CP",
            "DanhMuc": "Thịt và thủy sản",
        }
        egg = {
            "TenSP": "Trứng gà hộp 10 quả",
            "DanhMuc": "Thịt và thủy sản",
        }
        self.assertGreater(_product_relevance(chicken, "ga")[0], 0)
        self.assertEqual(_product_relevance(egg, "ga")[0], 0)

    def test_generic_milk_search_excludes_products_that_only_contain_milk(self) -> None:
        milk = {"TenSP": "Sữa tươi Vinamilk", "DanhMuc": "Sữa và chế phẩm"}
        bakery = {"TenSP": "Bánh quy sữa Cosy", "DanhMuc": "Bánh kẹo"}
        self.assertGreater(_product_relevance(milk, "sua")[0], 0)
        self.assertEqual(_product_relevance(bakery, "sua")[0], 0)

    def test_sugar_negation_excludes_explicitly_sweetened_products(self) -> None:
        query = "sua khong duong"
        sugar_free = {
            "MaSP": 2,
            "TenSP": "Sữa tươi Vinamilk không đường 1L",
            "ThuongHieu": "Vinamilk",
            "DanhMuc": "Sữa và chế phẩm",
            "MoTa": "",
        }
        sweetened = {
            "MaSP": 1,
            "TenSP": "Sữa tươi Vinamilk có đường 1L",
            "ThuongHieu": "Vinamilk",
            "DanhMuc": "Sữa và chế phẩm",
            "MoTa": "",
        }
        unspecified = {
            "MaSP": 8,
            "TenSP": "Sữa cacao Milo 180ml",
            "ThuongHieu": "Milo",
            "DanhMuc": "Sữa và chế phẩm",
            "MoTa": "Thức uống dinh dưỡng hương cacao.",
        }

        self.assertGreater(_product_relevance(sugar_free, query)[0], 0)
        self.assertEqual(_product_relevance(sweetened, query)[0], 0)
        self.assertEqual(_product_relevance(unspecified, query)[0], 0)

    def test_product_search_recommendations_return_up_to_five(self) -> None:
        products = [
            {
                "MaSP": product_id,
                "TenSP": f"Sữa Milo {product_id}",
                "DanhMuc": "Sữa và chế phẩm",
                "GiaBan": Decimal("10000"),
                "SoLuongTon": 4,
            }
            for product_id in range(1, 6)
        ]
        with (
            patch("backend.app.assistant.gemini_api_manager.is_configured", return_value=True),
            patch("backend.app.assistant.search_products", return_value=products) as search,
        ):
            result = answer_question(Mock(), "Tìm sữa Milo")

        self.assertEqual(search.call_args.kwargs["limit"], 5)
        self.assertEqual(search.call_args.kwargs["sort_by"], "relevance")
        self.assertEqual(len(result["products"]), 5)

    def test_specific_availability_search_ranks_matching_product_by_relevance(self) -> None:
        products = [
            {"MaSP": 1, "TenSP": "Sữa tươi Vinamilk có đường 1L", "SoLuongTon": 50},
            {"MaSP": 2, "TenSP": "Sữa tươi Vinamilk không đường 1L", "SoLuongTon": 45},
            {"MaSP": 9, "TenSP": "Sữa chua Vinamilk có đường", "SoLuongTon": 100},
        ]
        with (
            patch("backend.app.assistant.gemini_api_manager.is_configured", return_value=True),
            patch("backend.app.assistant.search_products", return_value=products) as search,
        ):
            result = answer_question(
                Mock(),
                "Còn hàng sữa tươi Vinamilk có đường 1L không?",
            )

        self.assertEqual(search.call_args.kwargs["sort_by"], "relevance")
        self.assertEqual(result["products"][0]["MaSP"], 1)

    def test_availability_search_includes_exact_matches_even_when_out_of_stock(self) -> None:
        unavailable = {
            "MaSP": 89,
            "TenSP": "Cánh gà",
            "DanhMuc": "Thịt và thủy sản",
            "GiaBan": Decimal("98000"),
            "SoLuongTon": 0,
        }
        with (
            patch("backend.app.assistant.gemini_api_manager.is_configured", return_value=False),
            patch("backend.app.assistant.answer_with_gemini", return_value=None),
            patch("backend.app.assistant.search_products", return_value=[unavailable]) as search,
        ):
            result = answer_question(Mock(), "Có cánh gà không?")

        self.assertFalse(search.call_args.kwargs["in_stock_only"])
        self.assertEqual(result["products"], [unavailable])
        self.assertIn("hết hàng", result["answer"])

    def test_specific_product_price_lookup_returns_only_top_relevant_match(self) -> None:
        products = [
            {
                "MaSP": 1,
                "TenSP": "Sữa tươi Vinamilk có đường 1L",
                "GiaBan": 36000,
                "SoLuongTon": 50,
            },
            {
                "MaSP": 2,
                "TenSP": "Sữa tươi Vinamilk không đường 1L",
                "GiaBan": 35000,
                "SoLuongTon": 45,
            },
            {
                "MaSP": 9,
                "TenSP": "Sữa chua Vinamilk có đường",
                "GiaBan": 12000,
                "SoLuongTon": 100,
            },
        ]
        with (
            patch("backend.app.assistant.gemini_api_manager.is_configured", return_value=True),
            patch("backend.app.assistant.search_products", return_value=products) as search,
        ):
            result = answer_question(
                Mock(),
                "Giá sữa tươi Vinamilk có đường 1L bao nhiêu?",
            )

        self.assertEqual(search.call_args.kwargs["sort_by"], "relevance")
        self.assertEqual(search.call_args.kwargs["limit"], 1)
        self.assertEqual(result["products"][0]["MaSP"], 1)

    def test_query_uses_parameters_and_safe_sort(self) -> None:
        db = Mock()
        db.execute.return_value.fetchall.return_value = []

        self.assertEqual(
            search_products(
                db,
                keyword="sua",
                category="milk",
                brand="Vinamilk",
                max_price=Decimal("100000"),
                in_stock_only=True,
                out_of_stock_only=False,
                sort_by="price",
                descending=True,
            ),
            [],
        )
        query, params = db.execute.call_args.args
        query_text = str(query)
        self.assertIn("ORDER BY sp.MaSP ASC", query_text)
        self.assertIn("Vietnamese_CI_AI", query_text)
        self.assertIn("sp.SoLuongTon > 0", query_text)
        self.assertIn("sp.GiaBan <= :max_price", query_text)
        self.assertEqual(params["max_price"], Decimal("100000"))
        self.assertNotIn("100000", query_text)

    def test_multiple_brand_and_out_of_stock_filters_use_bound_parameters(self) -> None:
        db = Mock()
        db.execute.return_value.fetchall.return_value = []

        search_products(
            db,
            brand=["Vinamilk", "TH true MILK"],
            out_of_stock_only=True,
        )

        query, params = db.execute.call_args.args
        query_text = str(query)
        self.assertIn("sp.SoLuongTon = 0", query_text)
        self.assertIn("sp.ThuongHieu COLLATE Vietnamese_CI_AI LIKE :brand_0", query_text)
        self.assertIn("sp.ThuongHieu COLLATE Vietnamese_CI_AI LIKE :brand_1", query_text)
        self.assertEqual(params["brand_0"], "%Vinamilk%")
        self.assertEqual(params["brand_1"], "%TH true MILK%")

    def test_statistics_and_low_stock_use_bound_parameters(self) -> None:
        db = Mock()
        db.execute.return_value.mappings.return_value.one.return_value = {
            "total_products": 8,
            "in_stock_products": 6,
            "out_of_stock_products": 2,
        }
        db.execute.return_value.fetchall.return_value = []

        stats = get_product_statistics(db, category="Sữa")
        query, params = db.execute.call_args.args
        self.assertEqual(stats["total_products"], 8)
        self.assertIn("dm.TenDM COLLATE Vietnamese_CI_AI LIKE :category", str(query))
        self.assertEqual(params, {"category": "%Sữa%"})

        self.assertEqual(get_low_stock_products(db, threshold=4), [])
        query, params = db.execute.call_args.args
        self.assertIn("sp.SoLuongTon BETWEEN 1 AND :threshold", str(query))
        self.assertEqual(params["threshold"], 4)

    def test_tool_dispatch_rejects_untrusted_sort_and_unknown_tool(self) -> None:
        db = Mock()
        self.assertIn("error", _dispatch_tool(db, "search_products", {"sort_by": "MaSP DESC"}))
        self.assertIn("error", _dispatch_tool(db, "run_sql", {"query": "DELETE"}))
        db.execute.assert_not_called()

    def test_gemini_product_search_tool_obeys_recommendation_result_limit(self) -> None:
        products = [{"MaSP": product_id} for product_id in range(1, 6)]
        db = Mock()
        with patch(
            "backend.app.gemini_service.search_products",
            return_value=products,
        ) as search:
            result = _dispatch_tool(
                db,
                "search_products",
                {"keyword": "sua", "limit": 20},
                max_search_results=5,
                excluded_product_ids={1},
            )

        self.assertEqual(search.call_args.kwargs["limit"], 5)
        self.assertEqual([item["MaSP"] for item in result["products"]], [2, 3, 4, 5])


class GeminiToolCallingTests(unittest.TestCase):
    def test_general_comparison_is_not_routed_to_product_search(self) -> None:
        question = "Giải thích sự khác nhau giữa RAM và SSD."
        with (
            patch("backend.app.assistant.answer_with_gemini", return_value=None),
            patch(
                "backend.app.assistant.gemini_api_manager.is_configured",
                return_value=False,
            ),
            patch("backend.app.assistant.search_products") as search_products,
        ):
            result = answer_question(Mock(), question)

        self.assertEqual(result["intent"], "general")
        self.assertEqual(result["products"], [])
        self.assertIn("GEMINI_API_KEY", result["answer"])
        search_products.assert_not_called()

    def test_recipe_question_is_not_routed_to_general_chat(self) -> None:
        expected = {
            "answer": "Có thể nấu sườn non rim mặn ngọt.",
            "products": [],
            "recipes": [],
        }
        with (
            patch(
                "backend.app.assistant.build_recipe_consultation",
                return_value=expected,
            ) as recipe_consultation,
            patch(
                "backend.app.assistant.answer_with_gemini",
                side_effect=AssertionError("recipe question must not use general chat"),
            ),
        ):
            result = answer_question(Mock(), "Sườn làm món gì?")

        self.assertEqual(result, expected)
        recipe_consultation.assert_called_once()

    def test_simple_search_uses_verified_sql_products_without_gemini(self) -> None:
        product = {
            "MaSP": 8,
            "TenSP": "Sữa cacao Milo 180ml",
            "DanhMuc": "Sữa và chế phẩm",
            "GiaBan": Decimal("10000"),
            "SoLuongTon": 7,
            "DonViTinh": "Hộp",
        }
        with (
            patch("backend.app.assistant.gemini_api_manager.is_configured", return_value=True),
            patch("backend.app.assistant.search_products", return_value=[product]),
            patch(
                "backend.app.assistant.answer_with_gemini",
                side_effect=AssertionError("simple product search should not call Gemini"),
            ),
        ):
            result = answer_question(Mock(), "Tìm sữa Milo")

        self.assertEqual(result["source"], "sql")
        self.assertEqual(result["products"], [product])
        self.assertIn("Milo", result["answer"])

    def test_general_food_taste_uses_gemini_without_catalog_search(self) -> None:
        with (
            patch(
                "backend.app.assistant.answer_with_gemini",
                return_value={
                    "answer": "Cam thường có vị ngọt hoặc chua ngọt tùy giống và độ chín.",
                    "products": [],
                    "source": "gemini",
                },
            ) as gemini,
            patch("backend.app.assistant.search_products") as search,
        ):
            result = answer_question(Mock(), "Cam chua hay ngọt?")

        self.assertEqual(result["source"], "gemini")
        self.assertEqual(result["intent"], "food_taste")
        self.assertIn("Cam thường", result["answer"])
        self.assertEqual(result["products"], [])
        self.assertEqual(gemini.call_args.kwargs["intent"], "general")
        self.assertIsNone(gemini.call_args.kwargs["verified_products"])
        search.assert_not_called()

    def test_general_food_storage_ignores_catalog_rag_and_old_product_history(self) -> None:
        history = [
            {"role": "user", "content": "Tìm sữa Milo"},
            {"role": "assistant", "content": "Tệp dữ liệu được cung cấp ghi một hướng dẫn riêng."},
        ]
        with (
            patch(
                "backend.app.assistant.answer_with_gemini",
                return_value={"answer": "Bảo quản thịt sống trong hộp kín.", "products": []},
            ) as gemini,
            patch("backend.app.assistant.search_products") as search,
            patch("backend.app.assistant.get_products_by_ids") as get_recent,
        ):
            result = answer_question(
                Mock(),
                "Thịt bò bảo quản như nào?",
                history=history,
                recent_product_ids=[8],
            )

        self.assertEqual(result["intent"], "food_storage")
        self.assertEqual(result["source"], "gemini")
        self.assertEqual(result["products"], [])
        self.assertIsNone(gemini.call_args.args[2])
        self.assertIsNone(gemini.call_args.kwargs["verified_products"])
        self.assertEqual(gemini.call_args.kwargs["intent"], "general")
        self.assertEqual(gemini.call_args.kwargs["food_knowledge_kind"], "food_storage")
        search.assert_not_called()
        get_recent.assert_not_called()

    def test_product_specific_storage_uses_only_the_matching_verified_product(self) -> None:
        stale_milk = {
            "MaSP": 6,
            "TenSP": "Sữa Vinamilk không đường",
            "ThuongHieu": "Vinamilk",
            "DanhMuc": "Sữa",
        }
        beef = {
            "MaSP": 42,
            "TenSP": "Thịt bò CP tươi 300g",
            "ThuongHieu": "CP",
            "DanhMuc": "Thịt và thủy sản",
            "SoLuongTon": 7,
            "product_knowledge": {
                "verified_fields": {
                    "storage_instructions": {"value": "Bảo quản lạnh theo hướng dẫn trên nhãn."}
                }
            },
        }
        with (
            patch("backend.app.assistant.get_products_by_ids", return_value=[stale_milk]),
            patch("backend.app.assistant.search_products", return_value=[beef]) as search,
            patch("backend.app.assistant.answer_with_gemini", return_value={
                "answer": "Thông tin bảo quản của sản phẩm CP.", "products": [beef]
            }) as gemini,
        ):
            result = answer_question(
                Mock(),
                "Sản phẩm thịt bò CP bảo quản thế nào?",
                recent_product_ids=[6],
            )

        self.assertEqual(result["intent"], "product_information")
        self.assertEqual(gemini.call_args.kwargs["verified_products"], [beef])
        self.assertEqual(gemini.call_args.kwargs["intent"], "product_information")
        self.assertEqual(search.call_count, 1)

    def test_unmatched_brand_specific_product_does_not_use_stale_rag_context(self) -> None:
        stale_milk = {"MaSP": 6, "TenSP": "Sữa Vinamilk", "ThuongHieu": "Vinamilk"}
        with (
            patch("backend.app.assistant.get_products_by_ids", return_value=[stale_milk]),
            patch("backend.app.assistant.search_products", return_value=[]),
            patch("backend.app.assistant._reference_search_answer", return_value={
                "answer": "chưa tìm thấy đúng sản phẩm CP trên nguồn xác minh.",
                "products": [],
                "intent": "product_information",
                "source": "internet",
            }),
            patch("backend.app.assistant.answer_with_gemini") as gemini,
        ):
            result = answer_question(
                Mock(),
                "Sản phẩm thịt bò CP bảo quản thế nào?",
                recent_product_ids=[6],
            )
        self.assertEqual(result["intent"], "product_information")
        self.assertEqual(result["products"], [])
        self.assertIn("chưa tìm thấy đúng sản phẩm", result["answer"])
        self.assertNotIn("Sữa Vinamilk", result["answer"])
        gemini.assert_called_once()
        self.assertFalse(gemini.call_args.kwargs["enable_tools"])

    def test_generic_milk_attribute_uses_general_knowledge_without_catalog_search(self) -> None:
        with (
            patch("backend.app.assistant.search_products") as search,
            patch(
                "backend.app.assistant.answer_with_gemini",
                return_value={"answer": "Công thức thay đổi theo nhãn hàng.", "products": []},
            ) as gemini,
        ):
            result = answer_question(Mock(), "Thành phần của sữa ít béo?")

        self.assertEqual(result["source"], "gemini")
        self.assertEqual(result["products"], [])
        self.assertIn("thay đổi", result["answer"])
        gemini.assert_called_once()
        self.assertIsNone(gemini.call_args.kwargs["verified_products"])
        self.assertFalse(gemini.call_args.kwargs["enable_tools"])
        self.assertTrue(gemini.call_args.kwargs["general_knowledge_mode"])
        search.assert_not_called()

    def test_product_attribute_follow_up_uses_recent_conversation_context(self) -> None:
        history = [
            {"role": "user", "content": "Sữa nào dành cho người già?"},
            {
                "role": "assistant",
                "content": "Có các nhóm sữa chuyên biệt, sữa ít béo và sữa không thêm đường.",
            },
            {"role": "user", "content": "Thành phần của sữa ít béo?"},
            {
                "role": "assistant",
                "content": "Sữa ít béo thường có protein và lactose; công thức tùy nhãn hàng.",
            },
        ]
        with (
            patch("backend.app.assistant.get_products_by_ids") as get_recent,
            patch("backend.app.assistant.search_products") as search,
            patch(
                "backend.app.assistant.answer_with_gemini",
                return_value={"answer": "Lượng đường phụ thuộc nhãn sản phẩm.", "products": []},
            ) as gemini,
        ):
            result = answer_question(Mock(), "Có bao nhiêu đường?", history=history)

        self.assertEqual(result["source"], "gemini")
        self.assertEqual(result["intent"], "product_information")
        self.assertIn("phụ thuộc", result["answer"])
        self.assertEqual(gemini.call_args.args[2], history)
        self.assertTrue(gemini.call_args.kwargs["general_knowledge_mode"])
        self.assertFalse(gemini.call_args.kwargs["enable_tools"])
        get_recent.assert_not_called()
        search.assert_not_called()

    def test_nonfood_product_attribute_uses_the_previous_product_group(self) -> None:
        history = [
            {"role": "user", "content": "Nước giặt nào tốt?"},
            {
                "role": "assistant",
                "content": "Có thể chọn theo nhu cầu giặt và loại vải; các công thức khác nhau theo hãng.",
            },
        ]
        with (
            patch("backend.app.assistant.search_products") as search,
            patch(
                "backend.app.assistant.answer_with_gemini",
                return_value={"answer": "Độ an toàn phụ thuộc công thức và nhãn sản phẩm.", "products": []},
            ) as gemini,
        ):
            result = answer_question(
                Mock(),
                "Thành phần có an toàn không?",
                history=history,
            )

        self.assertEqual(result["source"], "gemini")
        self.assertEqual(result["intent"], "product_information")
        self.assertIn("Nước giặt nào tốt?", [
            item["content"] for item in gemini.call_args.args[2]
        ])
        self.assertTrue(gemini.call_args.kwargs["general_knowledge_mode"])
        search.assert_not_called()

    def test_ambiguous_attribute_without_group_or_history_can_still_clarify(self) -> None:
        with (
            patch("backend.app.assistant.search_products") as search,
            patch("backend.app.assistant.answer_with_gemini") as gemini,
        ):
            result = answer_question(Mock(), "Thành phần của sản phẩm này là gì?")

        self.assertEqual(result["intent"], "clarification")
        self.assertIn("sản phẩm nào", result["answer"])
        search.assert_not_called()
        gemini.assert_not_called()

    def test_recipe_question_with_shopping_request_returns_combined_intents(self) -> None:
        beef = {"MaSP": 10, "TenSP": "Thịt bò tươi", "DanhMuc": "Thịt và thủy sản"}
        carrot = {"MaSP": 11, "TenSP": "Cà rốt", "DanhMuc": "Rau củ"}
        recipe_response = {
            "answer": "Công thức bò kho tham khảo.",
            "recipes": [{"Ingredients": [
                {"IngredientName": "Thịt bò"},
                {"IngredientName": "Cà rốt"},
            ]}],
            "products": [],
            "intent": "recipe_recommendation",
        }
        with (
            patch("backend.app.assistant.build_recipe_consultation", return_value=recipe_response),
            patch("backend.app.assistant.search_products", side_effect=[[beef], [carrot]]) as search,
            patch(
                "backend.app.assistant._match_catalog_product",
                side_effect=lambda _db, name, candidates, _cache: candidates[0],
            ),
        ):
            result = answer_question(
                Mock(),
                "Tôi muốn nấu bò kho, siêu thị có bán đủ nguyên liệu không?",
            )

        self.assertEqual(result["intent"], "food_recipe")
        self.assertEqual(result["intents"], ["food_recipe", "ingredient_lookup", "product_search"])
        self.assertEqual({product["MaSP"] for product in result["products"]}, {10, 11})
        self.assertEqual(result["shoppingCoverage"]["matched"], 2)
        self.assertEqual(result["shoppingCoverage"]["missing"], [])
        self.assertEqual(result["reference_products"], [])
        self.assertEqual(search.call_count, 2)

    def test_recipe_shopping_response_separates_missing_ingredients(self) -> None:
        catalog_item = {
            "MaSP": 10,
            "TenSP": "Gáº¡o Jasmine",
            "ThuongHieu": "SmartMart",
            "GiaBan": 28000,
            "SoLuongTon": 12,
        }
        response = {
            "recipes": [{"Ingredients": [
                {"IngredientName": "Gáº¡o tẻ", "ProductID": 10, "StoreProductName": "Gáº¡o Jasmine"},
                {"IngredientName": "Bí đỏ"},
                {"IngredientName": "Cà rốt"},
            ]}],
            "products": [catalog_item],
        }
        with (
            patch("backend.app.assistant.search_products", return_value=[]),
            patch("backend.app.assistant._match_catalog_product", return_value=None),
        ):
            result = _recipe_shopping_response(Mock(), response, ())
        self.assertEqual(result["shoppingCoverage"]["matched"], 1)
        self.assertEqual(result["shoppingCoverage"]["total"], 3)
        self.assertEqual(result["shoppingCoverage"]["missing"], ["Bí đỏ", "Cà rốt"])
        self.assertEqual(
            [item["name"] for item in result["reference_products"]],
            ["Bí đỏ", "Cà rốt"],
        )
        self.assertEqual(result["products"], [catalog_item])

    def test_recipe_without_catalog_matches_still_returns_missing_reference_list(self) -> None:
        recipe_response = {
            "answer": "Công thức cháo rau củ tham khảo.",
            "recipes": [{"Ingredients": [
                {"IngredientName": "Bí đỏ"},
                {"IngredientName": "Gạo tẻ"},
            ]}],
            "products": [],
        }
        with (
            patch("backend.app.assistant.build_recipe_consultation", return_value=recipe_response),
            patch("backend.app.assistant.search_products", return_value=[]) as search,
            patch("backend.app.assistant._match_catalog_product", return_value=None),
        ):
            result = answer_question(Mock(), "Cách nấu cháo rau củ?")
        self.assertEqual(result["products"], [])
        self.assertEqual(
            [item["name"] for item in result["reference_products"]],
            ["Bí đỏ", "Gạo tẻ"],
        )
        self.assertEqual(search.call_count, 2)

    def test_recipe_catalog_failure_keeps_generated_recipes_visible(self) -> None:
        recipe_response = {
            "answer": "Full recipe steps.",
            "recipes": [{"Ingredients": [
                {"IngredientName": "Goat meat"},
                {"IngredientName": "Onion"},
            ]}],
            "products": [],
        }
        with (
            patch("backend.app.assistant.build_recipe_consultation", return_value=recipe_response),
            patch(
                "backend.app.assistant._recipe_shopping_response",
                side_effect=RuntimeError("catalog unavailable"),
            ),
        ):
            result = answer_question(Mock(), "I want to cook goat meat")

        self.assertEqual(len(result["recipes"]), 1)
        self.assertEqual(result["recipes"][0], recipe_response["recipes"][0])
        self.assertEqual(
            [item["name"] for item in result["reference_products"]],
            ["Goat meat", "Onion"],
        )
        self.assertFalse(result["shoppingCoverage"]["catalogLookupAvailable"])

    def test_contextual_product_attribute_uses_only_the_referenced_catalog_item(self) -> None:
        milk = {
            "MaSP": 2,
            "TenSP": "Sữa tươi Vinamilk không đường 1L",
            "DanhMuc": "Sữa và chế phẩm từ sữa",
            "GiaBan": Decimal("35000"),
            "SoLuongTon": 45,
            "product_knowledge": {
                "verified_fields": {
                    "nutrition": {"value": {"sugar": "0 g"}}
                }
            },
        }
        history = [
            {"role": "user", "content": "Tìm sữa Vinamilk"},
            {"role": "assistant", "content": "Mình tìm thấy sữa Vinamilk."},
        ]
        with (
            patch("backend.app.assistant.get_products_by_ids", return_value=[milk]),
            patch(
                "backend.app.assistant.answer_with_gemini",
                return_value={
                    "answer": "Dữ liệu đã xác minh ghi nhận sản phẩm không đường.",
                    "products": [milk],
                    "intent": "product_information",
                    "source": "gemini",
                },
            ) as gemini,
            patch("backend.app.assistant.search_products") as search,
        ):
            result = answer_question(
                Mock(),
                "Sữa này có đường không?",
                history=history,
                recent_product_ids=[2],
            )

        self.assertEqual(result["intent"], "product_information")
        self.assertEqual(result["products"], [])
        self.assertEqual(gemini.call_args.kwargs["verified_products"], [milk])
        search.assert_not_called()

    def test_product_search_uses_sql_without_calling_gemini(self) -> None:
        product = {
            "MaSP": 8,
            "TenSP": "Sữa cacao Milo 180ml",
            "DanhMuc": "Sữa và chế phẩm",
            "GiaBan": Decimal("10000"),
            "SoLuongTon": 7,
            "DonViTinh": "Hộp",
        }
        with (
            patch(
                "backend.app.assistant.answer_with_gemini",
                side_effect=AssertionError("product catalog answers must stay SQL-grounded"),
            ) as gemini,
            patch("backend.app.assistant.search_products", return_value=[product]),
            patch(
                "backend.app.assistant.gemini_api_manager.is_configured",
                return_value=False,
            ),
        ):
            result = answer_question(Mock(), "Tìm sữa Milo")

        self.assertEqual(result["source"], "sql")
        self.assertEqual(result["products"], [product])
        self.assertNotIn("Gemini", result["answer"])
        gemini.assert_not_called()

    def test_gemini_receives_only_verified_product_fields_and_intent(self) -> None:
        db = Mock()
        client = Mock()
        client.models.generate_content.return_value = SimpleNamespace(
            candidates=[],
            text="Sữa Milo đang có hàng.",
        )
        product = {
            "MaSP": 8,
            "TenSP": "Sữa cacao Milo 180ml",
            "DanhMuc": "Sữa và chế phẩm",
            "GiaBan": Decimal("10000"),
            "SoLuongTon": 7,
            "GiaNhap": Decimal("8000"),
            "HanSuDung": "2027-01-01",
            "HinhAnh": b"private-image-data",
        }

        with (
            patch.object(settings, "gemini_model", "gemini-test"),
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                return_value=client.models.generate_content.return_value,
            ) as generate_content,
            patch(
                "backend.app.gemini_service.enrich_products_with_knowledge",
                side_effect=lambda _db, items: items,
            ),
        ):
            result = answer_with_gemini(
                db,
                "Có thể chế biến món gì?",
                verified_products=[product],
                intent="recommendation",
            )

        self.assertEqual(result["source"], "gemini")
        context = generate_content.call_args.kwargs["contents"][0]
        context_text = context.parts[0].text
        self.assertIn("Ý ĐỊNH ĐÃ PHÂN TÍCH: recommendation", context_text)
        self.assertIn("Sữa cacao Milo 180ml", context_text)
        self.assertIn("10000", context_text)
        self.assertNotIn("GiaNhap", context_text)
        self.assertNotIn("HanSuDung", context_text)
        self.assertNotIn("private-image-data", context_text)

    def test_gemini_function_call_returns_database_statistics(self) -> None:
        db = Mock()
        db.execute.return_value.mappings.return_value.one.return_value = {
            "total_products": 8,
            "in_stock_products": 6,
            "out_of_stock_products": 2,
        }
        model_content = types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="get_product_statistics",
                        args={},
                    )
                )
            ],
        )
        final_content = types.Content(
            role="model",
            parts=[types.Part.from_text(text="SmartMart có 8 sản phẩm đang hoạt động.")],
        )
        client = Mock()
        client.models.generate_content.side_effect = [
            SimpleNamespace(candidates=[SimpleNamespace(content=model_content)], text=None),
            SimpleNamespace(
                candidates=[SimpleNamespace(content=final_content)],
                text="SmartMart có 8 sản phẩm đang hoạt động.",
            ),
        ]

        with (
            patch.object(settings, "gemini_model", "gemini-test"),
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                side_effect=[
                    SimpleNamespace(candidates=[SimpleNamespace(content=model_content)], text=None),
                    SimpleNamespace(
                        candidates=[SimpleNamespace(content=final_content)],
                        text="SmartMart có 8 sản phẩm đang hoạt động.",
                    ),
                ],
            ) as generate_content,
        ):
            result = answer_with_gemini(db, "SmartMart có bao nhiêu sản phẩm?")

        self.assertEqual(result["statistics"]["total_products"], 8)
        self.assertEqual(result["source"], "gemini")
        self.assertEqual(generate_content.call_count, 2)
        tool_content = generate_content.call_args.kwargs["contents"][-1]
        self.assertEqual(tool_content.role, "user")

    def test_short_follow_up_reuses_previous_category(self) -> None:
        intent = _resolve_follow_up(
            "Loại nào rẻ nhất?",
            [{"role": "user", "content": "Có những loại sữa nào?"}],
            detect_intent("Loại nào rẻ nhất?"),
        )
        self.assertEqual(intent.kind, "price")
        self.assertEqual(intent.category, "milk")

    def test_stock_follow_up_uses_current_sql_product_values(self) -> None:
        product = {
            "MaSP": 8,
            "TenSP": "Sữa cacao Milo 180ml",
            "DanhMuc": "Sữa và chế phẩm",
            "MoTa": "Sữa cacao.",
            "ThuongHieu": "Milo",
            "Anh": "Images/Products/sua-milo.jpg",
            "DonViTinh": "Hộp",
            "GiaBan": Decimal("10000"),
            "SoLuongTon": 7,
            "HanSuDung": None,
        }
        with (
            patch("backend.app.assistant.get_products_by_ids", return_value=[product]),
            patch("backend.app.assistant.answer_with_gemini", side_effect=AssertionError("must use SQL context")),
        ):
            result = answer_question(
                Mock(),
                "Còn hàng không?",
                recent_product_ids=[8],
            )
        self.assertEqual(result["source"], "sql")
        self.assertEqual(result["products"], [product])
        self.assertIn("còn 7 Hộp", result["answer"])

    def test_price_follow_up_uses_the_referenced_recent_product_from_sql(self) -> None:
        products = [
            {
                "MaSP": 8,
                "TenSP": "Sữa cacao Milo 180ml",
                "DanhMuc": "Sữa và chế phẩm",
                "GiaBan": Decimal("9000"),
                "SoLuongTon": 7,
                "DonViTinh": "Hộp",
            },
            {
                "MaSP": 2,
                "TenSP": "Sữa tươi không đường 1L",
                "DanhMuc": "Sữa và chế phẩm",
                "GiaBan": Decimal("35000"),
                "SoLuongTon": 4,
                "DonViTinh": "Hộp",
            },
        ]
        products_by_id = {item["MaSP"]: item for item in products}
        with (
            patch(
                "backend.app.assistant.get_products_by_ids",
                side_effect=lambda _db, product_ids: [
                    products_by_id[product_id]
                    for product_id in product_ids
                    if product_id in products_by_id
                ],
            ),
            patch(
                "backend.app.assistant.answer_with_gemini",
                side_effect=AssertionError("price follow-up must use SQL"),
            ),
        ):
            result = answer_question(
                Mock(),
                "Loại đầu tiên bao nhiêu tiền?",
                recent_product_ids=[8, 2],
            )

        self.assertEqual(result["source"], "sql")
        self.assertEqual(result["products"], [products[0]])
        self.assertIn("9.000 đồng", result["answer"])

    def test_recipe_follow_up_uses_live_recent_product(self) -> None:
        product = {
            "MaSP": 8,
            "TenSP": "Sữa cacao Milo 180ml",
            "DanhMuc": "Sữa và chế phẩm",
            "GiaBan": Decimal("10000"),
            "SoLuongTon": 7,
            "DonViTinh": "Hộp",
        }
        with (
            patch("backend.app.assistant.get_products_by_ids", return_value=[product]),
            patch(
                "backend.app.assistant.build_recipe_consultation",
                return_value={
                    "answer": "Có thể dùng sữa trong món ăn.",
                    "products": [product],
                    "recipes": [],
                },
            ) as recipe_lookup,
        ):
            result = answer_question(
                Mock(),
                "Có thể chế biến món gì?",
                history=[{"role": "user", "content": "Tìm sữa Milo"}],
                recent_product_ids=[8],
            )

        self.assertEqual(result["products"], [product])
        self.assertEqual(
            recipe_lookup.call_args.args[2],
            [product],
        )

    def test_cheaper_follow_up_filters_below_recent_sql_products(self) -> None:
        recent_products = [
            {
                "MaSP": 106,
                "TenSP": "Bánh bông lan Solite",
                "DanhMuc": "Bánh kẹo",
                "GiaBan": Decimal("20000"),
                "SoLuongTon": 5,
                "DonViTinh": "Gói",
            }
        ]
        alternatives = [{"MaSP": 101, "TenSP": "Bánh quy Danisa", "GiaBan": Decimal("15000")}]
        with (
            patch("backend.app.assistant.get_products_by_ids", return_value=recent_products),
            patch("backend.app.assistant.search_products", return_value=alternatives) as search,
            patch("backend.app.assistant.answer_with_gemini", side_effect=AssertionError("must use SQL context")),
        ):
            result = answer_question(Mock(), "Có loại nào rẻ hơn không?", recent_product_ids=[106])
        self.assertEqual(result["products"], alternatives)
        self.assertEqual(search.call_args.kwargs["category"], "Bánh kẹo")
        self.assertEqual(search.call_args.kwargs["max_price"], Decimal("19999.99"))


if __name__ == "__main__":
    unittest.main()
