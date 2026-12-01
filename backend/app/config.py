"""Đọc cấu hình từ biến môi trường, không ghi khóa bí mật trong mã nguồn."""

from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    app_name: str = "SmartMart AI"
    debug: bool = False
    database_url: str = ""
    database_connect_timeout_seconds: int = Field(default=5, ge=1, le=60)
    database_query_timeout_seconds: int = Field(default=15, ge=1, le=120)
    database_pool_size: int = Field(default=5, ge=1, le=100)
    database_max_overflow: int = Field(default=10, ge=0, le=100)
    database_pool_timeout_seconds: int = Field(default=30, ge=1, le=300)
    database_pool_recycle_seconds: int = Field(default=1800, ge=60, le=86400)
    database_allow_sqlite_fallback: bool = False
    cors_allowed_origins: str = ""
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"
    gemini_vision_model: str = "gemini-3.5-flash-lite"
    gemini_recipe_model: str = "gemini-3.1-flash-lite"
    gemini_image_model: str = "gemini-3.1-flash-image"
    gemini_use_environment_proxy: bool = False
    gemini_timeout_ms: int = Field(default=30000, ge=1000, le=120000)
    gemini_vision_timeout_ms: int = Field(default=20000, ge=1000, le=120000)
    gemini_recipe_timeout_ms: int = Field(default=90000, ge=1000, le=120000)
    gemini_image_timeout_ms: int = Field(default=45000, ge=10000, le=120000)
    gemini_chat_budget_ms: int = Field(default=90000, ge=1000, le=300000)
    gemini_recipe_budget_ms: int = Field(default=95000, ge=1000, le=300000)
    gemini_max_retries: int = Field(default=1, ge=0, le=5)
    gemini_retry_base_seconds: float = Field(default=0.5, ge=0.1, le=10)
    gemini_retry_max_seconds: float = Field(default=4, ge=0.1, le=60)
    gemini_max_concurrent_requests: int = Field(default=2, ge=1, le=20)
    gemini_queue_timeout_seconds: float = Field(default=3, ge=0.1, le=60)
    gemini_circuit_breaker_threshold: int = Field(default=3, ge=1, le=20)
    gemini_circuit_breaker_cooldown_seconds: int = Field(default=30, ge=1, le=600)
    gemini_quota_cooldown_seconds: int = Field(
        default=86400,
        ge=1,
        le=7 * 24 * 60 * 60,
    )
    dataset_dir: Path = Path("../dataset/GroceryStoreDataset/dataset")
    faiss_index_dir: Path = Path("../faiss_index")
    image_search_top_k: int = Field(default=10, ge=1, le=10)
    visual_search_batch_size: int = Field(default=16, ge=1, le=128)
    visual_search_model: str = "ViT-B-32"
    visual_search_pretrained: str = "laion2b_s34b_b79k"
    visual_search_vision_enabled: bool = True
    admin_api_token: str = ""
    web_search_enabled: bool = False
    web_search_provider: str = "duckduckgo"
    web_search_api_key: str = ""
    web_search_cx: str = ""
    web_search_timeout_seconds: int = Field(default=12, ge=3, le=60)
    web_search_use_environment_proxy: bool = False
    product_web_search_enabled: bool = True
    product_reference_allowed_domains: str = (
        "vinamilk.com.vn,abbott.com,abbottvietnam.com.vn,family.abbott,"
        "anlene.com,enplusgold.com.vn,nutifood.com.vn,nestlehealthscience.vn,"
        "bachhoaxanh.com,winmart.vn,go-vietnam.vn,"
        "thmilk.vn,thtrue.com,unilever.com,pg.com"
    )
    health_reference_search_enabled: bool = True
    health_reference_allowed_domains: str = (
        "vinamilk.com.vn,abbott.com,abbottvietnam.com.vn,family.abbott,"
        "anlene.com,enplusgold.com.vn,nutifood.com.vn,nestlehealthscience.vn,"
        "thmilk.vn,thtrue.com,unilever.com,pg.com"
    )
    max_image_size_mb: int = 8
    allowed_image_types: str = "image/jpeg,image/png,image/webp"

    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        extra="ignore",
    )

    @field_validator("dataset_dir", "faiss_index_dir", mode="after")
    @classmethod
    def resolve_project_path(cls, value: Path) -> Path:
        if value.is_absolute():
            return value
        return (BACKEND_DIR / value).resolve()

    @field_validator("debug", mode="before")
    @classmethod
    def normalize_debug_value(cls, value: object) -> object:
        # Some launch environments expose DEBUG as an environment label rather
        # than a boolean. Treat release-like labels as production mode.
        if isinstance(value, str):
            normalized = value.strip().casefold()
            if normalized in {"release", "production", "prod"}:
                return False
            if normalized in {"development", "dev"}:
                return True
        return value

    @property
    def allowed_image_type_set(self) -> set[str]:
        return {item.strip().lower() for item in self.allowed_image_types.split(",")}

    @property
    def cors_allowed_origin_list(self) -> list[str]:
        origins: list[str] = []
        for value in self.cors_allowed_origins.split(","):
            origin = value.strip().rstrip("/")
            if not origin:
                continue
            parsed = urlsplit(origin)
            if (
                origin == "*"
                or parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
                or (
                    parsed.scheme != "https"
                    and (
                        not self.debug
                        or parsed.hostname.casefold()
                        not in {"localhost", "127.0.0.1", "::1"}
                    )
                )
            ):
                raise ValueError(
                    "CORS_ALLOWED_ORIGINS must contain only HTTPS origins "
                    "(HTTP is allowed for local development)."
                )
            origins.append(origin)
        return list(dict.fromkeys(origins))

    @property
    def health_reference_domain_set(self) -> set[str]:
        return {
            item.strip().lower().lstrip(".")
            for item in self.health_reference_allowed_domains.split(",")
            if item.strip()
        }

    @property
    def product_reference_domain_set(self) -> set[str]:
        return {
            item.strip().lower().lstrip(".")
            for item in self.product_reference_allowed_domains.split(",")
            if item.strip()
        }

    @property
    def gemini_configured(self) -> bool:
        return self.gemini_api_key.strip() not in {"", "YOUR_GEMINI_API_KEY", "your_gemini_api_key"}


settings = Settings()
