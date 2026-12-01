"""Resolve and serve product images from the existing project image directory."""

from __future__ import annotations

import unicodedata
from functools import lru_cache
from pathlib import Path, PurePosixPath

from PIL import Image, UnidentifiedImageError

from .config import settings

PRODUCT_IMAGE_ROOT = (Path(__file__).resolve().parents[1] / "static").resolve()
DATASET_IMAGE_ROOT = (
    settings.dataset_dir / "iconic-images-and-descriptions"
).resolve()
ALLOWED_IMAGE_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
IMAGE_FILENAME_ALIASES = {
    "nuoc-mam-chinsu.jpg": "nuoc-man-chinsu.jpg",
    "mayonnaise.jpg": "mayonaise.jpg",
    "spaghetti.jpg": "spagetti.jpg",
    "dau-den.jpg": "dau-den .jpg",
    "tam-tre.jpg": "tam-tre.jpg.png",
}

# Ingredient image fallbacks use only real files already shipped with the
# project. The aliases describe ingredients, never dish names, and are checked
# longest first so (for example) chicken wings win over generic chicken.
RECIPE_INGREDIENT_IMAGE_ALIASES = (
    ("cánh gà", "canh-ga.jpg"),
    ("chicken wings", "canh-ga.jpg"),
    ("sườn heo", "suon-non.jpg"),
    ("sườn non", "suon-non.jpg"),
    ("pork ribs", "suon-non.jpg"),
    ("thịt ba chỉ", "thit-ba-chi.jpg"),
    ("ba chỉ heo", "thit-ba-chi.jpg"),
    ("pork belly", "thit-ba-chi.jpg"),
    ("thịt nạc vai", "thit-nac-vai.jpg"),
    ("nạc vai heo", "thit-nac-vai.jpg"),
    ("pork shoulder", "thit-nac-vai.jpg"),
    ("thịt thăn", "thit-than.jpg"),
    ("pork tenderloin", "thit-than.jpg"),
    ("thịt bò xay", "bo-xay.jpg"),
    ("bò xay", "bo-xay.jpg"),
    ("ground beef", "bo-xay.jpg"),
    ("thịt bò", "bo-than.jpg"),
    ("bò", "bo-than.jpg"),
    ("beef", "bo-than.jpg"),
    ("thịt heo", "thit-nac-vai.jpg"),
    ("thịt lợn", "thit-nac-vai.jpg"),
    ("pork", "thit-nac-vai.jpg"),
    ("ức gà", "uc-ga.jpg"),
    ("chicken breast", "uc-ga.jpg"),
    ("đùi gà", "dui-ga.jpg"),
    ("chicken thigh", "dui-ga.jpg"),
    ("thịt gà", "dui-ga.jpg"),
    ("chicken", "dui-ga.jpg"),
    ("cá hồi", "ca-hoi.jpg"),
    ("salmon", "ca-hoi.jpg"),
    ("cá thu", "ca-thu.jpg"),
    ("mackerel", "ca-thu.jpg"),
    ("cá basa", "ca-basa.jpg"),
    ("basa", "ca-basa.jpg"),
    ("cá", "ca-basa.jpg"),
    ("fish", "ca-basa.jpg"),
    ("tôm", "tom-the.jpg"),
    ("shrimp", "tom-the.jpg"),
    ("mực", "muc-ong.jpg"),
    ("squid", "muc-ong.jpg"),
    ("trứng vịt", "trung-vit.jpg"),
    ("duck egg", "trung-vit.jpg"),
    ("trứng gà", "trung-ga.jpg"),
    ("trứng", "trung-ga.jpg"),
    ("egg", "trung-ga.jpg"),
    ("rau muống", "rau-muong.jpg"),
    ("water spinach", "rau-muong.jpg"),
    ("cà chua", "ca-chua.jpg"),
    ("tomato", "ca-chua.jpg"),
    ("cà rốt", "ca-rot.jpg"),
    ("carrot", "ca-rot.jpg"),
    ("bắp cải", "bap-cai.jpg"),
    ("cabbage", "bap-cai.jpg"),
    ("cải ngọt", "cai-ngot.jpg"),
    ("cải thìa", "cai-thia.jpg"),
    ("khoai tây", "khoai-tay.jpg"),
    ("potato", "khoai-tay.jpg"),
    ("nấm hương", "nam-huong.jpg"),
    ("shiitake", "nam-huong.jpg"),
    ("nấm kim châm", "nam-kim-cham.jpg"),
    ("enoki", "nam-kim-cham.jpg"),
    ("hành tây", "hanh-tay.jpg"),
    ("onion", "hanh-tay.jpg"),
    ("hành tím", "hanh-tim.jpg"),
    ("tỏi", "toi.jpg"),
    ("garlic", "toi.jpg"),
    ("ớt đỏ", "ot-do.jpg"),
    ("red chili", "ot-do.jpg"),
    ("gừng", "gung.jpg"),
    ("ginger", "gung.jpg"),
    ("bắp", "ngo-ngot.jpg"),
    ("ngô", "ngo-ngot.jpg"),
    ("sweet corn", "ngo-ngot.jpg"),
    ("đậu que", "dau-que.jpg"),
    ("green beans", "dau-que.jpg"),
    ("súp lơ", "sup-lo.jpg"),
    ("cauliflower", "sup-lo.jpg"),
)

DEFAULT_PRODUCT_IMAGE = """\
<svg xmlns="http://www.w3.org/2000/svg" width="640" height="480" viewBox="0 0 640 480">
  <defs>
    <linearGradient id="background" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#f0faf5"/>
      <stop offset="1" stop-color="#e6f0eb"/>
    </linearGradient>
    <linearGradient id="bag" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#ffffff"/>
      <stop offset="1" stop-color="#d5e9dd"/>
    </linearGradient>
  </defs>
  <rect width="640" height="480" rx="32" fill="url(#background)"/>
  <circle cx="320" cy="210" r="118" fill="#ffffff" opacity=".52"/>
  <path d="M259 146h122l20 154a18 18 0 0 1-18 20H257a18 18 0 0 1-18-20l20-154Z" fill="url(#bag)" stroke="#94b7a3" stroke-width="5"/>
  <path d="M277 146c0-25 16-43 43-43s43 18 43 43" fill="none" stroke="#94b7a3" stroke-width="8" stroke-linecap="round"/>
  <path d="M320 190c-27 21-31 50 0 72 31-22 27-51 0-72Z" fill="#13815f"/>
  <path d="M320 199v50" stroke="#e8f4ec" stroke-width="4" stroke-linecap="round"/>
  <text x="320" y="376" text-anchor="middle" fill="#21483a" font-family="Segoe UI, sans-serif" font-size="24" font-weight="700">SmartMart</text>
  <text x="320" y="407" text-anchor="middle" fill="#698579" font-family="Segoe UI, sans-serif" font-size="16">Chưa có hình ảnh sản phẩm</text>
</svg>
""".encode("utf-8")

DATASET_IMAGE_MATCHES = {
    "táo đỏ": "Fruit/Apple/Red-Delicious/Red-Delicious_Iconic.jpg",
    "táo xanh": "Fruit/Apple/Granny-Smith/Granny-Smith_Iconic.jpg",
    "táo vàng": "Fruit/Apple/Golden-Delicious/Golden-Delicious_Iconic.jpg",
    "chuối": "Fruit/Banana/Banana_Iconic.jpg",
    "cam": "Fruit/Orange/Orange_Iconic.jpg",
    "quýt": "Fruit/Satsumas/Satsumas_Iconic.jpg",
    "dưa hấu": "Fruit/Melon/Watermelon/Watermelon_Iconic.jpg",
    "dưa lưới": "Fruit/Melon/Cantaloupe/Cantaloupe_Iconic.jpg",
    "xoài": "Fruit/Mango/Mango_Iconic.jpg",
    "lê": "Fruit/Pear/Anjou/Anjou_Iconic.jpg",
    "kiwi": "Fruit/Kiwi/Kiwi_Iconic.jpg",
    "bơ": "Fruit/Avocado/Avocado_Iconic.jpg",
    "bắp cải": "Vegetables/Cabbage/Cabbage_Iconic.jpg",
    "cà rốt": "Vegetables/Carrots/Carrots_Iconic.jpg",
    "khoai tây": "Vegetables/Potato/Floury-Potato/Floury-Potato_Iconic.jpg",
    "cà chua": "Vegetables/Tomato/Regular-Tomato/Regular-Tomato_Iconic.jpg",
    "dưa leo": "Vegetables/Cucumber/Cucumber_Iconic.jpg",
    "dưa chuột": "Vegetables/Cucumber/Cucumber_Iconic.jpg",
    "hành tây": "Vegetables/Onion/Yellow-Onion/Yellow-Onion_Iconic.jpg",
    "tỏi": "Vegetables/Garlic/Garlic_Iconic.jpg",
    "ớt đỏ": "Vegetables/Pepper/Red-Bell-Pepper/Red-Bell-Pepper_Iconic.jpg",
    "gừng": "Vegetables/Ginger/Ginger_Iconic.jpg",
    "măng tây": "Vegetables/Asparagus/Asparagus_Iconic.jpg",
    "cà tím": "Vegetables/Aubergine/Aubergine_Iconic.jpg",
    "bí ngòi": "Vegetables/Zucchini/Zucchini_Iconic.jpg",
    "hành boa rô": "Vegetables/Leek/Leek_Iconic.jpg",
}


def resolve_product_image_path(reference: str | None) -> Path | None:
    """Resolve a database reference and reuse the validated path for this root."""
    return _resolve_product_image_path_cached(
        reference,
        str(PRODUCT_IMAGE_ROOT.resolve()),
    )


@lru_cache(maxsize=4096)
def _resolve_product_image_path_cached(
    reference: str | None,
    product_root: str,
) -> Path | None:
    """Resolve a database reference without allowing reads outside static assets."""
    if not reference:
        return None
    root = Path(product_root).resolve()

    normalized = reference.strip().replace("\\", "/")
    if not normalized or normalized.startswith(("http://", "https://")):
        return None
    if normalized.casefold().startswith("/api/products/"):
        return None

    parts = list(PurePosixPath(normalized).parts)
    if parts and parts[0] == "/":
        parts.pop(0)
    if len(parts) >= 2 and [part.casefold() for part in parts[:2]] == ["backend", "static"]:
        parts = parts[2:]
    elif parts and parts[0].casefold() == "static":
        parts = parts[1:]
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return None

    reference_path = Path(*parts)
    candidate = (
        reference_path.resolve()
        if reference_path.is_absolute()
        else (root / reference_path).resolve()
    )
    try:
        candidate.relative_to(root)
    except ValueError:
        return None

    if not candidate.is_file():
        alias = IMAGE_FILENAME_ALIASES.get(candidate.name.casefold())
        if alias:
            candidate = candidate.with_name(alias)
    if candidate.suffix.lower() not in ALLOWED_IMAGE_TYPES or not candidate.is_file():
        return None
    try:
        with Image.open(candidate) as image:
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError):
        return None
    return candidate


def resolve_recipe_ingredient_image_path(ingredient_name: str | None) -> Path | None:
    """Resolve a curated ingredient alias to a validated local image."""
    if not ingredient_name:
        return None
    return _resolve_recipe_ingredient_image_path_cached(
        ingredient_name,
        str(PRODUCT_IMAGE_ROOT.resolve()),
    )


@lru_cache(maxsize=1024)
def _resolve_recipe_ingredient_image_path_cached(
    ingredient_name: str,
    product_root: str,
) -> Path | None:
    normalized_name = _normalize_product_name(ingredient_name)
    aliases = sorted(
        RECIPE_INGREDIENT_IMAGE_ALIASES,
        key=lambda item: len(_normalize_product_name(item[0])),
        reverse=True,
    )
    for alias, filename in aliases:
        normalized_alias = _normalize_product_name(alias)
        padded_name = f" {normalized_name} "
        padded_alias = f" {normalized_alias} "
        if padded_alias in padded_name:
            path = _resolve_product_image_path_cached(
                f"Images/Products/{filename}",
                product_root,
            )
            if path is not None:
                return path
    return None


def _normalize_product_name(value: str) -> str:
    decomposed = unicodedata.normalize("NFD", value.casefold())
    normalized = "".join(
        character
        for character in decomposed
        if unicodedata.category(character) != "Mn"
    )
    return " ".join(normalized.replace("đ", "d").split())


@lru_cache(maxsize=1)
def _dataset_image_matches() -> tuple[tuple[str, Path], ...]:
    matches = [
        (keyword, (DATASET_IMAGE_ROOT / Path(*relative_path.split("/"))).resolve())
        for keyword, relative_path in DATASET_IMAGE_MATCHES.items()
    ]
    valid_matches = []
    for keyword, path in matches:
        try:
            path.relative_to(DATASET_IMAGE_ROOT)
        except ValueError:
            continue
        if path.is_file():
            valid_matches.append((keyword, path))
    return tuple(sorted(valid_matches, key=lambda match: len(match[0]), reverse=True))


def resolve_dataset_product_image(
    product_name: str | None,
    category: str | None,
) -> Path | None:
    """Return a real, semantically matched dataset image for eligible product names."""
    if not product_name:
        return None

    normalized_name = _normalize_product_name(product_name)
    normalized_category = _normalize_product_name(category or "")
    is_fruit = normalized_category == "trai cay"
    is_vegetable = normalized_category == "rau cu"
    if not (is_fruit or is_vegetable):
        return None

    for keyword, path in _dataset_image_matches():
        normalized_keyword = _normalize_product_name(keyword)
        if normalized_keyword in normalized_name:
            return path
    return None
