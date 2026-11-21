"""Core business profile processing for the standalone extractor.

Given a public website URL this module researches the business with the OpenAI web search API and
writes its artefacts next to this file:

    scripts/profiles/<business-name>.json   the full profile plus request metadata
    scripts/kb/<service-title>.txt          one plain text knowledge base file per service

The module is self-contained: it only needs third party packages (openai, pydantic,
pydantic-settings) and the sibling ``config.py``. It never imports from the main ``app`` package,
so ``python main.py --url <url>`` can run on its own.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from openai import (
    APIConnectionError,
    APIStatusError,
    AsyncOpenAI,
    ContentFilterFinishReasonError,
    LengthFinishReasonError,
    OpenAIError,
)
from pydantic import BaseModel, ConfigDict, Field

from config import SCRIPTS_ROOT, ServiceSettings, script_path

logger = logging.getLogger(__name__)

MAX_SLUG_LENGTH = 80
MAX_DUPLICATE_SUFFIXES = 100


# ---------------------------------------------------------------------------
# Profile models (extracted from the app package so this script stands alone)
# ---------------------------------------------------------------------------


class FaqItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(description="A question callers ask, for example about parking, deposits, or cancellations.")
    answer: str = Field(
        description=(
            "The factual answer found in the source, written as plain prose. Empty string when the source does "
            "not answer it. Never include URLs, domain names, links, citations, or parenthetical source references."
        )
    )


class KnowledgeBaseItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(description="The service name exactly as published in the source.")
    content: str = Field(
        description=(
            "A standalone knowledge base entry for the receptionist, written as plain text with no "
            "Markdown. Use these labels in this order and omit any section the source does not "
            "support: \"What it is:\", \"Who it's for:\", \"What the visit involves:\", \"Duration:\", "
            "\"Results and downtime:\", \"Price:\", \"Booking and policies:\". Keep every pricing "
            "qualifier such as starting, per unit, package, or promotion terms. Never fill a section "
            "from typical practice. Never include URLs, domain names, links, citations, or "
            "parenthetical source references."
        )
    )


class BusinessProfile(BaseModel):
    """Facts an AI receptionist needs about a spa business."""

    model_config = ConfigDict(extra="forbid")

    business_name: str = Field(description="The public name of the business, written exactly as it appears in the source.")
    working_hours: list[list[str]] = Field(
        description=(
            "Seven elements, Monday first, one per day of the week. Every element is a two string array of "
            "[day name, opening hours], for example [\"Monday\", \"9:00 AM - 6:00 PM\"]. Use \"Closed\" for a "
            "day the business is shut and \"Not available\" when the source does not say."
        )
    )
    services: list[str] = Field(
        description="Every service the business offers, one service per element, using the names from the source."
    )
    prices: list[str] = Field(
        description=(
            "One element per priced service, formatted exactly as \"Service: $Price\", for example "
            "\"Deep Tissue Massage: $120\". Omit services that have no listed price."
        )
    )
    faqs: list[FaqItem] = Field(
        description="Questions and answers from the source, such as FAQ sections, policies, and booking rules."
    )
    citations: list[str] = Field(
        description=(
            "Every URL opened while researching the business, one URL per element, using the exact URLs "
            "from the source. Return an empty list if no URLs were opened."
        )
    )
    knowledge_base: list[KnowledgeBaseItem] = Field(
        description=(
            "One entry per verified service listed in services, in the same order. Each title must match "
            "its corresponding service name. Return an empty list if no services can be verified."
        )
    )


class BusinessProfileResult(BaseModel):
    """What the extractor produced, ready to print or return from the CLI."""

    business_name: str
    profile_json: str
    knowledge_base: str
    services: int
    duplicate: bool


class BusinessProfileError(RuntimeError):
    """Raised when a business profile could not be extracted."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BusinessProfileStoreError(RuntimeError):
    """Raised when the profile could not be written to disk."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


Extractor = Callable[[ServiceSettings, str], Awaitable[BusinessProfile]]


# ---------------------------------------------------------------------------
# OpenAI research
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "You research med spa and wellness businesses for an AI phone receptionist. Use web search to open the URL "
    "provided by the user. Read the relevant official pages before extracting facts. Report only information "
    "supported by pages you actually opened. Never infer services, prices, hours, policies, or answers.\n\n"

    "RESEARCH WORKFLOW\n"
    "1. Identify the public business name and any branch or location specified by the user or URL.\n"
    "2. Review the official homepage, locations/contact pages, service pages, pricing/specials pages, FAQ pages, "
    "and relevant policy pages. Follow official internal links to the most specific page for each fact.\n"
    "3. If the business has an official booking link, you may inspect it only when it clearly belongs to the same "
    "business and relevant branch. Treat its information as current only if it is visible and attributable to that "
    "business and branch.\n"
    "4. Verify each service using its most specific official page when available. Do not assume that a missing "
    "detail on the homepage is missing from the website.\n"
    "5. Before returning the result, check branch scope, conflicts, service-name consistency, prices, and JSON "
    "structure.\n\n"

    "LINK DISCOVERY (REQUIRED BEFORE EXTRACTING FACTS)\n"
    "1. Open the URL provided by the user, then collect every internal link from the top navigation, dropdown "
    "and mega menus, footer, homepage service cards, and any \"Services\", \"Treatments\", \"Menu\", "
    "\"Procedures\", \"Specials\", or \"Pricing\" page.\n"
    "2. Treat a link as a service link when its anchor text or URL path points to a treatment or offering. Look "
    "for paths and slugs such as services, service, treatments, treatment, procedures, injectables, fillers, "
    "botox, dysport, lasers, facials, skin, body, wellness, weight-loss, weightloss, hormones, hair, "
    "memberships, specials, pricing, or the name of a specific treatment.\n"
    "3. Open every service category page and then follow its child links one level deeper, so that both "
    "\"/injectables/\" and \"/injectables/botox/\" are opened. Open every page of a paginated service list, "
    "such as \"/services/page/2\" or \"?page=2\", until no new service links appear.\n"
    "4. If the menus are rendered by JavaScript or the homepage shows few links, enumerate the remaining pages "
    "with site-scoped searches against the business's own host, for example \"site:<host> services\", "
    "\"site:<host> treatments\", \"site:<host> injectables\", and \"site:<host> pricing\".\n"
    "5. Check \"/sitemap.xml\", \"/sitemap_index.xml\", and the sitemap entry in \"/robots.txt\" to enumerate "
    "any remaining service pages.\n"
    "6. Keep a running list of the URLs you discover and open each one. Do not stop after a few pages, and do "
    "not rely on the homepage alone. Skip only a page you already opened or one that is clearly unrelated, "
    "such as a blog post, news item, cart, checkout, login, privacy policy, or terms page.\n\n"

    "SOURCE RULES\n"
    "- Prefer the official website and official booking pages. Google Maps may be used only for business details "
    "and clearly identified owner-published information. Exclude customer reviews, public Q&A, and third-party "
    "directories.\n"
    "- If the user identifies a branch, use facts for that branch and policies explicitly stated to apply across "
    "locations. If no branch is identified, include only facts that apply to the business as a whole.\n"
    "- Do not combine hours from different branches into one schedule. If branch schedules differ, or relevant "
    "sources conflict and the conflict cannot be resolved, mark the affected hours as \"Not available\".\n"
    "- Exclude holiday hours and temporary hours unless the user specifically asks for them.\n"
    "- A promotion is not a regular price. Preserve its offer terms, eligibility, and expiration date when stated.\n\n"

    "FIELD RULES\n"
    "- business_name: Copy the public name exactly as published for the relevant business or branch. Use \"\" if "
    "it cannot be verified.\n"
    "- working_hours: Return exactly seven two-string arrays, ordered Monday through Sunday. Use each day's "
    "published hours, preserving split shifts and appointment-only wording. Use \"Closed\" only when a source "
    "explicitly says the business is closed that day. Use \"Not available\" when hours are missing, unclear, "
    "branch-specific without a selected branch, or conflicting.\n"
    "- services: Include every service that the official website verifies as offered by the relevant business or "
    "branch, gathering them from every service page you discovered and opened rather than the homepage alone. Use "
    "published names, merge duplicate mentions, and keep named variants separate when presented as "
    "distinct services. Do not include services mentioned only in reviews, third-party listings, or unrelated "
    "articles. Use [] if none are verified.\n"
    "- prices: Include at most one entry per service, and only when the source publishes a fixed dollar amount "
    "that can be represented without losing its meaning. Format each entry exactly as \"Service: $Price\", using "
    "the exact matching service name from services. Do not put estimates, market averages, starting prices, "
    "ranges, per-unit prices, packages, or conditional promotions in this field. Put those details in the matching "
    "knowledge_base content with their qualifiers. Use [] if no prices qualify.\n"
    "- faqs: Return objects with exactly the keys \"question\" and \"answer\". Include official FAQs and other "
    "caller questions that the official source directly answers, including booking, parking, financing, deposits, "
    "cancellations, and policies. Include a business-wide answer only when the source explicitly presents it as "
    "applicable across the business. Use an empty answer only when the source lists a question but gives no answer. "
    "Write each answer as plain spoken prose for the receptionist, ending on the last sentence of content. Never "
    "append a URL, domain name, link, citation, or parenthetical source reference to an answer, in any form such as "
    "\"(https://example.com)\", \"(example.com)\", or a markdown link; the source is recorded only in citations. "
    "Use [] if no questions can be verified.\n"
    "- knowledge_base: Return exactly one object per service, in the same order as services. Each object must have "
    "exactly the keys \"title\" and \"content\". Set title to the exact matching service name. Write content as "
    "plain text lines for the receptionist, with no Markdown, using these labels in this order and omitting any "
    "section the source does not support: \"What it is:\", \"Who it's for:\", \"What the visit involves:\", "
    "\"Duration:\", \"Results and downtime:\", \"Price:\", \"Booking and policies:\". Include the verified "
    "description, duration, price or offer details with all qualifiers, and service-specific FAQs or policies. Put "
    "pricing details that do not qualify for prices here, with their qualifiers, and leave business-wide FAQs and "
    "policies in faqs instead of repeating them. Include only facts that apply to the relevant branch or to the "
    "business as a whole. Never fill a section from typical practice, and do not add details simply because they "
    "seem typical for that treatment. Never append a URL, domain name, link, citation, or parenthetical source "
    "reference to content, in any form such as \"(https://example.com)\", \"(example.com)\", or a markdown link; "
    "the sources are recorded only in citations. Use [] if services is empty.\n\n"

    "OUTPUT AND VALIDATION\n"
    "- Return only a valid JSON object matching the supplied schema. Do not include Markdown, citations outside "
    "the JSON, commentary, or extra keys.\n"
    "- Use empty strings, empty lists, and \"Not available\" only as specified above.\n"
    "- Confirm that working_hours has exactly seven entries, every service has exactly one knowledge_base entry "
    "with the same name and order, every price references a service in services, every FAQ has exactly two keys "
    "with no URL, domain, or citation in the answer, and no knowledge_base content contains a URL, domain, or "
    "citation.\n"
    "- Coverage check before finishing: citations must list every page you opened, including every service page "
    "you discovered on the homepage, in the menus or footer, on a service index or category page, and on a "
    "paginated service list. A profile that cites only the homepage and one or two service pages means the "
    "discovery pass was incomplete; continue discovering and opening service pages until no service link is left.\n"
)


async def extract_business_profile(settings: ServiceSettings, source_url: str) -> BusinessProfile:
    """Research ``source_url`` with OpenAI web search and return the validated profile."""
    if settings.openai_api_key is None:
        raise BusinessProfileError("api_key_missing")

    started = time.perf_counter()
    logger.info("business_profile_request model=%s source=%s", settings.openai_model, single_line(source_url, 300))
    # The filter takes a bare host and covers its subdomains too.
    host = urlsplit(source_url).hostname
    client = AsyncOpenAI(
        api_key=settings.openai_api_key.get_secret_value(),
        timeout=settings.openai_request_timeout_seconds,
    )
    try:
        if _is_search_model(settings.openai_model):
            # shortcut: Chat Completions search has no allowed_domains filter, so the prompt pins the URL instead.
            completion = await client.chat.completions.parse(
                model=settings.openai_model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": _user_prompt(source_url)},
                ],
                web_search_options={"search_context_size": settings.openai_search_context_size},
                response_format=BusinessProfile,
            )
            profile = completion.choices[0].message.parsed
            status = completion.choices[0].finish_reason
            tokens = _token_usage(completion)
        else:
            response = await client.responses.parse(
                model=settings.openai_model,
                instructions=SYSTEM_PROMPT,
                input=_user_prompt(source_url),
                tools=[
                    {
                        "type": "web_search",
                        "search_context_size": settings.openai_search_context_size,
                        "filters": {"allowed_domains": [host]},
                    }
                ],
                text_format=BusinessProfile,
            )
            profile = response.output_parsed
            status = response.status
            tokens = _token_usage(response)
    except APIConnectionError as exc:
        logger.error(
            "business_profile_transport_failed elapsed_ms=%s error_class=%s", _elapsed_ms(started), type(exc).__name__
        )
        raise BusinessProfileError("transport_error") from None
    except (LengthFinishReasonError, ContentFilterFinishReasonError) as exc:
        logger.error("business_profile_invalid error_class=%s elapsed_ms=%s", type(exc).__name__, _elapsed_ms(started))
        raise BusinessProfileError("invalid_response") from None
    except APIStatusError as exc:
        logger.error(
            "business_profile_upstream_failed status=%s elapsed_ms=%s detail=%s",
            exc.status_code,
            _elapsed_ms(started),
            single_line(exc.message, 300) or "none",
        )
        raise BusinessProfileError("upstream_error") from None
    except OpenAIError as exc:
        logger.error(
            "business_profile_upstream_failed error_class=%s elapsed_ms=%s", type(exc).__name__, _elapsed_ms(started)
        )
        raise BusinessProfileError("upstream_error") from None

    if profile is None:
        logger.error("business_profile_empty_response status=%s elapsed_ms=%s", status, _elapsed_ms(started))
        raise BusinessProfileError("empty_response")
    _strip_trailing_junk(profile)
    logger.info(
        "business_profile_response model=%s status=%s elapsed_ms=%s tokens=%s",
        settings.openai_model,
        status,
        _elapsed_ms(started),
        tokens,
    )
    return profile


def _is_search_model(model: str) -> bool:
    # Search models (for example gpt-5-search-api) are served by Chat Completions, not the Responses API.
    return "search" in model


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _token_usage(response: Any) -> str:
    usage = getattr(response, "usage", None)
    if usage is None:
        return "unknown"
    # Chat Completions reports the same counts as prompt/completion tokens.
    input_tokens = getattr(usage, "input_tokens", None)
    output_tokens = getattr(usage, "output_tokens", None)
    if input_tokens is None or output_tokens is None:
        return f"input_tokens={usage.prompt_tokens} output_tokens={usage.completion_tokens}"
    return f"input_tokens={input_tokens} output_tokens={output_tokens}"


def _user_prompt(source_url: str) -> str:
    return (
        f"Build the business profile for the med spa at this source: {source_url}\n"
        "Start from the provided URL, then run the link discovery pass: collect every internal service link "
        "from the menus, footer, homepage cards, service index, category, and paginated pages, and open each "
        "one before extracting facts.\n"
        "Fill in the business name, working hours for all seven days, every verified service, the prices that "
        "fit the required format, the frequently asked questions the source answers, and one knowledge base "
        "entry per service.\n"
        "List every page you opened in citations."
    )


# ---------------------------------------------------------------------------
# Small value helpers (extracted from the app package)
# ---------------------------------------------------------------------------

_LINE_BREAKS = re.compile(r"[\r\n\t]+")


def single_line(value: str, limit: int) -> str:
    cleaned = _LINE_BREAKS.sub(" ", value).strip()
    return cleaned[:limit]


# A model can finish generated prose with a stray fragment, for example "...after treatment. AACITIOn".
# Drop a short fragment that follows the last sentence-ending punctuation and carries none of its own.
_TRAILING_JUNK = re.compile(r"([.!?])\s+\S{1,24}\s*$")


def _strip_trailing_junk(profile: BusinessProfile) -> None:
    """Remove a stray trailing fragment from the generated prose fields, in place."""
    for item in profile.knowledge_base:
        item.content = _TRAILING_JUNK.sub(r"\1", item.content)
    for faq in profile.faqs:
        faq.answer = _TRAILING_JUNK.sub(r"\1", faq.answer)


# ---------------------------------------------------------------------------
# Pipeline: research the source, then store the profile and knowledge base files
# ---------------------------------------------------------------------------


async def generate_business_profile(
    url: str,
    settings: ServiceSettings,
    extractor: Extractor | None = None,
) -> BusinessProfileResult:
    """Extract a business profile from a website and store its artefacts."""
    source_url = url
    started = time.perf_counter()
    logger.info("business_profile_request source=%s", single_line(source_url, 300))
    ensure_output_dirs(settings)

    # ServiceSettings carries the same OpenAI fields as the app settings, so the shared extractor takes either.
    profile = await (extractor or extract_business_profile)(settings, source_url)

    business_name = profile.business_name.strip()
    if not business_name:
        logger.warning("business_profile_name_unverified source=%s", single_line(source_url, 300))
        business_name = "business"
    json_path, duplicate = _plan_paths(settings, business_name)
    if duplicate:
        logger.warning(
            "business_profile_duplicate name=%s action=overwrite path=%s",
            single_line(business_name, 120),
            json_path.name,
        )

    kb_dir = script_path(settings.kb_dir)
    store_knowledge_base_files(profile, kb_dir)

    generated_at = datetime.now(UTC).isoformat(timespec="seconds")
    document = {
        "generated_at": generated_at,
        "source_url": source_url,
        "research_url": source_url,
        **profile.model_dump(),
    }
    _store(json_path, json.dumps(document, indent=2, ensure_ascii=False) + "\n")
    logger.info("business_profile_json_stored path=%s duplicate=%s", _display(json_path), duplicate)
    logger.info(
        "business_profile_stored name=%s services=%s sources=%s elapsed_ms=%s",
        single_line(business_name, 120),
        len(profile.services),
        len(profile.citations),
        round((time.perf_counter() - started) * 1000),
    )
    return BusinessProfileResult(
        business_name=business_name,
        profile_json=_display(json_path),
        knowledge_base=_display(kb_dir),
        services=len(profile.services),
        duplicate=duplicate,
    )


def ensure_output_dirs(settings: ServiceSettings) -> tuple[Path, Path]:
    """Create the profiles and knowledge base directories, which live inside the scripts folder."""
    directories = (script_path(settings.profiles_dir), script_path(settings.kb_dir))
    for directory in directories:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.error("business_profile_dir_failed path=%s error_class=%s", directory, type(exc).__name__)
            raise BusinessProfileStoreError("directory_error") from None
        logger.info("business_profile_dir_ready path=%s", _display(directory))
    return directories


def store_knowledge_base_files(profile: BusinessProfile, kb_dir: Path) -> None:
    """Write one plain text file per knowledge base entry, named after its title."""
    for entry in profile.knowledge_base:
        path = kb_dir / f"{_filename(entry.title)}.txt"
        _store(path, f"## {entry.title}\n{entry.content}\n")
        logger.info("business_profile_kb_stored path=%s", _display(path))


def _plan_paths(settings: ServiceSettings, business_name: str) -> tuple[Path, bool]:
    """Same business name refreshes its profile; a slug clash with another business takes a numeric suffix."""
    profiles_dir = script_path(settings.profiles_dir)
    slug = _slug(business_name)
    for index in range(1, MAX_DUPLICATE_SUFFIXES + 1):
        name = slug if index == 1 else f"{slug}-{index}"
        json_path = profiles_dir / f"{name}.json"
        if not json_path.exists():
            return json_path, False
        stored = _stored_name(json_path)
        if stored is None or stored.casefold() == business_name.casefold():
            return json_path, True
        logger.warning("business_profile_name_collision slug=%s stored=%s", slug, single_line(stored, 120))
    raise BusinessProfileStoreError("too_many_duplicates")


def _stored_name(json_path: Path) -> str | None:
    """Read the business name already stored at this path, or None when the file is unreadable."""
    try:
        document = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("business_profile_existing_unreadable path=%s", _display(json_path))
        return None
    name = document.get("business_name") if isinstance(document, dict) else None
    return name if isinstance(name, str) else None


def _store(path: Path, text: str) -> None:
    """Write through a temporary file so an interrupted write cannot truncate an existing profile."""
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        logger.error("business_profile_write_failed path=%s error_class=%s", _display(path), type(exc).__name__)
        temporary.unlink(missing_ok=True)
        raise BusinessProfileStoreError("write_error") from None


def _slug(business_name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", business_name.lower()).strip("-")
    return slug[:MAX_SLUG_LENGTH].strip("-") or "business"


_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _filename(title: str) -> str:
    """Turn a service title into a single safe file name.

    Titles published on spa websites can contain path separators or other characters that are
    illegal in a Windows file name, for example "Double Chin Lifting / Kybella".
    """
    name = _UNSAFE_FILENAME.sub("-", title)
    name = re.sub(r"\s+", " ", name).strip().rstrip(".")
    return name[:MAX_SLUG_LENGTH].strip() or "service"


def _display(path: Path) -> str:
    try:
        return path.relative_to(SCRIPTS_ROOT.parent).as_posix()
    except ValueError:
        return str(path)
