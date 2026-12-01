import unittest

from backend.app.config import Settings


class CorsOriginSettingsTests(unittest.TestCase):
    def test_parses_and_deduplicates_https_origins(self):
        settings = Settings(
            _env_file=None,
            cors_allowed_origins=(
                "https://shop.example, https://shop.example/, https://admin.example"
            ),
        )

        self.assertEqual(
            settings.cors_allowed_origin_list,
            ["https://shop.example", "https://admin.example"],
        )

    def test_rejects_wildcard_and_non_https_public_origins(self):
        for origin in ("*", "http://shop.example", "https://shop.example/path"):
            with self.subTest(origin=origin):
                settings = Settings(_env_file=None, cors_allowed_origins=origin)
                with self.assertRaises(ValueError):
                    settings.cors_allowed_origin_list

    def test_allows_http_localhost_for_development(self):
        settings = Settings(
            _env_file=None,
            debug=True,
            cors_allowed_origins="http://localhost:5500,http://127.0.0.1:5500",
        )

        self.assertEqual(
            settings.cors_allowed_origin_list,
            ["http://localhost:5500", "http://127.0.0.1:5500"],
        )

    def test_rejects_http_localhost_in_production(self):
        settings = Settings(
            _env_file=None,
            debug=False,
            cors_allowed_origins="http://localhost:5500",
        )

        with self.assertRaises(ValueError):
            settings.cors_allowed_origin_list


if __name__ == "__main__":
    unittest.main()
