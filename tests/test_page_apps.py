"""Pages of another organization's own Meta app (META_PAGE_APPS).

Invariants: the primary Page behaves exactly as before; a listed Page is read only
with ITS app's System User token (from its file), never the primary one; its leads
carry its app id in the CRM connection_key; a missing token file is an error, not a
fallback.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from meta_ads.channels.meta import client as client_mod
from meta_ads.config import Settings

PRIMARY_PAGE, PRIMARY_APP = "723322257538609", "1111"
AGENCY_PAGE, AGENCY_APP = "341829795677621", "2235532190360180"


def _settings(tmp_path: Path, pairs: str = f"{AGENCY_PAGE}={AGENCY_APP}") -> Settings:
    return Settings(
        _env_file=None,
        meta_app_id=PRIMARY_APP,
        meta_page_id=PRIMARY_PAGE,
        meta_extra_page_ids="",
        meta_page_apps=pairs,
        meta_app_token_dir=str(tmp_path),
        meta_system_user_token="primary-system-user",
        meta_page_token="primary-page-token",
    )


@pytest.fixture
def use_settings(monkeypatch: pytest.MonkeyPatch):
    def apply(s: Settings) -> Settings:
        monkeypatch.setattr(client_mod, "get_settings", lambda: s)
        import meta_ads.ingest.resolver as resolver_mod

        monkeypatch.setattr(resolver_mod, "get_settings", lambda: s)
        return s

    return apply


def test_page_apps_parsing_and_page_ids(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    assert s.page_apps == {AGENCY_PAGE: AGENCY_APP}
    assert s.page_ids == [PRIMARY_PAGE, AGENCY_PAGE]
    assert s.app_id_for_page(AGENCY_PAGE) == AGENCY_APP
    assert s.app_id_for_page(PRIMARY_PAGE) == PRIMARY_APP
    assert s.app_id_for_page(None) == PRIMARY_APP
    assert s.app_token_file(AGENCY_APP) == tmp_path / f"system-user-{AGENCY_APP}.token"
    assert _settings(tmp_path, "").page_apps == {}
    assert _settings(tmp_path, "").page_ids == [PRIMARY_PAGE]


@pytest.mark.parametrize("bad", ["341829795677621", "abc=1", "341829795677621=", f"{PRIMARY_PAGE}=2235532190360180"])
def test_malformed_or_primary_pairs_fail_loudly(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        _ = _settings(tmp_path, bad).page_apps


def test_agency_page_token_is_minted_only_from_its_own_system_user(tmp_path: Path, use_settings, monkeypatch) -> None:
    use_settings(_settings(tmp_path))
    (tmp_path / f"system-user-{AGENCY_APP}.token").write_text("agency-system-user\n", encoding="utf-8")
    seen: list[tuple[str, str | None]] = []

    async def fake_mint(page_id: str, system_user_token: str | None = None) -> str:
        seen.append((page_id, system_user_token))
        return f"page-token-for-{page_id}"

    monkeypatch.setattr(client_mod, "_mint_page_token", fake_mint)
    assert asyncio.run(client_mod.get_token(client_mod.PAGE, AGENCY_PAGE)) == f"page-token-for-{AGENCY_PAGE}"
    assert seen == [(AGENCY_PAGE, "agency-system-user")]
    assert asyncio.run(client_mod.get_token(client_mod.SYSTEM_USER, f"app:{AGENCY_APP}")) == "agency-system-user"


def test_missing_token_file_is_an_error_not_the_primary_token(tmp_path: Path, use_settings, monkeypatch) -> None:
    use_settings(_settings(tmp_path))

    async def never(*_: Any, **__: Any) -> str:  # pragma: no cover - must not be reached
        raise AssertionError("must not mint with the primary System User")

    monkeypatch.setattr(client_mod, "_mint_page_token", never)
    with pytest.raises(client_mod.AppTokenUnavailable, match="no System User token file"):
        asyncio.run(client_mod.get_token(client_mod.PAGE, AGENCY_PAGE))
    (tmp_path / f"system-user-{AGENCY_APP}.token").write_text("  \n", encoding="utf-8")
    with pytest.raises(client_mod.AppTokenUnavailable, match="empty System User token file"):
        asyncio.run(client_mod.get_token(client_mod.SYSTEM_USER, f"app:{AGENCY_APP}"))


def test_primary_page_keeps_its_env_token(tmp_path: Path, use_settings) -> None:
    use_settings(_settings(tmp_path))
    # No DB in unit tests: the lookup falls back to .env exactly as before this change.
    assert asyncio.run(client_mod.get_token(client_mod.PAGE, PRIMARY_PAGE)) == "primary-page-token"
    assert asyncio.run(client_mod.get_token(client_mod.SYSTEM_USER)) == "primary-system-user"
    assert client_mod.system_user_asset_for_page(PRIMARY_PAGE) is None
    assert client_mod.system_user_asset_for_page(AGENCY_PAGE) == f"app:{AGENCY_APP}"


def test_payload_connection_key_follows_the_page_app(tmp_path: Path, use_settings, monkeypatch) -> None:
    import meta_ads.ingest.resolver as resolver_mod

    use_settings(_settings(tmp_path))
    names_pages: list[str | None] = []

    async def fake_names(ad_id: str | None, form_id: str | None, page_id: str | None = None) -> dict[str, str]:
        names_pages.append(page_id)
        return {}

    async def no_questions(*_: Any) -> None:
        return None

    monkeypatch.setattr(resolver_mod, "_names_for", fake_names)
    monkeypatch.setattr(resolver_mod._form_questions, "get", no_questions)
    raw = {"id": "1", "form_id": "77", "ad_id": "5", "field_data": [{"name": "email", "values": ["a@example.test"]}]}
    agency = asyncio.run(resolver_mod.build_crm_payload("1", raw, "77", AGENCY_PAGE))
    primary = asyncio.run(resolver_mod.build_crm_payload("1", raw, "77", PRIMARY_PAGE))
    assert agency["connection_key"] == f"meta:{AGENCY_APP}:{AGENCY_PAGE}"
    assert primary["connection_key"] == f"meta:{PRIMARY_APP}:{PRIMARY_PAGE}"
    assert names_pages == [AGENCY_PAGE, PRIMARY_PAGE]


def test_settings_refuse_a_bad_mapping_when_they_load(tmp_path: Path) -> None:
    # At worker start — never later inside the lead loop, where it would stall every Page.
    with pytest.raises(ValueError):
        _settings(tmp_path, "not-a-pair")


def test_unknown_page_is_never_minted_from_the_primary_system_user(tmp_path: Path, use_settings, monkeypatch) -> None:
    # The agency Page with its META_PAGE_APPS entry lost must fail, not be read as a primary Page.
    use_settings(_settings(tmp_path, ""))

    async def never(*_: Any, **__: Any) -> str:  # pragma: no cover - must not be reached
        raise AssertionError("must not mint with the primary System User")

    monkeypatch.setattr(client_mod, "_mint_page_token", never)
    with pytest.raises(client_mod.AppTokenUnavailable, match="not a Page of the primary app"):
        asyncio.run(client_mod.get_token(client_mod.PAGE, AGENCY_PAGE))


def test_unavailable_app_token_is_recorded_as_its_own_category(tmp_path: Path, use_settings, monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import meta_ads.ingest.resolver as resolver_mod

    use_settings(_settings(tmp_path))

    async def no_token(*_: Any, **__: Any) -> dict[str, Any]:
        raise client_mod.AppTokenUnavailable("no System User token file for app 1")

    monkeypatch.setattr(resolver_mod, "resolve_lead", no_token)
    worker = resolver_mod.InboundResolver()
    record = AsyncMock()
    monkeypatch.setattr(worker, "_record", record)
    session = SimpleNamespace(scalar=AsyncMock(return_value=False))
    assert asyncio.run(worker.ingest_and_record(session, leadgen_id="9", form_id="7", page_id=AGENCY_PAGE)) is False
    assert record.await_args.kwargs == {"result": None, "error": "provider_token_unavailable"}
