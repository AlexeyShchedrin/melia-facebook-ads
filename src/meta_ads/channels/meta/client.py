"""Thin async Graph API client + token access.

Tokens live encrypted in `meta.oauth_tokens` (written by `fb auth-bootstrap`);
this module decrypts them on demand. We use raw httpx here rather than the SDK
because the pieces we care about (chunked video upload, leadgen resolve,
Conversions API for CRM) are simpler over HTTP.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from sqlalchemy import text

from meta_ads.config import get_settings
from meta_ads.security import decrypt_token

logger = logging.getLogger(__name__)

# provider constants (match meta.oauth_tokens.provider)
SYSTEM_USER = "meta_system_user"
PAGE = "meta_page"
DATASET = "meta_dataset"
# get_token(SYSTEM_USER, "app:<app_id>") = the System User of another org's app.
APP_ASSET_PREFIX = "app:"


class AppTokenUnavailable(RuntimeError):
    """No token may serve this Page: its own app's token file is missing or empty,
    or the Page belongs to no configured app. Never answered with the primary token."""


def app_system_user_token(app_id: str) -> str:
    """The System User token of an app listed in META_PAGE_APPS, read from its
    root-only file. Missing or empty fails: there is no fallback token."""
    path = get_settings().app_token_file(app_id)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise AppTokenUnavailable(f"no System User token file for app {app_id}") from exc
    if not token:
        raise AppTokenUnavailable(f"empty System User token file for app {app_id}")
    return token


def system_user_asset_for_page(page_id: str | None) -> str | None:
    """SYSTEM_USER asset for reads about a Page's ads: its own app's, else the primary."""
    app = get_settings().page_apps.get(page_id or "")
    return f"{APP_ASSET_PREFIX}{app}" if app else None


class GraphError(RuntimeError):
    """A Graph API error response (non-2xx). Carries the parsed error body."""

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self.body = body
        err = body.get("error", {}) if isinstance(body, dict) else {}
        super().__init__(f"Graph {status}: {err.get('message', body)} (code={err.get('code')})")


def default_asset_id(provider: str) -> str:
    """The natural asset a token is scoped to when the caller doesn't specify."""
    s = get_settings()
    if provider == PAGE:
        return s.meta_page_id
    if provider == DATASET:
        return s.meta_dataset_id
    return ""  # System User is account-global here


async def get_token(provider: str, asset_id: str | None = None) -> str:
    """Fetch + decrypt a stored token; fall back to the .env bootstrap value.

    The DB (schema `meta`) may be unreachable when running the CLI/MCP locally —
    creatives + campaigns are a local, disk-first workflow. In that case fall
    back to the .env token instead of failing on the DB lookup.
    """
    if not asset_id:
        asset_id = default_asset_id(provider)

    # Another organization's own app (META_PAGE_APPS): its Page and its System
    # User are served ONLY from that app's token file — never from the DB rows or
    # the .env tokens of the primary app, and never minted by the primary System
    # User, even if that one could see the Page.
    s = get_settings()
    if provider == PAGE and asset_id in s.page_apps:
        return await _mint_page_token(asset_id, system_user_token=app_system_user_token(s.page_apps[asset_id]))
    if provider == SYSTEM_USER and asset_id.startswith(APP_ASSET_PREFIX):
        return app_system_user_token(asset_id[len(APP_ASSET_PREFIX):])
    # An agency's dataset (META_AGENCY_DATASETS) receives events only with its own app's System User token.
    if provider == DATASET:
        dataset_app = s.app_id_for_dataset(asset_id)
        if dataset_app:
            return app_system_user_token(dataset_app)

    row = None
    try:
        from meta_ads.db import async_session_maker  # noqa: PLC0415

        async with async_session_maker() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT encrypted_token FROM meta.oauth_tokens "
                        "WHERE provider = :p AND asset_id = :a"
                    ),
                    {"p": provider, "a": asset_id},
                )
            ).first()
    except Exception:
        logger.debug("oauth_tokens lookup unavailable — falling back to .env", exc_info=True)

    if row is not None:
        return decrypt_token(row.encrypted_token)

    s = get_settings()
    if provider == SYSTEM_USER and s.meta_system_user_token.get_secret_value():
        return s.meta_system_user_token.get_secret_value()
    if provider == PAGE:
        # The .env bootstrap token belongs to the PRIMARY page only — handing
        # it out for another page_id (multi-page: e.g. the Sunraf Page) would
        # resolve that page's leads with the wrong token. Extra pages mint via
        # the System User (which must hold a role on them) instead.
        if s.meta_page_token.get_secret_value() and asset_id == s.meta_page_id:
            return s.meta_page_token.get_secret_value()
        # Mint a Page token from the System User (which has a role on the Page) —
        # no need to store a separate Page token. Only for the primary app's own
        # Pages: a Page missing from the configuration (e.g. another organization's
        # Page whose META_PAGE_APPS entry was lost) must fail, not be read as ours.
        page = asset_id or s.meta_page_id
        if page not in s.primary_page_ids:
            raise AppTokenUnavailable(f"Page {page} is not a Page of the primary app")
        return await _mint_page_token(page)
    if provider == DATASET and s.meta_system_user_token.get_secret_value():
        return s.meta_system_user_token.get_secret_value()  # dataset events via System User
    raise RuntimeError(
        f"No token for provider={provider!r} asset_id={asset_id!r} — run `fb auth-bootstrap`."
    )


async def _mint_page_token(page_id: str, system_user_token: str | None = None) -> str:
    """GET /{page_id}?fields=access_token with the System User token → Page token.

    TODO(phase-b): cache this for the high-volume lead-resolve worker instead of
    minting per call.
    """
    if not page_id:
        raise RuntimeError("META_PAGE_ID not set — cannot mint a Page token.")
    su = system_user_token or await get_token(SYSTEM_USER)
    base = get_settings().graph_base.rstrip("/") + "/"
    async with httpx.AsyncClient(base_url=base, timeout=30.0) as h:
        body = (await h.get(page_id, params={"fields": "access_token", "access_token": su})).json()
    token = body.get("access_token")
    if not token:
        raise RuntimeError(f"could not mint Page token for {page_id}: {body.get('error', body)}")
    return token


class GraphClient:
    """One httpx client per provider token. `async with GraphClient(...) as g:`."""

    def __init__(self, token: str) -> None:
        self._token = token
        # base_url MUST end with '/' or httpx's RFC-3986 join drops the version
        # segment ("…/v25.0" + "act_x" → "…/act_x"). Keep the trailing slash.
        self._base = get_settings().graph_base.rstrip("/") + "/"
        self._http = httpx.AsyncClient(base_url=self._base, timeout=120.0)

    @classmethod
    async def for_provider(cls, provider: str, asset_id: str | None = None) -> GraphClient:
        return cls(await get_token(provider, asset_id))

    async def __aenter__(self) -> GraphClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._http.aclose()

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self._request("GET", path, params=params)

    async def post(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._request("POST", path, data=data, files=files)

    async def delete(self, path: str) -> dict[str, Any]:
        return await self._request("DELETE", path)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        auth = {"access_token": self._token}
        query = {**(params or {}), **auth} if method in ("GET", "DELETE") else params
        form = {**(data or {}), **auth} if method == "POST" else data
        resp = await self._http.request(
            method, path.lstrip("/"), params=query, data=form, files=files
        )
        body: dict[str, Any] = resp.json() if resp.content else {}
        if resp.status_code >= 400:
            raise GraphError(resp.status_code, body)
        return body
