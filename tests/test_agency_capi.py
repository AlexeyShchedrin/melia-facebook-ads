"""Agency CRM outcomes for Meta (META_AGENCY_DATASETS, CRM ads_contract.v_agency_outbox, 14.12.2026).

Invariants: an organization's events go only to its own dataset, with its own app's System User token; the primary
token and dataset are never used for them; a row whose Page belongs to another app is skipped; nothing but the Meta
lead id identifies the person.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from meta_ads.channels.meta import client as client_mod
from meta_ads.config import Settings
from meta_ads.conversions.capi_drain import _AgencyRow, agency_event

PRIMARY_PAGE, PRIMARY_APP, PRIMARY_DATASET = "723322257538609", "1111", "1322604432905922"
AGENCY_PAGE, AGENCY_APP, AGENCY_DATASET = "341829795677621", "2235532190360180", "2091275521586465"


def _settings(tmp_path: Path, datasets: str = f"2={AGENCY_DATASET}:{AGENCY_APP}") -> Settings:
    return Settings(
        _env_file=None,
        meta_app_id=PRIMARY_APP,
        meta_page_id=PRIMARY_PAGE,
        meta_dataset_id=PRIMARY_DATASET,
        meta_page_apps=f"{AGENCY_PAGE}={AGENCY_APP}",
        meta_agency_datasets=datasets,
        meta_app_token_dir=str(tmp_path),
        meta_system_user_token="primary-system-user",
    )


def _row(**payload) -> _AgencyRow:
    base = {"organization_id": 2, "meta_lead_id": "2657614424682170", "meta_page_id": AGENCY_PAGE, "changed_at": "2026-12-14T18:00:00Z"}
    return _AgencyRow(id=77, kind=payload.pop("kind", "agency_lifecycle_lost"), organization_id=payload.pop("organization_id", 2),
                      payload={**base, **payload}, created_at=datetime(2026, 12, 14, tzinfo=UTC))


def test_settings_accept_only_the_organizations_own_app_and_dataset(tmp_path: Path) -> None:
    assert _settings(tmp_path).agency_datasets == {2: (AGENCY_DATASET, AGENCY_APP)}
    assert _settings(tmp_path, "").agency_datasets == {}
    with pytest.raises(ValueError, match="not an app listed"):
        _settings(tmp_path, f"2={AGENCY_DATASET}:{PRIMARY_APP}")
    with pytest.raises(ValueError, match="primary dataset"):
        _settings(tmp_path, f"2={PRIMARY_DATASET}:{AGENCY_APP}")
    with pytest.raises(ValueError, match="malformed"):
        _settings(tmp_path, f"2={AGENCY_DATASET}")


def test_agency_dataset_token_comes_only_from_its_app_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(tmp_path)
    monkeypatch.setattr(client_mod, "get_settings", lambda: s)
    with pytest.raises(client_mod.AppTokenUnavailable):
        asyncio.run(client_mod.get_token(client_mod.DATASET, AGENCY_DATASET))
    (tmp_path / f"system-user-{AGENCY_APP}.token").write_text("agency-system-user\n", encoding="utf-8")
    assert asyncio.run(client_mod.get_token(client_mod.DATASET, AGENCY_DATASET)) == "agency-system-user"


def test_agency_event_carries_only_the_meta_lead_id_and_the_outcome(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    dataset, event = agency_event(_row(loss_reason="just_looking", loss_reasons=["just_looking", "price"]), s)
    assert dataset == AGENCY_DATASET
    assert event.action_name == "lead_lost" and event.meta_lead_id == "2657614424682170" and event.order_id == "crm-outbox-77"
    assert event.properties == {"loss_reason": "just_looking", "loss_reasons": "just_looking,price"}
    assert event.hashed_email is None and event.hashed_phone is None and event.value_eur is None
    _, qualified = agency_event(_row(kind="agency_lifecycle_qualified", contact_outcome="other_property"), s)
    assert qualified.action_name == "lead_qualified" and qualified.properties == {"wants_other_property": "true"}


def test_misrouted_or_unconfigured_rows_are_never_sent(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    assert agency_event(_row(organization_id=9), s) == "no agency dataset"
    assert agency_event(_row(meta_page_id=PRIMARY_PAGE), s) == "page not of the dataset's app"
    assert agency_event(_row(meta_lead_id="abc"), s) == "not a meta lead (no lead_id)"
    assert agency_event(_row(kind="agency_lifecycle_won"), s) == "unknown kind agency_lifecycle_won"
