from __future__ import annotations

import csv
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pandas as pd
from bs4 import BeautifulSoup
from playwright.sync_api import Page, sync_playwright, TimeoutError as PlaywrightTimeoutError


def load_env_file(path: Path = Path(".env")) -> None:
    """Load simple KEY=VALUE lines from .env without adding another dependency."""
    if not path.exists():
        return

    with path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key.removeprefix("export ").strip()
            value = value.strip().strip('"').strip("'")
            if key:
                os.environ[key] = value


load_env_file()

# -----------------------------
# Settings you can change
# -----------------------------
INPUT_LINKS_FILE = Path("input_links.csv")
EBAY_TEMPLATE_FILE = Path("ebay_uk_draft_template.csv")
OUTPUT_EBAY_FILE = Path("output_ebay_uk_drafts.csv")
RESEARCH_OUTPUT_FILE = Path("research_output.csv")
IMAGE_AUDIT_OUTPUT_FILE = Path("image_audit.csv")
CATEGORY_RULES_FILE = Path("category_rules.csv")

DEFAULT_MARKUP_PERCENT = 35.0
DEFAULT_QUANTITY = 1
DEFAULT_CONDITION_ID = "NEW"
DEFAULT_FORMAT = "FixedPrice"
DEFAULT_ACTION = "Draft"

# eBay bulk draft uploads allow up to 12 image URLs in Item photo URL.
MAX_EBAY_PHOTOS = 12

# Set DESCRIPTION_PROVIDER to ollama or openai to enable AI-written eBay descriptions.
USE_AI_DESCRIPTIONS = True
DESCRIPTION_PROVIDER = os.getenv("DESCRIPTION_PROVIDER", "ollama").strip().lower()
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
OLLAMA_DESCRIPTION_MODEL = os.getenv("OLLAMA_DESCRIPTION_MODEL", "llama3.2:3b")
OPENAI_DESCRIPTION_MODEL = os.getenv("OPENAI_DESCRIPTION_MODEL", "gpt-5.2")
OPENAI_API_URL = "https://api.openai.com/v1/responses"
MAX_DETAIL_CHARS_FOR_AI = 2500

# Use a hidden browser by default. Set HEADLESS=false if AliExpress asks for manual login/CAPTCHA.
HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in {"0", "false", "no", "off"}
SLOW_MO_MS = int(os.getenv("SLOW_MO_MS", "0"))
PAGE_LOAD_WAIT_SECONDS = float(os.getenv("PAGE_LOAD_WAIT_SECONDS", "3"))
IMAGE_RETRY_WAIT_SECONDS = float(os.getenv("IMAGE_RETRY_WAIT_SECONDS", "4"))
MIN_PRODUCT_IMAGE_DIMENSION = int(os.getenv("MIN_PRODUCT_IMAGE_DIMENSION", "300"))
IMAGE_MIN_SUCCESS_COUNT = int(os.getenv("IMAGE_MIN_SUCCESS_COUNT", "3"))
IMAGE_SCROLL_STEPS = int(os.getenv("IMAGE_SCROLL_STEPS", "8"))
USE_OLLAMA_CATEGORY = os.getenv("USE_OLLAMA_CATEGORY", "true").strip().lower() in {"1", "true", "yes", "on"}

# eBay title limit is usually 80 characters.
EBAY_TITLE_LIMIT = 80


@dataclass
class ProductExtract:
    url: str
    supplier_title: str = ""
    supplier_description: str = ""
    supplier_details: str = ""
    supplier_price_text: str = ""
    supplier_price_number: Optional[float] = None
    main_image_url: str = ""
    image_urls: str = ""
    status: str = "Review manually"
    notes: str = ""


@dataclass
class CategoryRule:
    category_id: str
    category_name: str
    keywords: list[str]
    priority: int = 0


@dataclass
class CategoryGuess:
    category_id: str = ""
    category_name: str = ""
    matched_keywords: str = ""
    source: str = "Not detected"


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def extract_money_value(text: str) -> tuple[str, Optional[float]]:
    """Extracts the first visible £/$/€ price-looking value from text.

    AliExpress changes its markup frequently. This is intentionally conservative.
    Always review prices manually before uploading to eBay.
    """
    if not text:
        return "", None

    matches = re.findall(r"(?:£|GBP|US\s?\$|\$|€)\s?\d{1,4}(?:[,.]\d{2})?", text, re.IGNORECASE)
    if not matches:
        return "", None

    price_text = matches[0].replace(" ", "")
    number_text = re.sub(r"[^\d.]", "", price_text.replace(",", "."))
    try:
        return price_text, float(number_text)
    except ValueError:
        return price_text, None


def money(value: float) -> str:
    return f"{value:.2f}"


def make_sku(index: int, raw_sku: str | float | int | None) -> str:
    sku = clean_text(str(raw_sku)) if raw_sku is not None and str(raw_sku).lower() != "nan" else ""
    return sku or f"DS{index:03d}"


def optional_text(value: object) -> str:
    if value is None or pd.isna(value):
        return ""
    text = clean_text(str(value))
    return "" if text.lower() == "nan" else text


def get_text_value(row: pd.Series, column: str, default: str = "") -> str:
    if column not in row:
        return default
    return optional_text(row[column]) or default


def make_ebay_title(raw_title: str) -> str:
    title = clean_text(raw_title)
    remove_words = [
        "aliexpress", "choice", "hot sale", "2026", "2025", "dropshipping", "drop shipping",
        "free shipping", "new arrival", "wholesale", "best seller"
    ]
    for word in remove_words:
        title = re.sub(re.escape(word), "", title, flags=re.IGNORECASE)
    title = clean_text(title)
    return title[:EBAY_TITLE_LIMIT]


def make_description(title: str, supplier_url: str) -> str:
    safe_title = html.escape(title)
    safe_url = html.escape(supplier_url)
    return (
        f"<h3>{safe_title}</h3>"
        "<p>Please review the title, photos, and item details carefully before purchasing.</p>"
        "<ul>"
        "<li>Brand new item</li>"
        "<li>Dispatched securely</li>"
        "<li>Customer satisfaction is our priority</li>"
        "</ul>"
        "<p><strong>Package Includes:</strong><br>1x Item</p>"
        "<p><strong>Customer Service:</strong><br>"
        "If there is any issue with your order, please contact us before opening a case or leaving feedback. "
        "We will always try to resolve the issue quickly.</p>"
        f"<!-- Supplier reference for seller only: {safe_url} -->"
    )


def extract_response_text(response_json: dict) -> str:
    if response_json.get("output_text"):
        return clean_text(str(response_json["output_text"]))

    text_parts: list[str] = []
    for output_item in response_json.get("output", []):
        for content_item in output_item.get("content", []):
            text = content_item.get("text")
            if text:
                text_parts.append(str(text))
    return clean_text(" ".join(text_parts))


def sanitize_description_html(description: str) -> str:
    description = description.strip()
    description = re.sub(r"```(?:html)?|```", "", description, flags=re.IGNORECASE).strip()
    description = re.split(r"(?:^|\s)<p>\s*Note:|(?:^|\n|\s)Note:\s*", description, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    description = re.sub(r"\|\s*[-: ]+\s*\|", "", description)
    description = re.sub(r"(?:^|\s)\|[^<>]+\|(?:\s|$)", " ", description)
    description = re.sub(r"\[[^\]]*(?:not specified|not provided|missing|unknown)[^\]]*\]", "", description, flags=re.IGNORECASE)
    description = re.sub(r"\bPlease note that\b", "", description, flags=re.IGNORECASE)
    description = re.sub(
        r"[^.!?<>]*(?:left out|not provided|not specified|missing information|if you provide|more comprehensive|may vary|natural production variations|free shipping|limited time sale|easy return|seller offers|aliexpress|supplier title|buy from)[^.!?<>]*[.!?]",
        "",
        description,
        flags=re.IGNORECASE,
    )
    description = re.sub(
        r"<p>\s*the buyer is responsible for checking the photos and item details before making a purchase\.\s*</p>",
        "<p>Please check the photos and item details before purchase to confirm this is the right item for you.</p>",
        description,
        flags=re.IGNORECASE,
    )
    description = re.sub(
        r"<li>\s*[^<:]{1,80}:\s*(?:not specified|not provided|unknown|n/a)\s*</li>",
        "",
        description,
        flags=re.IGNORECASE,
    )
    description = re.sub(r"\bProduct Details:\s*", "", description, flags=re.IGNORECASE)

    allowed_tags = {
        "p", "br", "ul", "ol", "li", "strong", "b", "em", "i",
        "h3", "h4",
    }
    soup = BeautifulSoup(description, "html.parser")
    for table in soup.find_all("table"):
        table.decompose()
    for tag in soup.find_all(True):
        if tag.name in {"script", "style"}:
            tag.decompose()
            continue
        if tag.name not in allowed_tags:
            tag.unwrap()
            continue
        tag.attrs = {}
    for tag in soup.find_all(["li", "p"]):
        text = clean_text(tag.get_text(" "))
        if not text or re.fullmatch(r"[^:]{1,80}:\s*", text):
            tag.decompose()
        elif re.search(r"aliexpress|supplier title|buy from", text, flags=re.IGNORECASE):
            tag.decompose()
    return str(soup)


def make_description_prompt(
    title: str,
    category_name: str,
    extracted: ProductExtract,
    suggested_price: str,
) -> tuple[str, str]:
    facts = {
        "ebay_title": title,
        "supplier_title": extracted.supplier_title,
        "supplier_description": extracted.supplier_description,
        "supplier_details": extracted.supplier_details[:MAX_DETAIL_CHARS_FOR_AI],
        "category_name": category_name,
        "suggested_price_gbp": suggested_price,
        "image_count": len(extracted.image_urls.split("|")) if extracted.image_urls else 0,
    }

    system_prompt = (
        "You write concise, accurate, policy-conscious ecommerce descriptions. "
        "Ground every claim in the provided facts."
    )
    user_prompt = (
        "Write a polished UK eBay listing description as HTML using only the facts below.\n"
        "Do not mention AliExpress, supplier websites, scraped data, automation, or AI.\n"
        "Do not mention supplier title, source website, image count, internal price calculations, or where the item came from.\n"
        "Do not invent brand names, materials, measurements, certifications, delivery speeds, warranties, "
        "returns terms, compatibility, or package contents unless provided in the facts.\n"
        "Do not mention supplier shipping, free shipping, sales/promotions, easy returns, seller policies, or AliExpress marketing copy.\n"
        "Avoid medical, safety, authenticity, waterproof, or performance claims unless explicitly provided.\n"
        "Use one h3 heading, one short opening paragraph, one ul list of 4-7 factual bullet points, and one short closing paragraph.\n"
        "Output HTML only, using only h3, p, ul, li, strong, and br tags.\n"
        "Never include tables, markdown, a model note, caveat, explanation, or mention of missing/not provided facts.\n"
        "Skip any field if the value is missing, unknown, or not specified.\n"
        "Include a short buyer-facing reminder to check the photos and item details before purchase.\n\n"
        f"FACTS JSON:\n{json.dumps(facts, ensure_ascii=False, indent=2)}"
    )
    return system_prompt, user_prompt


def make_openai_description(
    title: str,
    category_name: str,
    extracted: ProductExtract,
    suggested_price: str,
) -> tuple[str, str]:
    api_key = clean_text(os.getenv("OPENAI_API_KEY"))
    if not api_key:
        return "", "OPENAI_API_KEY not set"
    if api_key == "your_api_key_here" or len(api_key) < 20 or not api_key.startswith("sk-"):
        return "", "OPENAI_API_KEY looks invalid. It should start with sk-"

    system_prompt, user_prompt = make_description_prompt(title, category_name, extracted, suggested_price)
    payload = {
        "model": OPENAI_DESCRIPTION_MODEL,
        "input": [
            {
                "role": "developer",
                "content": system_prompt,
            },
            {"role": "user", "content": user_prompt},
        ],
        "text": {"verbosity": "low"},
    }
    try:
        request = urllib.request.Request(
            OPENAI_API_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            response_json = json.loads(response.read().decode("utf-8"))
        description = sanitize_description_html(extract_response_text(response_json))
        if not description:
            return "", "OpenAI returned an empty description"
        return description, "AI generated"
    except urllib.error.HTTPError as exc:
        error_message = ""
        try:
            error_body = json.loads(exc.read().decode("utf-8"))
            error_message = clean_text(str(error_body.get("error", {}).get("message", "")))
        except (TypeError, ValueError, OSError):
            error_message = clean_text(str(exc.reason))
        detail = f": {error_message}" if error_message else ""
        return "", f"OpenAI description failed: HTTP {exc.code}{detail}"
    except urllib.error.URLError as exc:
        return "", f"OpenAI description failed: {exc}"
    except (TypeError, ValueError, KeyError) as exc:
        return "", f"OpenAI response could not be parsed: {exc}"


def make_ollama_description(
    title: str,
    category_name: str,
    extracted: ProductExtract,
    suggested_price: str,
) -> tuple[str, str]:
    system_prompt, user_prompt = make_description_prompt(title, category_name, extracted, suggested_price)
    payload = {
        "model": OLLAMA_DESCRIPTION_MODEL,
        "system": system_prompt,
        "prompt": user_prompt,
        "stream": False,
        "options": {
            "temperature": 0.4,
            "top_p": 0.9,
        },
    }
    try:
        request = urllib.request.Request(
            f"{OLLAMA_BASE_URL}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=180) as response:
            response_json = json.loads(response.read().decode("utf-8"))
        description = sanitize_description_html(clean_text(str(response_json.get("response", ""))))
        if not description:
            return "", "Ollama returned an empty description"
        return description, f"Ollama generated ({OLLAMA_DESCRIPTION_MODEL})"
    except urllib.error.HTTPError as exc:
        error_message = ""
        try:
            error_body = json.loads(exc.read().decode("utf-8"))
            error_message = clean_text(str(error_body.get("error", "")))
        except (TypeError, ValueError, OSError):
            error_message = clean_text(str(exc.reason))
        detail = f": {error_message}" if error_message else ""
        return "", f"Ollama description failed: HTTP {exc.code}{detail}"
    except urllib.error.URLError as exc:
        return "", f"Ollama description failed: {exc}"
    except (TypeError, ValueError, KeyError) as exc:
        return "", f"Ollama response could not be parsed: {exc}"


def make_ai_description(
    title: str,
    category_name: str,
    extracted: ProductExtract,
    suggested_price: str,
) -> tuple[str, str]:
    if not USE_AI_DESCRIPTIONS:
        return "", "AI descriptions disabled"

    if DESCRIPTION_PROVIDER == "ollama":
        return make_ollama_description(title, category_name, extracted, suggested_price)
    if DESCRIPTION_PROVIDER == "openai":
        return make_openai_description(title, category_name, extracted, suggested_price)
    return "", f"Unknown DESCRIPTION_PROVIDER: {DESCRIPTION_PROVIDER}"


def make_ollama_category_guess(extracted: ProductExtract, rules: list[CategoryRule]) -> CategoryGuess:
    if not USE_OLLAMA_CATEGORY or not rules or DESCRIPTION_PROVIDER != "ollama":
        return CategoryGuess()

    category_lines = [
        f"{rule.category_id}: {rule.category_name} | keywords: {', '.join(rule.keywords[:12])}"
        for rule in rules
    ]
    prompt = (
        "Choose the single best eBay UK category for this AliExpress product.\n"
        "You must choose only one category ID from the allowed list. Do not invent IDs.\n"
        "Return JSON only with keys: category_id, category_name, reason.\n\n"
        "PRODUCT:\n"
        f"Title: {extracted.supplier_title}\n"
        f"Description: {extracted.supplier_description[:1000]}\n"
        f"Details: {extracted.supplier_details[:1800]}\n\n"
        "ALLOWED CATEGORIES:\n"
        + "\n".join(category_lines)
    )
    payload = {
        "model": OLLAMA_DESCRIPTION_MODEL,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "options": {
            "temperature": 0.0,
            "top_p": 0.8,
        },
    }

    try:
        request = urllib.request.Request(
            f"{OLLAMA_BASE_URL}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=90) as response:
            response_json = json.loads(response.read().decode("utf-8"))
        raw_response = clean_text(str(response_json.get("response", "")))
        category_json = json.loads(raw_response)
    except Exception:
        return CategoryGuess()

    category_id = clean_text(str(category_json.get("category_id", "")))
    allowed_by_id = {rule.category_id: rule for rule in rules}
    if category_id not in allowed_by_id:
        return CategoryGuess()

    rule = allowed_by_id[category_id]
    reason = clean_text(str(category_json.get("reason", "")))
    return CategoryGuess(
        category_id=rule.category_id,
        category_name=rule.category_name,
        matched_keywords=reason[:200],
        source="Ollama detected",
    )


def check_openai_key() -> None:
    api_key = clean_text(os.getenv("OPENAI_API_KEY"))
    print(f"OPENAI_API_KEY visible: {bool(api_key)}")
    print(f"OPENAI_API_KEY starts with sk-: {api_key.startswith('sk-') if api_key else False}")
    print(f"OPENAI_API_KEY length: {len(api_key)}")
    print(f"Description model: {OPENAI_DESCRIPTION_MODEL}")


def check_ai_setup() -> None:
    print(f"DESCRIPTION_PROVIDER: {DESCRIPTION_PROVIDER}")
    print(f"OLLAMA_BASE_URL: {OLLAMA_BASE_URL}")
    print(f"OLLAMA_DESCRIPTION_MODEL: {OLLAMA_DESCRIPTION_MODEL}")
    print(f"OPENAI_DESCRIPTION_MODEL: {OPENAI_DESCRIPTION_MODEL}")
    if DESCRIPTION_PROVIDER == "ollama":
        try:
            with urllib.request.urlopen(f"{OLLAMA_BASE_URL}/api/tags", timeout=5) as response:
                response_json = json.loads(response.read().decode("utf-8"))
            models = [model.get("name", "") for model in response_json.get("models", [])]
            print("Ollama reachable: True")
            print(f"Ollama models: {', '.join(models) if models else '(none installed)'}")
            print(f"Selected Ollama model installed: {OLLAMA_DESCRIPTION_MODEL in models}")
        except Exception as exc:
            print("Ollama reachable: False")
            print(f"Ollama error: {exc}")


def collect_product_details(soup: BeautifulSoup, visible_text: str) -> tuple[str, str]:
    description_parts: list[str] = []
    details: list[str] = []

    for selector in (
        {"name": "description"},
        {"property": "og:description"},
        {"name": "keywords"},
    ):
        meta = soup.find("meta", attrs=selector)
        if meta and meta.get("content"):
            description_parts.append(clean_text(str(meta.get("content"))))

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (TypeError, ValueError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            for key in ("description", "sku", "brand", "material", "color", "size"):
                value = item.get(key)
                if isinstance(value, dict):
                    value = value.get("name")
                if value:
                    details.append(f"{key.title()}: {clean_text(str(value))}")

    for selector in (
        "[class*=spec]",
        "[class*=property]",
        "[class*=feature]",
        "[class*=description]",
        "[id*=description]",
    ):
        for element in soup.select(selector)[:20]:
            text = clean_text(element.get_text(" "))
            if 12 <= len(text) <= 500 and text not in details:
                details.append(text)

    if visible_text and len(" ".join(details)) < 500:
        details.append(visible_text[:MAX_DETAIL_CHARS_FOR_AI])

    supplier_description = clean_text(" ".join(dict.fromkeys(description_parts)))
    supplier_details = clean_text(" | ".join(dict.fromkeys(details)))
    return supplier_description, supplier_details


def keyword_matches(text: str, keyword: str) -> bool:
    keyword = clean_text(keyword).lower()
    if not keyword:
        return False
    if "+" in keyword:
        return all(keyword_matches(text, part) for part in keyword.split("+"))
    pattern = rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def get_int_from_text(text: str) -> Optional[int]:
    match = re.search(r"\d+", text or "")
    if not match:
        return None
    try:
        return int(match.group(0))
    except ValueError:
        return None


def load_category_rules(path: Path = CATEGORY_RULES_FILE) -> list[CategoryRule]:
    if not path.exists():
        return []

    rules: list[CategoryRule] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            category_id = clean_text(row.get("Category ID"))
            category_name = clean_text(row.get("Category Name"))
            keywords = [
                clean_text(keyword).lower()
                for keyword in str(row.get("Keywords", "")).split("|")
                if clean_text(keyword)
            ]
            if not category_id or not keywords:
                continue
            try:
                priority = int(float(clean_text(row.get("Priority")) or "0"))
            except ValueError:
                priority = 0
            rules.append(CategoryRule(category_id, category_name, keywords, priority))

    return sorted(rules, key=lambda rule: rule.priority, reverse=True)


def detect_category(title: str, rules: list[CategoryRule]) -> CategoryGuess:
    search_text = clean_text(title).lower()
    if not search_text:
        return CategoryGuess()

    for rule in rules:
        matches = [keyword for keyword in rule.keywords if keyword_matches(search_text, keyword)]
        if matches:
            return CategoryGuess(
                category_id=rule.category_id,
                category_name=rule.category_name,
                matched_keywords=" | ".join(matches),
                source="Auto detected",
            )

    return CategoryGuess()


def normalize_aliexpress_image_url(url: str) -> str:
    url = html.unescape(clean_text(url)).strip(" '\"),;")
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith("http"):
        return ""
    if url.startswith("http://"):
        url = "https://" + url.removeprefix("http://")

    url = url.replace("\\/", "/").replace("\\u002F", "/")
    url = url.split("?")[0]

    # AliExpress often appends thumbnail/webp transforms such as
    # .jpg_220x220.jpg_.webp. eBay is happier with the clean source URL.
    for _ in range(3):
        cleaned = re.sub(r"(\.(?:jpg|jpeg|png|webp))(?:_[^/?\s\"']+)+$", r"\1", url, flags=re.IGNORECASE)
        if cleaned == url:
            break
        url = cleaned

    # The same product image may appear as /kf/<image-id>.jpg and
    # /kf/<image-id>/<product-title>.jpg. Treat those as the same image.
    slug_match = re.match(r"(https?://[^/]+/kf/)([^/.?/]+)/(?:[^/?#]+\.(jpg|jpeg|png|webp))$", url, re.IGNORECASE)
    if slug_match:
        url = f"{slug_match.group(1)}{slug_match.group(2)}.{slug_match.group(3).lower()}"

    return url


def is_product_image_url(url: str, allow_png: bool = True) -> bool:
    if "alicdn.com" not in url and "aliexpress-media.com" not in url:
        return False
    lowered = url.lower()
    if "img.alicdn.com/tfs/" in lowered:
        return False
    if re.search(r"(sprite|logo|icon|badge|avatar|payment|qr-code|qrcode)", lowered):
        return False
    # AliExpress product photos are normally under /kf/. PNGs elsewhere on
    # product pages are often badges, payment icons, logos, or other UI assets.
    if not re.search(r"\.(?:jpg|jpeg|webp)$", url, re.IGNORECASE):
        if not (allow_png and "/kf/" in lowered and re.search(r"\.png$", lowered)):
            return False
    if re.search(r"/\d{1,3}x\d{1,3}\.", url, re.IGNORECASE):
        return False
    if re.search(r"_(?:\d{1,3}x\d{1,3}|\.webp)", url, re.IGNORECASE):
        return False
    return True


def collect_rendered_image_urls(page: Page) -> list[str]:
    """Collect lazy-loaded URLs from the rendered page, not just saved HTML."""
    try:
        script = """() => {
                const minProductImageDimension = __MIN_PRODUCT_IMAGE_DIMENSION__;
                const urls = [];
                const add = value => {
                    if (!value) return;
                    String(value).split(',').forEach(part => {
                        const first = part.trim().split(/\\s+/)[0];
                        if (first) urls.push(first);
                    });
                };

                document.querySelectorAll('img, source').forEach(el => {
                    const imageEl = el.tagName === 'IMG' ? el : el.closest('picture')?.querySelector('img');
                    if (imageEl) {
                        const width = imageEl.naturalWidth || imageEl.clientWidth || 0;
                        const height = imageEl.naturalHeight || imageEl.clientHeight || 0;
                        if (width && height && (width < minProductImageDimension || height < minProductImageDimension)) {
                            return;
                        }
                    }
                    add(el.currentSrc);
                    ['src', 'data-src', 'data-lazy-src', 'srcset', 'data-srcset'].forEach(attr => {
                        add(el.getAttribute(attr));
                    });
                });

                document.querySelectorAll('*').forEach(el => {
                    const rect = el.getBoundingClientRect();
                    if (rect.width < minProductImageDimension || rect.height < minProductImageDimension) {
                        return;
                    }
                    const bg = getComputedStyle(el).backgroundImage || '';
                    for (const match of bg.matchAll(/url\\(["']?([^"')]+)["']?\\)/g)) {
                        add(match[1]);
                    }
                });

                return Array.from(new Set(urls));
            }""".replace("__MIN_PRODUCT_IMAGE_DIMENSION__", str(MIN_PRODUCT_IMAGE_DIMENSION))
        return page.evaluate(script)
    except Exception:
        return []


def warm_up_product_images(page: Page) -> None:
    """Trigger AliExpress lazy-loaded gallery/detail images without user interaction."""
    try:
        script = """async () => {
                const scrollSteps = __IMAGE_SCROLL_STEPS__;
                const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
                const maxY = Math.min(document.body.scrollHeight || 0, window.innerHeight * scrollSteps);

                document.querySelectorAll('img').forEach(img => {
                    const rect = img.getBoundingClientRect();
                    if (rect.width >= 40 && rect.height >= 40) {
                        img.loading = 'eager';
                    }
                });

                for (let y = 0; y <= maxY; y += Math.max(400, Math.floor(window.innerHeight * 0.75))) {
                    window.scrollTo(0, y);
                    await pause(250);
                }

                const thumbnails = Array.from(document.querySelectorAll('img')).filter(img => {
                    const rect = img.getBoundingClientRect();
                    const src = img.currentSrc || img.src || img.getAttribute('data-src') || '';
                    return src.includes('/kf/') && rect.width >= 40 && rect.height >= 40;
                }).slice(0, 24);

                for (const img of thumbnails) {
                    img.scrollIntoView({block: 'center', inline: 'center'});
                    await pause(120);
                }

                window.scrollTo(0, 0);
                await pause(250);
            }""".replace("__IMAGE_SCROLL_STEPS__", str(IMAGE_SCROLL_STEPS))
        page.evaluate(script)
    except Exception:
        return


def collect_aliexpress_images(soup: BeautifulSoup, html_text: str, extra_urls: Optional[list[str]] = None) -> list[str]:
    images: list[str] = []

    def add_image(raw_url: str | None, allow_png: bool = True) -> None:
        if not raw_url:
            return
        url = normalize_aliexpress_image_url(str(raw_url))
        if url and is_product_image_url(url, allow_png=allow_png) and url not in images:
            images.append(url)

    og_image = soup.find("meta", property="og:image")
    if og_image and og_image.get("content"):
        add_image(str(og_image.get("content")))

    for img in soup.find_all("img"):
        width = get_int_from_text(str(img.get("width", "")))
        height = get_int_from_text(str(img.get("height", "")))
        if width and height and (width < MIN_PRODUCT_IMAGE_DIMENSION or height < MIN_PRODUCT_IMAGE_DIMENSION):
            continue
        allow_png = bool(width and height and width >= MIN_PRODUCT_IMAGE_DIMENSION and height >= MIN_PRODUCT_IMAGE_DIMENSION)
        for attr in ("src", "data-src", "data-lazy-src", "srcset", "data-srcset"):
            raw_value = img.get(attr)
            if not raw_value:
                continue
            for candidate in str(raw_value).split(","):
                add_image(candidate.strip().split(" ")[0], allow_png=allow_png)

    for raw_url in extra_urls or []:
        add_image(raw_url)

    image_url_pattern = re.compile(
        r"(?:https?:)?//[^\\\"'\s<>]+(?:alicdn\.com|aliexpress-media\.com)/"
        r"[^\\\"'\s<>]+?\.(?:jpg|jpeg|png|webp)(?:_[^\\\"'\s<>]+)*",
        re.IGNORECASE,
    )
    for searchable_text in {
        html_text,
        html_text.replace("\\/", "/"),
        html_text.replace("\\u002F", "/"),
        html_text.replace("\\u002f", "/"),
        urllib.parse.unquote(html_text),
    }:
        for match in image_url_pattern.findall(searchable_text):
            add_image(match, allow_png=False)

    return images[:MAX_EBAY_PHOTOS]


def get_float(row: pd.Series, column: str, default: Optional[float] = None) -> Optional[float]:
    if column not in row or pd.isna(row[column]) or str(row[column]).strip() == "":
        return default
    try:
        return float(str(row[column]).replace("%", "").strip())
    except ValueError:
        return default


def get_int(row: pd.Series, column: str, default: int) -> int:
    if column not in row or pd.isna(row[column]) or str(row[column]).strip() == "":
        return default
    try:
        return int(float(str(row[column]).strip()))
    except ValueError:
        return default


def extract_product(page: Page, url: str) -> ProductExtract:
    result = ProductExtract(url=url)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=70000)
        time.sleep(PAGE_LOAD_WAIT_SECONDS)

        html_text = page.content()
        soup = BeautifulSoup(html_text, "html.parser")
        visible_text = clean_text(soup.get_text(" "))

        # Title: prefer OpenGraph, then browser title, then h1.
        title = ""
        og_title = soup.find("meta", property="og:title")
        if og_title and og_title.get("content"):
            title = clean_text(og_title.get("content"))
        if not title:
            h1 = soup.find("h1")
            title = clean_text(h1.get_text(" ")) if h1 else ""
        if not title:
            title = clean_text(page.title())
        result.supplier_title = title
        result.supplier_description, result.supplier_details = collect_product_details(soup, visible_text)

        images = collect_aliexpress_images(soup, html_text, collect_rendered_image_urls(page))
        if len(images) < IMAGE_MIN_SUCCESS_COUNT:
            warm_up_product_images(page)
            html_text = page.content()
            soup = BeautifulSoup(html_text, "html.parser")
            images = collect_aliexpress_images(soup, html_text, collect_rendered_image_urls(page))
        if len(images) < IMAGE_MIN_SUCCESS_COUNT and IMAGE_RETRY_WAIT_SECONDS > 0:
            time.sleep(IMAGE_RETRY_WAIT_SECONDS)
            html_text = page.content()
            soup = BeautifulSoup(html_text, "html.parser")
            images = collect_aliexpress_images(soup, html_text, collect_rendered_image_urls(page))
        result.main_image_url = images[0] if images else ""
        result.image_urls = "|".join(images)

        price_text, price_num = extract_money_value(visible_text)
        result.supplier_price_text = price_text
        result.supplier_price_number = price_num

        if not title:
            result.status = "Needs manual title"
        if not result.main_image_url:
            result.status = "Needs manual image"
            if HEADLESS:
                image_note = "No product photos found. If this repeats, set HEADLESS=false in .env so AliExpress can be checked for login/CAPTCHA."
                result.notes = f"{result.notes} {image_note}".strip()
        if price_num is None:
            price_note = "Price not confidently extracted. Add Manual Supplier Cost GBP in input_links.csv."
            result.notes = f"{result.notes} {price_note}".strip()

        return result

    except PlaywrightTimeoutError as exc:
        result.status = "Failed"
        result.notes = f"Timeout loading page: {exc}"
        return result
    except Exception as exc:
        result.status = "Failed"
        result.notes = str(exc)
        return result


def read_template_prefix_and_header(path: Path) -> tuple[list[list[str]], list[str]]:
    """Reads the eBay CSV template and returns metadata rows + exact header row."""
    prefix_rows: list[list[str]] = []
    header: list[str] | None = None

    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        for row in reader:
            if row and row[0].startswith("Action("):
                header = row
                break
            prefix_rows.append(row)

    if header is None:
        raise RuntimeError("Could not find the eBay template header row starting with Action(...).")
    return prefix_rows, header


def write_ebay_csv(prefix_rows: list[list[str]], header: list[str], rows: list[dict[str, str]]) -> None:
    with OUTPUT_EBAY_FILE.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerows(prefix_rows)
        writer.writerow(header)
        for row in rows:
            writer.writerow([row.get(col, "") for col in header])


def check_images() -> None:
    if not INPUT_LINKS_FILE.exists():
        raise FileNotFoundError(f"Missing {INPUT_LINKS_FILE}")

    input_df = pd.read_csv(INPUT_LINKS_FILE)
    if "AliExpress URL" not in input_df.columns:
        raise RuntimeError("input_links.csv must contain an 'AliExpress URL' column.")

    audit_rows: list[dict[str, str]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS, slow_mo=SLOW_MO_MS)
        page = browser.new_page(viewport={"width": 1365, "height": 900})

        for index, row in input_df.iterrows():
            url = clean_text(str(row.get("AliExpress URL", "")))
            if not url or url.lower() == "nan" or "example.html" in url:
                continue

            sku = make_sku(index + 1, row.get("SKU"))
            print(f"Checking images for {sku}: {url}")
            extracted = extract_product(page, url)
            image_count = len(extracted.image_urls.split("|")) if extracted.image_urls else 0
            image_status = "OK" if image_count >= IMAGE_MIN_SUCCESS_COUNT else "LOW"
            print(f"  {image_status}: {image_count} photos")
            audit_rows.append({
                "SKU": sku,
                "AliExpress URL": url,
                "Photo Count": str(image_count),
                "Image Status": image_status,
                "Main Image": extracted.main_image_url,
                "Image URLs": extracted.image_urls,
                "Supplier Title": extracted.supplier_title,
                "Extract Status": extracted.status,
                "Notes": extracted.notes,
            })

        browser.close()

    pd.DataFrame(audit_rows).to_csv(IMAGE_AUDIT_OUTPUT_FILE, index=False, encoding="utf-8-sig")
    print(f"\nCreated: {IMAGE_AUDIT_OUTPUT_FILE}")
    print("Rows marked LOW need manual review or HEADLESS=false if AliExpress is blocking the page.")


def main() -> None:
    if not INPUT_LINKS_FILE.exists():
        raise FileNotFoundError(f"Missing {INPUT_LINKS_FILE}")
    if not EBAY_TEMPLATE_FILE.exists():
        raise FileNotFoundError(f"Missing {EBAY_TEMPLATE_FILE}")

    input_df = pd.read_csv(INPUT_LINKS_FILE)
    if "AliExpress URL" not in input_df.columns:
        raise RuntimeError("input_links.csv must contain an 'AliExpress URL' column.")

    prefix_rows, ebay_header = read_template_prefix_and_header(EBAY_TEMPLATE_FILE)
    action_col = ebay_header[0]
    category_rules = load_category_rules()

    ebay_rows: list[dict[str, str]] = []
    research_rows: list[dict[str, str]] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS, slow_mo=SLOW_MO_MS)
        page = browser.new_page(viewport={"width": 1365, "height": 900})

        for index, row in input_df.iterrows():
            url = clean_text(str(row.get("AliExpress URL", "")))
            if not url or url.lower() == "nan" or "example.html" in url:
                continue

            print(f"Processing {index + 1}: {url}")
            extracted = extract_product(page, url)

            sku = make_sku(index + 1, row.get("SKU"))
            manual_category_id = clean_text(str(row.get("Category ID", ""))) if not pd.isna(row.get("Category ID", "")) else ""
            category_guess = detect_category(extracted.supplier_title, category_rules)
            if not category_guess.category_id:
                category_guess = make_ollama_category_guess(extracted, category_rules)
            category_id = manual_category_id or category_guess.category_id
            category_source = "Manual" if manual_category_id else category_guess.source
            quantity = get_int(row, "Quantity", DEFAULT_QUANTITY)
            listing_format = get_text_value(row, "Format", DEFAULT_FORMAT)
            markup = get_float(row, "Markup %", DEFAULT_MARKUP_PERCENT) or DEFAULT_MARKUP_PERCENT
            manual_cost = get_float(row, "Manual Supplier Cost GBP", None)
            manual_shipping = get_float(row, "Manual Shipping GBP", 0.0) or 0.0

            cost = manual_cost if manual_cost is not None else extracted.supplier_price_number
            suggested_price = ""
            if cost is not None:
                suggested_price = money((cost + manual_shipping) * (1 + markup / 100))

            ebay_title = make_ebay_title(extracted.supplier_title)
            category_name_for_ai = (
                category_guess.category_name
                if not manual_category_id
                else clean_text(str(row.get("Category Name", ""))) if "Category Name" in row else ""
            )
            fallback_description = make_description(ebay_title or extracted.supplier_title or "Product", url)
            ai_description, description_source = make_ai_description(
                ebay_title or extracted.supplier_title or "Product",
                category_name_for_ai,
                extracted,
                suggested_price,
            )
            description = ai_description or fallback_description
            row_status = extracted.status
            row_notes = [extracted.notes] if extracted.notes else []
            if not ai_description:
                print(f"  Description fallback for {sku}: {description_source}")
                row_notes.append(description_source)
            if not category_id:
                row_status = "Needs manual category" if row_status == "Review manually" else row_status
                row_notes.append("No category rule matched. Add Category ID manually or update category_rules.csv.")

            ebay_row = {
                action_col: DEFAULT_ACTION,
                "Custom label (SKU)": sku,
                "Category ID": category_id,
                "Title": ebay_title,
                "UPC": "",
                "Price": suggested_price,
                "Quantity": str(quantity),
                "Item photo URL": extracted.image_urls,
                "Condition ID": DEFAULT_CONDITION_ID,
                "Description": description,
                "Format": listing_format,
            }
            ebay_rows.append(ebay_row)

            research_rows.append({
                "SKU": sku,
                "AliExpress URL": url,
                "Category ID": category_id,
                "Category Source": category_source,
                "Category Name": category_guess.category_name if not manual_category_id else "",
                "Category Match": category_guess.matched_keywords if not manual_category_id else "",
                "Supplier Title": extracted.supplier_title,
                "Supplier Description": extracted.supplier_description,
                "Supplier Details": extracted.supplier_details,
                "eBay Title": ebay_title,
                "Description Source": description_source,
                "Format": listing_format,
                "Supplier Price Extracted": extracted.supplier_price_text,
                "Supplier Cost Used GBP": cost if cost is not None else "",
                "Manual Shipping GBP": manual_shipping,
                "Markup %": markup,
                "Suggested eBay Price GBP": suggested_price,
                "Main Image": extracted.main_image_url,
                "Image URLs": extracted.image_urls,
                "Status": row_status,
                "Notes": " ".join(row_notes),
            })

        browser.close()

    write_ebay_csv(prefix_rows, ebay_header, ebay_rows)
    pd.DataFrame(research_rows).to_csv(RESEARCH_OUTPUT_FILE, index=False, encoding="utf-8-sig")

    print(f"\nCreated: {OUTPUT_EBAY_FILE}")
    print(f"Created: {RESEARCH_OUTPUT_FILE}")
    print("Review every draft carefully before publishing on eBay.")


if __name__ == "__main__":
    if "--check-ai" in sys.argv:
        check_ai_setup()
        raise SystemExit(0)
    if "--check-openai-key" in sys.argv:
        check_openai_key()
        raise SystemExit(0)
    if "--check-images" in sys.argv:
        check_images()
        raise SystemExit(0)
    main()
