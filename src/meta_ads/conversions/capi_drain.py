"""Pipeline C — drain the CRM outbox into Meta Conversions API for CRM.

Reads the SAME `ads_contract.v_outbox` google-ads uses, but:

  🔴 INVARIANT (PLAN.md §5): only leads with a Meta `lead_id` are uploaded.
     No meta_lead_id → the lead did not originate on Meta → SKIP. We never use
     hashed email/phone to *decide* origin, because Meta matches PII
     aggressively and would falsely attribute Google/website leads to Meta,
     corrupting the very quality signal we're feeding back.

Meta origin is read from `ads_contract.v_leads_meta` (leads ⨝ lead_external_keys),
which exposes `meta_lead_id`. Idempotency: `meta.processed_outbox`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from meta_ads.channels.base import ConversionEvent
from meta_ads.channels.meta.client import GraphError
from meta_ads.channels.meta.conversions import MetaCapiUploader
from meta_ads.config import get_settings
from meta_ads.conversions.hashing import (
    hash_email,
    hash_external_id,
    hash_name_part,
    hash_phone,
    split_full_name,
)
from meta_ads.conversions.taxonomy import (
    AGENCY_KIND_TO_EVENT,
    OUTBOX_KIND_SKIP,
    OUTBOX_KIND_TO_EVENT,
)

logger = logging.getLogger(__name__)


@dataclass
class DrainOutcome:
    fetched: int = 0
    uploaded: int = 0
    skipped: int = 0
    deferred: int = 0
    failed: int = 0


@dataclass
class _Row:
    id: int
    kind: str
    lead_id: int | None
    payload: dict[str, Any]
    created_at: datetime


def _parse_dt(value: Any, fallback: datetime) -> datetime:
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return fallback
    if isinstance(value, datetime):
        return value
    return fallback


@dataclass
class _AgencyRow:
    id: int
    kind: str
    organization_id: int | None
    payload: dict[str, Any]
    created_at: datetime


def agency_event(row: _AgencyRow, settings: Any) -> tuple[str, ConversionEvent] | str:
    """(dataset_id, event) for an agency CRM outcome, or the reason it is not sent.

    The agency's events go only to its own dataset (META_AGENCY_DATASETS) and only for a lead of a Page that
    belongs to that dataset's app (META_PAGE_APPS): a misrouted row is skipped, never sent with another token.
    The CRM row carries no contact details; the Meta lead id is the only key."""
    event_name = AGENCY_KIND_TO_EVENT.get(row.kind)
    if event_name is None:
        return f"unknown kind {row.kind}"
    target = settings.agency_datasets.get(row.organization_id) if row.organization_id is not None else None
    if target is None:
        return "no agency dataset"
    dataset_id, app_id = target
    meta_lead_id = str(row.payload.get("meta_lead_id") or "")
    if not meta_lead_id.isdigit():
        return "not a meta lead (no lead_id)"
    if settings.page_apps.get(str(row.payload.get("meta_page_id") or "")) != app_id:
        return "page not of the dataset's app"
    props: dict[str, str] = {}
    loss_reason = row.payload.get("loss_reason")
    loss_reasons = row.payload.get("loss_reasons")
    if loss_reason:
        props["loss_reason"] = str(loss_reason)
    if isinstance(loss_reasons, list) and len(loss_reasons) > 1:
        props["loss_reasons"] = ",".join(str(r) for r in loss_reasons)
    if row.payload.get("contact_outcome") == "other_property":
        props["wants_other_property"] = "true"
    # Meta's Conversions API for CRM reads these to treat the event as a CRM stage of a lead ad lead.
    props["event_source"] = "crm"
    props["lead_event_source"] = "Kvadra CRM"
    return dataset_id, ConversionEvent(
        action_name=event_name,
        event_time=_parse_dt(row.payload.get("changed_at"), row.created_at),
        meta_lead_id=meta_lead_id,
        order_id=f"crm-outbox-{row.id}",
        properties=props or None,
    )


# Meta refuses events older than seven days; a row that waited longer is recorded, never sent.
AGENCY_MAX_EVENT_AGE_SECONDS = 7 * 24 * 3600 - 3600


class CapiDrain:
    def __init__(self) -> None:
        self._settings = get_settings()
        # event_name -> (dataset_id, default_value_eur)
        self._dataset_map: dict[str, tuple[str, Decimal | None]] = {}

    async def _load_dataset_map(self, session: AsyncSession) -> None:
        rows = await session.execute(
            text(
                "SELECT event_name, dataset_id, default_value_eur "
                "FROM meta.conversion_dataset_map WHERE is_active = true"
            )
        )
        self._dataset_map = {r.event_name: (r.dataset_id, r.default_value_eur) for r in rows}

    async def _fetch_unprocessed(self, session: AsyncSession, limit: int) -> list[_Row]:
        rows = await session.execute(
            text(
                "SELECT o.id, o.kind, o.lead_id, o.payload, o.created_at "
                "FROM ads_contract.v_outbox o "
                "LEFT JOIN meta.processed_outbox p ON p.crm_outbox_id = o.id "
                "WHERE p.crm_outbox_id IS NULL "
                "ORDER BY o.created_at ASC LIMIT :lim"
            ),
            {"lim": limit},
        )
        return [
            _Row(id=r.id, kind=r.kind, lead_id=r.lead_id, payload=r.payload or {}, created_at=r.created_at)
            for r in rows
        ]

    async def _meta_attribution(self, session: AsyncSession, lead_id: int) -> dict[str, Any] | None:
        """Read from ads_contract.v_leads_meta. `meta_lead_id` NULL ⇒ not a Meta lead."""
        row = (
            await session.execute(
                text(
                    "SELECT meta_lead_id, email, phone, name, source_channel, status "
                    "FROM ads_contract.v_leads_meta WHERE lead_id = :id"
                ),
                {"id": lead_id},
            )
        ).first()
        if row is None:
            return None
        return {
            "meta_lead_id": row.meta_lead_id,
            "email": row.email,
            "phone": row.phone,
            "name": row.name,
            "source_channel": row.source_channel,
            "status": row.status,
        }

    async def _record(
        self, session: AsyncSession, row: _Row, *, meta_lead_id: str | None, error: str | None
    ) -> None:
        await session.execute(
            text(
                "INSERT INTO meta.processed_outbox "
                "(crm_outbox_id, kind, lead_id, meta_lead_id, event_id, error, attempts, processed_at) "
                "VALUES (:id, :kind, :lead_id, :mlid, :eid, :err, 1, now()) "
                # Same shape as meta.processed_inbound above: without the COALESCE a
                # re-record drops the meta_lead_id the CAPI event was sent with.
                "ON CONFLICT (crm_outbox_id) DO UPDATE SET "
                "meta_lead_id = COALESCE(EXCLUDED.meta_lead_id, meta.processed_outbox.meta_lead_id), "
                "error = EXCLUDED.error, attempts = meta.processed_outbox.attempts + 1, processed_at = now()"
            ),
            {
                "id": row.id,
                "kind": row.kind,
                "lead_id": row.lead_id,
                "mlid": meta_lead_id,
                "eid": f"crm-outbox-{row.id}",
                "err": error,
            },
        )

    async def _drain_agency(self, session: AsyncSession, *, limit: int, dry_run: bool, outcome: DrainOutcome) -> None:
        """Agency CRM outcomes (ads_contract.v_agency_outbox) to each organization's own dataset. Rows of an
        organization without a configured dataset stay unprocessed, so configuring it later sends them."""
        if not self._settings.agency_datasets:
            return
        rows = await session.execute(
            text(
                "SELECT o.id, o.kind, o.organization_id, o.payload, o.created_at "
                "FROM ads_contract.v_agency_outbox o "
                "LEFT JOIN meta.processed_outbox p ON p.crm_outbox_id = o.id "
                "WHERE p.crm_outbox_id IS NULL AND o.organization_id = ANY(:orgs) "
                "ORDER BY o.created_at ASC LIMIT :lim"
            ),
            {"lim": limit, "orgs": list(self._settings.agency_datasets)},
        )
        batches: dict[str, list[tuple[_Row, ConversionEvent]]] = {}
        for r in rows:
            outcome.fetched += 1
            row = _AgencyRow(id=r.id, kind=r.kind, organization_id=r.organization_id, payload=r.payload or {}, created_at=r.created_at)
            record_row = _Row(id=row.id, kind=row.kind, lead_id=None, payload=row.payload, created_at=row.created_at)
            if (datetime.now(UTC) - row.created_at).total_seconds() > AGENCY_MAX_EVENT_AGE_SECONDS:
                await self._record(session, record_row, meta_lead_id=None, error="skipped: older than Meta accepts")
                outcome.skipped += 1
                continue
            built = agency_event(row, self._settings)
            if built == "no agency dataset":
                outcome.deferred += 1
                continue
            if isinstance(built, str):
                await self._record(session, record_row, meta_lead_id=None, error=f"skipped: {built}")
                outcome.skipped += 1
                continue
            dataset_id, event = built
            batches.setdefault(dataset_id, []).append((record_row, event))
        for dataset_id, items in batches.items():
            if dry_run:
                await MetaCapiUploader(dataset_id).upload([ev for _, ev in items], dry_run=True)
                outcome.deferred += len(items)
                continue
            uploader = MetaCapiUploader(dataset_id)
            try:
                await uploader.upload([ev for _, ev in items], dry_run=False)
            except GraphError as exc:
                if exc.status != 400:
                    logger.exception("CAPI upload failed for agency dataset %s; %d event(s) stay queued", dataset_id, len(items))
                    outcome.failed += len(items)
                    continue
                # Meta rejected the batch: send each event alone, so one bad event cannot hold the others.
                for row, ev in items:
                    try:
                        await uploader.upload([ev], dry_run=False)
                    except GraphError as single:
                        if single.status != 400:
                            outcome.failed += 1
                            continue
                        outcome.failed += 1
                        await self._record(session, row, meta_lead_id=ev.meta_lead_id, error=f"rejected: {single}"[:500])
                        continue
                    outcome.uploaded += 1
                    await self._record(session, row, meta_lead_id=ev.meta_lead_id, error=None)
                continue
            except Exception:  # noqa: BLE001
                # Left unprocessed: a missing token or a network failure is fixed once, then every event still goes.
                logger.exception("CAPI upload failed for agency dataset %s; %d event(s) stay queued", dataset_id, len(items))
                outcome.failed += len(items)
                continue
            for row, ev in items:
                outcome.uploaded += 1
                await self._record(session, row, meta_lead_id=ev.meta_lead_id, error=None)

    async def drain(self, *, limit: int = 100, dry_run: bool | None = None) -> DrainOutcome:
        from meta_ads.db import async_session_maker  # noqa: PLC0415

        if dry_run is None:
            dry_run = self._settings.fb_dry_run_default
        outcome = DrainOutcome()

        async with async_session_maker() as session:
            await self._load_dataset_map(session)
            # An agency dataset that is also a Meliá dataset would mix the two organizations' tokens: send nothing.
            overlap = {d for d, _ in self._settings.agency_datasets.values()} & {d for d, _ in self._dataset_map.values()}
            if overlap:
                logger.error("agency datasets %s are also Meliá datasets: CAPI drain stopped until fixed", sorted(overlap))
                return outcome
            rows = await self._fetch_unprocessed(session, limit)
            outcome.fetched = len(rows)

            # dataset_id -> list of (row, ConversionEvent)
            batches: dict[str, list[tuple[_Row, ConversionEvent]]] = {}

            for row in rows:
                if row.kind in OUTBOX_KIND_SKIP:
                    await self._record(session, row, meta_lead_id=None, error="skipped (kind)")
                    outcome.skipped += 1
                    continue

                mapped = OUTBOX_KIND_TO_EVENT.get(row.kind)
                if mapped is None:
                    await self._record(session, row, meta_lead_id=None, error=f"unknown kind {row.kind}")
                    outcome.skipped += 1
                    continue
                event_name, taxonomy_value = mapped

                attribution = (
                    await self._meta_attribution(session, row.lead_id) if row.lead_id else None
                ) or {}
                meta_lead_id = attribution.get("meta_lead_id")

                # 🔴 INVARIANT: no Meta lead_id ⇒ not our lead ⇒ never upload.
                if not meta_lead_id:
                    await self._record(session, row, meta_lead_id=None, error="not a meta lead (no lead_id)")
                    outcome.skipped += 1
                    continue

                dataset = self._dataset_map.get(event_name)
                if dataset is None:
                    # dataset/event not configured yet — leave UNPROCESSED to retry
                    # after `fb setup-datasets`.
                    outcome.deferred += 1
                    continue
                dataset_id, dataset_default = dataset

                email = attribution.get("email")
                phone = attribution.get("phone")
                fn, ln = split_full_name(attribution.get("name") or "")
                # CRM loss reasons are a multi-select since 2026-07:
                # `loss_reason` stays the single PRIMARY code (stable field,
                # pre-multi-select payloads only have it), `loss_reasons` is
                # the full ordered list. Send the primary under the original
                # key and the full list comma-joined only when there's more
                # than one, so single-reason events keep the exact old shape.
                loss_reason = row.payload.get("loss_reason")
                loss_reasons = row.payload.get("loss_reasons")
                props: dict[str, str] = {}
                if loss_reason:
                    props["loss_reason"] = str(loss_reason)
                if isinstance(loss_reasons, list) and len(loss_reasons) > 1:
                    props["loss_reasons"] = ",".join(str(r) for r in loss_reasons)
                event = ConversionEvent(
                    action_name=event_name,
                    event_time=_parse_dt(
                        row.payload.get("changed_at") or row.payload.get("submitted_at"),
                        row.created_at,
                    ),
                    value_eur=taxonomy_value if taxonomy_value is not None else dataset_default,
                    hashed_email=hash_email(email) if email else None,
                    hashed_phone=hash_phone(phone) if phone else None,
                    hashed_fn=hash_name_part(fn) if fn else None,
                    hashed_ln=hash_name_part(ln) if ln else None,
                    hashed_external_id=hash_external_id(row.lead_id) if row.lead_id else None,
                    meta_lead_id=meta_lead_id,
                    lead_id=row.lead_id,
                    order_id=f"crm-outbox-{row.id}",
                    properties=props or None,
                )
                batches.setdefault(dataset_id, []).append((row, event))

            # Upload per dataset, then record each result. In dry_run we do NOT
            # record upload candidates as processed — a later live drain must
            # still pick them up (skips above ARE recorded: they're
            # deterministic classifications, independent of dry_run).
            for dataset_id, items in batches.items():
                if dry_run:
                    await MetaCapiUploader(dataset_id).upload(
                        [ev for _, ev in items], dry_run=True
                    )
                    outcome.deferred += len(items)
                    continue
                uploader = MetaCapiUploader(dataset_id)
                try:
                    await uploader.upload([ev for _, ev in items], dry_run=False)
                    ok, err = True, None
                except Exception as exc:  # noqa: BLE001
                    ok, err = False, str(exc)
                    logger.exception("CAPI upload failed for dataset %s", dataset_id)
                for row, ev in items:
                    if ok:
                        outcome.uploaded += 1
                    else:
                        outcome.failed += 1
                    await self._record(session, row, meta_lead_id=ev.meta_lead_id, error=err)

            await session.commit()

        # The agency part runs in its own session after Meliá's work is committed: a missing view, grant or token on
        # the agency side can never roll back or stall Meliá's queue.
        if self._settings.agency_datasets:
            try:
                async with async_session_maker() as agency_session:
                    await self._drain_agency(agency_session, limit=limit, dry_run=dry_run, outcome=outcome)
                    await agency_session.commit()
            except Exception:  # noqa: BLE001
                logger.exception("agency CAPI drain failed; agency events stay queued")

        logger.info(
            "capi drain: fetched=%d uploaded=%d skipped=%d deferred=%d failed=%d dry_run=%s",
            outcome.fetched, outcome.uploaded, outcome.skipped, outcome.deferred, outcome.failed, dry_run,
        )
        return outcome
