from __future__ import annotations

import json
import unittest
import csv
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch
from uuid import uuid4

from google.genai import types

from backend.app.assistant import (
    ChatIntent,
    _build_product_info_answer_from_knowledge,
    _gemini_product_advice_fallback,
    _infer_question_domain,
    _requested_product_knowledge_field,
    answer_product_information_from_json,
    answer_question,
    detect_intent,
    sanitize_user_facing_answer,
)
from backend.app.config import settings
from backend.app.conversation_service import _summarize_history
from backend.app.gemini_service import answer_with_gemini
from backend.app.product_knowledge import (
    ProductKnowledgeLoadError,
    _knowledge_from_row,
    _json_product_knowledge,
    enrich_products_with_knowledge,
    load_official_product_knowledge,
    search_official_product_knowledge,
)
from backend.app.products import search_products_by_verified_knowledge
from backend.app.web_search import (
    _bing_html_search,
    _product_page_record,
    _search_provider,
    search_web,
    search_web_with_status,
)
from scripts.import_products_knowledge import (
    build_verified_payload,
    load_products,
    load_supplied_product_files,
)


class ProductKnowledgeTests(unittest.TestCase):
    def test_sql_verified_status_without_full_checklist_is_downgraded(self) -> None:
        knowledge = _knowledge_from_row(
            {
                "MaSP": 88002,
                "ThanhPhan": "Sữa tươi và đường.",
                "TruongDaXacMinhJson": '["ingredients"]',
                "NguonDuLieuJson": json.dumps(
                    {
                        "ingredients": {
                            "ten_nguon": "Nhãn sản phẩm",
                            "tham_chieu": "https://manufacturer.example/label",
                        }
                    }
                ),
                "TrangThaiXacMinh": "verified",
            }
        )

        self.assertEqual(knowledge["status"], "partially_verified")
        self.assertEqual(
            knowledge["verified_fields"]["ingredients"]["value"],
            "Sữa tươi và đường.",
        )

    def test_product_search_does_not_misread_possessive_cua_as_fish_category(self) -> None:
        intent = detect_intent(
            "Tìm Sữa tươi Vinamilk có đường 1L của thương hiệu Vinamilk"
        )

        self.assertEqual(intent.kind, "search")
        self.assertEqual(intent.category, "milk")
        self.assertIn("sua tuoi vinamilk", intent.keyword)

    def test_volume_question_uses_verified_category_attribute(self) -> None:
        question = "Sữa tươi organic 1L có dung tích bao nhiêu?"
        source_url = (
            "https://thmilk.vn/thong-bao-ra-mat-san-pham-moi-sua-tuoi-tiet-trung-"
            "huu-co-th-true-milk-organic-nguyen-chat-1-lit/"
        )
        product = {
            "TenSP": "Sữa tươi organic 1L",
            "ThuongHieu": "TH true MILK",
            "product_knowledge": {
                "verified_fields": {
                    "category_attributes": {
                        "volume": {
                            "value": "1 lít.",
                            "source": {
                                "source_name": "TH true MILK official",
                                "reference": source_url,
                            },
                        }
                    }
                }
            },
        }

        self.assertEqual(
            _requested_product_knowledge_field(question),
            "category_attributes.volume",
        )
        answer = _build_product_info_answer_from_knowledge(question, [product])

        self.assertIn("Dung tích: 1 lít.", answer)
        self.assertIn(source_url, answer)

    def test_volume_question_matches_the_verified_organic_product(self) -> None:
        matches = search_official_product_knowledge(
            "Sữa tươi organic 1L có dung tích bao nhiêu?",
            limit=5,
        )

        self.assertEqual(matches[0]["MaSP"], 17)
        self.assertEqual(
            matches[0]["product_knowledge"]["verified_fields"]["category_attributes"]["volume"]["value"],
            "1 lít.",
        )

    def test_verified_catalog_search_fails_closed_when_sql_schema_is_unavailable(self) -> None:
        db = Mock()
        db.get_bind.return_value = SimpleNamespace(
            dialect=SimpleNamespace(name="sqlite")
        )
        db.execute.side_effect = RuntimeError("missing knowledge table")

        result = search_products_by_verified_knowledge(db, "Vinamilk", limit=1)

        self.assertEqual(result, [])
        db.rollback.assert_called_once_with()

    def test_only_verified_fields_with_source_references_reach_chat_context(self) -> None:
        db = Mock()
        db.execute.side_effect = [
            Mock(scalar=Mock(return_value=1)),
            Mock(
                mappings=Mock(
                    return_value=Mock(
                        all=Mock(
                            return_value=[
                                {
                                    "MaSP": 2,
                                    "MoTaChiTiet": "Sữa tươi tiệt trùng không đường.",
                                    "ThanhPhan": "Sữa tươi",
                                    "HuongVi": "Vị ngọt",
                                    "ThongTinDinhDuongJson": json.dumps(
                                        {
                                            "calcium_mg": 120,
                                            "sugar_g": 4.7,
                                            "protein_g": 3.2,
                                        }
                                    ),
                                    "CongDung": "Uống trực tiếp hoặc dùng cùng ngũ cốc.",
                                    "DoiTuongSuDung": None,
                                    "HuongDanSuDung": None,
                                    "CachBaoQuan": None,
                                    "QuyCachDongGoi": None,
                                    "NguonGoc": None,
                                    "ThongTinHanSuDung": None,
                                    "ThuocTinhDanhMucJson": json.dumps(
                                        {"do_ngot": "thấp", "kich_thuoc": "1L"}
                                    ),
                                    "TruongDaXacMinhJson": json.dumps(
                                        [
                                            "ingredients",
                                            "detailed_description",
                                            "nutrition.calcium_mg",
                                            "nutrition.protein_g",
                                            "category_attributes.do_ngot",
                                        ]
                                    ),
                                    "NguonDuLieuJson": json.dumps(
                                        {
                                            "ingredients": {
                                                "ten_nguon": "Nhãn sản phẩm",
                                                "tham_chieu": "Ảnh nhãn mặt sau",
                                            },
                                            "uses": {
                                                "ten_nguon": "Tệp được cung cấp",
                                                "tham_chieu": "Nguồn sản phẩm tham khảo",
                                            },
                                            "detailed_description": {
                                                "ten_nguon": "SQL Server dbo.SanPham.MoTa",
                                                "tham_chieu": "dbo.SanPham.MoTa",
                                            },
                                            "nutrition.calcium_mg": {
                                                "ten_nguon": "Nhãn sản phẩm",
                                                "tham_chieu": "Ảnh bảng dinh dưỡng",
                                            },
                                            "nutrition.protein_g": {
                                                "ten_nguon": "Nhãn sản phẩm",
                                                "tham_chieu": "Ảnh bảng dinh dưỡng",
                                            },
                                            "category_attributes.do_ngot": {
                                                "ten_nguon": "Tài liệu nhà sản xuất",
                                                "tham_chieu": "Trang thông số sản phẩm",
                                            },
                                        }
                                    ),
                                    "TrangThaiXacMinh": "partially_verified",
                                }
                            ]
                        )
                    )
                )
            ),
        ]

        result = enrich_products_with_knowledge(
            db,
            [{"MaSP": 2, "TenSP": "Sữa tươi không đường"}],
        )

        knowledge = result[0]["product_knowledge"]
        verified = knowledge["verified_fields"]
        self.assertEqual(knowledge["status"], "partially_verified")
        self.assertEqual(
            knowledge["available_fields"],
            [
                "category_attributes.do_ngot",
                "category_attributes.kich_thuoc",
                "detailed_description",
                "flavor",
                "ingredients",
                "nutrition.calcium_mg",
                "nutrition.protein_g",
                "nutrition.sugar_g",
                "uses",
            ],
        )
        self.assertEqual(
            knowledge["unverified_fields"],
            [
                "category_attributes.kich_thuoc",
                "flavor",
                "nutrition.sugar_g",
                "uses",
            ],
        )
        self.assertEqual(
            verified["detailed_description"]["value"],
            "Sữa tươi tiệt trùng không đường.",
        )
        self.assertEqual(verified["ingredients"]["value"], "Sữa tươi")
        self.assertEqual(verified["nutrition"]["calcium_mg"]["value"], 120)
        self.assertEqual(verified["nutrition"]["protein_g"]["value"], 3.2)
        self.assertEqual(
            verified["category_attributes"]["do_ngot"]["value"],
            "thấp",
        )
        self.assertNotIn("flavor", verified)
        self.assertNotIn("sugar_g", verified.get("nutrition", {}))
        self.assertNotIn("kich_thuoc", verified.get("category_attributes", {}))
        self.assertEqual(
            knowledge["provided_fields"]["uses"]["value"],
            "Uống trực tiếp hoặc dùng cùng ngũ cốc.",
        )
        self.assertNotIn("uses", verified)

    def test_missing_migration_is_reported_instead_of_claiming_details(self) -> None:
        db = Mock()
        db.execute.return_value.scalar.return_value = 0

        products = enrich_products_with_knowledge(
            db,
            [{"MaSP": 20, "TenSP": "Sữa bắp Nuti 180ml"}],
        )

        knowledge = products[0]["product_knowledge"]
        self.assertEqual(knowledge["status"], "schema_not_installed")
        self.assertEqual(knowledge["verified_fields"], {})
        self.assertEqual(knowledge["provided_fields"], {})
        self.assertEqual(
            set(knowledge["available_fields"]),
            set(knowledge["unverified_fields"]),
        )
        self.assertEqual(db.execute.call_count, 1)

    def test_general_questions_are_not_routed_to_product_search(self) -> None:
        db = Mock()

        with (
            patch("backend.app.assistant.answer_with_gemini", return_value={
                "answer": "Cách giải phương trình bậc hai là...",
                "products": [],
                "source": "gemini",
                "intent": "general",
            }) as mock_answer,
            patch("backend.app.assistant.search_products") as mock_search,
        ):
            result = answer_question(
                db,
                "Giải phương trình bậc hai x^2 - 5x + 6 = 0",
            )

        self.assertEqual(result["source"], "gemini")
        mock_answer.assert_called_once()
        mock_search.assert_not_called()

    def test_general_explanation_does_not_follow_a_false_keyword_product_match(self) -> None:
        db = Mock()
        with (
            patch("backend.app.assistant.answer_with_gemini", return_value={
                "answer": "Mạng nơ-ron học mẫu từ dữ liệu đầu vào.",
                "products": [],
                "source": "gemini",
                "intent": "general",
            }) as mock_answer,
            patch("backend.app.assistant.search_products") as mock_search,
        ):
            result = answer_question(db, "Giải thích mạng nơ-ron hoạt động thế nào?")

        self.assertEqual(result["intent"], "general")
        self.assertTrue(mock_answer.call_args.kwargs["enable_tools"])
        mock_search.assert_not_called()

    def test_gemini_semantic_product_route_uses_external_flow_after_empty_catalog(self) -> None:
        db = Mock()
        reference = {
            "answer": "Chưa có sản phẩm trong catalog; đây là nguồn tham khảo.",
            "products": [],
            "reference_products": [{"name": "Laptop reference", "source_url": "https://example.com/laptop"}],
            "intent": "product_search",
            "source": "internet",
        }
        with (
            patch("backend.app.assistant.detect_intent", return_value=ChatIntent("general")),
            patch("backend.app.assistant._infer_question_domain", return_value="general"),
            patch("backend.app.assistant.answer_with_gemini", return_value={
                "answer": "Không có bản ghi phù hợp trong catalog.",
                "products": [],
                "source": "gemini",
                "intent": "shopping",
            }) as mock_answer,
            patch("backend.app.assistant._reference_search_answer", return_value=reference) as mock_reference,
            patch.object(settings, "product_web_search_enabled", True),
        ):
            result = answer_question(db, "Bạn gợi ý laptop nào giá vừa phải?")

        self.assertEqual(result["source"], "internet")
        self.assertEqual(result["reference_products"][0]["name"], "Laptop reference")
        self.assertTrue(mock_answer.call_args.kwargs["enable_tools"])
        mock_reference.assert_called_once()

    @patch("backend.app.web_search._web_opener")
    def test_web_search_returns_external_results(self, mock_web_opener: Mock) -> None:
        mock_context = Mock()
        mock_context.status = 200
        mock_context.read.return_value = json.dumps({
            "Heading": "Giá vàng hôm nay",
            "AbstractText": "Giá vàng đang biến động trong ngày.",
            "AbstractURL": "https://example.com/vang",
            "RelatedTopics": [{
                "Text": "Giá vàng niêm yết tại SJC - https://example.com/sjc",
                "FirstURL": "https://example.com/sjc",
            }],
        }).encode("utf-8")
        mock_web_opener.return_value.open.return_value.__enter__ = Mock(return_value=mock_context)
        mock_web_opener.return_value.open.return_value.__exit__ = Mock(return_value=None)

        results = search_web("giá vàng hôm nay", limit=2)

        self.assertTrue(results)
        self.assertIn("https://example.com/vang", results[0]["url"])

    @patch("backend.app.web_search._web_opener")
    def test_web_search_extracts_regular_results_and_reports_status(self, mock_web_opener: Mock) -> None:
        html = """
        <div class="result results_links">
          <a class="result__a" href="https://www.vinamilk.com.vn/products/senior-milk">Sữa cho người cao tuổi | Vinamilk</a>
          <a class="result__snippet">Dòng sữa dinh dưỡng dành cho người từ 60 tuổi trở lên.</a>
        </div>
        """
        mock_context = Mock()
        mock_context.status = 200
        mock_context.read.return_value = html.encode("utf-8")
        mock_web_opener.return_value.open.return_value.__enter__ = Mock(return_value=mock_context)
        mock_web_opener.return_value.open.return_value.__exit__ = Mock(return_value=None)

        results, status = search_web_with_status("sữa người cao tuổi", limit=3)

        self.assertEqual(status, "ok")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], "https://www.vinamilk.com.vn/products/senior-milk")
        self.assertIn("60 tuổi", results[0]["snippet"])

    @patch("backend.app.web_search._web_opener")
    def test_web_search_tries_json_endpoint_when_html_search_errors(self, mock_web_opener: Mock) -> None:
        payload = Mock()
        payload.read.return_value = json.dumps({
            "Heading": "Senior milk",
            "AbstractText": "Nutrition for adults aged 60 years and older.",
            "AbstractURL": "https://www.vinamilk.com.vn/products/senior-milk",
        }).encode("utf-8")
        response = Mock()
        response.status = 200
        response.__enter__ = Mock(return_value=payload)
        response.__exit__ = Mock(return_value=None)
        mock_web_opener.return_value.open.side_effect = [OSError("HTML search blocked"), response]

        results, status = search_web_with_status("senior milk", limit=3)

        self.assertEqual(status, "ok")
        self.assertEqual(results[0]["url"], "https://www.vinamilk.com.vn/products/senior-milk")
        self.assertEqual(mock_web_opener.return_value.open.call_count, 2)

    @patch("backend.app.web_search._web_opener")
    def test_web_search_reports_unavailable_when_both_endpoints_fail(self, mock_web_opener: Mock) -> None:
        mock_web_opener.return_value.open.side_effect = [OSError("HTML search blocked"), OSError("JSON search blocked")]

        results, status = search_web_with_status("senior milk", limit=3)

        self.assertEqual(results, [])
        self.assertEqual(status, "unavailable")
        self.assertEqual(mock_web_opener.return_value.open.call_count, 3)

    @patch("backend.app.web_search._web_opener")
    def test_bing_product_search_unwraps_official_result_urls(self, mock_web_opener: Mock) -> None:
        import base64

        target_url = "https://www.anlene.com/vn/vi/products/powders/anlene-total-10"
        encoded_target = "a1" + base64.urlsafe_b64encode(target_url.encode("utf-8")).decode("ascii").rstrip("=")
        body = f"""
        <ol>
          <li class="b_algo">
            <h2><a href="https://www.bing.com/ck/a?u={encoded_target}">Sữa bột Total 10</a></h2>
            <div class="b_caption"><p>Dành cho người lớn tuổi.</p></div>
          </li>
        </ol>
        """
        response = Mock()
        response.status = 200
        response.read.return_value = body.encode("utf-8")
        mock_web_opener.return_value.open.return_value.__enter__ = Mock(return_value=response)
        mock_web_opener.return_value.open.return_value.__exit__ = Mock(return_value=None)

        results = _bing_html_search("sữa người cao tuổi", limit=3)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], target_url)
        self.assertEqual(results[0]["title"], "Sữa bột Total 10")

    def test_product_search_uses_bing_first_and_duckduckgo_as_fallback(self) -> None:
        expected = [{"title": "Official product", "url": "https://anlene.com/product", "snippet": ""}]
        with (
            patch("backend.app.web_search._bing_html_search", return_value=expected) as bing,
            patch("backend.app.web_search._duckduckgo_search") as duckduckgo,
        ):
            results = _search_provider("senior milk", limit=3, product_search=True)

        self.assertEqual(results, expected)
        bing.assert_called_once()
        duckduckgo.assert_not_called()

    def test_general_web_search_falls_back_to_bing_when_duckduckgo_is_empty(self) -> None:
        expected = [{"title": "Current reference", "url": "https://example.com/page", "snippet": "Verified text"}]
        with (
            patch.object(settings, "web_search_provider", "duckduckgo"),
            patch("backend.app.web_search._duckduckgo_search", return_value=[]) as duckduckgo,
            patch("backend.app.web_search._bing_html_search", return_value=expected) as bing,
        ):
            results = _search_provider("weather today", limit=3)

        self.assertEqual(results, expected)
        duckduckgo.assert_called_once()
        bing.assert_called_once()

    def test_general_web_search_falls_back_to_bing_after_provider_error(self) -> None:
        expected = [{"title": "Reference", "url": "https://example.com/page", "snippet": "Text"}]
        with (
            patch.object(settings, "web_search_provider", "duckduckgo"),
            patch("backend.app.web_search._duckduckgo_search", side_effect=TimeoutError("timeout")),
            patch("backend.app.web_search._bing_html_search", return_value=expected),
        ):
            self.assertEqual(_search_provider("current question", limit=2), expected)

    @patch("backend.app.web_search._web_opener")
    def test_official_product_page_can_supply_visible_audience_and_packshot(self, mock_web_opener: Mock) -> None:
        page = """
        <html><head>
          <meta name="template" content="anlenerevamp-product-page">
          <meta name="keywords" content="40+, Sữa bột">
          <title>Sữa bột Total 10</title>
        </head><body>
          <p>Hệ dưỡng chất TotalMax cung cấp dinh dưỡng đầy đủ và cân đối.</p>
          <h3>Anlene TOTAL 10 phù hợp với những ai</h3>
          <p>Anlene TOTAL 10 phù hợp với người lớn tuổi.</p>
          <img src="/products/total-10-packshot.png" alt="Sữa bột Total 10">
        </body></html>
        """
        response = Mock()
        response.geturl.return_value = "https://www.anlene.com/vn/vi/products/powders/anlene-total-10"
        response.read.return_value = page.encode("utf-8")
        mock_web_opener.return_value.open.return_value.__enter__ = Mock(return_value=response)
        mock_web_opener.return_value.open.return_value.__exit__ = Mock(return_value=None)

        record = _product_page_record(response.geturl.return_value, timeout=2)

        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["name"], "Sữa bột Total 10")
        self.assertIn("người lớn tuổi", str(record["audience"]))
        self.assertEqual(record["category"], "Sữa bột")
        self.assertEqual(record["image_url"], "https://www.anlene.com/products/total-10-packshot.png")

    def test_history_summary_compacts_old_context(self) -> None:
        history = [
            {"role": "user", "content": f"Câu hỏi {index}"}
            for index in range(1, 16)
        ]

        compact = _summarize_history(history)

        self.assertLess(len(compact), len(history))
        self.assertTrue(any("Tóm tắt ngữ cảnh" in item["content"] for item in compact))

    def test_question_bank_has_ten_cases_for_every_catalog_category(self) -> None:
        question_file = (
            Path(__file__).resolve().parents[1]
            / "backend"
            / "knowledge"
            / "product_knowledge_test_questions.json"
        )
        question_bank = json.loads(question_file.read_text(encoding="utf-8"))
        categories = question_bank["categories"]

        self.assertEqual(question_bank["case_count"], 100)
        self.assertEqual(len(categories), 10)
        self.assertTrue(all(len(item["questions"]) == 10 for item in categories))
        ids = [
            question["id"]
            for category in categories
            for question in category["questions"]
        ]
        self.assertEqual(len(set(ids)), 100)

    def test_general_question_bank_has_fifty_plus_multi_domain_cases(self) -> None:
        question_file = (
            Path(__file__).resolve().parents[1]
            / "backend"
            / "knowledge"
            / "general_question_bank.json"
        )
        question_bank = json.loads(question_file.read_text(encoding="utf-8"))
        categories = question_bank["categories"]

        self.assertEqual(question_bank["case_count"], 60)
        self.assertGreaterEqual(len(categories), 9)
        self.assertTrue(all(len(item["questions"]) >= 6 for item in categories))
        ids = [
            question["id"]
            for category in categories
            for question in category["questions"]
        ]
        self.assertEqual(len(ids), 60)
        self.assertEqual(len(set(ids)), 60)

    def test_general_domain_router_prioritizes_math_and_programming_questions(self) -> None:
        self.assertEqual(_infer_question_domain("Giải phương trình bậc hai x^2 - 5x + 6 = 0"), "general")
        self.assertEqual(_infer_question_domain("Viết hàm Python kiểm tra số nguyên tố"), "general")
        self.assertEqual(_infer_question_domain("Nước giặt OMO 2.7kg có giá bao nhiêu và còn hàng không"), "shopping")

    def test_budget_shopping_requests_are_not_routed_as_recipe_questions(self) -> None:
        db = Mock()
        products = [
            {"MaSP": 10, "TenSP": "Sữa tươi ít đường", "DanhMuc": "Sữa", "GiaBan": 45000, "SoLuongTon": 5},
            {"MaSP": 11, "TenSP": "Sữa tươi không đường", "DanhMuc": "Sữa", "GiaBan": 52000, "SoLuongTon": 4},
        ]

        with (
            patch("backend.app.assistant.answer_with_gemini", return_value={
                "answer": "Dưới 150000 đồng, tôi có 2 lựa chọn phù hợp.",
                "products": products,
                "source": "gemini",
                "intent": "shopping",
            }),
            patch("backend.app.assistant.search_products", return_value=products),
            patch("backend.app.assistant.is_recipe_question", return_value=True),
            patch("backend.app.assistant.build_recipe_consultation") as mock_recipe,
        ):
            result = __import__("backend.app.assistant", fromlist=["answer_question"]).answer_question(
                db,
                "Tôi muốn chọn sản phẩm theo ngân sách 150000 đồng, gợi ý cho tôi 3 lựa chọn.",
            )

        self.assertEqual(result["intent"], "shopping")
        self.assertEqual(result["source"], "gemini")
        mock_recipe.assert_not_called()


class OfficialProductKnowledgeJsonTests(unittest.TestCase):
    def _fixture_path(self, data: object) -> Path:
        path = Path(__file__).resolve().parents[1] / ".tmp" / f"official-knowledge-{uuid4().hex}.json"
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    @staticmethod
    def _verified_product() -> dict:
        return {
            "ma_san_pham": 88001,
            "ten_san_pham": "Sữa tươi Nhãn mẫu có đường 1L",
            "ten_goi_khac": ["Nhãn mẫu Fresh Milk Sweetened 1L"],
            "thuong_hieu": "Nhãn mẫu",
            "danh_muc": "Sữa",
            "don_vi_tinh": "Hộp",
            "chatbot_usable": True,
            "trang_thai_xac_minh": "verified_partial",
            "thanh_phan": "Sữa tươi và đường.",
            "thong_tin_chi_tiet": {
                "thanh_phan": "Sữa tươi và đường.",
                "thong_tin_dinh_duong": {
                    "duong_tong_so": "7 g/100ml",
                    "nang_luong": "60 kcal/100ml",
                },
            },
            "verified_fields": {
                "ingredients": {
                    "value": "Sữa tươi và đường.",
                    "verification_status": "verified",
                    "source": {
                        "source_name": "Nhãn nhà sản xuất",
                        "reference": "https://manufacturer.example/label",
                        "field": "ingredients",
                        "verification_status": "verified",
                        "loai_nguon": "official_manufacturer",
                    },
                },
                "nutrition.duong_tong_so": {
                    "value": "7 g/100ml",
                    "verification_status": "verified",
                    "source": {
                        "source_name": "Bảng dinh dưỡng",
                        "reference": "https://manufacturer.example/nutrition",
                        "field": "nutrition.duong_tong_so",
                        "verification_status": "verified",
                        "loai_nguon": "official_manufacturer",
                    },
                },
                "nutrition.energy": {
                    "value": "60 kcal/100ml",
                    "verification_status": "verified",
                    "source": {
                        "source_name": "Bảng dinh dưỡng",
                        "reference": "https://manufacturer.example/nutrition",
                    },
                },
            },
        }

    def test_source_verified_vinamilk_entry_is_available_to_chatbot_search(self) -> None:
        question = "thành phần của sữa Vinamilk có đường 1L"
        intent = detect_intent(question)
        matches = search_official_product_knowledge(question)

        self.assertEqual(intent.kind, "product_information")
        self.assertEqual(intent.category, "milk")
        self.assertEqual(matches[0]["MaSP"], 1)
        knowledge = matches[0]["product_knowledge"]
        self.assertEqual(knowledge["status"], "partially_verified")
        self.assertIn("ingredients", knowledge["verified_fields"])
        self.assertEqual(
            knowledge["verified_fields"]["ingredients"]["source"]["source_name"],
            "Vinamilk official product page (sweetened 1L)",
        )

    def test_unverified_variants_are_not_available_to_chatbot_search(self) -> None:
        self.assertEqual(
            [item["MaSP"] for item in search_official_product_knowledge(
                "thành phần của sữa Vinamilk có đường 1000ml"
            )],
            [1],
        )
        self.assertEqual(
            [item["MaSP"] for item in search_official_product_knowledge(
                "thành phần của sữa Vinamilk không đường 1 lít"
            )],
            [2],
        )
        self.assertEqual(
            search_official_product_knowledge("thành phần của sữa Vinamilk có đường 500ml"),
            [],
        )

    def test_status_alias_and_field_source_are_required_per_field(self) -> None:
        path = self._fixture_path({"products": [self._verified_product()]})
        product = search_official_product_knowledge(
            "thành phần sữa Nhãn mẫu có đường 1L",
            path=path,
        )[0]
        knowledge = product["product_knowledge"]

        self.assertEqual(knowledge["status"], "partially_verified")
        self.assertEqual(
            knowledge["verified_fields"]["ingredients"]["value"],
            "Sữa tươi và đường.",
        )
        self.assertEqual(
            knowledge["verified_fields"]["nutrition"]["duong_tong_so"]["value"],
            "7 g/100ml",
        )
        self.assertNotIn("nang_luong", knowledge["verified_fields"].get("nutrition", {}))
        self.assertEqual(
            knowledge["rejection_reasons"]["nutrition.nang_luong"],
            "missing_field_source",
        )

    def test_primary_file_does_not_accept_approved_fields(self) -> None:
        product = self._verified_product()
        product.pop("verified_fields")
        product["approved_fields"] = {
            "ingredients": {
                "value": "Sữa tươi và đường.",
                "verification_status": "verified",
                "source": {
                    "source_name": "Nhãn nhà sản xuất",
                    "reference": "https://manufacturer.example/label",
                    "field": "ingredients",
                    "verification_status": "verified",
                    "loai_nguon": "official_manufacturer",
                },
            }
        }
        path = self._fixture_path([product])

        self.assertEqual(
            search_official_product_knowledge(
                "thành phần sữa Nhãn mẫu có đường 1L",
                path=path,
            ),
            [],
        )

    def test_draft_file_does_not_accept_verified_fields(self) -> None:
        product = self._verified_product()
        product.pop("verified_fields")
        path = self._fixture_path(
            {
                "verification_policy": "approved_fields only",
                "products": [product],
            }
        )

        self.assertEqual(
            search_official_product_knowledge(
                "thành phần sữa Nhãn mẫu có đường 1L",
                path=path,
            ),
            [],
        )

    def test_product_name_and_brand_are_independently_source_allowlisted(self) -> None:
        for source_kind, allowlist_name in (
            ("primary", "verified_fields"),
            ("draft", "approved_fields"),
        ):
            with self.subTest(source_kind=source_kind):
                product = self._verified_product()
                product["trang_thai_xac_minh"] = "verified_partial"
                if source_kind == "draft":
                    product.pop("verified_fields")
                    product["_knowledge_source_kind"] = "draft"

                product[allowlist_name] = {
                    field: {
                        "value": value,
                        "verification_status": "verified",
                        "source": {
                            "source_name": "Product page",
                            "reference": "https://manufacturer.example/product",
                            "field": field,
                            "verification_status": "verified",
                            "loai_nguon": "official_manufacturer",
                        },
                    }
                    for field, value in (
                        ("product_name", product["ten_san_pham"]),
                        ("brand", product["thuong_hieu"]),
                    )
                }

                knowledge = _json_product_knowledge(product)

                self.assertEqual(knowledge["status"], "partially_verified")
                self.assertEqual(
                    knowledge["verified_fields"]["product_name"]["value"],
                    product["ten_san_pham"],
                )
                self.assertEqual(
                    knowledge["verified_fields"]["brand"]["value"],
                    product["thuong_hieu"],
                )
                self.assertNotIn("product_name", knowledge["unverified_fields"])
                self.assertNotIn("brand", knowledge["unverified_fields"])

    def test_field_source_must_identify_the_claimed_field(self) -> None:
        product = self._verified_product()
        product["verified_fields"]["ingredients"]["source"]["field"] = "uses"
        path = self._fixture_path({"products": [product]})
        match = search_official_product_knowledge(
            "thành phần sữa Nhãn mẫu có đường 1L",
            path=path,
        )[0]

        self.assertNotIn("ingredients", match["product_knowledge"]["verified_fields"])
        self.assertIn(
            "ingredients",
            match["product_knowledge"]["unverified_fields"],
        )

    def test_field_allowlist_without_value_entry_is_not_evidence(self) -> None:
        product = self._verified_product()
        source = product["verified_fields"]["ingredients"]["source"]
        product["verified_fields"] = ["ingredients"]
        product["field_sources"] = {"ingredients": source}
        knowledge = _json_product_knowledge(product)

        self.assertNotIn("ingredients", knowledge["verified_fields"])

    def test_field_evidence_rejects_unverified_or_ineligible_sources(self) -> None:
        invalid_sources = (
            ("verification_status", "unverified"),
            ("loai_nguon", "user_submitted"),
            ("reference", "http://manufacturer.example/label"),
        )
        for key, value in invalid_sources:
            with self.subTest(key=key, value=value):
                product = self._verified_product()
                product["verified_fields"]["ingredients"]["source"][key] = value
                knowledge = _json_product_knowledge(product)

                self.assertNotIn("ingredients", knowledge["verified_fields"])
                self.assertEqual(
                    knowledge["rejection_reasons"]["ingredients"],
                    "missing_field_source",
                )

        product = self._verified_product()
        product["verified_fields"]["ingredients"]["verification_status"] = "unverified"
        knowledge = _json_product_knowledge(product)

        self.assertNotIn("ingredients", knowledge["verified_fields"])
        self.assertEqual(
            knowledge["rejection_reasons"]["ingredients"],
            "field_not_explicitly_verified",
        )

    def test_verified_status_requires_all_required_fields_and_identity_evidence(self) -> None:
        product = self._verified_product()
        product["trang_thai_xac_minh"] = "verified"
        knowledge = _json_product_knowledge(product)

        self.assertEqual(knowledge["status"], "partially_verified")
        self.assertEqual(
            knowledge["rejection_reasons"]["verification_status"],
            "incomplete_required_fields_or_product_identity",
        )

    def test_complete_verified_status_requires_full_checklist(self) -> None:
        product = self._verified_product()
        product["trang_thai_xac_minh"] = "verified"
        product["thong_tin_chi_tiet"] = {}
        scalar_values = {
            "detailed_description": ("mo_ta_chi_tiet", "Mô tả sản phẩm."),
            "ingredients": ("thanh_phan", "Sữa tươi và đường."),
            "flavor": ("huong_vi", "Vị tự nhiên."),
            "uses": ("cong_dung", "Dùng làm thực phẩm."),
            "target_users": ("doi_tuong_su_dung", "Người trưởng thành."),
            "usage_instructions": ("huong_dan_su_dung", "Dùng theo hướng dẫn."),
            "storage_instructions": ("cach_bao_quan", "Bảo quản nơi khô mát."),
            "packaging": ("quy_cach_dong_goi", "Hộp 1 lít."),
            "origin": ("nguon_goc", "Việt Nam."),
            "shelf_life_information": ("thong_tin_han_su_dung", "Hạn dùng theo nhãn."),
        }
        verified_fields = {}
        for field, (raw_key, value) in scalar_values.items():
            product[raw_key] = value
            verified_fields[field] = {
                "value": value,
                "verification_status": "verified",
                "source": {
                    "source_name": "Nhà sản xuất",
                    "reference": "https://manufacturer.example/product",
                    "field": field,
                    "verification_status": "verified",
                    "loai_nguon": "official_manufacturer",
                },
            }
        product["verified_fields"] = verified_fields
        product["verification_checklist"] = {
            "product_identity": {
                "product_id": product["ma_san_pham"],
                "product_name": product["ten_san_pham"],
                "verification_status": "verified",
                "source": {
                    "source_name": "Nhãn sản phẩm",
                    "reference": "https://manufacturer.example/product-label",
                    "field": "product_identity",
                    "verification_status": "verified",
                    "loai_nguon": "product_label",
                },
            }
        }

        knowledge = _json_product_knowledge(product)

        self.assertEqual(knowledge["status"], "verified")
        self.assertEqual(len(knowledge["verified_fields"]), 10)

    def test_conflicting_top_level_and_nested_values_need_a_matching_verified_value(self) -> None:
        product = self._verified_product()
        product["thanh_phan"] = "Nhãn ghi thành phần A."
        product["thong_tin_chi_tiet"]["thanh_phan"] = "Nhãn ghi thành phần B."
        product["verified_fields"] = {
            "thanh_phan": {
                "value": "Nhãn ghi thành phần A.",
                "verification_status": "verified",
                "source": {
                    "source_name": "Nhãn sản phẩm",
                    "reference": "https://manufacturer.example/label",
                    "field": "ingredients",
                    "verification_status": "verified",
                    "loai_nguon": "product_label",
                },
            }
        }
        path = self._fixture_path([product])
        match = search_official_product_knowledge(
            "thành phần sữa Nhãn mẫu có đường 1L",
            path=path,
        )[0]
        self.assertEqual(
            match["product_knowledge"]["verified_fields"]["ingredients"]["value"],
            "Nhãn ghi thành phần A.",
        )

        product["verified_fields"]["thanh_phan"]["value"] = "Giá trị không có trong dữ liệu."
        bad_path = self._fixture_path([product])
        bad_matches = search_official_product_knowledge(
            "thành phần sữa Nhãn mẫu có đường 1L",
            path=bad_path,
        )
        self.assertEqual(bad_matches, [])

    def test_draft_file_loads_but_only_explicitly_approved_fields_are_searchable(self) -> None:
        draft_path = Path(__file__).resolve().parents[1] / "backend" / "knowledge" / "product_knowledge_drafts.json"
        drafts = load_official_product_knowledge(draft_path)
        self.assertEqual(len(drafts), 200)
        matches = search_official_product_knowledge(
            "thành phần của sữa Vinamilk có đường 1L",
            path=draft_path,
        )
        self.assertEqual(matches[0]["MaSP"], 1)
        self.assertIn("ingredients", matches[0]["product_knowledge"]["verified_fields"])
        self.assertEqual(
            matches[0]["product_knowledge"]["verified_fields"]["ingredients"]["source"]["source_file"],
            "product_knowledge_drafts.json",
        )

    def test_unapproved_draft_facts_do_not_reach_product_knowledge(self) -> None:
        draft = {
            "ma_san_pham": 88101,
            "ten_san_pham": "Sữa Alpha có đường 1L",
            "thuong_hieu_catalog": "Alpha",
            "chatbot_usable": True,
            "trang_thai_xac_minh": "verified_partial",
            "thong_tin_chi_tiet": {
                "thanh_phan": "Sữa và đường.",
                "thong_tin_dinh_duong": {"nang_luong": "60 kcal/100ml"},
            },
            "approved_fields": {
                "nutrition.energy": {
                    "value": "60 kcal/100ml",
                    "verification_status": "verified",
                    "source": {
                        "source_name": "Nhãn nhà sản xuất",
                        "reference": "https://alpha.example/label",
                        "field": "nutrition.energy",
                        "verification_status": "verified",
                        "loai_nguon": "official_manufacturer",
                    },
                }
            },
        }
        path = self._fixture_path({"verification_policy": "approved_fields only", "products": [draft]})
        match = search_official_product_knowledge("Sữa Alpha có đường 1L", path=path)[0]
        knowledge = match["product_knowledge"]
        self.assertIn("nang_luong", knowledge["verified_fields"]["nutrition"])
        self.assertNotIn("ingredients", knowledge["verified_fields"])
        self.assertNotIn("ingredients", knowledge["provided_fields"])

    def test_default_loader_merges_both_files_with_primary_source_precedence(self) -> None:
        matches = search_official_product_knowledge("thành phần của sữa Vinamilk có đường 1L")
        self.assertEqual(matches[0]["MaSP"], 1)
        entry = matches[0]["product_knowledge"]["verified_fields"]["ingredients"]
        self.assertEqual(entry["source"]["source_file"], "products_knowledge.json")

    def test_default_loader_exposes_draft_and_ai_review_as_advisory_only(self) -> None:
        match = search_official_product_knowledge(
            "đối tượng sử dụng của sữa Vinamilk có đường 1L",
            include_unverified=True,
        )[0]
        knowledge = match["product_knowledge"]
        self.assertIn("product_knowledge_drafts.json", knowledge["source_files"])
        self.assertIn(
            "product_knowledge_ai_review-20261201.json",
            knowledge["source_files"],
        )
        self.assertNotIn("target_users", knowledge["verified_fields"])
        target_users = knowledge["advisory_fields"]["target_users"]
        self.assertTrue(target_users["values"])
        self.assertTrue(any(
            entry["source_kind"] == "ai_review"
            and entry["field_status"] == "NEEDS_REVIEW"
            for entry in target_users["values"]
        ))

    def test_unverified_search_is_opt_in_and_keeps_conflicting_values_separate(self) -> None:
        path = self._fixture_path({
            "products": [{
                "ma_san_pham": 88102,
                "ten_san_pham": "Sữa Beta 1L",
                "trang_thai_xac_minh": "unverified",
                "thong_tin_chi_tiet": {"thanh_phan": "Thành phần nguồn chính."},
                "_advisory_draft_record": {
                    "ma_san_pham": 88102,
                    "ten_san_pham": "Sữa Beta 1L",
                    "_knowledge_source_file": "product_knowledge_drafts.json",
                    "thong_tin_chi_tiet": {"thanh_phan": "Thành phần bản nháp."},
                    "approved_fields": {},
                },
                "_advisory_draft_identity_match": True,
                "_ai_review_record": {
                    "ma_san_pham": 88102,
                    "ten_san_pham": "Sữa Beta 1L",
                    "_knowledge_source_file": "product_knowledge_ai_review-20261201.json",
                    "fields": {
                        "ingredients": {
                            "status": "CONFLICT",
                            "source_value": "Thành phần nguồn chính.",
                            "assessed_value": "Thành phần đánh giá khác.",
                            "sources": [{"url": "https://example.test/label"}],
                        },
                        "uses": {
                            "status": "VERIFIED",
                            "source_value": "AI review ghi nhận công dụng tham khảo.",
                            "assessed_value": "AI review ghi nhận công dụng tham khảo.",
                            "sources": [{"url": "https://example.test/uses"}],
                        },
                    },
                },
                "_ai_review_identity_match": True,
            }]
        })
        self.assertEqual(
            search_official_product_knowledge("thành phần sữa Beta 1L", path=path),
            [],
        )
        match = search_official_product_knowledge(
            "thành phần sữa Beta 1L",
            path=path,
            include_unverified=True,
        )[0]
        knowledge = match["product_knowledge"]
        self.assertEqual(knowledge["verified_fields"], {})
        ingredients = knowledge["advisory_fields"]["ingredients"]
        self.assertTrue(ingredients["conflict"])
        values = {entry["value"] for entry in ingredients["values"]}
        self.assertIn("Thành phần nguồn chính.", values)
        self.assertIn("Thành phần bản nháp.", values)
        self.assertIn("Thành phần đánh giá khác.", values)
        self.assertNotIn("uses", knowledge["verified_fields"])
        self.assertEqual(
            knowledge["advisory_fields"]["uses"]["values"][0]["field_status"],
            "VERIFIED",
        )

    def test_invalid_json_is_logged_and_raises_instead_of_looking_empty(self) -> None:
        path = self._fixture_path("{invalid json")
        with self.assertLogs("backend.app.product_knowledge", level="ERROR") as captured:
            with self.assertRaises(ProductKnowledgeLoadError):
                load_official_product_knowledge(path)
        self.assertIn("load_success=false", "\n".join(captured.output))

    def test_json_is_reloaded_when_the_file_changes(self) -> None:
        first = {
            "ma_san_pham": 99001,
            "ten_san_pham": "Alpha Dairy Drink 330ml",
            "thuong_hieu": "Alpha",
            "chatbot_usable": True,
            "trang_thai_xac_minh": "verified_partial",
            "thanh_phan": "Coffee beans.",
            "verified_fields": {
                "ingredients": {
                    "value": "Coffee beans.",
                    "verification_status": "verified",
                    "source": {
                        "source_name": "Alpha maker",
                        "reference": "https://alpha.example/label",
                        "field": "ingredients",
                        "verification_status": "verified",
                        "loai_nguon": "official_manufacturer",
                    },
                }
            },
        }
        path = self._fixture_path([first])
        self.assertEqual(
            [item["MaSP"] for item in search_official_product_knowledge("Alpha Dairy Drink 330ml", path=path)],
            [99001],
        )
        second = {
            **first,
            "ten_san_pham": "Beta Dairy Drink 330ml",
            "thuong_hieu": "Beta",
        }
        path.write_text(json.dumps([second], ensure_ascii=False), encoding="utf-8")

        self.assertEqual(search_official_product_knowledge("Alpha Dairy Drink 330ml", path=path), [])
        self.assertEqual(
            [item["MaSP"] for item in search_official_product_knowledge("Beta Dairy Drink 330ml", path=path)],
            [99001],
        )


class ProductKnowledgeImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.product = {
            "ma_san_pham": 1,
            "ten_san_pham": "Sữa tươi Vinamilk có đường 1L",
            "thanh_phan": "Sữa tươi 96,3%, đường 3,5%.",
            "dac_diem_noi_bat": "Bổ sung vitamin A, D3 và selen.",
            "thong_tin_dinh_duong": {
                "don_vi": "100ml",
                "nang_luong": "72,1 kcal",
                "chat_dam": "3,0 g",
            },
            "gia_ban": 36000,
            "so_luong_ton_kho": 50,
            "du_lieu_tham_khao": [
                {
                    "ten_nguon": "Vinamilk - Product page",
                    "url": "https://www.vinamilk.com.vn/products/example",
                    "loai_nguon": "official_manufacturer",
                    "noi_dung_xac_minh": [
                        "Thành phần",
                        "Giá trị dinh dưỡng",
                        "Đặc điểm nổi bật",
                        "Dung tích",
                    ],
                }
            ],
        }

    def test_import_payload_includes_only_source_labeled_knowledge(self) -> None:
        payload = build_verified_payload(self.product)

        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload["ingredients"], self.product["thanh_phan"])
        self.assertEqual(payload["nutrition"], self.product["thong_tin_dinh_duong"])
        self.assertEqual(
            payload["attributes"],
            {
                "highlights": self.product["dac_diem_noi_bat"],
                "volume": "1L",
            },
        )
        self.assertIn("ingredients", payload["verified_fields"])
        self.assertIn("nutrition.nang_luong", payload["verified_fields"])
        self.assertIn(
            "category_attributes.highlights",
            payload["verified_fields"],
        )
        self.assertNotIn("gia_ban", payload)
        self.assertNotIn("so_luong_ton_kho", payload)

    def test_unsupported_or_unverified_data_is_not_imported(self) -> None:
        product = {
            **self.product,
            "du_lieu_tham_khao": [],
        }

        self.assertIsNone(build_verified_payload(product))

        product["du_lieu_tham_khao"] = [{
            **self.product["du_lieu_tham_khao"][0],
            "noi_dung_xac_minh": ["Công dụng"],
        }]
        self.assertIsNone(build_verified_payload(product))

    def test_supported_claim_requires_a_valid_https_source(self) -> None:
        product = {
            **self.product,
            "du_lieu_tham_khao": [{
                **self.product["du_lieu_tham_khao"][0],
                "url": "http://example.com/product",
            }],
        }

        with self.assertRaisesRegex(ValueError, "valid trusted HTTPS source"):
            build_verified_payload(product)

    def test_load_products_rejects_duplicate_ids(self) -> None:
        path = Path(__file__).with_name("duplicate_products_knowledge.json")
        try:
            path.write_text(
                json.dumps([self.product, self.product], ensure_ascii=False),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "duplicate product IDs"):
                load_products(path)
        finally:
            if path.exists():
                path.unlink()

    def test_supplied_json_csv_are_joined_by_id_and_not_promoted_to_verified(self) -> None:
        product = {
            "MaSP": 1,
            "TenSP": "Sữa tươi Vinamilk có đường 1L",
            "GiaBan": 36000,
            "SoLuongTon": 50,
            "TrangThaiXacMinh": True,
            "NguonDuLieu": "Trang tham khảo: https://example.com/products/1",
        }
        csv_product = {
            "MaSP": "1",
            "TenSP": product["TenSP"],
            "ThanhPhan": "Thành phần ghi trên tệp.",
            "CongDung": "Dùng theo hướng dẫn trên tệp.",
            "HuongDanSuDung": "Sử dụng theo hướng dẫn.",
            "HuongDanBaoQuan": "Bảo quản theo hướng dẫn.",
            "ThongTinDinhDuong": "Chưa có số liệu định lượng.",
            "KhoiLuong": "1L",
            "HanSuDung": "Kiểm tra hạn dùng trên bao bì.",
        }
        test_directory = Path(__file__).resolve().parents[1] / ".tmp"
        test_id = uuid4().hex
        json_path = test_directory / f"product-knowledge-supplied-{test_id}.json"
        csv_path = test_directory / f"product-knowledge-supplied-{test_id}.csv"
        try:
            json_path.write_text(json.dumps([product]), encoding="utf-8")
            with csv_path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=csv_product.keys())
                writer.writeheader()
                writer.writerow(csv_product)

            loaded = load_supplied_product_files(json_path, csv_path)
        finally:
            json_path.unlink(missing_ok=True)
            csv_path.unlink(missing_ok=True)

        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["product_id"], 1)
        self.assertTrue(loaded[0]["file_claimed_verified"])
        self.assertEqual(
            loaded[0]["provided_fields"]["ingredients"]["value"],
            "Thành phần ghi trên tệp.",
        )
        self.assertEqual(
            loaded[0]["provided_fields"]["nutrition"]["provided_note"]["value"],
            "Chưa có số liệu định lượng.",
        )
        self.assertNotIn("verified_fields", loaded[0])


class ProductKnowledgeAnswerIntegrationTests(unittest.TestCase):
    def test_user_answer_sanitizer_hides_internal_statuses_sources_and_duplicate_facts(self) -> None:
        answer = sanitize_user_facing_answer(
            "**Sữa Beta 1L**\n"
            "- Công dụng: Bổ sung năng lượng. (trạng thái NEEDS_REVIEW)\n"
            "- Công dụng: Dùng như thức uống hằng ngày.\n"
            "- Nguồn xác minh: https://example.com/product\n"
            "Dữ liệu hiện có về thành phần chưa thống nhất: sữa; sữa và đường. "
            "Mình chưa thể chọn một giá trị."
        )

        self.assertEqual(answer.count("Công dụng:"), 1)
        self.assertIn("Bổ sung năng lượng", answer)
        self.assertIn("Dùng như thức uống", answer)
        self.assertIn("Các thông tin về thành phần khác nhau", answer)
        self.assertNotIn("NEEDS_REVIEW", answer)
        self.assertNotIn("chưa thể chọn", answer.lower())
        self.assertNotIn("Nguồn xác minh", answer)
        self.assertNotIn("https://", answer)

    def test_successful_gemini_fallback_does_not_append_previous_search_answer(self) -> None:
        with patch(
            "backend.app.assistant.answer_with_gemini",
            return_value={"answer": "Bạn muốn loại sữa nào?"},
        ):
            result = _gemini_product_advice_fallback(
                Mock(),
                "Sữa nào phù hợp?",
                [],
                reference_status="no_results",
                search_note="Mình chưa xác minh được sản phẩm phù hợp.",
            )

        self.assertEqual(result["answer"], "Bạn muốn loại sữa nào?")
        self.assertNotIn("chưa xác minh", result["answer"].lower())

    def test_answer_question_sanitizes_before_emitting_stream_text(self) -> None:
        streamed: list[str] = []
        with patch(
            "backend.app.assistant._answer_question_impl",
            return_value={"answer": "Thành phần sữa. NEEDS_REVIEW"},
        ) as implementation:
            result = answer_question(
                Mock(),
                "Thành phần sữa Beta?",
                on_text_delta=streamed.append,
            )

        self.assertEqual(result["answer"], "Thành phần sữa.")
        self.assertEqual(streamed, ["Thành phần sữa."])
        self.assertIsNone(implementation.call_args.kwargs["on_text_delta"])

    def test_verified_json_field_is_answered_with_its_source(self) -> None:
        product = {
            "MaSP": 88001,
            "TenSP": "Sữa tươi Nhãn mẫu có đường 1L",
            "ThuongHieu": "Nhãn mẫu",
            "_json_match_method": "brand_volume_attribute_match",
            "_json_record": {},
            "product_knowledge": {
                "status": "partially_verified",
                "verified_fields": {
                    "ingredients": {
                        "value": "Sữa tươi và đường.",
                        "source": {
                            "source_name": "Nhãn nhà sản xuất",
                            "reference": "https://manufacturer.example/label",
                            "source_file": "products_knowledge.json",
                        },
                    }
                },
                "provided_fields": {},
                "available_fields": ["ingredients"],
                "unverified_fields": [],
                "rejection_reasons": {},
                "source_file": "products_knowledge.json",
            },
        }
        question = "thành phần của sữa Nhãn mẫu có đường 1L"
        with (
            patch("backend.app.assistant.search_official_product_knowledge", return_value=[product]),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[product]),
        ):
            result = answer_product_information_from_json(Mock(), question)

        self.assertEqual(result["source"], "product_knowledge_json")
        self.assertIn("Sữa tươi và đường.", result["answer"])
        self.assertNotIn("https://", result["answer"])
        self.assertNotIn("Nguồn xác minh", result["answer"])

    def test_verified_actual_vinamilk_ingredient_uses_source_and_skips_fallback(self) -> None:
        question = "thành phần của sữa Vinamilk có đường 1L"
        with (
            patch("backend.app.assistant._reference_search_answer") as fallback,
        ):
            result = answer_product_information_from_json(Mock(), question)

        self.assertIsNotNone(result)
        self.assertEqual(result["source"], "product_knowledge_advisory")
        self.assertIn("Sữa tươi", result["answer"])
        self.assertIn("khác nhau", result["answer"])
        self.assertNotIn("https://", result["answer"])
        self.assertNotIn("NEEDS_REVIEW", result["answer"])
        fallback.assert_not_called()

    def test_ai_review_target_users_are_used_without_internal_status_labels(self) -> None:
        question = "Đối tượng sử dụng của sữa Vinamilk có đường 1L?"
        result = answer_product_information_from_json(Mock(), question)

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["requested_field"], "target_users")
        self.assertIn("đối tượng sử dụng", result["answer"].lower())
        self.assertIn("người tiêu dùng", result["answer"].lower())
        self.assertNotIn("cần rà soát", result["answer"].lower())
        self.assertNotIn("NEEDS_REVIEW", result["answer"])
        self.assertNotEqual(result.get("fact_status"), "VERIFIED")
        self.assertNotIn("https://", result["answer"])

    def test_nutrition_overview_includes_all_verified_fields_not_only_sugar(self) -> None:
        result = answer_product_information_from_json(
            Mock(),
            "Thông tin dinh dưỡng của sữa Vinamilk có đường 1L",
        )

        self.assertIsNotNone(result)
        assert result is not None
        returned_metrics = (
            "Năng lượng", "Natri", "Phospho", "Canxi", "Chất béo", "Carbohydrate",
        )
        self.assertGreaterEqual(
            sum(metric in result["answer"] for metric in returned_metrics),
            2,
        )
        self.assertNotIn("Nguồn xác minh", result["answer"])
        self.assertNotIn("https://", result["answer"])

    def test_explicit_audience_question_does_not_fall_through_to_gemini(self) -> None:
        no_external_facts = {
            "answer": "Không có kết quả bên ngoài.",
            "products": [],
            "reference_products": [],
            "reference_search_status": "no_results",
            "source": "internet",
        }
        with (
            patch("backend.app.assistant._reference_search_answer", return_value=no_external_facts),
            patch("backend.app.assistant.answer_with_gemini") as gemini,
        ):
            result = answer_question(
                Mock(),
                "Sữa tươi Vinamilk có đường 1L phù hợp với đối tượng nào?",
            )

        self.assertNotEqual(result["source"], "gemini")
        self.assertIn("khác nhau", result["answer"].lower())
        self.assertIn("kiểm tra nhãn", result["answer"].lower())
        self.assertNotIn("NEEDS_REVIEW", result["answer"])
        gemini.assert_not_called()

    def test_combined_usage_storage_question_checks_both_verified_fields(self) -> None:
        with patch("backend.app.assistant.answer_with_gemini") as gemini:
            result = answer_question(
                Mock(),
                "Cách sử dụng và bảo quản Sữa tươi Vinamilk có đường 1L?",
            )

        self.assertNotEqual(result["source"], "gemini")
        self.assertIn("Hướng dẫn sử dụng", result["answer"])
        self.assertIn("Cách bảo quản", result["answer"])
        self.assertIn("khác nhau", result["answer"])
        self.assertNotIn("trạng thái", result["answer"].lower())
        gemini.assert_not_called()

    def test_unverified_catalog_product_is_not_completed_from_gemini(self) -> None:
        no_external_facts = {
            "answer": "Không có kết quả bên ngoài.",
            "products": [],
            "reference_products": [],
            "reference_search_status": "no_results",
            "source": "internet",
        }
        with (
            patch("backend.app.assistant._reference_search_answer", return_value=no_external_facts),
            patch("backend.app.assistant.answer_with_gemini") as gemini,
        ):
            result = answer_question(Mock(), "Thành phần sữa bột Dielac 400g?")

        self.assertNotEqual(result["source"], "gemini")
        self.assertIn("khác nhau", result["answer"].lower())
        self.assertIn("kiểm tra nhãn", result["answer"].lower())
        self.assertNotIn("CONFLICT", result["answer"])
        gemini.assert_not_called()

    def test_allowed_ai_inference_is_labeled_and_not_saved_as_verified(self) -> None:
        question = "Công dụng của bánh quy Mẫu 200g là gì?"
        product = {
            "MaSP": 88004,
            "TenSP": "Bánh quy Mẫu 200g",
            "ThuongHieu": "Mẫu",
            "_json_match_score": 10,
            "_json_record": {"ten_san_pham": "Bánh quy Mẫu 200g"},
            "product_knowledge": {
                "status": "unverified",
                "verified_fields": {},
                "provided_fields": {},
            },
        }
        with (
            patch("backend.app.assistant.search_official_product_knowledge", return_value=[product]),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[product]),
            patch("backend.app.assistant._reference_search_answer", return_value={"reference_products": []}),
            patch(
                "backend.app.assistant.answer_with_gemini",
                return_value={"answer": "Có thể dùng như món ăn nhẹ."},
            ) as gemini,
        ):
            result = answer_product_information_from_json(Mock(), question)

        self.assertEqual(result["fact_status"], "AI_INFERRED")
        self.assertIn("Gợi ý tham khảo:", result["answer"])
        self.assertNotIn("AI_INFERRED", result["answer"])
        self.assertEqual(result["confidence"], "LOW")
        gemini.assert_called_once()
        self.assertEqual(product["product_knowledge"]["verified_fields"], {})

    def test_explicit_named_product_search_is_classified_as_catalog_search(self) -> None:
        intent = detect_intent("Tìm sản phẩm sữa Vinamilk có đường 1L theo tên và thương hiệu")

        self.assertEqual(intent.kind, "search")
        self.assertIn("vinamilk", intent.keyword or "")

    def test_nutrition_question_words_do_not_block_product_name_match(self) -> None:
        matches = search_official_product_knowledge(
            "Thông tin dinh dưỡng sữa đặc Ông Thọ 380g"
        )

        self.assertTrue(matches)
        self.assertEqual(matches[0]["MaSP"], 5)

    def test_how_to_storage_question_words_do_not_block_product_name_match(self) -> None:
        matches = search_official_product_knowledge(
            "Cà phê sữa Birdy bảo quản như thế nào?"
        )

        self.assertTrue(matches)
        self.assertEqual(matches[0]["MaSP"], 35)
        self.assertIn(
            "storage_instructions",
            matches[0]["product_knowledge"]["verified_fields"],
        )

    def test_packaging_question_words_do_not_block_product_name_match(self) -> None:
        matches = search_official_product_knowledge(
            "Trà xanh Không Độ 455ml có quy cách đóng gói gì?"
        )

        self.assertTrue(matches)
        self.assertEqual(matches[0]["MaSP"], 26)
        self.assertIn("packaging", matches[0]["product_knowledge"]["verified_fields"])

    def test_uses_question_dung_lam_gi_routes_to_verified_product_knowledge(self) -> None:
        question = "Sữa đặc Ông Thọ dùng làm gì?"
        with patch("backend.app.assistant.answer_with_gemini") as gemini:
            result = answer_question(Mock(), question)

        self.assertEqual(result["source"], "product_knowledge_advisory")
        self.assertEqual(result["product_id"], 5)
        self.assertEqual(result["requested_field"], "uses")
        self.assertIn("khác nhau", result["answer"])
        self.assertNotIn("Nguồn xác minh", result["answer"])
        self.assertNotIn("https://", result["answer"])
        gemini.assert_not_called()

    def test_verified_packaging_field_is_answered_from_its_source(self) -> None:
        question = "Trà xanh Không Độ 455ml có quy cách đóng gói gì?"
        with patch("backend.app.assistant.answer_with_gemini") as gemini:
            result = answer_question(Mock(), question)

        self.assertEqual(result["source"], "product_knowledge_json")
        self.assertEqual(result["product_id"], 26)
        self.assertEqual(result["requested_field"], "packaging")
        self.assertIn("Chai nhựa PET dung tích 455ml", result["answer"])
        self.assertNotIn("Nguồn xác minh", result["answer"])
        self.assertNotIn("https://", result["answer"])
        gemini.assert_not_called()

    def test_target_users_question_with_ai_matches_verified_product(self) -> None:
        matches = search_official_product_knowledge(
            "Sữa đậu nành Fami 200ml phù hợp với ai?"
        )

        self.assertTrue(matches)
        self.assertEqual(matches[0]["MaSP"], 7)
        self.assertIn(
            "target_users",
            matches[0]["product_knowledge"]["verified_fields"],
        )

    def test_verified_information_summary_lists_only_source_backed_fields(self) -> None:
        question = "Sữa tươi Vinamilk có đường 1L có những thông tin nào đã được xác minh?"
        with patch("backend.app.assistant.answer_with_gemini") as gemini:
            result = answer_question(Mock(), question)

        self.assertEqual(result["intent"], "product_information")
        self.assertEqual(result["source"], "product_knowledge_json")
        self.assertEqual(result["product_id"], 1)
        self.assertIn("ingredients", result["verified_fields"])
        self.assertNotIn("Nguồn xác minh", result["answer"])
        self.assertNotIn("https://", result["answer"])
        self.assertNotIn("NEEDS_REVIEW", result["answer"])
        self.assertNotIn("uses", result["verified_fields"])
        gemini.assert_not_called()

    def test_named_product_search_uses_catalog_without_gemini(self) -> None:
        product = {
            "MaSP": 1,
            "TenSP": "Sữa tươi Vinamilk có đường 1L",
            "DanhMuc": "Sữa và chế phẩm từ sữa",
            "ThuongHieu": "Vinamilk",
            "GiaBan": 36000,
            "SoLuongTon": 50,
        }
        with (
            patch("backend.app.assistant.search_products", return_value=[product]) as search,
            patch("backend.app.assistant.answer_with_gemini") as gemini,
        ):
            result = answer_question(
                Mock(),
                "Tìm sản phẩm sữa Vinamilk có đường 1L theo tên và thương hiệu",
            )

        self.assertEqual(result["source"], "sql")
        self.assertEqual(result["products"][0]["MaSP"], 1)
        self.assertEqual(search.call_args.kwargs["limit"], 1)
        gemini.assert_not_called()

    def test_official_external_fact_is_clearly_labeled_and_identity_matched(self) -> None:
        question = "thành phần của sữa Vinamilk có đường 1L"
        partially_verified_product = {
            "MaSP": 1,
            "TenSP": "Sữa tươi Vinamilk có đường 1L",
            "ThuongHieu": "Vinamilk",
            "_json_record": {
                "ma_san_pham": 1,
                "ten_san_pham": "Sữa tươi Vinamilk có đường 1L",
                "ten_goc": "Sữa tươi Vinamilk có đường 1L",
                "thuong_hieu": "Vinamilk",
            },
            "product_knowledge": {
                "status": "partially_verified",
                "verified_fields": {
                    "flavor": {
                        "value": "Vị sữa có đường.",
                        "source": {
                            "source_name": "Nhãn nhà sản xuất",
                            "reference": "https://manufacturer.example/label",
                        },
                    }
                },
                "rejection_reasons": {
                    "ingredients": "missing_verified_fields_metadata",
                },
            },
        }
        external_product = {
            "name": "Sữa tươi Vinamilk có đường 1L",
            "brand": "Vinamilk",
            "ingredients": "Sữa tươi và đường theo nhãn.",
            "source_name": "Trang Vinamilk",
            "source_url": "https://www.vinamilk.com.vn/products/example",
            "source_type": "internet",
        }
        external_result = {
            "answer": "Nguồn bên ngoài.",
            "products": [],
            "reference_products": [external_product],
            "reference_search_status": "ok",
            "source": "internet",
        }
        with (
            patch(
                "backend.app.assistant.search_official_product_knowledge",
                return_value=[partially_verified_product],
            ),
            patch("backend.app.assistant.enrich_products_with_knowledge", side_effect=lambda _db, products: products),
            patch("backend.app.assistant._reference_search_answer", return_value=external_result),
        ):
            result = answer_product_information_from_json(Mock(), question)

        self.assertEqual(result["source"], "internet")
        self.assertIn("thông tin tham khảo bên ngoài", result["answer"].lower())
        self.assertNotIn("chưa được xác minh", result["answer"].lower())
        self.assertIn("Sữa tươi và đường theo nhãn", result["answer"])
        self.assertNotIn("Trang Vinamilk", result["answer"])
        self.assertNotIn("https://", result["answer"])
        self.assertEqual(len(result["reference_products"]), 1)

    def test_unmatched_product_uses_external_lookup_then_stops_without_guessing(self) -> None:
        result_from_web = {
            "answer": "Không tìm thấy.",
            "products": [],
            "reference_products": [],
            "reference_search_status": "no_results",
            "source": "internet",
        }
        with (
            patch("backend.app.assistant.search_official_product_knowledge", return_value=[]),
            patch("backend.app.assistant._reference_search_answer", return_value=result_from_web) as search,
        ):
            result = answer_product_information_from_json(
                Mock(),
                "thành phần của nước uống Mẫu lạ 500ml",
                allow_external_on_no_match=True,
            )

        search.assert_called_once()
        self.assertIn("gửi thương hiệu", result["answer"].lower())
        self.assertEqual(result["products"], [])

    def test_unverified_primary_json_value_is_labeled_not_verified(self) -> None:
        question = "Công dụng của bánh quy Mẫu 200g là gì?"
        product = {
            "MaSP": 88002,
            "TenSP": "Bánh quy Mẫu 200g",
            "ThuongHieu": "Mẫu",
            "_json_match_score": 10,
            "_json_record": {
                "ten_san_pham": "Bánh quy Mẫu 200g",
                "thuong_hieu": "Mẫu",
                "thong_tin_chi_tiet": {"cong_dung": "Dùng làm món ăn nhẹ."},
            },
            "product_knowledge": {
                "status": "unverified",
                "verified_fields": {},
                "provided_fields": {},
                "source_files": ["products_knowledge.json"],
            },
        }
        no_external_facts = {
            "reference_products": [],
            "reference_search_status": "no_results",
        }
        with (
            patch("backend.app.assistant.search_official_product_knowledge", return_value=[product]),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[product]),
            patch("backend.app.assistant._reference_search_answer", return_value=no_external_facts),
        ):
            result = answer_product_information_from_json(Mock(), question)

        self.assertEqual(result["fact_status"], "NEEDS_REVIEW")
        self.assertEqual(result["source"], "product_knowledge_unverified")
        self.assertIn("Dùng làm món ăn nhẹ", result["answer"])
        self.assertIn("tham khảo", result["answer"].lower())
        self.assertNotIn("chưa được xác minh", result["answer"].lower())
        self.assertNotIn("NEEDS_REVIEW", result["answer"])
        self.assertNotIn("uses", product["product_knowledge"]["verified_fields"])

    def test_advisory_json_answers_before_external_search_and_surfaces_conflicts(self) -> None:
        question = "Thành phần sữa Beta 1L là gì?"
        product = {
            "MaSP": 88004,
            "TenSP": "Sữa Beta 1L",
            "ThuongHieu": "Beta",
            "_json_match_score": 1000,
            "product_knowledge": {
                "status": "unverified",
                "verified_fields": {},
                "provided_fields": {},
                "source_files": [
                    "product_knowledge_drafts.json",
                    "product_knowledge_ai_review-20261201.json",
                ],
                "advisory_fields": {
                    "ingredients": {
                        "conflict": True,
                        "values": [
                            {
                                "value": "Sữa và đường.",
                                "source_kind": "draft",
                                "field_status": "NEEDS_REVIEW",
                                "source_file": "product_knowledge_drafts.json",
                                "identity_match": True,
                            },
                            {
                                "value": "Sữa, đường và dầu thực vật.",
                                "source_kind": "ai_review",
                                "field_status": "CONFLICT",
                                "source_file": "product_knowledge_ai_review-20261201.json",
                                "identity_match": True,
                            },
                        ],
                    }
                },
            },
        }
        with (
            patch("backend.app.assistant.search_official_product_knowledge", return_value=[product]),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[product]),
            patch("backend.app.assistant._reference_search_answer") as external_search,
        ):
            result = answer_product_information_from_json(Mock(), question)

        self.assertEqual(result["fact_status"], "CONFLICT")
        self.assertIn("Sữa và đường", result["answer"])
        self.assertIn("Sữa, đường và dầu thực vật", result["answer"])
        self.assertIn("khác nhau", result["answer"])
        self.assertNotIn("CONFLICT", result["answer"])
        self.assertNotIn("https://", result["answer"])
        external_search.assert_not_called()
        self.assertEqual(product["product_knowledge"]["verified_fields"], {})

    def test_seed_expiry_date_is_not_claimed_as_the_current_lot_expiry(self) -> None:
        product = {
            "MaSP": 88005,
            "TenSP": "Sữa Beta 1L",
            "_json_match_score": 1000,
            "product_knowledge": {
                "status": "unverified",
                "verified_fields": {},
                "provided_fields": {},
                "advisory_fields": {
                    "shelf_life_information": {
                        "conflict": False,
                        "values": [{
                            "value": "2027-05-09",
                            "source_kind": "ai_review",
                            "field_status": "NEEDS_REVIEW",
                            "identity_match": True,
                        }],
                    }
                },
            },
        }
        with (
            patch("backend.app.assistant.search_official_product_knowledge", return_value=[product]),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[product]),
            patch("backend.app.assistant._reference_search_answer") as external_search,
        ):
            result = answer_product_information_from_json(
                Mock(),
                "Hạn sử dụng của sữa Beta 1L?",
            )

        self.assertIn("2027-05-09", result["answer"])
        self.assertIn("hạn sử dụng của từng lô", result["answer"])
        external_search.assert_not_called()

    def test_sensitive_missing_product_fact_does_not_use_generative_fallback(self) -> None:
        question = "Thành phần bánh quy Mẫu 200g là gì?"
        product = {
            "MaSP": 88003,
            "TenSP": "Bánh quy Mẫu 200g",
            "ThuongHieu": "Mẫu",
            "_json_match_score": 10,
            "_json_record": {"ten_san_pham": "Bánh quy Mẫu 200g"},
            "product_knowledge": {
                "status": "unverified",
                "verified_fields": {},
                "provided_fields": {},
            },
        }
        with (
            patch("backend.app.assistant.search_official_product_knowledge", return_value=[product]),
            patch("backend.app.assistant.enrich_products_with_knowledge", return_value=[product]),
            patch("backend.app.assistant._reference_search_answer", return_value={"reference_products": []}),
            patch("backend.app.assistant.answer_with_gemini") as gemini,
        ):
            result = answer_product_information_from_json(Mock(), question)

        self.assertEqual(result["fact_status"], "UNKNOWN")
        self.assertIn("nội dung nhãn", result["answer"].lower())
        self.assertNotIn("ảnh", result["answer"].lower())
        gemini.assert_not_called()

    def test_database_outage_routes_product_question_to_json_before_gemini(self) -> None:
        from backend.app.main import _answer_without_database

        payload = SimpleNamespace(
            question="thành phần của sữa Vinamilk có đường 1L",
            history=[],
            recent_product_ids=[],
            image_base64=None,
        )
        json_answer = {
            "answer": "Trường này chưa được xác minh.",
            "products": [],
            "intent": "product_information",
            "source": "product_knowledge_unverified",
        }
        with (
            patch("backend.app.main.answer_product_information_from_json", return_value=json_answer) as lookup,
            patch("backend.app.main.answer_with_gemini") as gemini,
        ):
            result = _answer_without_database(payload, Mock())

        lookup.assert_called_once()
        gemini.assert_not_called()
        self.assertNotEqual(result["source"], "gemini")
        self.assertNotIn("Catalog SmartMart hiện không kết nối được", result["answer"])
        self.assertNotIn("chưa được xác minh", result["answer"].lower())

    def test_normal_product_information_route_checks_json_before_sql_search(self) -> None:
        db = Mock()
        expected = {
            "answer": "Đã trả lời từ JSON.",
            "products": [],
            "intent": "product_information",
            "source": "product_knowledge_json",
        }
        with (
            patch("backend.app.assistant.answer_product_information_from_json", return_value=expected) as lookup,
            patch("backend.app.assistant.search_products", side_effect=AssertionError("SQL must not run first")),
        ):
            result = answer_question(db, "thành phần của sữa Vinamilk có đường 1L")

        self.assertEqual(result, expected)
        lookup.assert_called_once()


class GeminiKnowledgeIntegrationTests(unittest.TestCase):
    def test_gemini_receives_labeled_advisory_values_without_source_urls(self) -> None:
        db = Mock()
        product = {
            "MaSP": 7,
            "TenSP": "Sữa mẫu 1L",
            "HanSuDung": "2027-01-01",
            "ThongTinDinhDuongJson": {"nang_luong": "777 kcal/100ml"},
            "product_knowledge": {
                "source_file": "products_knowledge.json",
                "status": "partially_verified",
                "verified_fields": {
                    "ingredients": {
                        "value": "Sữa tươi",
                        "source": {
                            "source_name": "Nhãn sản phẩm",
                            "reference": "Ảnh nhãn mặt sau",
                            "url": "https://example.com/label",
                        },
                    }
                },
                "unverified_fields": ["nutrition", "shelf_life"],
                "advisory_fields": {
                    "nutrition.nang_luong": {
                        "conflict": False,
                        "values": [{
                            "value": "777 kcal/100ml",
                            "source_file": "product_knowledge_ai_review-20261201.json",
                            "source_kind": "ai_review",
                            "field_status": "NEEDS_REVIEW",
                            "identity_match": True,
                            "value_kind": "source_value",
                            "confidence": None,
                            "source_metadata": {
                                "sources": [{"url": "https://example.com/review"}],
                            },
                        }],
                    }
                },
            },
        }
        final_content = types.Content(
            role="model",
            parts=[types.Part.from_text(text="Thành phần đã xác minh là sữa tươi.")],
        )

        with (
            patch.object(settings, "gemini_model", "gemini-test"),
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                return_value=SimpleNamespace(
                    candidates=[SimpleNamespace(content=final_content)],
                    text="Thành phần đã xác minh là sữa tươi.",
                ),
            ) as generate_content,
        ):
            answer = answer_with_gemini(
                db,
                "Thành phần sữa mẫu là gì?",
                verified_products=[product],
                intent="product_information",
                enable_tools=False,
            )

        self.assertEqual(answer["source"], "gemini")
        sent_contents = generate_content.call_args.kwargs["contents"]
        context_text = "\n".join(
            part.text
            for content in sent_contents
            for part in (content.parts or [])
            if isinstance(getattr(part, "text", None), str)
        )
        self.assertIn("products_knowledge.json", context_text)
        self.assertIn("ingredients", context_text)
        self.assertIn("Sữa tươi", context_text)
        self.assertIn("777 kcal/100ml", context_text)
        self.assertIn("NEEDS_REVIEW", context_text)
        self.assertNotIn("https://example.com/label", context_text)
        self.assertNotIn("https://example.com/review", context_text)
        self.assertIn(
            "https://example.com/label",
            product["product_knowledge"]["verified_fields"]["ingredients"]["source"]["url"],
        )
        self.assertNotIn("2027-01-01", context_text)

    def test_comparison_context_contains_advisory_fields_for_both_products(self) -> None:
        products = [
            {
                "MaSP": product_id,
                "TenSP": name,
                "product_knowledge": {
                    "verified_fields": {},
                    "provided_fields": {},
                    "advisory_fields": {
                        "ingredients": {
                            "conflict": False,
                            "values": [{
                                "value": ingredient,
                                "source_kind": "ai_review",
                                "field_status": "NEEDS_REVIEW",
                                "identity_match": True,
                            }],
                        }
                    },
                },
            }
            for product_id, name, ingredient in (
                (71, "Sữa Beta 1L", "Sữa tươi và đường."),
                (72, "Sữa Gamma 1L", "Sữa tươi không đường."),
            )
        ]
        final_content = types.Content(
            role="model",
            parts=[types.Part.from_text(text="Dữ liệu hiện có chưa xác minh đầy đủ.")],
        )
        with (
            patch.object(settings, "gemini_model", "gemini-test"),
            patch("backend.app.gemini_service.gemini_api_manager.is_configured", return_value=True),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                return_value=SimpleNamespace(
                    candidates=[SimpleNamespace(content=final_content)],
                    text="Dữ liệu hiện có chưa xác minh đầy đủ.",
                ),
            ) as generate_content,
        ):
            answer_with_gemini(
                Mock(),
                "So sánh thành phần hai loại sữa.",
                verified_products=products,
                intent="comparison",
                enable_tools=False,
            )

        context_text = "\n".join(
            part.text
            for content in generate_content.call_args.kwargs["contents"]
            for part in (content.parts or [])
            if isinstance(getattr(part, "text", None), str)
        )
        self.assertIn("Sữa tươi và đường.", context_text)
        self.assertIn("Sữa tươi không đường.", context_text)
        self.assertIn("NEEDS_REVIEW", context_text)

    def test_function_tool_context_includes_verified_knowledge_not_seed_expiry(self) -> None:
        db = Mock()
        product = {
            "MaSP": 1,
            "TenSP": "Sữa tươi Vinamilk có đường 1L",
            "DanhMuc": "Sữa và chế phẩm từ sữa",
            "MoTa": "Sữa tươi tiệt trùng có đường.",
            "HanSuDung": "2027-01-01",
            "GiaBan": 36000,
            "SoLuongTon": 10,
        }
        enriched_product = {
            **product,
            "product_knowledge": {
                "status": "partially_verified",
                "verified_fields": {
                    "ingredients": {
                        "value": "Sữa tươi",
                        "source": {
                            "source_name": "Nhãn sản phẩm",
                            "reference": "Ảnh nhãn mặt sau",
                        },
                    }
                },
                "provided_fields": {
                    "uses": {
                        "value": "Tệp ghi công dụng tham khảo.",
                        "source": {
                            "source_name": "Tệp SmartMart cung cấp",
                            "reference": "JSON + CSV",
                        },
                    }
                },
            },
        }
        tool_call = types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="search_products",
                        args={"keyword": "sữa Vinamilk", "limit": 1},
                    )
                )
            ],
        )
        final_content = types.Content(
            role="model",
            parts=[types.Part.from_text(text="Dữ liệu đã được kiểm tra.")],
        )

        with (
            patch.object(settings, "gemini_model", "gemini-test"),
            patch(
                "backend.app.gemini_service.gemini_api_manager.is_configured",
                return_value=True,
            ),
            patch(
                "backend.app.gemini_service.gemini_api_manager.generate_content",
                side_effect=[
                    SimpleNamespace(
                        candidates=[SimpleNamespace(content=tool_call)],
                        text=None,
                    ),
                    SimpleNamespace(
                        candidates=[SimpleNamespace(content=final_content)],
                        text="Dữ liệu đã được kiểm tra.",
                    ),
                ],
            ) as generate_content,
            patch(
                "backend.app.gemini_service.search_products",
                return_value=[product],
            ),
            patch(
                "backend.app.gemini_service.enrich_products_with_knowledge",
                return_value=[enriched_product],
            ),
        ):
            answer = answer_with_gemini(db, "Thành phần sữa này là gì?")

        self.assertEqual(answer["source"], "gemini")
        tool_result = generate_content.call_args_list[1].kwargs["contents"][-1]
        response_data = tool_result.parts[0].function_response.response
        self.assertIn("product_knowledge", response_data["products"][0])
        self.assertIn("ingredients", response_data["products"][0]["product_knowledge"]["verified_fields"])
        self.assertIn("uses", response_data["products"][0]["product_knowledge"]["provided_fields"])
        self.assertNotIn("HanSuDung", response_data["products"][0])


if __name__ == "__main__":
    unittest.main()
