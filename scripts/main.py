"""Command line entry point for the standalone business profile extractor.

Research a spa website and write its profile and knowledge base:

    python main.py --url https://example.com
    python main.py --url https://example.com https://example.com/services

The first URL is the primary source; any further URLs are extra seed pages the model should open as
well, which is useful when a key page is hard to reach through link discovery alone.

The script is self-contained and only needs the third party packages listed in README.md plus an
OpenAI API key (see scripts/.env.example). It writes its output next to this file under
scripts/profiles/ and scripts/kb/.

Exit codes:
    0  profile stored
    2  bad or missing arguments (argparse)
    3  configuration problem, for example a missing OPENAI_API_KEY
    4  research failed upstream or returned an unusable result
    5  the profile could not be written to disk
    130  interrupted by the user
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from pydantic import HttpUrl, ValidationError

from config import get_settings
from service import (
    BusinessProfileError,
    BusinessProfileResult,
    BusinessProfileStoreError,
    generate_business_profile,
)

EXIT_OK = 0
EXIT_CONFIG = 3
EXIT_EXTRACTION = 4
EXIT_STORAGE = 5
EXIT_CANCELLED = 130

# Reason codes raised by service.py that map to a configuration problem rather than a failure.
_CONFIG_REASONS = {"api_key_missing"}


def parse_url(value: str) -> str:
    """Validate --url and return the normalized URL, or raise for a clear argparse error."""
    candidate = value.strip()
    if not candidate:
        raise argparse.ArgumentTypeError("URL must not be empty")
    try:
        return str(HttpUrl(candidate))
    except ValidationError:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a valid http(s) URL, for example https://example.com"
        ) from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="Research a spa website and store its business profile.",
    )
    parser.add_argument(
        "--url",
        required=True,
        nargs="+",
        type=parse_url,
        metavar="URL",
        help="One or more public http(s) website URLs to profile. The first is the primary source; extra URLs are opened as additional seed pages.",
    )
    return parser


async def _extract(urls: list[str]) -> BusinessProfileResult:
    return await generate_business_profile(urls, get_settings())


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logger = logging.getLogger("main")

    try:
        result = asyncio.run(_extract(args.url))
    except BusinessProfileStoreError as exc:
        logger.error("business_profile_store_failed reason=%s", exc.reason)
        print(f"error: could not store the business profile ({exc.reason})", file=sys.stderr)
        return EXIT_STORAGE
    except BusinessProfileError as exc:
        logger.error("business_profile_failed reason=%s", exc.reason)
        if exc.reason in _CONFIG_REASONS:
            print(
                "error: OPENAI_API_KEY is not set. Add it to scripts/.env or export it, then retry.",
                file=sys.stderr,
            )
            return EXIT_CONFIG
        print(f"error: business profile extraction failed ({exc.reason})", file=sys.stderr)
        return EXIT_EXTRACTION
    except KeyboardInterrupt:
        print("cancelled", file=sys.stderr)
        return EXIT_CANCELLED

    print(f"Business: {result.business_name}")
    print(f"Profile JSON: {result.profile_json}")
    print(f"Knowledge base: {result.knowledge_base}")
    print(f"Services: {result.services}")
    print(f"Duplicate: {'yes' if result.duplicate else 'no'}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
