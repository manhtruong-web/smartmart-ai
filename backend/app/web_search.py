"""Optional web search helpers for real-time general knowledge."""

from __future__ import annotations

import base64
import json
import logging
import re
import socket
import unicodedata
from html.parser import HTMLParser
from decimal import Decimal, InvalidOperation
from urllib import parse, request
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse

from .config import settings

logger = logging.getLogger(__name__)


class _SearchProviderError(RuntimeError):
    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


def _web_opener(*handlers):
    """Build an opener that avoids a stale system proxy unless explicitly enabled."""
    if not settings.web_search_use_environment_proxy and not any(
        isinstance(handler, request.ProxyHandler) for handler in handlers
    ):
        handlers = (request.ProxyHandler({}), *handlers)
    return request.build_opener(*handlers)


class _DuckDuckGoHTMLParser(HTMLParser):
    """Extract ordinary search results, rather than only instant-answer topics."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._active_field: str | None = None
        self._active_tag: str | None = None

    @staticmethod
    def _classes(attrs: list[tuple[str, str | None]]) -> set[str]:
        class_value = dict(attrs).get("class") or ""
        return set(class_value.split())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = self._classes(attrs)
        if tag == "a" and "result__a" in classes:
            href = dict(attrs).get("href") or ""
            self.results.append({"title": "", "url": href, "snippet": ""})
            self._active_field = "title"
            self._active_tag = tag
        elif self.results and "result__snippet" in classes:
            self._active_field = "snippet"
            self._active_tag = tag

    def handle_endtag(self, tag: str) -> None:
        if tag == self._active_tag:
            self._active_field = None
            self._active_tag = None

    def handle_data(self, data: str) -> None:
        if self._active_field and self.results:
            self.results[-1][self._active_field] += data


class _BingHTMLParser(HTMLParser):
    """Extract organic result links from Bing's public HTML results page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._item: dict[str, str] | None = None
        self._capture: str | None = None

    @staticmethod
    def _classes(attrs: list[tuple[str, str | None]]) -> set[str]:
        return set((dict(attrs).get("class") or "").split())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = self._classes(attrs)
        values = dict(attrs)
        if tag == "li" and "b_algo" in classes:
            self._item = {"title": "", "url": "", "snippet": ""}
        elif self._item is not None and tag == "h2":
            self._capture = "title"
        elif self._item is not None and tag == "a" and self._capture == "title":
            self._item["url"] = values.get("href") or ""
        elif self._item is not None and tag == "p":
            self._capture = "snippet"

    def handle_endtag(self, tag: str) -> None:
        if self._item is None:
            return
        if tag == "h2" and self._capture == "title":
            self._capture = None
        elif tag == "p" and self._capture == "snippet":
            self._capture = None
        elif tag == "li":
            if self._item.get("url") and self._item.get("title"):
                self.results.append(self._item)
            self._item = None
            self._capture = None

    def handle_data(self, data: str) -> None:
        if self._item is not None and self._capture:
            self._item[self._capture] += data


class _ProductPageParser(HTMLParser):
    """Collect public metadata and JSON-LD from an official product page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.json_ld: list[str] = []
        self._script: list[str] | None = None
        self.title = ""
        self.heading = ""
        self.paragraphs: list[str] = []
        self.blocks: list[tuple[str, str]] = []
        self.images: list[dict[str, str]] = []
        self._capture: str | None = None
        self._capture_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): value or "" for key, value in attrs}
        if tag.lower() == "meta":
            key = values.get("property") or values.get("name") or values.get("itemprop")
            content = values.get("content", "").strip()
            if key and content:
                self.meta[key.casefold()] = content
        elif tag.lower() == "script" and "ld+json" in values.get("type", "").casefold():
            self._script = []
        elif tag.lower() == "img":
            self.images.append(values)
        elif tag.lower() == "title":
            self._capture = "title"
            self._capture_text = []
        elif tag.lower() in {"h1", "h2", "h3", "h4"}:
            capture = "heading" if tag.lower() == "h1" else tag.lower()
            if capture != "heading" or not self.heading:
                self._capture = capture
                self._capture_text = []
        elif tag.lower() == "p" and len(self.paragraphs) < 80:
            self._capture = "paragraph"
            self._capture_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._script is not None:
            self.json_ld.append("".join(self._script))
            self._script = None
        elif self._capture and tag.lower() == self._capture_tag(self._capture):
            value = re.sub(r"\s+", " ", " ".join(self._capture_text)).strip()
            if value:
                if self._capture == "title":
                    self.title = value[:200]
                elif self._capture == "heading":
                    self.heading = value[:200]
                elif self._capture == "paragraph":
                    value = value[:2000]
                    self.paragraphs.append(value)
                self.blocks.append((self._capture, value[:2000]))
            self._capture = None
            self._capture_text = []

    @staticmethod
    def _capture_tag(capture: str) -> str:
        return {
            "title": "title",
            "heading": "h1",
            "h2": "h2",
            "h3": "h3",
            "h4": "h4",
            "paragraph": "p",
        }[capture]

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script.append(data)
        elif self._capture:
            self._capture_text.append(data)


PRODUCT_RETAILER_DOMAINS = (
    "bachhoaxanh.com",
    "go-vietnam.vn",
    "winmart.vn",
)


class _OfficialSiteRedirectHandler(request.HTTPRedirectHandler):
    """Prevent an allowed search-result URL from redirecting to an arbitrary host."""

    def __init__(self, allowed_domains: list[str]) -> None:
        super().__init__()
        self.allowed_domains = allowed_domains

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlparse(newurl)
        if target.scheme != "https" or not target.hostname or not any(
            _host_matches_domain(target.hostname, domain) for domain in self.allowed_domains
        ):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _host_matches_domain(host: str, domain: str) -> bool:
    host = host.casefold().rstrip(".")
    domain = domain.casefold().lstrip(".").rstrip(".")
    return bool(domain and (host == domain or host.endswith("." + domain)))


def _official_product_domains() -> list[str]:
    return list(dict.fromkeys((
        *PRODUCT_RETAILER_DOMAINS,
        *settings.product_reference_domain_set,
        *settings.health_reference_domain_set,
    )))


def _google_cse_search(query: str, *, limit: int, timeout: int | None = None) -> list[dict[str, str]]:
    params = parse.urlencode({
        "key": settings.web_search_api_key,
        "cx": settings.web_search_cx,
        "q": query,
        "num": min(max(limit, 1), 10),
    })
    req = request.Request(
        f"https://www.googleapis.com/customsearch/v1?{params}",
        headers={"User-Agent": "SmartMartAI/1.0", "Accept": "application/json"},
    )
    with _web_opener().open(req, timeout=timeout or settings.web_search_timeout_seconds) as response:
        payload = json.loads(response.read(1_000_000).decode("utf-8"))
    return [
        {
            "title": str(item.get("title") or "")[:160],
            "url": str(item.get("link") or ""),
            "snippet": str(item.get("snippet") or "")[:500],
        }
        for item in payload.get("items", [])
        if isinstance(item, dict)
    ]


def _search_provider(
    query: str,
    *,
    limit: int,
    product_search: bool = False,
    timeout: int | None = None,
) -> list[dict[str, str]]:
    if settings.web_search_provider.casefold() in {"google", "google_cse", "custom_search"}:
        try:
            if not settings.web_search_api_key.strip() or not settings.web_search_cx.strip():
                raise RuntimeError("Google Custom Search credentials are not configured")
            results = _google_cse_search(query, limit=limit, timeout=timeout)
            if results:
                return results
        except Exception as exc:
            logger.info("Google web search failed; trying another provider (%s)", type(exc).__name__)
    if product_search:
        try:
            bing_results = _bing_html_search(query, limit=limit, timeout=timeout)
            if bing_results:
                return bing_results
        except Exception as exc:
            logger.info("Bing product search failed; trying DuckDuckGo (%s)", type(exc).__name__)
        return _duckduckgo_search(
            query,
            limit=limit,
            require_snippet=False,
            timeout=timeout,
        )
    duckduckgo_error: Exception | None = None
    try:
        results = _duckduckgo_search(
            query,
            limit=limit,
            require_snippet=True,
            timeout=timeout,
        )
        if results:
            return results
    except Exception as exc:
        duckduckgo_error = exc
        logger.info("DuckDuckGo web search failed; trying Bing (%s)", type(exc).__name__)
    try:
        results = _bing_html_search(query, limit=limit, timeout=timeout)
        if results:
            return results
    except Exception as exc:
        logger.info("Bing web search fallback failed (%s)", type(exc).__name__)
        if duckduckgo_error is None:
            raise
    if duckduckgo_error is not None:
        raise duckduckgo_error
    return []


def _jsonld_products(value: object) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    if isinstance(value, list):
        for item in value:
            found.extend(_jsonld_products(item))
    elif isinstance(value, dict):
        item_type = value.get("@type")
        types = item_type if isinstance(item_type, list) else [item_type]
        if any(
            isinstance(name, str)
            and name.rsplit("/", 1)[-1].rsplit("#", 1)[-1].casefold() in {"product", "productgroup"}
            for name in types
        ):
            found.append(value)
        for key in ("@graph", "mainEntity", "mainEntityOfPage", "hasVariant"):
            if key in value:
                found.extend(_jsonld_products(value[key]))
    return found


def _structured_label_text(value: object) -> str:
    """Flatten the human-readable parts of Schema.org label fields."""
    if isinstance(value, (str, int, float)):
        return str(value).strip()
    if isinstance(value, list):
        return " ".join(_structured_label_text(item) for item in value if item is not None)
    if isinstance(value, dict):
        preferred = (
            "name", "description", "audienceType", "suggestedMinAge",
            "suggestedMaxAge", "requiredMinAge", "requiredMaxAge", "age",
            "value", "unitText", "unitCode",
        )
        parts = []
        for key in preferred:
            if value.get(key) is None:
                continue
            text_value = _structured_label_text(value[key])
            if key in {"suggestedMinAge", "requiredMinAge"}:
                text_value = f"from {text_value} years"
            elif key in {"suggestedMaxAge", "requiredMaxAge"}:
                text_value = f"up to {text_value} years"
            parts.append(text_value)
        return " ".join(part for part in parts if part)
    return ""


def _normalize_evidence(value: str) -> str:
    normalized = unicodedata.normalize("NFD", value.casefold())
    normalized = "".join(char for char in normalized if unicodedata.category(char) != "Mn")
    return re.sub(r"\s+", " ", normalized.replace("đ", "d")).strip()


def _product_name_key(value: str) -> str:
    normalized = _normalize_evidence(value)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", normalized)).strip()


def _page_audience_evidence(parser: _ProductPageParser) -> str:
    """Read an audience statement from visible content on a first-party page."""
    suitability_terms = ("phu hop voi nhung ai", "danh cho ai", "who is this for", "suitable for")
    for index, (kind, heading) in enumerate(parser.blocks):
        if kind not in {"h2", "h3", "h4"}:
            continue
        if not any(term in _normalize_evidence(heading) for term in suitability_terms):
            continue
        for next_kind, next_value in parser.blocks[index + 1:index + 4]:
            if next_kind == "paragraph" and next_value:
                return f"{heading}: {next_value}"[:500]
    audience_terms = (
        "nguoi cao tuoi", "nguoi lon tuoi", "seniors", "senior adults",
        "elderly", "aged 60", "from 60 years", "60 years and older",
    )
    for paragraph in parser.paragraphs:
        if any(term in _normalize_evidence(paragraph) for term in audience_terms):
            return paragraph[:500]
    return ""


def _product_page_record(url: str, *, timeout: int) -> dict[str, object] | None:
    """Fetch a trusted official product page; never trust search snippets as facts."""
    parsed = urlparse(url)
    allowed_domains = _official_product_domains()
    if parsed.scheme != "https" or not parsed.hostname or not any(
        _host_matches_domain(parsed.hostname, domain) for domain in allowed_domains
    ):
        return None
    req = request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; SmartMartAI/1.0; +https://smartmart.local)",
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    opener = _web_opener(_OfficialSiteRedirectHandler(allowed_domains))
    with opener.open(req, timeout=timeout) as response:
        final_url = response.geturl()
        final = urlparse(final_url)
        if final.scheme != "https" or not final.hostname or not any(
            _host_matches_domain(final.hostname, domain) for domain in allowed_domains
        ):
            return None
        body = response.read(1_500_000).decode("utf-8", errors="replace")

    parser = _ProductPageParser()
    parser.feed(body)
    candidates: list[dict[str, object]] = []
    for script in parser.json_ld:
        try:
            candidates.extend(_jsonld_products(json.loads(script)))
        except (json.JSONDecodeError, TypeError):
            continue

    structured = max(
        candidates,
        key=lambda item: sum(bool(item.get(field)) for field in ("name", "offers", "image", "description", "nutrition", "ingredients")),
        default={},
    )
    template = parser.meta.get("template", "").casefold()
    product_page = (
        bool(candidates)
        or parser.meta.get("og:type", "").casefold() == "product"
        or bool(parser.meta.get("product:price:amount"))
        or bool(parser.meta.get("product:brand"))
        or "product" in template
        or "/products/" in urlparse(final_url).path.casefold()
    )
    if not (
        product_page
    ):
        return None
    title = str(
        structured.get("name") or parser.meta.get("og:title")
        or parser.meta.get("twitter:title") or parser.heading or parser.title or ""
    ).strip()
    title = re.sub(r"\s+", " ", title)[:200]
    if not title:
        return None

    brand_value = structured.get("brand")
    brand = (
        _structured_label_text(brand_value)
        or parser.meta.get("product:brand", "").strip()
    )[:100] or None
    description = str(
        structured.get("description")
        or parser.meta.get("og:description")
        or parser.meta.get("description")
        or next((paragraph for paragraph in parser.paragraphs if paragraph), "")
    ).strip()
    description = re.sub(r"\s+", " ", description)[:500]

    image_value = structured.get("image")
    if isinstance(image_value, list):
        image_value = next((item for item in image_value if isinstance(item, str)), None)
    if isinstance(image_value, dict):
        image_value = image_value.get("url") or image_value.get("contentUrl")
    image_value = image_value or parser.meta.get("og:image") or parser.meta.get("twitter:image")
    if not image_value:
        title_tokens = {
            token for token in _normalize_evidence(title).split()
            if len(token) > 2 and token not in {"sua", "bot", "milk", "powder", "product"}
        }
        image_candidates = []
        for image in parser.images:
            source = next((
                image.get(key) for key in ("src", "data-src", "data-lazy-src", "data-original")
                if image.get(key)
            ), "")
            alt = _normalize_evidence(image.get("alt", ""))
            source_normalized = _normalize_evidence(source)
            if not source:
                continue
            if "packshot" in source_normalized:
                image_candidates.append((0, source))
            elif title_tokens and all(token in alt for token in title_tokens):
                image_candidates.append((1, source))
        if image_candidates:
            image_value = min(image_candidates, key=lambda item: item[0])[1]
    image_url = urljoin(final_url, str(image_value)) if image_value else None
    if image_url:
        image_parsed = urlparse(image_url)
        if image_parsed.scheme != "https" or not image_parsed.hostname:
            image_url = None

    offers = structured.get("offers")
    if isinstance(offers, list):
        offers = next((item for item in offers if isinstance(item, dict)), {})
    offers = offers if isinstance(offers, dict) else {}
    raw_price = offers.get("price") or offers.get("lowPrice") or parser.meta.get("product:price:amount")
    price_qualifier = "from" if offers.get("price") is None and offers.get("lowPrice") is not None else "exact"
    currency = str(offers.get("priceCurrency") or parser.meta.get("product:price:currency") or "").upper()
    price: str | None = None
    try:
        amount = Decimal(str(raw_price).replace(",", "").strip())
        if amount.is_finite() and amount > 0 and currency in {"VND", "USD", "EUR"}:
            price = format(amount, "f")
    except (InvalidOperation, ValueError, TypeError):
        pass

    additional_properties = structured.get("additionalProperty")
    if isinstance(additional_properties, dict):
        additional_properties = [additional_properties]
    property_values: dict[str, str] = {}
    for item in additional_properties if isinstance(additional_properties, list) else []:
        if not isinstance(item, dict):
            continue
        property_name = str(item.get("name") or "").strip().casefold()
        property_value = item.get("value")
        if property_name and isinstance(property_value, (str, int, float)):
            property_values[property_name] = str(property_value).strip()
    size_value = structured.get("size") or structured.get("weight") or next((
        value for key, value in property_values.items()
        if any(term in key for term in ("quy cach", "packaging", "weight", "size", "volume"))
    ), "")
    if isinstance(size_value, dict):
        size_number = size_value.get("value") or size_value.get("amount")
        size_unit = size_value.get("unitText") or size_value.get("unitCode")
        size_value = f"{size_number} {size_unit}".strip() if size_number is not None else ""
    size = re.sub(r"\s+", " ", str(size_value).strip())[:100] or None
    ingredients = structured.get("ingredients") or property_values.get("ingredients")
    ingredients_text = (
        " ".join(str(item) for item in ingredients if item is not None)
        if isinstance(ingredients, list) else str(ingredients or "")
    )
    flavor = str(
        structured.get("flavor") or property_values.get("flavor") or property_values.get("taste") or ""
    ).strip()[:200] or None
    origin_value = structured.get("countryOfOrigin") or structured.get("countryOfAssembly")
    if isinstance(origin_value, dict):
        origin_value = origin_value.get("name")
    origin = str(origin_value or property_values.get("origin") or "").strip()[:200] or None
    audience_value = structured.get("audience") or next((
        value for key, value in property_values.items()
        if any(term in key for term in ("audience", "target user", "age group", "doi tuong", "do tuoi"))
    ), "")
    audience = (
        _structured_label_text(audience_value)
        or _page_audience_evidence(parser)
    )[:500] or None
    keyword_values = [
        value.strip() for value in re.split(r"[,;|]", parser.meta.get("keywords", ""))
        if value.strip()
    ]
    keyword_category = next((
        value for value in keyword_values
        if any(term in _normalize_evidence(value) for term in ("sua", "milk", "formula", "nutrition"))
    ), "")
    category = (
        _structured_label_text(structured.get("category"))
        or keyword_category
        or (title if any(term in _normalize_evidence(title) for term in ("sua", "milk", "formula")) else "")
    )[:200] or None
    nutrition = structured.get("nutrition")
    nutrition_text = ""
    if isinstance(nutrition, dict):
        nutrition_text = "; ".join(
            f"{key}: {value}" for key, value in nutrition.items()
            if key not in {"@type", "servingSize"} and isinstance(value, (str, int, float))
        )
    elif isinstance(nutrition, str):
        nutrition_text = nutrition
    uses_value = structured.get("usageInfo") or structured.get("usageInstructions") or next((
        value for key, value in property_values.items()
        if any(term in key for term in ("uses", "usage", "benefit", "purpose", "cong dung"))
    ), None)
    uses = (
        " ".join(str(item) for item in uses_value if item is not None)
        if isinstance(uses_value, list) else str(uses_value or "")
    )[:500] or None
    canonical = parser.meta.get("og:url")
    canonical_url = urljoin(final_url, canonical) if canonical else final_url
    canonical_parsed = urlparse(canonical_url)
    if canonical_parsed.scheme != "https" or not canonical_parsed.hostname or not any(
        _host_matches_domain(canonical_parsed.hostname, domain) for domain in allowed_domains
    ):
        canonical_url = final_url
        canonical_parsed = urlparse(final_url)

    return {
        "name": title,
        "brand": brand,
        "description": description or None,
        "image_url": image_url,
        "price": price,
        "price_qualifier": price_qualifier if price is not None else None,
        "currency": currency if price is not None else None,
        "package_size": size,
        "audience": audience,
        "category": category,
        "ingredients": ingredients_text[:500] or None,
        "nutrition": nutrition_text[:500] or None,
        "uses": uses,
        "flavor": flavor,
        "origin": origin,
        "source_url": canonical_url,
        "source_name": canonical_parsed.hostname.lower(),
        "kind": "external_product",
        "source_type": "internet",
    }


def _preferred_retailer_domain(query: str) -> str | None:
    normalized = " ".join(query.casefold().split())
    aliases = (
        (("bach hoa xanh", "bachhoaxanh"), "bachhoaxanh.com"),
        (("winmart", "win mart"), "winmart.vn"),
        (("go!", "go vietnam", "go-vietnam"), "go-vietnam.vn"),
    )
    for terms, domain in aliases:
        if any(term in normalized for term in terms):
            return domain
    return None


def _product_search_results(query: str, domain_clause: str, limit: int, timeout: int) -> list[dict[str, str]]:
    return _search_provider(
        f"{query} {domain_clause}".strip(),
        limit=limit,
        product_search=True,
        timeout=timeout,
    )


def _query_terms(query: str) -> set[str]:
    normalized = unicodedata.normalize("NFD", query.casefold())
    normalized = "".join(char for char in normalized if unicodedata.category(char) != "Mn")
    normalized = normalized.replace("đ", "d")
    ignored = {
        "san", "pham", "hang", "hoa", "tim", "kiem", "mua", "gi", "nao",
        "cho", "toi", "can", "muon", "loai", "co", "khong", "tai", "o",
        "gia", "re", "hon", "price", "product", "products", "find", "search",
        "cheap", "cheaper", "than", "this", "that", "with", "from", "the",
        "winmart", "vietnam", "bach", "xanh",
    }
    return {
        token for token in re.findall(r"[a-z0-9]+", normalized)
        if len(token) > 2 and token not in ignored and not token.isdigit()
    }


def _result_is_relevant(query: str, result: dict[str, str]) -> bool:
    terms = _query_terms(query)
    if not terms:
        return True
    evidence = " ".join((result.get("title") or "", result.get("snippet") or "")).casefold()
    evidence = unicodedata.normalize("NFD", evidence)
    evidence = "".join(char for char in evidence if unicodedata.category(char) != "Mn").replace("đ", "d")
    return any(term in evidence for term in terms)


def _collect_product_records(
    search_results: list[dict[str, str]],
    *,
    query: str,
    allowed_domains: list[str],
    timeout: int,
    limit: int,
    max_price: Decimal | None,
) -> tuple[list[dict[str, object]], str | None]:
    records: list[dict[str, object]] = []
    seen_urls: set[str] = set()
    seen_names: set[str] = set()
    page_failure_status: str | None = None
    domain_priority = {domain: index for index, domain in enumerate(allowed_domains)}

    def priority(item: dict[str, str]) -> int:
        host = (urlparse(str(item.get("url") or "")).hostname or "").casefold()
        return min((rank for domain, rank in domain_priority.items() if _host_matches_domain(host, domain)), default=999)

    for item in sorted(search_results, key=priority):
        if not _result_is_relevant(query, item):
            continue
        result_url = str(item.get("url") or "").strip()
        parsed = urlparse(result_url)
        if parsed.scheme != "https" or not parsed.hostname:
            continue
        if not any(_host_matches_domain(parsed.hostname, domain) for domain in allowed_domains):
            continue
        result_url = parsed._replace(fragment="").geturl()
        if result_url in seen_urls:
            continue
        seen_urls.add(result_url)
        try:
            product = _product_page_record(result_url, timeout=timeout)
        except Exception as exc:
            status = _search_error_status(exc)
            if status in {
                "timeout", "rate_limited", "forbidden", "unavailable",
                "connection_refused", "dns_error", "provider_blocked",
            }:
                page_failure_status = status
            logger.info("Official product page could not be read (%s): %s", type(exc).__name__, parsed.hostname)
            continue
        if not product:
            continue
        name_key = _product_name_key(str(product.get("name") or ""))
        if not name_key or name_key in seen_names:
            continue
        if max_price is not None:
            if product.get("price") is None or product.get("currency") != "VND":
                continue
            try:
                if Decimal(str(product["price"])) >= max_price:
                    continue
            except InvalidOperation:
                continue
        records.append(product)
        seen_names.add(name_key)
        if len(records) >= min(limit, 5):
            break
    return records, page_failure_status


def search_product_references(
    query: str,
    *,
    limit: int = 5,
    max_price: Decimal | None = None,
    allowed_domains: list[str] | set[str] | None = None,
) -> tuple[list[dict[str, object]], str]:
    """Search and extract independently verified product facts from official sites.

    Only retailer/manufacturer pages in the configured allowlist can produce a
    reference card. Prices and product attributes must be present on the page's
    structured metadata; a search-result snippet is never treated as evidence.
    """
    query = " ".join((query or "").split())[:300]
    if not query:
        return [], "invalid_query"
    if limit <= 0:
        return [], "invalid_limit"
    if not settings.product_web_search_enabled:
        return [], "disabled"
    limit = min(limit, 5)
    scoped_domains: list[str] | None = None
    if allowed_domains is not None:
        trusted_domains = set(_official_product_domains())
        scoped_domains = sorted({
            str(domain).strip().lower().lstrip(".")
            for domain in allowed_domains
            if isinstance(domain, str)
            and re.fullmatch(r"[a-z0-9.-]+", domain.strip().lower().lstrip("."))
            and domain.strip().lower().lstrip(".") in trusted_domains
        })
        if not scoped_domains:
            return [], "misconfigured"
    timeout = min(settings.web_search_timeout_seconds, 6)
    preferred = None if scoped_domains else _preferred_retailer_domain(query)
    manufacturer_domains: list[str] = []
    if scoped_domains:
        search_domains = scoped_domains
    else:
        search_domains = [preferred] if preferred else list(PRODUCT_RETAILER_DOMAINS)
        if not preferred:
            manufacturer_domains = [
                domain for domain in _official_product_domains()
                if domain not in PRODUCT_RETAILER_DOMAINS
            ]
    retailer_clause = (
        "(" + " OR ".join(f"site:{domain}" for domain in search_domains) + ")"
    )
    search_status = "no_results"
    search_results: list[dict[str, str]] = []
    try:
        search_results = _product_search_results(query, retailer_clause, max(5, limit * 2), timeout)
        search_status = "ok" if search_results else "no_results"
    except Exception as exc:
        search_status = _search_error_status(exc)
        logger.warning("Official retail product search failed (%s): %s", search_status, type(exc).__name__)

    # If an official retailer has no indexed result, use the configured official
    # brand/manufacturer domains as the second source tier.
    collection_domains = scoped_domains or _official_product_domains()
    page_timeout = min(timeout, 4)
    records, page_failure_status = _collect_product_records(
        search_results,
        query=query,
        allowed_domains=collection_domains,
        timeout=page_timeout,
        limit=limit,
        max_price=max_price,
    )
    if len(records) < limit and not preferred and manufacturer_domains:
        clause = "(" + " OR ".join(f"site:{domain}" for domain in manufacturer_domains) + ")"
        try:
            search_results = _product_search_results(query, clause, max(5, limit * 2), timeout)
            manufacturer_search_status = "ok" if search_results else "no_results"
        except Exception as exc:
            manufacturer_search_status = _search_error_status(exc)
            logger.warning("Official manufacturer product search failed (%s): %s", manufacturer_search_status, type(exc).__name__)
            search_results = []
        manufacturer_records, manufacturer_page_failure = _collect_product_records(
            search_results,
            query=query,
            allowed_domains=manufacturer_domains,
            timeout=page_timeout,
            limit=5,
            max_price=max_price,
        )
        page_failure_status = page_failure_status or manufacturer_page_failure
        seen_urls = {str(record.get("source_url") or "") for record in records}
        seen_names = {_product_name_key(str(record.get("name") or "")) for record in records}
        for record in manufacturer_records:
            name_key = _product_name_key(str(record.get("name") or ""))
            url = str(record.get("source_url") or "")
            if not name_key or url in seen_urls or name_key in seen_names:
                continue
            seen_urls.add(url)
            seen_names.add(name_key)
            records.append(record)
            if len(records) >= limit:
                break
        if not records and manufacturer_search_status != "no_results":
            search_status = manufacturer_search_status
    if records:
        return records, "ok"
    if page_failure_status:
        return [], page_failure_status
    if not search_results:
        return [], search_status
    return [], "unverified" if search_status == "ok" else search_status


def _unwrap_result_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.hostname and parsed.hostname.endswith("duckduckgo.com"):
        redirected = parse.parse_qs(parsed.query).get("uddg", [""])[0]
        if redirected:
            value = parse.unquote(redirected)
            parsed = urlparse(value)
    elif parsed.hostname and parsed.hostname.endswith("bing.com"):
        encoded_target = parse.parse_qs(parsed.query).get("u", [""])[0]
        if encoded_target.startswith("a1"):
            encoded_target = encoded_target[2:]
            try:
                padding = "=" * (-len(encoded_target) % 4)
                decoded_target = base64.urlsafe_b64decode(encoded_target + padding).decode("utf-8")
                decoded = urlparse(decoded_target)
                if decoded.scheme == "https" and decoded.hostname:
                    value = decoded_target
                    parsed = decoded
            except (ValueError, UnicodeDecodeError):
                pass
    if parsed.scheme != "https" or not parsed.hostname:
        return ""
    return parsed._replace(fragment="").geturl()


def _search_error_status(exc: Exception) -> str:
    if isinstance(exc, _SearchProviderError):
        return exc.status
    reason = getattr(exc, "reason", None)
    if isinstance(exc, ConnectionRefusedError) or isinstance(reason, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(reason, socket.gaierror):
        return "dns_error"
    if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError):
        return "timeout"
    if isinstance(exc, RuntimeError) and "requires WEB_SEARCH_API_KEY" in str(exc):
        return "misconfigured"
    if isinstance(exc, HTTPError):
        if exc.code == 429:
            return "rate_limited"
        if exc.code in {401, 403}:
            return "forbidden"
    return "unavailable"


def _duckduckgo_html_search(
    query: str,
    *,
    limit: int,
    require_snippet: bool = True,
    timeout: int | None = None,
) -> list[dict[str, str]]:
    url = f"https://html.duckduckgo.com/html/?q={parse.quote_plus(query)}"
    req = request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html",
        },
    )
    with _web_opener().open(req, timeout=timeout or 8) as response:
        if response.status == 202:
            raise _SearchProviderError("provider_blocked")
        if response.status == 429:
            raise _SearchProviderError("rate_limited")
        html = response.read(1_000_000).decode("utf-8", errors="replace")
    parser = _DuckDuckGoHTMLParser()
    parser.feed(html)
    results = []
    for item in parser.results:
        result_url = _unwrap_result_url(item.get("url", ""))
        title = " ".join(item.get("title", "").split())
        snippet = " ".join(item.get("snippet", "").split())
        if result_url and title and (snippet or not require_snippet):
            results.append({"title": title[:160], "url": result_url, "snippet": snippet[:500]})
        if len(results) >= limit:
            break
    return results


def _duckduckgo_search(
    query: str,
    *,
    limit: int = 5,
    require_snippet: bool = True,
    timeout: int | None = None,
) -> list[dict[str, str]]:
    try:
        html_results = _duckduckgo_html_search(
            query,
            limit=limit,
            require_snippet=require_snippet,
            timeout=timeout,
        )
    except Exception as exc:
        if isinstance(exc, _SearchProviderError):
            raise
        logger.info("DuckDuckGo HTML search failed; trying JSON endpoint: %s", exc)
        html_results = []
    if html_results:
        return html_results

    encoded_query = parse.quote_plus(query)
    url = f"https://api.duckduckgo.com/?q={encoded_query}&format=json&no_html=1&skip_disambig=1"
    req = request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        },
    )
    with _web_opener().open(req, timeout=timeout or 12) as response:
        payload = json.loads(response.read().decode("utf-8"))
    results: list[dict[str, str]] = []
    abstract = payload.get("AbstractText")
    abstract_url = payload.get("AbstractURL")
    if isinstance(abstract, str) and abstract.strip():
        results.append({
            "title": payload.get("Heading") or "Tổng hợp từ DuckDuckGo",
            "url": abstract_url or "https://duckduckgo.com/",
            "snippet": abstract.strip(),
        })
    for item in payload.get("RelatedTopics", []) or []:
        if not isinstance(item, dict):
            continue
        text = item.get("Text")
        url_value = item.get("FirstURL")
        if isinstance(text, str) and text.strip() and isinstance(url_value, str):
            results.append({
                "title": text.split(" - ", 1)[0][:120],
                "url": url_value,
                "snippet": text.strip(),
            })
        if len(results) >= limit:
            break
    if results:
        return results[:limit]

    if isinstance(payload.get("Definition"), str) and payload.get("Definition").strip():
        return [{
            "title": "Definition",
            "url": payload.get("DefinitionURL") or "https://duckduckgo.com/",
            "snippet": payload.get("Definition").strip(),
        }]
    return []


def _bing_html_search(
    query: str,
    *,
    limit: int,
    timeout: int | None = None,
) -> list[dict[str, str]]:
    """Use Bing's public HTML results as a fallback for official product pages."""
    url = f"https://www.bing.com/search?q={parse.quote_plus(query)}"
    req = request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html",
        },
    )
    with _web_opener().open(req, timeout=timeout or settings.web_search_timeout_seconds) as response:
        if response.status == 429:
            raise _SearchProviderError("rate_limited")
        html = response.read(1_000_000).decode("utf-8", errors="replace")
    parser = _BingHTMLParser()
    parser.feed(html)
    results: list[dict[str, str]] = []
    for item in parser.results:
        result_url = _unwrap_result_url(item.get("url", ""))
        title = " ".join(item.get("title", "").split())
        snippet = " ".join(item.get("snippet", "").split())
        if result_url and title:
            results.append({"title": title[:160], "url": result_url, "snippet": snippet[:500]})
        if len(results) >= limit:
            break
    return results


def search_web_with_status(
    query: str,
    *,
    limit: int = 5,
    product_search: bool = False,
    allowed_domains: list[str] | set[str] | None = None,
) -> tuple[list[dict[str, str]], str]:
    """Return results and distinguish a failed search from a successful empty one.

    This is intentionally optional and honest: if the provider is not configured or
    the request fails, callers should report that web search is unavailable.
    """
    query = (query or "").strip()
    if not query:
        return [], "invalid_query"
    if limit <= 0:
        return [], "invalid_limit"
    if product_search:
        products, product_status = search_product_references(
            query,
            limit=min(limit, 5),
            allowed_domains=allowed_domains,
        )
        if products:
            results: list[dict[str, str]] = []
            for product in products:
                description = " ".join(
                    str(product.get(field) or "").strip()
                    for field in ("description", "audience", "category")
                    if product.get(field)
                )
                result = {
                    "title": str(product.get("name") or ""),
                    "snippet": description[:500],
                    "url": str(product.get("source_url") or ""),
                }
                for field in (
                    "name", "brand", "description", "image_url", "price",
                    "price_qualifier", "currency", "package_size", "audience",
                    "category", "ingredients", "nutrition", "flavor", "origin",
                    "uses", "source_name", "source_type", "kind",
                ):
                    value = product.get(field)
                    if value is not None:
                        result[field] = str(value)
                results.append(result)
            return results, "ok"
        if product_status in {
            "timeout", "rate_limited", "forbidden", "unavailable", "misconfigured",
            "connection_refused", "dns_error", "provider_blocked",
        }:
            return [], product_status
        generic_query = query
        if allowed_domains:
            scoped = sorted({
                str(domain).strip().lower().lstrip(".")
                for domain in allowed_domains
                if isinstance(domain, str)
                and re.fullmatch(r"[a-z0-9.-]+", domain.strip().lower().lstrip("."))
            })
            if scoped:
                generic_query += " (" + " OR ".join(f"site:{domain}" for domain in scoped) + ")"
        query = generic_query
    try:
        results = _search_provider(query, limit=limit)
        return results, "ok" if results else "no_results"
    except Exception as exc:  # pragma: no cover - network safety fallback
        status = _search_error_status(exc)
        # Search queries may contain health information. Log provider and error
        # class, not the query or exception body.
        logger.warning(
            "Web search failed (provider=%s, status=%s, error=%s)",
            settings.web_search_provider,
            status,
            type(exc).__name__,
        )
        return [], status


def search_web(query: str, *, limit: int = 5) -> list[dict[str, str]]:
    """Return fresh web results when a general query needs external evidence."""
    return search_web_with_status(query, limit=limit)[0]
