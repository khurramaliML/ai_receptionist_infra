import logging
from functools import lru_cache

from retell import Retell

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _retell_client(api_key: str) -> Retell:
    return Retell(api_key=api_key)


def retell_client(api_key: str) -> Retell:
    return _retell_client(api_key)


def verify_retell_signature(raw_body: str, signature: str | None, api_key: str) -> bool:
    if signature is None or not signature or len(signature) > 256:
        return False
    try:
        client = _retell_client(api_key)
        return bool(client.verify(raw_body, api_key=api_key, signature=signature))
    except Exception as exc:
        logger.warning("webhook_signature_check_failed error_class=%s", type(exc).__name__)
        return False
