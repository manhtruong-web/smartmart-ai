from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from google.genai import types

from backend.app.config import settings
from backend.app.gemini_service import _build_history, _dispatch_tool, answer_with_gemini


class GeminiFunctionCallingTests(unittest.TestCase):
    def test_product_search_tool_attaches_safe_advisory_context(self) -> None:
        product = {
            "MaSP": 901,
            "TenSP": "Sữa Beta 1L",
            "product_knowledge": {
                "verified_fields": {},
                "provided_fields": {},
                "advisory_fields": {
                    "ingredients": {
                        "conflict": False,
                        "values": [{
                            "value": "Sữa tươi và đường.",
                            "source_kind": "ai_review",
                            "field_status": "NEEDS_REVIEW",
                            "identity_match": True,
                            "source_metadata": {
                                "sources": [{"url": "https://example.test/label"}],
                            },
                        }],
                    }
                },
            },
        }
        with (
            patch("backend.app.gemini_service.search_products", return_value=[product]),
            patch(
                "backend.app.gemini_service.enrich_products_with_knowledge",
                return_value=[product],
            ),
        ):
            result = _dispatch_tool(
                Mock(),
                "search_products",
                {"keyword": "Sữa Beta", "limit": 1},
            )

        model_knowledge = result["products"][0]["product_knowledge"]
        self.assertEqual(
            model_knowledge["advisory_fields"]["ingredients"]["values"][0]["value"],
            "Sữa tươi và đường.",
        )
        self.assertEqual(
            model_knowledge["advisory_fields"]["ingredients"]["values"][0]["field_status"],
            "NEEDS_REVIEW",
        )
        self.assertNotIn("source_metadata", str(model_knowledge))
        self.assertNotIn("https://", str(result))

    def test_gemini_text_parts_are_joined_and_retained_in_order(self) -> None:
        response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_text(text="Phần đầu. "),
                            types.Part.from_bytes(data=b"image-bytes", mime_type="image/png"),
                            types.Part.from_text(text="Phần tiếp theo."),
                        ],
                    )
                )
            ],
            text="Phần đầu. Phần tiếp theo.",
        )
        with (
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                return_value=response,
            ),
        ):
            result = answer_with_gemini(Mock(), "Hãy giải thích.", intent="general")

        self.assertEqual(result["answer"], "Phần đầu. Phần tiếp theo.")
        self.assertEqual(
            [part["type"] for part in result["content_parts"]],
            ["text", "image", "text"],
        )
        self.assertEqual(result["content_parts"][0]["text"], "Phần đầu. ")
        self.assertEqual(result["content_parts"][1]["mime_type"], "image/png")
        self.assertEqual(result["content_parts"][1]["data"], "aW1hZ2UtYnl0ZXM=")
        self.assertEqual(result["content_parts"][2]["text"], "Phần tiếp theo.")

    def test_general_answer_streams_text_without_using_non_streaming_api(self) -> None:
        chunks = [
            SimpleNamespace(text="RAM lưu dữ liệu tạm thời "),
            SimpleNamespace(text="còn SSD lưu trữ lâu dài."),
        ]
        streamed = []
        with (
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content_stream",
                return_value=iter(chunks),
            ) as generate_stream,
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                side_effect=AssertionError("stream path must not use non-streaming API"),
            ),
        ):
            result = answer_with_gemini(
                Mock(),
                "RAM và SSD khác nhau thế nào?",
                intent="general",
                on_text_delta=streamed.append,
            )

        self.assertEqual(
            result["answer"],
            "RAM lưu dữ liệu tạm thời còn SSD lưu trữ lâu dài.",
        )
        self.assertEqual(streamed, [chunk.text for chunk in chunks])
        generate_stream.assert_called_once()

    def test_general_question_omits_catalog_tools_and_uses_bounded_budget(self) -> None:
        response = SimpleNamespace(
            candidates=[SimpleNamespace(content=None)],
            text="RAM lưu dữ liệu tạm thời; SSD lưu dữ liệu lâu dài.",
        )
        with (
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                return_value=response,
            ) as generate_content,
        ):
            result = answer_with_gemini(
                Mock(),
                "RAM và SSD khác nhau thế nào?",
                intent="general",
            )

        config = generate_content.call_args.kwargs["config"]
        self.assertEqual(result["answer"], response.text)
        self.assertFalse(config.tools)
        self.assertEqual(config.max_output_tokens, 2048)
        contents = generate_content.call_args.kwargs["contents"]
        self.assertEqual(len(contents), 1)
        self.assertEqual(
            contents[0].parts[0].text,
            "RAM và SSD khác nhau thế nào?",
        )
        self.assertEqual(
            generate_content.call_args.kwargs["total_timeout_ms"],
            min(settings.gemini_chat_budget_ms, 90000),
        )

    def test_general_semantic_router_can_use_tools_when_explicitly_enabled(self) -> None:
        response = SimpleNamespace(
            candidates=[SimpleNamespace(content=None)],
            text="Tôi chưa tìm thấy sản phẩm phù hợp trong catalog.",
        )
        with (
            patch("backend.app.gemini_service.gemini_api_manager.is_configured", return_value=True),
            patch("backend.app.gemini_service.gemini_api_manager.generate_content", return_value=response) as generate_content,
        ):
            answer_with_gemini(Mock(), "Bạn biết mẫu laptop nào giá vừa phải không?", intent="general", enable_tools=True)

        self.assertTrue(generate_content.call_args.kwargs["config"].tools)

    def test_general_route_can_semantically_search_catalog_and_return_real_records(self) -> None:
        product = {"MaSP": 17, "TenSP": "Sữa yến mạch", "GiaBan": 32000, "SoLuongTon": 4}
        first_response = SimpleNamespace(
            candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(
                function_call=SimpleNamespace(
                    name="search_products",
                    args={"keyword": "sữa yến mạch", "limit": 3},
                )
            )]))],
            text=None,
        )
        final_response = SimpleNamespace(
            candidates=[SimpleNamespace(content=types.Content(
                role="model", parts=[types.Part.from_text(text="Có một sản phẩm phù hợp trong catalog.")]
            ))],
            text="Có một sản phẩm phù hợp trong catalog.",
        )
        with (
            patch("backend.app.gemini_service.gemini_api_manager.is_configured", return_value=True),
            patch("backend.app.gemini_service.gemini_api_manager.generate_content", side_effect=[first_response, final_response]) as generate_content,
            patch("backend.app.gemini_service.search_products", return_value=[product]),
            patch("backend.app.gemini_service.enrich_products_with_knowledge", side_effect=lambda _db, products: products),
        ):
            result = answer_with_gemini(
                Mock(), "Bạn có đồ uống từ yến mạch không?", intent="general", enable_tools=True
            )

        self.assertEqual(result["intent"], "shopping")
        self.assertEqual(result["products"], [product])
        function_response = generate_content.call_args_list[1].kwargs["contents"][-1].parts[0].function_response
        self.assertEqual(function_response.name, "search_products")

    def test_catalog_database_error_becomes_a_tool_result_and_rolls_back(self) -> None:
        from sqlalchemy.exc import OperationalError

        db = Mock()
        with patch(
            "backend.app.gemini_service.search_products",
            side_effect=OperationalError("select", {}, RuntimeError("connection lost")),
        ):
            result = _dispatch_tool(db, "search_products", {"keyword": "sữa", "limit": 3})

        self.assertIn("temporarily unavailable", result["error"])
        self.assertEqual(result["products"], [])
        db.rollback.assert_called_once()

    def test_general_food_mode_explicitly_blocks_product_rag_language(self) -> None:
        response = SimpleNamespace(
            candidates=[SimpleNamespace(content=None)],
            text="Bảo quản thực phẩm sống trong hộp sạch, kín.\n- Đậy kín trước khi làm lạnh.",
        )
        with (
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                return_value=response,
            ) as generate_content,
            patch("backend.app.gemini_service.enrich_products_with_knowledge") as enrich,
        ):
            result = answer_with_gemini(
                Mock(),
                "Thịt bò bảo quản như nào?",
                history=None,
                verified_products=None,
                intent="general",
                food_knowledge_kind="food_storage",
            )

        config = generate_content.call_args.kwargs["config"]
        self.assertEqual(result["answer"], response.text)
        self.assertIn("\n", result["answer"])
        self.assertFalse(config.tools)
        self.assertIn("No catalog or product RAG context", config.system_instruction)
        self.assertIn("Never mention a provided file", config.system_instruction)
        enrich.assert_not_called()

    def test_contextual_product_group_mode_uses_history_without_catalog_tools(self) -> None:
        response = SimpleNamespace(
            candidates=[SimpleNamespace(content=None)],
            text="Công thức và lượng đường tùy thương hiệu.",
        )
        history = [
            {"role": "user", "content": "Sữa dành cho người cao tuổi"},
            {"role": "assistant", "content": "Có các nhóm sữa ít béo và sữa không thêm đường."},
        ]
        with (
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                return_value=response,
            ) as generate_content,
        ):
            answer_with_gemini(
                Mock(),
                "Có bao nhiêu đường?",
                history=history,
                intent="general",
                enable_tools=False,
                general_knowledge_mode=True,
            )

        config = generate_content.call_args.kwargs["config"]
        self.assertFalse(config.tools)
        self.assertIn("Use the current question and recent conversation", config.system_instruction)
        self.assertIn("do not ask for a brand name merely to answer general knowledge", config.system_instruction)
        self.assertIn("do not give numeric grams", config.system_instruction)
        self.assertIn("tách từng ý thành một", config.system_instruction)
        self.assertIn("đặt tiêu đề riêng trên", config.system_instruction)
        self.assertIn("không tự ý bỏ", config.system_instruction)
        self.assertIn("không tự tạo công dụng", config.system_instruction)
        contents = generate_content.call_args.kwargs["contents"]
        self.assertIn("Sữa dành cho người cao tuổi", contents[0].parts[0].text)

    def test_product_group_mode_removes_unverified_numeric_nutrition_claims(self) -> None:
        text = "Sữa ít béo có khoảng 12 gram đường mỗi cốc. Công thức thay đổi theo thương hiệu."
        response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text=text)],
                    )
                )
            ],
            text=text,
        )
        with (
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                return_value=response,
            ),
        ):
            result = answer_with_gemini(
                Mock(),
                "Có bao nhiêu đường?",
                intent="general",
                enable_tools=False,
                general_knowledge_mode=True,
            )

        self.assertNotIn("12 gram", result["answer"])
        self.assertIn("Công thức thay đổi", result["answer"])
        self.assertIn(
            "Thành phần và hàm lượng có thể khác nhau tùy sản phẩm",
            result["answer"],
        )
        self.assertEqual(result["content_parts"][0]["text"], result["answer"])

    def test_streamed_product_group_answer_is_sanitized_before_emitting(self) -> None:
        chunks = [SimpleNamespace(text="Sữa có khoảng 12 gram đường mỗi cốc.")]
        streamed = []
        with (
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content_stream",
                return_value=iter(chunks),
            ),
        ):
            result = answer_with_gemini(
                Mock(),
                "Có bao nhiêu đường?",
                intent="general",
                enable_tools=False,
                general_knowledge_mode=True,
                on_text_delta=streamed.append,
            )

        self.assertNotIn("12 gram", "".join(streamed))
        self.assertEqual(streamed, [result["answer"]])

    def test_chat_budget_can_use_configured_value_up_to_hard_limit(self) -> None:
        response = SimpleNamespace(
            candidates=[SimpleNamespace(content=None)],
            text="Câu trả lời ngắn.",
        )
        with (
            patch.object(settings, "gemini_chat_budget_ms", 90000),
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                return_value=response,
            ) as generate_content,
        ):
            answer_with_gemini(
                Mock(),
                "Câu hỏi kiến thức chung.",
                intent="general",
            )

        self.assertEqual(
            generate_content.call_args.kwargs["total_timeout_ms"],
            90000,
        )

    def test_history_is_limited_and_duplicate_messages_are_removed(self) -> None:
        history = [
            {"role": "user", "content": "old"},
            {"role": "user", "content": "repeat"},
            {"role": "user", "content": "repeat"},
            {"role": "assistant", "content": "A" * 1500},
            *[
                {"role": "user", "content": f"message {index}"}
                for index in range(6)
            ],
        ]

        contents = _build_history(history)
        texts = [item.parts[0].text for item in contents]

        self.assertNotIn("old", texts)
        self.assertEqual(texts.count("repeat"), 1)
        self.assertLessEqual(max(map(len, texts)), 1000)

    def test_function_response_uses_supported_user_role(self) -> None:
        function_call = SimpleNamespace(name="list_categories", args={})
        first_response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[SimpleNamespace(function_call=function_call)]
                    )
                )
            ],
            text=None,
        )
        final_response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text="Có 10 danh mục.")],
                    )
                )
            ],
            text="Có 10 danh mục.",
        )

        with (
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                side_effect=[first_response, final_response],
            ) as generate_content,
            patch("backend.app.gemini_service.list_categories", return_value=[]),
        ):
            result = answer_with_gemini(Mock(), "Liệt kê danh mục.")

        self.assertEqual(result["answer"], "Có 10 danh mục.")
        self.assertEqual(result["suggestions"], [])
        second_request_contents = generate_content.call_args_list[1].kwargs["contents"]
        self.assertEqual(second_request_contents[-1].role, "user")
        self.assertIsNotNone(second_request_contents[-1].parts[0].function_response)


if __name__ == "__main__":
    unittest.main()
