from functools import lru_cache

from postgrest import SyncPostgrestClient
from supabase import Client, ClientOptions, create_client

from app.config import Settings, get_settings


def create_user_client(access_token: str | None = None) -> Client:
    """Create a client for sign-in or requests scoped to a signed-in user."""
    settings = get_settings()
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
    return create_client(
        str(settings.supabase_url),
        settings.supabase_publishable_key.get_secret_value(),
        options=ClientOptions(
            headers=headers, auto_refresh_token=False, persist_session=False
        ),
    )


def create_admin_client(settings: Settings | None = None) -> Client:
    """Create a backend-only client for privileged Supabase API calls."""
    settings = settings or get_settings()
    return _create_admin_client(str(settings.supabase_url), settings.supabase_secret_key.get_secret_value())


def _create_admin_client(url: str, key: str) -> Client:
    return create_client(
        url,
        key,
        options=ClientOptions(
            auto_refresh_token=False, persist_session=False, postgrest_client_timeout=5
        ),
    )


def admin_database(settings: Settings) -> SyncPostgrestClient:
    return _admin_database(str(settings.supabase_url), settings.supabase_secret_key.get_secret_value())


@lru_cache(maxsize=1)
def _admin_database(url: str, key: str) -> SyncPostgrestClient:
    return _create_admin_client(url, key).postgrest
