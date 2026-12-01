from __future__ import annotations

import json
import unittest
from uuid import uuid4
from unittest.mock import Mock

from backend.app.conversation_service import (
    _history_context,
    confirm_recommendation_displayed,
    get_conversation,
    load_conversation_history,
    load_recommendation_state,
    save_chat_turn,
    save_user_message,
)


class ConversationHistoryTests(unittest.TestCase):
    def test_suggestion_context_restores_all_option_names_without_recipe_details(self) -> None:
        response = {
            "recipe_suggestions_only": True,
            "catalog_context_products": [
                {"MaSP": 24, "TenSP": "Sup lo xanh", "DanhMuc": "Rau cu"}
            ],
            "recipes": [
                {"RecipeName": f"Dish {index}", "Description": "A short idea."}
                for index in range(1, 9)
            ],
        }

        context = _history_context(json.dumps(response))

        self.assertIn("[COOKING_CONTEXT]", context)
        self.assertIn("[CATALOG_PRODUCTS_CONTEXT]", context)
        self.assertLess(
            context.index("[CATALOG_PRODUCTS_CONTEXT]"),
            context.index("[COOKING_CONTEXT]"),
        )
        for index in range(1, 9):
            self.assertIn(f"Dish {index}", context)
        self.assertNotIn("ingredients", context)
        self.assertNotIn("steps", context)

    def test_product_search_results_are_retained_for_referenced_meal_ideas(self) -> None:
        response = {
            "products": [
                {"MaSP": 24, "TenSP": "Sup lo xanh", "DanhMuc": "Rau cu"},
            ]
        }

        context = _history_context(json.dumps(response))

        self.assertIn("[CATALOG_PRODUCTS_CONTEXT]", context)
        self.assertIn('"product_id": 24', context)
        self.assertIn('"name": "Sup lo xanh"', context)

    def test_health_consultation_context_is_restored_only_into_private_history(self) -> None:
        health_context = {
            "active": True,
            "concern": "toi bi om nen uong sua gi",
            "age_group": None,
            "product_category": "milk",
            "awaiting": "age",
        }
        encoded = json.dumps({"health_consultation": health_context}, ensure_ascii=False)

        restored_context = _history_context(encoded)

        self.assertIn("[HEALTH_CONSULTATION_CONTEXT]", restored_context)
        self.assertIn('"awaiting": "age"', restored_context)
        self.assertNotIn("Bé bao nhiêu tuổi", restored_context)

    def test_full_response_and_long_markdown_are_persisted_without_truncation(self) -> None:
        long_answer = "# Gợi ý\n\n" + ("Đoạn trả lời dài. " * 1800)
        full_response = {
            "answer": long_answer,
            "content_parts": [{"type": "text", "text": long_answer}],
            "products": [{
                "MaSP": 8,
                "TenSP": "Sữa",
                "Anh": "/api/products/8/image",
                "product_knowledge": {"full_record": "metadata giữ nguyên"},
            }],
            "recipes": [{
                "RecipeName": "Món đầy đủ",
                "Ingredients": [{"IngredientName": "Thịt", "Quantity": "300", "Unit": "g"}],
                "Instructions": [{"step_number": 1, "instruction": "Nấu chín kỹ."}],
            }],
            "suggestions": ["Câu hỏi tiếp theo"],
            "recommendation_candidate": True,
        }
        db = Mock()

        save_chat_turn(db, str(uuid4()), "Câu hỏi", full_response)

        assistant_insert = db.execute.call_args_list[0]
        params = assistant_insert.args[1]
        self.assertEqual(params["content"], long_answer)
        stored = json.loads(params["tool_result"])
        self.assertEqual(stored, full_response)
        db.commit.assert_called_once()

    def test_user_text_and_image_are_saved_before_generation(self) -> None:
        long_question = "câu hỏi " * 300
        image = "data:image/jpeg;base64," + ("a" * 100)
        db = Mock()

        save_user_message(db, str(uuid4()), long_question, image)

        insert = db.execute.call_args_list[0]
        self.assertEqual(insert.args[1]["content"], long_question)
        self.assertEqual(json.loads(insert.args[1]["tool_result"]), {"image": image})
        db.commit.assert_called_once()

    def test_saved_conversation_restores_message_order_and_full_structure(self) -> None:
        conversation_id = uuid4()
        response = {
            "answer": "A" * 24000,
            "products": [{"MaSP": 3, "Anh": "/api/products/3/image"}],
            "recipes": [{"Ingredients": [{"IngredientName": "Gạo"}]}],
        }
        conversation_result = Mock()
        conversation_result.mappings.return_value.first.return_value = {
            "ConversationId": str(conversation_id),
            "SessionKey": None,
            "Title": "Lịch sử món ăn",
            "StartedAt": "2026-11-22 10:00:00",
            "LastMessageAt": "2026-11-22 10:01:00",
        }
        messages_result = Mock()
        messages_result.mappings.return_value.all.return_value = [
            {
                "MessageId": 1,
                "Role": "user",
                "Content": "Gợi ý món ăn",
                "ToolResultJson": json.dumps({"image": "data:image/jpeg;base64,abc"}),
                "CreatedAt": "2026-11-22 10:00:00",
            },
            {
                "MessageId": 2,
                "Role": "assistant",
                "Content": response["answer"],
                "ToolResultJson": json.dumps(response),
                "CreatedAt": "2026-11-22 10:01:00",
            },
        ]
        db = Mock()
        db.execute.side_effect = [conversation_result, Mock(), messages_result]

        loaded = get_conversation(db, conversation_id, uuid4())

        self.assertEqual([message["message_id"] for message in loaded["messages"]], [1, 2])
        self.assertEqual(loaded["messages"][0]["image"], "data:image/jpeg;base64,abc")
        restored = loaded["messages"][1]
        self.assertEqual(len(restored["content"]), 24000)
        self.assertEqual(restored["response"]["recipes"], response["recipes"])
        self.assertEqual(restored["response"]["products"], response["products"])

    def test_persisted_recipe_details_are_loaded_for_follow_up_turns(self) -> None:
        conversation_id = uuid4()
        existing = Mock()
        existing.mappings.return_value.first.return_value = {"Status": "active"}
        message = {
            "Role": "assistant",
            "Content": "Ba món phù hợp.",
            "ToolResultJson": json.dumps(
                {
                    "recipes": [
                        {
                            "RecipeName": "Thịt heo rang",
                            "Servings": 2,
                            "Ingredients": [
                                {
                                    "IngredientName": "Thịt heo",
                                    "Quantity": "300",
                                    "Unit": "g",
                                    "IsPrimary": True,
                                }
                            ],
                            "Instructions": [
                                {
                                    "step_number": 1,
                                    "instruction": "Rang thịt đến khi chín.",
                                    "duration_minutes": 15,
                                }
                            ],
                        }
                    ]
                },
                ensure_ascii=False,
            ),
        }
        messages = Mock()
        messages.mappings.return_value.all.return_value = [message]
        db = Mock()
        db.execute.side_effect = [existing, messages]

        loaded_id, history = load_conversation_history(
            db,
            conversation_id,
            [{"role": "user", "content": "Lịch sử khác không được dùng."}],
            "Ướp thịt bao lâu?",
        )

        self.assertEqual(loaded_id, str(conversation_id))
        self.assertEqual(len(history), 1)
        self.assertIn("[COOKING_CONTEXT]", history[0]["content"])
        self.assertIn('"number": 1', history[0]["content"])
        self.assertIn("Thịt heo rang", history[0]["content"])
        self.assertIn("Rang thịt đến khi chín", history[0]["content"])
        self.assertNotIn("Lịch sử khác", history[0]["content"])

    def test_up_to_five_recipes_keep_their_order_for_follow_up(self) -> None:
        conversation_id = uuid4()
        existing = Mock()
        existing.mappings.return_value.first.return_value = {"Status": "active"}
        message = {
            "Role": "assistant",
            "Content": "Năm gợi ý món ăn.",
            "ToolResultJson": json.dumps(
                {
                    "recipes": [
                        {"RecipeName": f"Món số {index}"}
                        for index in range(1, 6)
                    ]
                },
                ensure_ascii=False,
            ),
        }
        messages = Mock()
        messages.mappings.return_value.all.return_value = [message]
        db = Mock()
        db.execute.side_effect = [existing, messages]

        _, history = load_conversation_history(
            db,
            conversation_id,
            [],
            "Món thứ năm làm thế nào?",
        )

        self.assertIn('"number": 1', history[0]["content"])
        self.assertIn('"number": 5', history[0]["content"])
        self.assertIn("Món số 5", history[0]["content"])

    def test_unknown_conversation_id_does_not_import_other_client_history(self) -> None:
        supplied_id = uuid4()
        existing = Mock()
        existing.mappings.return_value.first.return_value = None
        db = Mock()
        db.execute.return_value = existing

        generated_id, history = load_conversation_history(
            db,
            supplied_id,
            [{"role": "user", "content": "Thông tin của cuộc trò chuyện khác."}],
            "Câu hỏi mới",
        )

        self.assertNotEqual(generated_id, str(supplied_id))
        self.assertEqual(history, [])
        self.assertEqual(db.execute.call_count, 2)
        db.commit.assert_called_once()

    def test_recommendation_state_is_loaded_from_conversation_metadata(self) -> None:
        result = Mock()
        result.mappings.return_value.first.return_value = {
            "MetadataJson": json.dumps(
                {
                    "hasRecommended": True,
                    "recommendedProductIds": [8, 8, 2, True, -1],
                }
            )
        }
        db = Mock()
        db.execute.return_value = result

        state = load_recommendation_state(db, str(uuid4()))

        self.assertEqual(
            state,
            {"hasRecommended": True, "recommendedProductIds": [8, 2]},
        )

    def test_recommendation_is_persisted_only_for_products_in_latest_candidate(self) -> None:
        conversation_result = Mock()
        conversation_result.mappings.return_value.first.return_value = {
            "MetadataJson": json.dumps({"existing": "metadata"})
        }
        message_result = Mock()
        message_result.mappings.return_value.first.return_value = {
            "ToolResultJson": json.dumps(
                {
                    "recommendation_candidate": True,
                    "products": [{"MaSP": 8}, {"MaSP": 3}],
                }
            )
        }
        db = Mock()
        db.execute.side_effect = [
            conversation_result,
            message_result,
            Mock(),
        ]

        state = confirm_recommendation_displayed(db, str(uuid4()), [8])

        self.assertEqual(
            state,
            {"hasRecommended": True, "recommendedProductIds": [8]},
        )
        metadata = json.loads(db.execute.call_args.args[1]["metadata"])
        self.assertEqual(metadata["existing"], "metadata")
        self.assertTrue(metadata["hasRecommended"])
        self.assertEqual(metadata["recommendedProductIds"], [8])
        db.commit.assert_called_once()

    def test_non_candidate_products_cannot_set_recommendation_state(self) -> None:
        conversation_result = Mock()
        conversation_result.mappings.return_value.first.return_value = {
            "MetadataJson": None
        }
        message_result = Mock()
        message_result.mappings.return_value.first.return_value = {
            "ToolResultJson": json.dumps(
                {
                    "recommendation_candidate": False,
                    "products": [{"MaSP": 8}],
                }
            )
        }
        db = Mock()
        db.execute.side_effect = [conversation_result, message_result]

        with self.assertRaises(ValueError):
            confirm_recommendation_displayed(db, str(uuid4()), [8])
        db.commit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
