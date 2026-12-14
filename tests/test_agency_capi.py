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
    crm = {"event_source": "crm", "lead_event_source": "Kvadra CRM"}
    assert event.properties == {"loss_reason": "just_looking", "loss_reasons": "just_looking,price", **crm}
    assert event.hashed_email is None and event.hashed_phone is None and event.value_eur is None
    _, qualified = agency_event(_row(kind="agency_lifecycle_qualified", contact_outcome="other_property"), s)
    assert qualified.action_name == "lead_qualified" and qualified.properties == {"wants_other_property": "true", **crm}


def test_misrouted_or_unconfigured_rows_are_never_sent(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    assert agency_event(_row(organization_id=9), s) == "no agency dataset"
    assert agency_event(_row(meta_page_id=PRIMARY_PAGE), s) == "page not of the dataset's app"
    assert agency_event(_row(meta_lead_id="abc"), s) == "not a meta lead (no lead_id)"
    assert agency_event(_row(kind="agency_lifecycle_won"), s) == "unknown kind agency_lifecycle_won"
    _, received = agency_event(_row(kind="agency_lifecycle_lead"), s)
    assert received.action_name == "lead_received"


class _FakeResult(list):
    pass


class _FakeSession:
    def __init__(self, rows):
        self.rows, self.recorded = rows, []

    async def execute(self, query, params=None):
        sql = str(query)
        if "v_agency_outbox" in sql:
            return _FakeResult(self.rows)
        if "INSERT INTO meta.processed_outbox" in sql:
            self.recorded.append((params["id"], params["err"]))
        return _FakeResult([])


def _db_row(id_: int, *, age_days: float = 0, page: str = AGENCY_PAGE):
    from datetime import timedelta
    from types import SimpleNamespace
    created = datetime.now(UTC) - timedelta(days=age_days)
    return SimpleNamespace(id=id_, kind="agency_lifecycle_lost", organization_id=2, created_at=created,
                           payload={"organization_id": 2, "meta_lead_id": f"26576144246821{id_:02d}", "meta_page_id": page})


def _drain_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows, fail):
    from meta_ads.channels.meta.client import GraphError
    from meta_ads.conversions import capi_drain as drain_mod

    s = _settings(tmp_path)
    monkeypatch.setattr(drain_mod, "get_settings", lambda: s)
    sent: list[list[str]] = []

    class _Uploader:
        def __init__(self, dataset_id):
            assert dataset_id == AGENCY_DATASET

        async def upload(self, events, dry_run=False):
            ids = [e.order_id for e in events]
            sent.append(ids)
            status = fail(ids)
            if status:
                raise GraphError(status, {"error": {"message": "rejected", "code": 100}})
            return {"events_received": len(events)}

    monkeypatch.setattr(drain_mod, "MetaCapiUploader", _Uploader)
    session = _FakeSession(rows)
    outcome = drain_mod.DrainOutcome()
    asyncio.run(drain_mod.CapiDrain()._drain_agency(session, limit=100, dry_run=False, outcome=outcome))
    return session, outcome, sent


def test_one_rejected_event_does_not_hold_the_others(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_db_row(1), _db_row(2), _db_row(3)]
    session, outcome, sent = _drain_with(tmp_path, monkeypatch, rows,
                                         lambda ids: 400 if len(ids) > 1 or ids == ["crm-outbox-2"] else 0)
    assert sent[0] == ["crm-outbox-1", "crm-outbox-2", "crm-outbox-3"]
    assert dict(session.recorded)[1] is None and dict(session.recorded)[3] is None
    assert dict(session.recorded)[2].startswith("rejected")
    assert (outcome.uploaded, outcome.failed) == (2, 1)


def test_a_network_failure_leaves_events_queued_and_old_events_are_never_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session, outcome, _ = _drain_with(tmp_path, monkeypatch, [_db_row(1), _db_row(2, age_days=8)], lambda ids: 500)
    assert session.recorded == [(2, "skipped: older than Meta accepts")]
    assert outcome.failed == 1


def test_overlapping_dataset_stops_the_whole_drain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from meta_ads import db as db_mod
    from meta_ads.conversions import capi_drain as drain_mod

    s = _settings(tmp_path)
    monkeypatch.setattr(drain_mod, "get_settings", lambda: s)
    queried: list[str] = []

    class _Session:
        async def execute(self, query, params=None):
            sql = str(query)
            queried.append(sql)
            if "conversion_dataset_map" in sql:
                return [SimpleNamespace(event_name="lead_qualified", dataset_id=AGENCY_DATASET, default_value_eur=None)]
            return []

        async def commit(self):
            queried.append("commit")

    @asynccontextmanager
    async def _maker():
        yield _Session()

    monkeypatch.setattr(db_mod, "async_session_maker", _maker)
    outcome = asyncio.run(drain_mod.CapiDrain().drain(dry_run=False))
    assert outcome.fetched == 0 and not any("v_outbox" in q or "v_agency_outbox" in q for q in queried)
