from __future__ import annotations

import json
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.assistant import detect_intent
from backend.app.product_images import resolve_recipe_ingredient_image_path
from backend.app.config import settings
from backend.app.recipe_service import (
    ClassificationItem,
    CookingAssistantResponse,
    GeminiRecipeGenerator,
    RecipeDraft,
    RecipeIngredientDraft,
    RecipeProviderError,
    RecipeStepDraft,
    _ingredient_matches_product,
    _ingredient_image_url,
    _match_catalog_product,
    _generated_recipe_payload,
    _recipe_contract_fields,
    _requested_recipe_name,
    _stored_recipe_ingredient_payload,
    _cooking_request_mode,
    _force_safe_classification,

    build_recipe_consultation,
    extract_recipe_ingredient_queries,
    extract_recipe_product_query,
    find_database_recipes,
    get_product_recipes,
    is_recipe_question,
    recipe_product_candidates,
)
from backend.app.gemini_client_manager import GeminiManagerError


class RecipeIntentTests(unittest.TestCase):
    def test_circuit_open_is_retryable_and_does_not_repeat_on_fallback_model(self) -> None:
        with (
            patch("backend.app.recipe_service.gemini_api_manager.is_configured", return_value=True),
            patch(
                "backend.app.recipe_service.gemini_api_manager.generate_content",
                side_effect=GeminiManagerError(
                    "circuit_open",
                    retry_after_seconds=30,
                    http_status=None,
                ),
            ),
        ):
            generator = GeminiRecipeGenerator()
            with self.assertRaises(RecipeProviderError) as caught:
                generator._generate("recipe prompt", CookingAssistantResponse)

        self.assertEqual(caught.exception.code, "provider_circuit_open")
        self.assertTrue(caught.exception.retryable)
        self.assertIn("retry_after_seconds=30.0", caught.exception.diagnostic)

        retry_generator = GeminiRecipeGenerator(client=Mock())
        with patch.object(
            retry_generator,
            "_generate",
            side_effect=RecipeProviderError(
                "circuit open", code="provider_circuit_open", retryable=True
            ),
        ) as generate:
            with self.assertRaises(RecipeProviderError):
                retry_generator.answer_cooking_question("Gà làm món gì ngon?")
        generate.assert_called_once()

    def test_dish_group_prompts_show_options_before_full_recipes(self) -> None:
        for question in (
            "Tôi muốn ăn lẩu",
            "Tôi muốn ăn canh",
            "Tôi muốn ăn súp",
            "Tôi muốn ăn cháo",
            "Tôi muốn ăn món chiên",
            "Tôi muốn ăn món chay",
        ):
            with self.subTest(question=question):
                self.assertTrue(is_recipe_question(question))
                self.assertEqual(_cooking_request_mode(question, None), "suggestions")
                self.assertEqual(detect_intent(question).kind, "recipe_suggestion")

        self.assertEqual(
            _cooking_request_mode("Tôi muốn nấu súp bí đỏ", None),
            "instructions",
        )

    def test_curated_ingredient_images_cover_the_requested_food_groups(self) -> None:
        expected = {
            "Cánh gà": "canh-ga.jpg",
            "Thịt bò": "bo-than.jpg",
            "Thịt heo": "thit-nac-vai.jpg",
            "Sườn heo": "suon-non.jpg",
            "Cá": "ca-basa.jpg",
            "Tôm": "tom-the.jpg",
            "Mực": "muc-ong.jpg",
            "Trứng gà": "trung-ga.jpg",
            "Rau muống": "rau-muong.jpg",
        }
        for ingredient, filename in expected.items():
            with self.subTest(ingredient=ingredient):
                image_path = resolve_recipe_ingredient_image_path(ingredient)
                self.assertIsNotNone(image_path)
                self.assertEqual(image_path.name, filename)

    def test_database_contract_selects_food_over_large_seasoning_quantity(self) -> None:
        recipe = _recipe_contract_fields({
            "RecipeName": "Cánh gà chiên nước mắm",
            "Ingredients": [
                {"IngredientName": "Nước mắm", "Quantity": 3000, "Unit": "ml", "IsPrimary": True},
                {"IngredientName": "Cánh gà", "Quantity": 500, "Unit": "g", "IsPrimary": False},
                {"IngredientName": "Tỏi", "Quantity": 2, "Unit": "củ", "IsPrimary": False},
            ],
        })
        self.assertEqual(recipe["PrimaryIngredientName"], "Cánh gà")
        self.assertIn("/api/recipe-ingredient-image?name=", recipe["PrimaryIngredientImageURL"])
        self.assertEqual(recipe["ImageURL"], recipe["PrimaryIngredientImageURL"])
        self.assertTrue(recipe["ImageIsIngredientReference"])
        self.assertEqual(recipe["ImageGenerationStatus"], "not_generated")
        self.assertTrue(recipe["Ingredients"][1]["IsPrimary"])
        self.assertFalse(recipe["Ingredients"][0]["IsPrimary"])

    def test_explicit_primary_ingredient_field_takes_precedence(self) -> None:
        recipe = _recipe_contract_fields({
            "RecipeName": "Trứng sốt cà chua",
            "mainIngredient": "Cà chua",
            "Ingredients": [
                {"IngredientName": "Trứng gà", "IsPrimary": True},
                {"IngredientName": "Cà chua", "IsPrimary": False},
            ],
        })
        self.assertEqual(recipe["PrimaryIngredientName"], "Cà chua")
        self.assertIn("/api/recipe-ingredient-image?name=", recipe["ImageURL"])
        self.assertTrue(recipe["Ingredients"][1]["IsPrimary"])

    def test_generated_recipe_survives_catalog_search_failure(self) -> None:
        recipe = _sample_recipe("Goat stew")
        with patch(
            "backend.app.recipe_service.search_products",
            side_effect=RuntimeError("catalog unavailable"),
        ):
            payload, matched = _generated_recipe_payload(Mock(), recipe, [], {})

        self.assertEqual(payload["RecipeName"], "Goat stew")
        self.assertEqual(matched, [])
        self.assertTrue(payload["Instructions"])
        self.assertTrue(all(item["ProductID"] is None for item in payload["Ingredients"]))

    def test_generated_recipe_uses_main_ingredient_image_without_image_generation(self) -> None:
        recipe = _sample_recipe("Cánh gà chiên nước mắm")
        recipe.ingredients = [
            RecipeIngredientDraft(
                ingredient_name="Nước mắm", quantity=Decimal("3000"), unit="ml", is_primary=True
            ),
            RecipeIngredientDraft(
                ingredient_name="Cánh gà", quantity=Decimal("500"), unit="g"
            ),
            RecipeIngredientDraft(
                ingredient_name="Tỏi", quantity=Decimal("2"), unit="củ"
            ),
        ]
        with patch("backend.app.recipe_service.search_products", return_value=[]):
            payload, matched = _generated_recipe_payload(Mock(), recipe, [], {})
        self.assertEqual(matched, [])
        self.assertEqual(payload["PrimaryIngredientName"], "Cánh gà")
        self.assertEqual(payload["ImageURL"], payload["PrimaryIngredientImageURL"])
        self.assertIn("/api/recipe-ingredient-image?name=", payload["ImageURL"])
        self.assertNotIn("/api/recipes/images/", payload["ImageURL"])

    def test_generated_recipe_image_matrix_uses_the_food_ingredient(self) -> None:
        cases = [
            ("Cánh gà chiên nước mắm", "Cánh gà", "canh-ga.jpg"),
            ("Cánh gà kho gừng", "Cánh gà", "canh-ga.jpg"),
            ("Bò kho", "Thịt bò", "bo-than.jpg"),
            ("Bò lúc lắc", "Thịt bò", "bo-than.jpg"),
            ("Thịt heo kho tàu", "Thịt heo", "thit-nac-vai.jpg"),
            ("Sườn xào chua ngọt", "Sườn heo", "suon-non.jpg"),
            ("Cá kho tộ", "Cá basa", "ca-basa.jpg"),
            ("Canh chua cá", "Cá basa", "ca-basa.jpg"),
            ("Tôm rang me", "Tôm", "tom-the.jpg"),
            ("Mực xào cần tây", "Mực", "muc-ong.jpg"),
            ("Trứng sốt cà chua", "Trứng gà", "trung-ga.jpg"),
            ("Rau muống xào tỏi", "Rau muống", "rau-muong.jpg"),
        ]
        for recipe_name, main_name, expected_image in cases:
            with self.subTest(recipe=recipe_name), patch(
                "backend.app.recipe_service.search_products", return_value=[]
            ):
                recipe = _sample_recipe(recipe_name)
                recipe.ingredients = [
                    RecipeIngredientDraft(
                        ingredient_name=main_name,
                        quantity=Decimal("500"),
                        unit="g",
                        is_primary=False,
                        role="main_protein",
                    ),
                    RecipeIngredientDraft(
                        ingredient_name="Nước mắm",
                        quantity=Decimal("3000"),
                        unit="ml",
                        is_primary=True,
                        role="seasoning",
                    ),
                    RecipeIngredientDraft(
                        ingredient_name="Tỏi",
                        quantity=Decimal("2"),
                        unit="củ",
                        role="seasoning",
                    ),
                ]
                payload, _ = _generated_recipe_payload(Mock(), recipe, [], {})
            self.assertEqual(payload["PrimaryIngredientName"], main_name)
            self.assertTrue(payload["ImageURL"].startswith("/api/recipe-ingredient-image?"))
            self.assertEqual(
                resolve_recipe_ingredient_image_path(main_name).name,
                expected_image,
            )
            self.assertNotIn("/api/recipes/images/", payload["ImageURL"])

            saved_payload = _recipe_contract_fields({
                "RecipeName": recipe_name,
                "SourceType": "database",
                "Ingredients": [
                    {"IngredientName": main_name, "Quantity": 500, "Unit": "g"},
                    {"IngredientName": "Nước mắm", "Quantity": 3000, "Unit": "ml", "IsPrimary": True},
                    {"IngredientName": "Tỏi", "Quantity": 2, "Unit": "củ"},
                ],
            })
            self.assertEqual(saved_payload["PrimaryIngredientName"], main_name)
            self.assertEqual(
                resolve_recipe_ingredient_image_path(main_name).name,
                expected_image,
            )
            self.assertEqual(saved_payload["sourceType"], "database")

    def test_valid_catalog_image_is_preferred_over_library_fallback(self) -> None:
        image_url = _ingredient_image_url({
            "ProductID": 24,
            "IngredientName": "Cánh gà",
            "ProductImageReference": "Images/Products/canh-ga.jpg",
        })
        self.assertEqual(image_url, "/api/products/24/image")

    def test_catalog_matcher_covers_six_recipe_families_without_cross_protein_matches(self) -> None:
        cases = [
            ("Thịt ba chỉ", "Thịt heo ba chỉ", "Thịt bò ba chỉ", "Thịt và thủy sản"),
            ("Thịt bò thăn", "Thịt bò thăn", "Thịt heo thăn", "Thịt và thủy sản"),
            ("Cánh gà", "Cánh gà CP", "Trứng gà Ba Huân", "Thịt và thủy sản"),
            ("Cá basa", "Cá basa", "Thịt bò basa", "Thịt và thủy sản"),
            ("Rau muống", "Rau muống", "Rau cải", "Rau củ"),
            ("Đậu phụ", "Đậu phụ", "Thịt heo", "Thực phẩm khô"),
        ]
        for ingredient, exact_name, unrelated_name, category in cases:
            with self.subTest(ingredient=ingredient):
                exact = {"MaSP": 1, "TenSP": exact_name, "DanhMuc": category}
                unrelated = {"MaSP": 2, "TenSP": unrelated_name, "DanhMuc": category}
                self.assertIs(
                    _match_catalog_product(Mock(), ingredient, [unrelated, exact], {}),
                    exact,
                )
                with patch("backend.app.recipe_service.search_products", return_value=[]):
                    self.assertIsNone(
                        _match_catalog_product(Mock(), ingredient, [unrelated], {})
                    )

    def test_product_fact_questions_do_not_enter_recipe_flow(self) -> None:
        self.assertFalse(is_recipe_question("Thịt bò có chất dinh dưỡng gì?"))
        self.assertFalse(is_recipe_question("Cách bảo quản thịt bò?"))
        self.assertFalse(is_recipe_question("Có cánh gà không?"))
        self.assertFalse(is_recipe_question("Có thịt bò không?"))
        self.assertFalse(is_recipe_question("Tìm thịt gà"))
        self.assertFalse(is_recipe_question("Cánh gà giá bao nhiêu?"))
        self.assertFalse(is_recipe_question("Cánh gà có chất dinh dưỡng gì?"))
        self.assertTrue(is_recipe_question("Có thịt bò thì nấu món gì?"))
        self.assertTrue(is_recipe_question("Gợi ý 5 món từ cánh gà"))
        self.assertTrue(is_recipe_question("Cách làm cánh gà chiên nước mắm"))
        self.assertTrue(is_recipe_question("Hướng dẫn làm gà rang muối"))

    def test_bare_dish_names_enter_recipe_flow_without_misrouting_product_questions(self) -> None:
        for question in (
            "Bò kho", "Bò lúc lắc", "Bò sốt vang", "Thịt heo kho tàu",
            "Bò xào hành tây", "Bò xào cần tây", "Bò né", "Bò hầm khoai tây",
            "Thịt heo rang cháy cạnh", "Thịt heo nướng mật ong", "Thịt heo giả cầy",
            "Cánh gà chiên nước mắm", "Cá kho tộ", "Tôm rang me",
            "Canh chua cá", "Trứng sốt cà chua", "Rau muống xào tỏi",
            "Gà hấp lá chanh", "Sườn xào chua ngọt", "Mực xào cần tây",
            "Phở bò", "Phở gà", "Bún bò", "Bún riêu", "Mì trộn", "Cháo gà",
            "Cơm rang trứng", "Lẩu Thái", "Lẩu gà lá giang", "Chè bưởi",
            "Bánh flan", "Hoa quả dầm",
        ):
            with self.subTest(question=question):
                self.assertTrue(is_recipe_question(question))
                self.assertEqual(detect_intent(question).kind, "recipe_instruction")

        for question in (
            "Có thịt lợn không?", "Thịt heo giá bao nhiêu?",
            "Dầu ăn này dùng chiên được không?", "Sản phẩm này giá bao nhiêu?",
            "Cam có ngọt không?", "Cần những nguyên liệu gì?",
        ):
            with self.subTest(question=question):
                self.assertFalse(_requested_recipe_name(question))

    def test_recipe_product_matcher_rejects_chicken_egg_and_variant_mismatches(self) -> None:
        self.assertFalse(_ingredient_matches_product("Thịt gà", "Trứng gà Ba Huân"))
        self.assertFalse(_ingredient_matches_product("Thịt bò thăn", "Thịt bò viên"))
        self.assertTrue(_ingredient_matches_product("Nước mắm", "Nước mắm Chinsu"))
        self.assertFalse(_ingredient_matches_product("Bò", "Bánh quy bơ Danisa"))
        self.assertFalse(_ingredient_matches_product("Nấm", "Chuối già Nam Mỹ"))

    def test_saved_recipe_catalog_link_is_revalidated_before_frontend_payload(self) -> None:
        stored = {
            "ProductID": 51,
            "IngredientName": "Thịt bò thăn",
            "Quantity": Decimal("200"),
            "Unit": "g",
            "IsPrimary": True,
            "StoreProductName": "Thịt heo thăn",
            "StoreCategory": "Thịt và thủy sản",
            "StoreDescription": "Thịt heo tươi",
            "StorePrice": Decimal("100000"),
            "SoLuongTon": 10,
        }
        payload = _stored_recipe_ingredient_payload(stored)
        self.assertIsNone(payload["ProductID"])
        self.assertFalse(payload["IsAvailableInStore"])
        self.assertIsNone(payload["StoreProductName"])
        self.assertIsNone(payload["ProductImageURL"])

    def test_saved_ingredient_exposes_verified_store_category_and_current_stock(self) -> None:
        stored = {
            "ProductID": 121,
            "IngredientName": "Nước mắm",
            "Quantity": Decimal("15"),
            "Unit": "ml",
            "IsPrimary": False,
            "StoreProductName": "Nước mắm Chinsu 500ml",
            "StoreBrand": "Chinsu",
            "StoreCategory": "Gia vị",
            "StoreUnit": "chai",
            "StorePrice": Decimal("42000"),
            "SoLuongTon": 35,
            "StoreDescription": "Nước mắm",
        }
        payload = _stored_recipe_ingredient_payload(stored)
        self.assertEqual(payload["StoreCategory"], "Gia vị")
        self.assertEqual(payload["SoLuongTon"], 35)
        self.assertEqual(payload["StorePrice"], Decimal("42000"))
        self.assertTrue(payload["IsAvailableInStore"])

    def test_public_recipe_lookup_returns_only_approved_content(self) -> None:
        db = Mock()
        db.execute.return_value.mappings.return_value.all.return_value = []

        self.assertEqual(get_product_recipes(db, 81), [])

        query = str(db.execute.call_args.args[0])
        self.assertIn("pc.ReviewStatus = 'approved'", query)
        self.assertIn("r.Status = 'approved'", query)

    def test_named_saved_recipe_lookup_uses_accent_insensitive_database_match(self) -> None:
        db = Mock()
        db.get_bind.return_value.dialect.name = "mssql"
        db.execute.return_value.mappings.return_value.all.return_value = [
            {"RecipeID": 9, "PrimaryProductID": 81, "RecipeName": "Bò kho"}
        ]
        saved = {
            "RecipeID": 9,
            "RecipeName": "Bò kho",
            "Description": "Món hầm đậm đà.",
            "Servings": 4,
            "PreparationTimeMinutes": 20,
            "CookingTimeMinutes": 90,
            "Ingredients": [
                {"IngredientName": "Thịt bò", "Quantity": 500, "Unit": "g"}
            ],
            "Instructions": [],
            "SourceType": "database",
        }
        with (
            patch("backend.app.recipe_service._recipe_schema_available", return_value=True),
            patch("backend.app.recipe_service.get_product_recipes", return_value=[saved]),
        ):
            result = find_database_recipes(db, "Bò kho")

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["sourceType"], "database")
        self.assertEqual(result[0]["recipeName"], "Bò kho")
        self.assertEqual(result[0]["ingredients"][0]["productMatches"], [])
        query = str(db.execute.call_args.args[0])
        self.assertIn("Latin1_General_100_CI_AI", query)
        self.assertIn("r.Status = 'approved'", query)

    def test_extracts_product_name_from_recipe_question(self) -> None:
        question = "Nước rửa chén này nấu được món gì?"
        self.assertTrue(is_recipe_question(question))
        self.assertEqual(extract_recipe_product_query(question), "nuoc rua chen")
        self.assertEqual(extract_recipe_product_query("Có thể chế biến món gì?"), "")

    def test_extracts_multiple_ingredients_and_ignores_recipe_phrasing(self) -> None:
        self.assertEqual(
            extract_recipe_ingredient_queries(
                "toi co thit heo ba chi, goi y che bien mon an"
            ),
            ["thit heo ba chi"],
        )
        self.assertEqual(
            extract_recipe_ingredient_queries(
                "toi co trung, ca chua va hanh la, nau gi"
            ),
            ["trung", "ca chua", "hanh la"],
        )
        self.assertEqual(
            extract_recipe_ingredient_queries(
                "toi muon nau mot bua com gia dinh voi 100.000 dong"
            ),
            [],
        )

    def test_follow_up_questions_use_stored_cooking_context(self) -> None:
        history = [
            {
                "role": "assistant",
                "content": (
                    "Ba món phù hợp. [COOKING_CONTEXT] "
                    '[{"number":1,"name":"Sườn rim mặn ngọt"}]'
                ),
            }
        ]

        self.assertTrue(is_recipe_question("Uop thit trong bao lau?", history))
        self.assertEqual(
            _cooking_request_mode("Uop thit trong bao lau?", history),
            "follow_up",
        )
        self.assertEqual(
            _cooking_request_mode("Dieu chinh mon nay cho 4 nguoi", history),
            "adjustment",
        )
        self.assertEqual(
            _cooking_request_mode("Món thứ nhất làm như thế nào?", history),
            "instructions",
        )
        self.assertTrue(is_recipe_question("Nguyên liệu làm món này mua ở đâu?", history))
        self.assertEqual(
            detect_intent("Hướng dẫn món thứ hai.", history).kind,
            "recipe_instruction",
        )
        self.assertEqual(
            detect_intent("Cần những nguyên liệu gì?", history).kind,
            "ingredient_lookup",
        )
        self.assertEqual(
            detect_intent("Siêu thị có bán không?", history).kind,
            "ingredient_lookup",
        )
        self.assertEqual(
            detect_intent("Tôi muốn mua nguyên liệu làm phở bò.").kind,
            "ingredient_lookup",
        )
        self.assertEqual(
            _cooking_request_mode("Nguyên liệu làm món này mua ở đâu?", history),
            "follow_up",
        )
        self.assertTrue(is_recipe_question("Cần mua nguyên liệu gì?", history))
        self.assertEqual(
            _cooking_request_mode("Cần mua nguyên liệu gì?", history),
            "follow_up",
        )
        self.assertTrue(is_recipe_question("Cần mua những gì?", history))

    def test_new_dish_group_and_change_dish_override_previous_recipe_context(self) -> None:
        history = [
            {
                "role": "assistant",
                "content": (
                    "Cháo gà. [COOKING_CONTEXT] "
                    '[{"number":1,"name":"Cháo gà","description":"Ấm bụng."}]'
                ),
            }
        ]

        self.assertEqual(
            detect_intent("Có món súp nào ngon không?", history).kind,
            "recipe_suggestion",
        )
        self.assertEqual(
            detect_intent("Đổi sang món khác", history).kind,
            "recipe_suggestion",
        )

    def test_examples_are_classified_without_capturing_unrelated_help(self) -> None:
        self.assertEqual(
            extract_recipe_ingredient_queries("Sườn làm món gì?"),
            ["suon"],
        )
        self.assertEqual(
            extract_recipe_ingredient_queries("Cách làm sườn rim mặn ngọt?"),
            ["suon"],
        )
        self.assertEqual(
            extract_recipe_ingredient_queries("Thịt lợn nấu món gì ngon?"),
            ["thit lon"],
        )
        self.assertEqual(
            extract_recipe_ingredient_queries(
                "Tôi có thịt gà và khoai tây, nấu món gì?"
            ),
            ["thit ga", "khoai tay"],
        )
        self.assertEqual(
            _cooking_request_mode("Tôi muốn nấu món ăn đơn giản.", None),
            "suggestions",
        )
        self.assertFalse(is_recipe_question("Hướng dẫn viết email giúp tôi."))
        self.assertFalse(is_recipe_question("Sản phẩm này giá bao nhiêu?"))
        self.assertFalse(is_recipe_question("Xin chào, bạn có thể giúp gì cho tôi?"))

    def test_recipe_candidates_require_product_name_token_match(self) -> None:
        candidates = [
            {"MaSP": 165, "TenSP": "Nước rửa chén Sunlight"},
            {"MaSP": 189, "TenSP": "Miếng rửa chén"},
            {"MaSP": 178, "TenSP": "Nước rửa tay Lifebuoy"},
        ]
        with patch(
            "backend.app.recipe_service.search_products",
            return_value=candidates,
        ):
            matches = recipe_product_candidates(
                Mock(),
                "Nước rửa chén này nấu được món gì?",
            )
        self.assertEqual([item["MaSP"] for item in matches], [165])

    def test_new_recipe_request_does_not_reuse_recent_products(self) -> None:
        old_product = {"MaSP": 81, "TenSP": "Thịt heo ba chỉ", "DanhMuc": "Thịt và thủy sản"}
        self.assertEqual(
            recipe_product_candidates(Mock(), "Hôm nay ăn gì?", [old_product]),
            [],
        )

    def test_explicit_recipe_follow_up_reuses_the_product_from_chat_history(self) -> None:
        chicken = {
            "MaSP": 82,
            "TenSP": "Cánh gà CP",
            "DanhMuc": "Thịt và thủy sản",
        }
        history = [
            {"role": "user", "content": "Có cánh gà không?"},
            {"role": "assistant", "content": "Có, SmartMart tìm thấy Cánh gà CP."},
        ]
        self.assertEqual(
            recipe_product_candidates(
                Mock(), "Nấu món gì ngon?", [chicken], history,
            ),
            [chicken],
        )

    def test_meal_ideas_reuse_recently_found_catalog_ingredients(self) -> None:
        products = [
            {"MaSP": 1, "TenSP": "Sup lo xanh", "DanhMuc": "Rau cu"},
            {"MaSP": 2, "TenSP": "Ngo ngot", "DanhMuc": "Rau cu"},
            {"MaSP": 3, "TenSP": "Ca rot", "DanhMuc": "Rau cu"},
            {"MaSP": 4, "TenSP": "Thit ga", "DanhMuc": "Thit va thuy san"},
        ]
        context = json.dumps(
            [{"product_id": item["MaSP"], "name": item["TenSP"]} for item in products]
        )
        history = [
            {"role": "user", "content": "Tim sup lo xanh, ngo ngot, ca rot va thit ga"},
            {"role": "assistant", "content": "Da tim thay. [CATALOG_PRODUCTS_CONTEXT] " + context},
        ]

        matches = recipe_product_candidates(
            Mock(),
            "Toi muon an mon ngon tu nguyen lieu vua tim",
            products,
            history,
        )

        self.assertEqual([item["MaSP"] for item in matches], [1, 2, 3, 4])

        group_matches = recipe_product_candidates(
            Mock(), "Toi muon an sup", products, history,
        )
        self.assertEqual([item["MaSP"] for item in group_matches], [1, 2, 3, 4])
        referenced_matches = recipe_product_candidates(
            Mock(), "Toi muon an mon ngon tu nhung nguyen lieu nay", products, history,
        )
        self.assertEqual([item["MaSP"] for item in referenced_matches], [1, 2, 3, 4])

        suggestion_history = [
            {
                "role": "assistant",
                "content": (
                    "[CATALOG_PRODUCTS_CONTEXT] " + context
                    + " [COOKING_CONTEXT] [{\"number\":1,\"name\":\"Sup ga ngo non\"}]"
                ),
            }
        ]
        selected_matches = recipe_product_candidates(
            Mock(), "Mon dau tien", products, suggestion_history,
        )
        self.assertEqual([item["MaSP"] for item in selected_matches], [1, 2, 3, 4])
        other_matches = recipe_product_candidates(
            Mock(), "Goi y mon khac", products, suggestion_history,
        )
        self.assertEqual([item["MaSP"] for item in other_matches], [1, 2, 3, 4])

    def test_recipe_candidates_search_each_user_ingredient(self) -> None:
        products = {
            "trung": [{"MaSP": 2, "TenSP": "Trứng gà Ba Huân"}],
            "ca chua": [{"MaSP": 3, "TenSP": "Cà chua"}],
            "hanh la": [{"MaSP": 4, "TenSP": "Hành lá"}],
        }
        with patch(
            "backend.app.recipe_service.search_products",
            side_effect=lambda _db, keyword, **_kwargs: products.get(keyword, []),
        ) as search:
            matches = recipe_product_candidates(
                Mock(),
                "toi co trung, ca chua va hanh la, nau gi",
            )

        self.assertEqual([item["MaSP"] for item in matches], [2, 3, 4])
        self.assertEqual(search.call_count, 3)

    def test_recipe_candidates_match_pork_synonyms(self) -> None:
        pork = {"MaSP": 81, "TenSP": "Thịt heo ba chỉ"}
        with patch(
            "backend.app.recipe_service.search_products",
            side_effect=lambda _db, keyword, **_kwargs: (
                [pork] if keyword == "thit heo" else []
            ),
        ) as search:
            matches = recipe_product_candidates(
                Mock(),
                "Thịt lợn nấu món gì ngon?",
            )

        self.assertEqual(matches, [pork])
        self.assertEqual(
            [call.kwargs["keyword"] for call in search.call_args_list],
            ["thit lon", "thit heo"],
        )

def _sample_recipe(name: str) -> RecipeDraft:
    return RecipeDraft(
        category_name="Món mặn",
        recipe_name=name,
        description="Món ăn tham khảo từ thịt heo ba chỉ.",
        ingredients=[
            RecipeIngredientDraft(
                ingredient_name="Thịt heo ba chỉ",
                quantity=Decimal("300"),
                unit="g",
                is_primary=True,
            ),
            RecipeIngredientDraft(
                ingredient_name="Hành tím",
                quantity=Decimal("1"),
                unit="củ",
            ),
        ],
        servings=2,
        preparation_time_minutes=10,
        cooking_time_minutes=20,
        difficulty="easy",
        steps=[
            RecipeStepDraft(step_number=1, instruction="Sơ chế nguyên liệu."),
            RecipeStepDraft(step_number=2, instruction="Nấu chín hoàn toàn rồi dùng."),
        ],
        tips="Nêm gia vị từ từ.",
        safety_notes="Dùng dao và thớt riêng cho thịt sống.",
        tools=["Chảo"],
        presentation="Dọn món khi còn nóng.",
        storage_notes="Bảo quản lạnh phần còn lại.",
    )


def _recipes_for_ingredient(ingredient: str, prefix: str = "Reference") -> list[RecipeDraft]:
    recipes = []
    for index in range(1, 4):
        recipe = _sample_recipe(f"{prefix} recipe {index}")
        recipe.ingredients = [
            RecipeIngredientDraft(
                ingredient_name=ingredient,
                quantity=Decimal("400"),
                unit="g",
                is_primary=True,
            ),
            RecipeIngredientDraft(
                ingredient_name="Onion",
                quantity=Decimal("1"),
                unit="piece",
            ),
        ]
        recipes.append(recipe)
    return recipes


class RecipeModelTests(unittest.TestCase):
    def test_recipe_budget_can_use_configured_value_up_to_hard_limit(self) -> None:
        with (
            patch(
                "backend.app.recipe_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch("backend.app.recipe_service.settings.gemini_recipe_budget_ms", 95000),
            patch(
                "backend.app.recipe_service.gemini_api_manager.generate_content",
                return_value=SimpleNamespace(
                    text=json.dumps({"answer": "Đã tra cứu.", "recipes": []})
                ),
            ) as generate_content,
        ):
            result = GeminiRecipeGenerator()._generate(
                "Return a cooking response.",
                CookingAssistantResponse,
            )

        self.assertEqual(result.answer, "Đã tra cứu.")
        self.assertEqual(
            generate_content.call_args.kwargs["total_timeout_ms"],
            95000,
        )

    def test_household_products_are_forced_to_non_food(self) -> None:
        product = {
            "MaSP": 161,
            "TenSP": "Nước giặt OMO",
            "DanhMuc": "Hóa mỹ phẩm",
            "MoTa": "Nước giặt dùng cho máy giặt.",
        }
        unsafe_classification = ClassificationItem(
            product_id=161,
            classification="COOKING_INGREDIENT",
            is_cookable=True,
            recipe_generation_allowed=True,
            classification_reason="Dữ liệu bị mô hình phân loại nhầm.",
            confidence=0.99,
        )

        classification = _force_safe_classification(product, unsafe_classification)

        self.assertEqual(classification.classification, "NON_FOOD")
        self.assertFalse(classification.is_cookable)
        self.assertFalse(classification.recipe_generation_allowed)

    def test_classification_batch_uses_structured_gemini_output(self) -> None:
        client = Mock()
        client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps(
                {
                    "items": [
                        {
                            "product_id": 81,
                            "classification": "COOKING_INGREDIENT",
                            "is_cookable": True,
                            "recipe_generation_allowed": True,
                            "classification_reason": "Thịt tươi phù hợp để chế biến.",
                            "confidence": 0.96,
                        }
                    ]
                }
            )
        )
        generator = GeminiRecipeGenerator(client)

        result = generator.classify_batch(
            [
                {
                    "MaSP": 81,
                    "TenSP": "Thịt heo ba chỉ",
                    "DanhMuc": "Thịt và thủy sản",
                    "MoTa": "Thịt ba chỉ heo tươi.",
                    "ThuongHieu": "Vissan",
                    "DonViTinh": "kg",
                }
            ]
        )

        self.assertEqual(result[0].classification, "COOKING_INGREDIENT")
        self.assertTrue(result[0].is_cookable)
        request = client.models.generate_content.call_args.kwargs
        self.assertIn("OUTPUT_JSON_SCHEMA", request["contents"])
        self.assertEqual(request["config"].response_mime_type, "application/json")
        self.assertIsNone(request["config"].response_schema)

    def test_generate_parses_fenced_json_and_validates_the_response_model(self) -> None:
        client = Mock()
        client.models.generate_content.return_value = SimpleNamespace(
            text='```json\n{"answer":"Có thể nấu món thịt heo rang.","recipes":[]}\n```'
        )

        result = GeminiRecipeGenerator(client)._generate(
            "Return a cooking response.",
            CookingAssistantResponse,
        )

        self.assertEqual(result.answer, "Có thể nấu món thịt heo rang.")

    def test_recipe_normalizer_fills_optional_fields_and_orders_steps(self) -> None:
        client = Mock()
        client.models.generate_content.return_value = SimpleNamespace(
            text=(
                "```json\n"
                '{"recipeName":"Trứng chiên","ingredients":['
                '{"name":"Trứng gà","quantity":2,"unit":"quả"},'
                '{"name":"Dầu ăn","quantity":1,"unit":"muỗng canh"}],'
                '"instructions":["Đánh trứng với gia vị.","Chiên trứng chín đều."]}'
                "\n```"
            )
        )

        result = GeminiRecipeGenerator(client)._generate(
            "Return a recipe.",
            CookingAssistantResponse,
        )

        recipe = result.recipes[0]
        self.assertEqual(recipe.recipe_name, "Trứng chiên")
        self.assertEqual(recipe.category_name, "Món ăn")
        self.assertEqual(recipe.description, "Công thức tham khảo cho món Trứng chiên.")
        self.assertEqual(recipe.servings, 2)
        self.assertEqual(recipe.preparation_time_minutes, 10)
        self.assertEqual(recipe.cooking_time_minutes, 20)
        self.assertEqual(recipe.difficulty, "medium")
        self.assertEqual(recipe.main_ingredient, "Trứng gà")
        self.assertEqual([step.step_number for step in recipe.steps], [1, 2])
        self.assertEqual([step.instruction for step in recipe.steps], [
            "Đánh trứng với gia vị.", "Chiên trứng chín đều."
        ])
        self.assertTrue(recipe.ingredients[0].is_primary)
        self.assertEqual(recipe.tips, "")
        self.assertTrue(recipe.safety_notes)
        self.assertEqual(
            client.models.generate_content.call_args.kwargs["config"].response_mime_type,
            "application/json",
        )

    def test_recipe_normalizer_rejects_missing_ingredient_quantity_or_unit(self) -> None:
        client = Mock()
        client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps({
                "recipeName": "Cá rán",
                "ingredients": [
                    {"name": "Cá", "quantity": 500, "unit": "g"},
                    {"name": "Muối", "unit": "muỗng cà phê"},
                ],
                "instructions": ["Sơ chế cá.", "Rán cá chín vàng."],
            })
        )

        with self.assertRaises(RecipeProviderError) as raised:
            GeminiRecipeGenerator(client)._generate(
                "Return a recipe.",
                CookingAssistantResponse,
            )

        self.assertEqual(raised.exception.code, "recipe_validation_failed")
        self.assertEqual(raised.exception.stage, "validation")
        self.assertIn("quantity", raised.exception.diagnostic or "")

    def test_one_invalid_recipe_does_not_discard_other_valid_recipes(self) -> None:
        client = Mock()
        client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps({
                "answer": "Có hai món tham khảo.",
                "recipes": [
                    {
                        "recipeName": "Cá rán thiếu định lượng",
                        "ingredients": [
                            {"name": "Cá", "unit": "g"},
                            {"name": "Muối", "quantity": 1, "unit": "muỗng cà phê"},
                        ],
                        "instructions": ["Sơ chế cá.", "Rán cá chín vàng."],
                    },
                    {
                        "recipeName": "Trứng chiên",
                        "ingredients": [
                            {"name": "Trứng gà", "quantity": 2, "unit": "quả"},
                            {"name": "Dầu ăn", "quantity": 1, "unit": "muỗng canh"},
                        ],
                        "instructions": ["Đánh trứng.", "Chiên chín đều."],
                    },
                ],
            })
        )

        result = GeminiRecipeGenerator(client)._generate(
            "Return recipes.",
            CookingAssistantResponse,
        )

        self.assertEqual(len(result.recipes), 1)
        self.assertEqual(result.recipes[0].recipe_name, "Trứng chiên")

    def test_recipe_ingredient_quantity_must_be_positive(self) -> None:
        with self.assertRaises(ValidationError):
            RecipeIngredientDraft(
                ingredient_name="Thịt heo",
                quantity=Decimal("0"),
                unit="g",
            )

    def test_recipe_generation_requires_primary_product_match(self) -> None:
        client = Mock()
        client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps(
                {
                    "recipes": [
                        {
                            "category_name": "Món xào",
                            "recipe_name": "Thịt heo xào rau",
                            "description": "Món xào dùng thịt heo làm nguyên liệu chính.",
                            "ingredients": [
                                {
                                    "ingredient_name": "Thịt bò",
                                    "quantity": "300",
                                    "unit": "g",
                                    "is_primary": True,
                                },
                                {
                                    "ingredient_name": "Rau cải",
                                    "quantity": "150",
                                    "unit": "g",
                                    "is_primary": False,
                                },
                            ],
                            "servings": 2,
                            "preparation_time_minutes": 10,
                            "cooking_time_minutes": 15,
                            "difficulty": "easy",
                            "steps": [
                                {
                                    "step_number": 1,
                                    "instruction": "Sơ chế thịt và rau riêng biệt.",
                                },
                                {
                                    "step_number": 2,
                                    "instruction": "Xào chín hoàn toàn rồi dùng ngay.",
                                    "temperature_c": 180,
                                    "duration_minutes": 10,
                                },
                            ],
                            "tips": "Không để thịt sống tiếp xúc với rau đã sơ chế.",
                            "safety_notes": "Rửa tay và dụng cụ sau khi sơ chế thịt sống.",
                        }
                    ],
                    "not_suitable_reason": None,
                }
            )
        )
        generator = GeminiRecipeGenerator(client)
        classification = ClassificationItem(
            product_id=81,
            classification="COOKING_INGREDIENT",
            is_cookable=True,
            recipe_generation_allowed=True,
            classification_reason="Thịt tươi dùng để nấu ăn.",
            confidence=0.96,
        )

        classification = classification.model_copy(
            update={
                "classification": "BEVERAGE",
                "is_cookable": False,
            }
        )
        with self.assertRaisesRegex(
            RecipeProviderError,
            "không gắn đúng nguyên liệu chính",
        ):
            generator.generate_recipes(
                {
                    "MaSP": 81,
                    "TenSP": "Nước cam đóng chai",
                    "DanhMuc": "Đồ uống",
                    "MoTa": "Nước cam đóng chai.",
                },
                classification,
            )

    def test_non_food_never_calls_recipe_generation(self) -> None:
        client = Mock()
        generator = GeminiRecipeGenerator(client)
        classification = ClassificationItem(
            product_id=161,
            classification="NON_FOOD",
            is_cookable=False,
            recipe_generation_allowed=False,
            classification_reason="Sản phẩm giặt tẩy.",
            confidence=1,
        )

        response = generator.generate_recipes(
            {"MaSP": 161, "TenSP": "Nước giặt OMO"},
            classification,
        )

        self.assertEqual(response.recipes, [])
        client.models.generate_content.assert_not_called()

    def test_unlisted_ingredient_requests_route_to_recipe_suggestions(self) -> None:
        requests = (
            "T\u00f4i mu\u1ed1n \u0103n c\u00e1",
            "T\u00f4i mu\u1ed1n \u0103n th\u1ecbt d\u00ea",
            "T\u00f4i mu\u1ed1n \u0103n th\u1ecbt \u1ebfch",
            "T\u00f4i mu\u1ed1n \u0103n l\u01b0\u01a1n",
            "T\u00f4i mu\u1ed1n \u0103n th\u1ecbt th\u1ecf",
            "T\u00f4i mu\u1ed1n \u0103n m\u1ef1c",
            "T\u00f4i mu\u1ed1n \u0103n t\u00f4m",
            "T\u00f4i mu\u1ed1n \u0103n rau c\u1ee7",
        )
        for question in requests:
            with self.subTest(question=question):
                self.assertTrue(is_recipe_question(question))
                self.assertEqual(_cooking_request_mode(question, None), "suggestions")
                self.assertEqual(detect_intent(question).kind, "recipe_suggestion")

        self.assertEqual(
            _cooking_request_mode("T\u00f4i mu\u1ed1n \u0103n c\u00e1 kho t\u1ed9", None),
            "instructions",
        )
        self.assertEqual(detect_intent("T\u00f4i mu\u1ed1n mua c\u00e1").kind, "search")
        self.assertEqual(
            detect_intent("C\u00e1 c\u00f3 ch\u1ea5t dinh d\u01b0\u1ee1ng g\u00ec?").kind,
            "food_knowledge",
        )

    def test_unlisted_ingredient_recipes_are_generated_without_catalog_data(self) -> None:
        cases = (
            ("T\u00f4i mu\u1ed1n \u0103n c\u00e1", "C\u00e1"),
            ("T\u00f4i mu\u1ed1n \u0103n th\u1ecbt d\u00ea", "Th\u1ecbt d\u00ea"),
            ("T\u00f4i mu\u1ed1n \u0103n th\u1ecbt \u1ebfch", "Th\u1ecbt \u1ebfch"),
            ("T\u00f4i mu\u1ed1n \u0103n l\u01b0\u01a1n", "L\u01b0\u01a1n"),
            ("T\u00f4i mu\u1ed1n \u0103n th\u1ecbt th\u1ecf", "Th\u1ecbt th\u1ecf"),
            ("T\u00f4i mu\u1ed1n \u0103n m\u1ef1c", "M\u1ef1c"),
            ("T\u00f4i mu\u1ed1n \u0103n t\u00f4m", "T\u00f4m"),
            ("T\u00f4i mu\u1ed1n \u0103n rau c\u1ee7", "Rau c\u1ee7"),
        )
        for question, ingredient in cases:
            with self.subTest(question=question):
                generator = GeminiRecipeGenerator(client=Mock())
                response = CookingAssistantResponse(
                    answer="Here are complete recipe options.",
                    recipes=_recipes_for_ingredient(ingredient),
                )
                with patch.object(generator, "_generate", return_value=response) as generate:
                    result = generator.answer_cooking_question(question, products=[])

                self.assertEqual(len(result.recipes), 3)
                self.assertTrue(all(recipe.ingredients[0].ingredient_name == ingredient for recipe in result.recipes))
                prompt = generate.call_args.args[0]
                self.assertIn("uncommon ingredients or ingredients absent from the catalog", prompt)
                self.assertIn("USER_REFERENCED_INGREDIENTS", prompt)

    def test_recipe_generation_retries_with_fallback_model_after_invalid_response(self) -> None:
        generator = GeminiRecipeGenerator(client=Mock())
        response = CookingAssistantResponse(
            answer="Here are goat recipes.",
            recipes=_recipes_for_ingredient("Th\u1ecbt d\u00ea", "Goat"),
        )
        with patch.object(
            generator,
            "_generate",
            side_effect=[
                RecipeProviderError("invalid structured response", code="invalid_json", retryable=True),
                response,
            ],
        ) as generate:
            result = generator.answer_cooking_question("T\u00f4i mu\u1ed1n \u0103n th\u1ecbt d\u00ea")

        self.assertEqual(len(result.recipes), 3)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(generate.call_args_list[1].kwargs["operation"], "recipe_fallback")
        self.assertIn("FALLBACK_RETRY", generate.call_args_list[1].args[0])

    def test_recipe_fallback_uses_remaining_request_budget(self) -> None:
        generator = GeminiRecipeGenerator(client=Mock())
        response = CookingAssistantResponse(
            answer="Complete goat recipes.",
            recipes=_recipes_for_ingredient("Thịt dê", "Goat"),
        )
        with (
            patch("backend.app.recipe_service.settings.gemini_recipe_budget_ms", 95000),
            patch("backend.app.recipe_service.settings.gemini_recipe_timeout_ms", 90000),
            patch("backend.app.recipe_service.time.monotonic", side_effect=[100.0, 102.0]),
            patch.object(
                generator,
                "_generate",
                side_effect=[
                    RecipeProviderError("provider busy", code="provider_server_error"),
                    response,
                ],
            ) as generate,
        ):
            result = generator.answer_cooking_question("Tôi muốn ăn thịt dê")

        self.assertEqual(len(result.recipes), 3)
        fallback_options = generate.call_args_list[1].kwargs
        self.assertEqual(fallback_options["total_timeout_ms"], 93000)
        self.assertEqual(fallback_options["timeout_ms"], 90000)

    def test_recipe_fallback_does_not_start_after_shared_budget_expires(self) -> None:
        generator = GeminiRecipeGenerator(client=Mock())
        with (
            patch("backend.app.recipe_service.settings.gemini_recipe_budget_ms", 95000),
            patch("backend.app.recipe_service.time.monotonic", side_effect=[100.0, 196.0]),
            patch.object(
                generator,
                "_generate",
                side_effect=RecipeProviderError("provider busy", code="provider_server_error"),
            ) as generate,
        ):
            with self.assertRaisesRegex(RecipeProviderError, "time budget"):
                generator.answer_cooking_question("Tôi muốn ăn thịt dê")

        self.assertEqual(generate.call_count, 1)

    def test_fallback_regenerates_when_primary_ingredient_does_not_match(self) -> None:
        generator = GeminiRecipeGenerator(client=Mock())
        response = CookingAssistantResponse(
            answer="Here are goat recipes.",
            recipes=_recipes_for_ingredient("Th\u1ecbt d\u00ea", "Goat"),
        )
        with patch.object(
            generator,
            "_generate",
            side_effect=[
                CookingAssistantResponse(
                    answer="Pork recipes.",
                    recipes=[_sample_recipe(f"Pork recipe {index}") for index in range(1, 4)],
                ),
                response,
            ],
        ) as generate:
            result = generator.answer_cooking_question("T\u00f4i mu\u1ed1n \u0103n th\u1ecbt d\u00ea")

        self.assertEqual(len(result.recipes), 3)
        self.assertTrue(all("d\u00ea" in recipe.ingredients[0].ingredient_name for recipe in result.recipes))
        self.assertEqual(generate.call_count, 2)

    def test_empty_recipe_result_retries_with_fallback_model(self) -> None:
        generator = GeminiRecipeGenerator(client=Mock())
        response = CookingAssistantResponse(
            answer="Here are goat recipes.",
            recipes=_recipes_for_ingredient("Th\u1ecbt d\u00ea", "Goat"),
        )
        with patch.object(
            generator,
            "_generate",
            side_effect=[
                CookingAssistantResponse(answer="No structured recipes were returned."),
                response,
            ],
        ) as generate:
            result = generator.answer_cooking_question("T\u00f4i mu\u1ed1n \u0103n th\u1ecbt d\u00ea")

        self.assertEqual(len(result.recipes), 3)
        self.assertEqual(generate.call_count, 2)
        # Fallback must use gemini_recipe_model (dedicated recipe model), not gemini_model
        # (the primary chat model). This ensures a true model fallback on 503/504.
        self.assertEqual(generate.call_args_list[1].kwargs["model"], settings.gemini_recipe_model)

    def test_cooking_suggestions_return_complete_recipes_immediately(self) -> None:
        generator = GeminiRecipeGenerator(client=Mock())
        response = CookingAssistantResponse(
            answer="Here are several hotpot recipes.",
            recipes=[_sample_recipe(f"Hotpot choice {index}") for index in range(1, 4)],
        )
        with patch.object(generator, "_generate", return_value=response) as generate:
            result = generator.answer_cooking_question("Toi muon an lau")

        self.assertEqual(len(result.recipes), 3)
        self.assertTrue(all(recipe.ingredients and recipe.steps for recipe in result.recipes))
        self.assertIn("CookingAssistantResponse", str(generate.call_args.args[1]))
        self.assertIn("REQUESTED_RECIPE_COUNT: 3", generate.call_args.args[0])
        self.assertIn("never return only dish names", generate.call_args.args[0])

    def test_recipe_is_not_rejected_for_not_matching_unrelated_store_candidates(self) -> None:
        generator = GeminiRecipeGenerator(client=Mock())
        recipe = _sample_recipe("Bò kho").model_copy(update={
            "ingredients": [
                RecipeIngredientDraft(
                    ingredient_name="Thịt bò",
                    quantity=Decimal("500"),
                    unit="g",
                    is_primary=True,
                ),
                RecipeIngredientDraft(
                    ingredient_name="Cà rốt",
                    quantity=Decimal("2"),
                    unit="củ",
                ),
            ],
        })
        response = CookingAssistantResponse(
            answer="Đây là công thức bò kho.",
            recipes=[recipe],
        )
        unrelated_store_product = {
            "MaSP": 8,
            "TenSP": "Thịt heo ba chỉ",
            "DanhMuc": "Thịt",
        }
        with patch.object(generator, "_generate", return_value=response):
            result = generator.answer_cooking_question(
                "Bò kho",
                products=[unrelated_store_product],
            )

        self.assertEqual(result.recipes[0].recipe_name, "Bò kho")
        self.assertEqual(result.recipes[0].ingredients[0].ingredient_name, "Thịt bò")

    def test_cooking_suggestions_return_requested_five_complete_recipes(self) -> None:
        generator = GeminiRecipeGenerator(client=Mock())
        response = CookingAssistantResponse(
            answer="Here are five different pork dishes.",
            recipes=[_sample_recipe(f"Pork dish {index}") for index in range(1, 6)],
        )
        with patch.object(generator, "_generate", return_value=response) as generate:
            result = generator.answer_cooking_question("Goi y 5 mon tu thit heo")

        self.assertEqual(len(result.recipes), 5)
        self.assertTrue(all(recipe.ingredients and len(recipe.steps) >= 2 for recipe in result.recipes))
        self.assertIn("REQUESTED_RECIPE_COUNT: 5", generate.call_args.args[0])

    def test_additional_recipes_drop_dishes_already_shown(self) -> None:
        generator = GeminiRecipeGenerator(client=Mock())
        history = [{
            "role": "assistant",
            "content": (
                "Previously suggested recipes. [COOKING_CONTEXT] "
                '[{"number":1,"name":"Pork ribs","ingredients":[]}]'
            ),
        }]
        response = CookingAssistantResponse(
            answer="Here are other recipes.",
            recipes=[_sample_recipe(name) for name in (
                "Pork ribs", "New dish 2", "New dish 3", "New dish 4", "New dish 5", "New dish 6",
            )],
        )
        with patch.object(generator, "_generate", return_value=response):
            result = generator.answer_cooking_question("Goi y them mon khac", history)

        names = [item.recipe_name for item in result.recipes]
        self.assertEqual(len(names), 5)
        self.assertNotIn("Pork ribs", names)

    def test_selecting_a_previous_recipe_requests_its_full_instructions(self) -> None:
        generator = GeminiRecipeGenerator(client=Mock())
        response = CookingAssistantResponse(
            answer="Đây là cách làm sườn rim mặn ngọt.",
            recipes=[_sample_recipe("Sườn rim mặn ngọt")],
        )
        history = [
            {
                "role": "assistant",
                "content": (
                    "Ba món gợi ý. [COOKING_CONTEXT] "
                    '[{"number":1,"name":"Sườn rim mặn ngọt"}]'
                ),
            }
        ]
        with patch.object(generator, "_generate", return_value=response) as generate:
            result = generator.answer_cooking_question(
                "Món thứ nhất làm như thế nào?",
                history,
            )

        self.assertEqual(len(result.recipes), 1)
        prompt = generate.call_args.args[0]
        self.assertIn("REQUEST_MODE: instructions", prompt)
        self.assertIn("Sườn rim mặn ngọt", prompt)

    def test_catalog_lookup_failure_does_not_block_recipe_generation(self) -> None:
        question = "T\u00f4i mu\u1ed1n \u0103n th\u1ecbt d\u00ea"
        response = CookingAssistantResponse(
            answer="Here are goat recipes.",
            recipes=_recipes_for_ingredient("Th\u1ecbt d\u00ea", "Goat"),
        )
        generator = Mock()
        generator.answer_cooking_question.return_value = response
        with (
            patch("backend.app.recipe_service.recipe_product_candidates", side_effect=AssertionError("recipe generation must not search catalog")),
            patch("backend.app.recipe_service.GeminiRecipeGenerator", return_value=generator),
            patch("backend.app.recipe_service.search_products", side_effect=RuntimeError("catalog unavailable")),
        ):
            result = build_recipe_consultation(Mock(), question)

        self.assertEqual(len(result["recipes"]), 3)
        self.assertEqual(result["products"], [])
        generator.answer_cooking_question.assert_called_once()

    def test_recently_selected_ingredients_are_forwarded_only_when_referenced(self) -> None:
        product = {
            "MaSP": 91,
            "TenSP": "Supu lo xanh",
            "DanhMuc": "Rau cu",
        }
        history = [{
            "role": "assistant",
            "content": "Catalog results [CATALOG_PRODUCTS_CONTEXT]: Supu lo xanh",
        }]
        generator = Mock()
        generator.answer_cooking_question.return_value = CookingAssistantResponse(
            answer="A recipe using the selected vegetable.",
            recipes=[_sample_recipe("A vegetable recipe")],
        )
        with (
            patch("backend.app.recipe_service.recipe_product_candidates", side_effect=AssertionError("new catalog candidates must not be searched")),
            patch("backend.app.recipe_service.GeminiRecipeGenerator", return_value=generator),
            patch("backend.app.recipe_service.search_products", return_value=[]),
        ):
            build_recipe_consultation(
                Mock(),
                "I want a tasty meal",
                recent_products=[product],
                history=history,
            )

        self.assertEqual(
            generator.answer_cooking_question.call_args.args[2],
            [product],
        )

    def test_unlisted_ingredient_builds_recipes_when_catalog_has_no_match(self) -> None:
        question = "T\u00f4i mu\u1ed1n \u0103n th\u1ecbt d\u00ea"
        response = CookingAssistantResponse(
            answer="Here are goat recipes.",
            recipes=_recipes_for_ingredient("Th\u1ecbt d\u00ea", "Goat"),
        )
        generator = Mock()
        generator.answer_cooking_question.return_value = response
        with (
            patch("backend.app.recipe_service.recipe_product_candidates", side_effect=AssertionError("recipe generation must not search catalog")),
            patch("backend.app.recipe_service.GeminiRecipeGenerator", return_value=generator),
            patch("backend.app.recipe_service.search_products", return_value=[]),
        ):
            result = build_recipe_consultation(Mock(), question)

        self.assertEqual(result["source"], "gemini")
        self.assertEqual(len(result["recipes"]), 3)
        self.assertEqual(result["products"], [])
        self.assertTrue(all(recipe["Instructions"] for recipe in result["recipes"]))
        generator.answer_cooking_question.assert_called_once()

    def test_recipe_chat_generates_before_matching_actual_catalog_products(self) -> None:
        product = {
            "MaSP": 81,
            "TenSP": "Thit heo ba chi",
            "DanhMuc": "Thit va thuy san",
            "MoTa": "Thit ba chi heo tuoi.",
            "ThuongHieu": "Vissan",
            "DonViTinh": "kg",
            "GiaBan": Decimal("165000"),
            "SoLuongTon": 15,
        }
        response = CookingAssistantResponse(
            answer="Here are three recipes using pork.",
            recipes=[_sample_recipe(f"Pork meal {index}") for index in range(1, 4)],
        )
        events = []
        generator = Mock()
        generator.answer_cooking_question.side_effect = lambda *_args, **_kwargs: (events.append("generate") or response)

        def search_after_generation(_db, keyword, **_kwargs):
            events.append("catalog_lookup")
            return [product] if "heo" in keyword.casefold() or "pork" in keyword.casefold() else []

        with (
            patch("backend.app.recipe_service.recipe_product_candidates", side_effect=AssertionError("recipe candidates must not constrain generation")),
            patch("backend.app.recipe_service.get_classification", side_effect=AssertionError("recipe classification is not part of generation")),
            patch("backend.app.recipe_service.get_product_recipes", return_value=[]),
            patch("backend.app.recipe_service.GeminiRecipeGenerator", return_value=generator),
            patch("backend.app.recipe_service.search_products", side_effect=search_after_generation),
        ):
            result = build_recipe_consultation(Mock(), "toi co thit heo ba chi, nau mon gi")

        self.assertEqual(result["source"], "gemini")
        self.assertEqual(len(result["recipes"]), 3)
        self.assertNotIn("recipe_suggestions_only", result)
        self.assertEqual(result["products"][0]["MaSP"], 81)
        self.assertTrue(result["recipes"][0]["Instructions"])
        self.assertTrue(result["recipes"][0]["Ingredients"])
        self.assertEqual(events[0], "generate")
        self.assertTrue(all(event == "catalog_lookup" for event in events[1:]))

    def test_named_recipe_is_generated_by_ai_independent_of_saved_recipe_catalog(self) -> None:
        response = CookingAssistantResponse(
            answer="Here is the requested recipe.",
            recipes=[_sample_recipe("Bo kho")],
        )
        generator = Mock()
        generator.answer_cooking_question.return_value = response
        with (
            patch(
                "backend.app.recipe_service.find_database_recipes",
                side_effect=AssertionError("recipe storage must not limit AI generation"),
            ) as saved_lookup,
            patch("backend.app.recipe_service.recipe_product_candidates", return_value=[]),
            patch("backend.app.recipe_service.GeminiRecipeGenerator", return_value=generator),
            patch("backend.app.recipe_service.search_products", return_value=[]),
        ):
            result = build_recipe_consultation(Mock(), "Bo kho")

        self.assertEqual(result["source"], "gemini")
        self.assertEqual(result["recipes"][0]["RecipeName"], "Bo kho")
        saved_lookup.assert_not_called()
        generator.answer_cooking_question.assert_called_once()

    def test_provider_failure_is_reported_without_a_second_masking_gemini_call(self) -> None:
        product = {
            "MaSP": 84,
            "TenSP": "Sườn non heo",
            "DanhMuc": "Thịt và thủy sản",
            "MoTa": "Sườn heo tươi.",
            "GiaBan": Decimal("180000"),
            "SoLuongTon": 8,
        }
        generator = Mock()
        generator.answer_cooking_question.side_effect = RecipeProviderError(
            "invalid JSON",
            code="invalid_json",
            stage="parse",
            retryable=True,
            http_status=200,
            diagnostic="json_error=Unterminated string; line=1; column=10",
        )
        engine = create_engine("sqlite:///:memory:")
        try:
            with (
                Session(engine) as db,
                patch("backend.app.recipe_service.recipe_product_candidates", return_value=[product]),
                patch("backend.app.recipe_service.GeminiRecipeGenerator", return_value=generator),
                patch("backend.app.gemini_service.answer_with_gemini") as fallback_gemini,
                patch("backend.app.recipe_service.search_products", return_value=[]),
            ):
                result = build_recipe_consultation(db, "Cách làm sườn non rim mặn ngọt")
        finally:
            engine.dispose()

        self.assertEqual(result["source"], "recipe_error")
        self.assertEqual(result["recipes"], [])
        self.assertEqual(result["errorCode"], "invalid_json")
        self.assertEqual(result["errorStage"], "parse")
        self.assertEqual(result["httpStatus"], 200)
        self.assertTrue(result["retryable"])
        self.assertIn("Cách làm sườn non rim mặn ngọt", result["suggestions"][0])
        fallback_gemini.assert_not_called()

    def test_broad_meal_request_returns_full_recipes_without_catalog_matches(self) -> None:
        response = CookingAssistantResponse(
            answer="Here are several easy meal ideas.",
            recipes=[_sample_recipe(f"Easy meal {index}") for index in range(1, 4)],
        )
        generator = Mock()
        generator.answer_cooking_question.return_value = response
        with (
            patch("backend.app.recipe_service.recipe_product_candidates", return_value=[]),
            patch("backend.app.recipe_service.GeminiRecipeGenerator", return_value=generator),
            patch("backend.app.recipe_service.search_products", return_value=[]),
        ):
            result = build_recipe_consultation(Mock(), "Toi muon nau mon an don gian")

        self.assertEqual(result["source"], "gemini")
        self.assertEqual(len(result["recipes"]), 3)
        self.assertNotIn("recipe_suggestions_only", result)
        self.assertTrue(all(recipe["Instructions"] for recipe in result["recipes"]))
        self.assertEqual(result["products"], [])
        generator.answer_cooking_question.assert_called_once()

    def test_shopping_follow_up_returns_only_catalog_matched_products(self) -> None:
        products = [
            {
                "MaSP": 84,
                "TenSP": "Sườn non heo",
                "DanhMuc": "Thịt và thủy sản",
                "GiaBan": Decimal("185000"),
                "SoLuongTon": 10,
            },
            {
                "MaSP": 75,
                "TenSP": "Tỏi",
                "DanhMuc": "Gia vị",
                "GiaBan": Decimal("12000"),
                "SoLuongTon": 5,
            },
        ]
        generator = Mock()
        generator.answer_cooking_question.return_value = CookingAssistantResponse(
            answer="Bạn có thể tìm sườn và tỏi trong danh mục.",
            shopping_items=["Sườn heo", "Tỏi", "Mật ong không có trong catalog"],
        )
        history = [
            {
                "role": "assistant",
                "content": (
                    "Sườn rim.\n[COOKING_CONTEXT] "
                    '[{"number":1,"name":"Sườn rim","ingredients":'
                    '[{"name":"Sườn non heo"},{"name":"Tỏi"}]}]'
                ),
            }
        ]
        with (
            patch(
                "backend.app.recipe_service.recipe_product_candidates",
                return_value=[],
            ),
            patch(
                "backend.app.recipe_service.get_classification",
                return_value=None,
            ),
            patch(
                "backend.app.recipe_service.GeminiRecipeGenerator",
                return_value=generator,
            ),
            patch(
                "backend.app.recipe_service.search_products",
                side_effect=lambda _db, keyword, **_kwargs: [
                    item
                    for item in products
                    if keyword.casefold() in item["TenSP"].casefold()
                ],
            ),
        ):
            result = build_recipe_consultation(
                Mock(),
                "Nguyên liệu làm món này mua ở đâu?",
                history=history,
                recent_products=products,
            )

        self.assertEqual(
            {product["MaSP"] for product in result["products"]},
            {84, 75},
        )
        self.assertEqual(generator.answer_cooking_question.call_count, 1)

    def test_sqlite_fallback_without_recipe_migration_does_not_fail_chat(self) -> None:
        product = {
            "MaSP": 84,
            "TenSP": "Sườn non heo",
            "DanhMuc": "Thịt và thủy sản",
            "MoTa": "Sườn heo tươi.",
        }
        generator = Mock()
        generator.answer_cooking_question.side_effect = RecipeProviderError(
            "Gemini chưa được cấu hình.",
            code="not_configured",
            stage="configuration",
        )
        engine = create_engine("sqlite:///:memory:")
        try:
            with (
                Session(engine) as db,
                patch(
                    "backend.app.recipe_service.recipe_product_candidates",
                    return_value=[product],
                ),
                patch(
                    "backend.app.recipe_service.GeminiRecipeGenerator",
                    return_value=generator,
                ),
                patch(
                    "backend.app.recipe_service.gemini_api_manager.is_configured",
                    return_value=False,
                ),
            ):
                result = build_recipe_consultation(
                    db,
                    "sườn non nấu món gì ngon",
                )
        finally:
            engine.dispose()

        self.assertEqual(result["source"], "recipe_error")
        self.assertEqual(result["products"], [])
        self.assertEqual(result["recipes"], [])
        self.assertEqual(result["errorCode"], "not_configured")
        self.assertIn("API Gemini", result["answer"])
        self.assertIn("sườn non nấu món gì ngon", result["suggestions"][0])
        generator.answer_cooking_question.assert_called_once()

    def test_non_food_catalog_product_is_not_sent_to_recipe_generation(self) -> None:
        product = {
            "MaSP": 165,
            "TenSP": "Nước rửa chén Sunlight",
            "DanhMuc": "Hóa mỹ phẩm",
            "MoTa": "Nước rửa chén.",
        }
        with (
            patch(
                "backend.app.recipe_service.recipe_product_candidates",
                return_value=[product],
            ),
            patch(
                "backend.app.recipe_service.get_classification",
                return_value=None,
            ),
            patch("backend.app.recipe_service.GeminiRecipeGenerator") as generator,
        ):
            result = build_recipe_consultation(
                Mock(),
                "nuoc rua chen nau mon gi",
            )

        self.assertEqual(result["recipes"], [])
        self.assertIn("không phải thực phẩm", result["answer"])
        generator.assert_not_called()


if __name__ == "__main__":
    unittest.main()
