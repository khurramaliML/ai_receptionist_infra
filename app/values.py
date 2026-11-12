import re
from urllib.parse import urlsplit

_E164 = re.compile(r"^\+[1-9][0-9]{1,14}\Z")
_PHONE_SEPARATORS = re.compile(r"[\s().-]")
_LINE_BREAKS = re.compile(r"[\r\n\t]+")


def https_url(value: str | None) -> str:
    if value is None:
        return ""
    candidate = value.strip()
    if not candidate or len(candidate) > 2000 or any(char in candidate for char in "\r\n\t"):
        return ""
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return ""
    if parsed.scheme != "https" or not parsed.hostname:
        return ""
    if parsed.username or parsed.password:
        return ""
    return candidate


def e164_phone(value: str | None) -> str:
    if value is None:
        return ""
    candidate = _PHONE_SEPARATORS.sub("", value.strip())
    if _E164.fullmatch(candidate):
        return candidate
    return ""


def single_line(value: str, limit: int) -> str:
    cleaned = _LINE_BREAKS.sub(" ", value).strip()
    return cleaned[:limit]
