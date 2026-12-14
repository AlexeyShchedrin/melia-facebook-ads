import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Project root = parent of src/. Resolving `.env` absolutely (not relative to
# CWD) lets the worker, CLI, and MCP server all find it no matter where they
# are launched from — the MCP server in particular is spawned by Claude Code
# with an unpredictable working directory. (Mirrors google-ads.)
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ─── Meta app + assets ───────────────────────────────────────────
    meta_app_id: str = Field(default="")
    meta_app_secret: SecretStr = Field(default=SecretStr(""))
    meta_api_version: str = Field(default="v25.0")
    meta_ad_account_id: str = Field(default="")  # act_<id>
    meta_page_id: str = Field(default="")
    # Additional Facebook Pages the workspace advertises from (multi-project:
    # e.g. the Sunraf Page next to the Melia one). Comma/semicolon-separated
    # ids; empty = single-page behaviour, byte-identical to before this knob
    # existed. Each extra Page needs the System User to hold a role on it
    # (Page tokens are minted per page) and the app subscribed to its leadgen
    # webhook. The webhook relay records page_id per lead; the resolver uses
    # it to pick the right Page token, and the reconciler sweeps every listed
    # Page's forms.
    meta_extra_page_ids: str = Field(default="")
    meta_dataset_id: str = Field(default="")  # Conversions API dataset
    # Pages of ANOTHER organization that advertises under its OWN Meta app — e.g.
    # the Christie's agency Page under its app "Kvadra CRM - Christie's". Pairs
    # "page_id=app_id", comma/semicolon-separated. Such a Page is never read with
    # the primary System User: its Page token is minted from that app's System
    # User token, kept as a root-only file
    # <META_APP_TOKEN_DIR>/system-user-<app_id>.token (written by the owner), and
    # its leads carry that app id in the CRM connection_key. The reconciler
    # sweeps these Pages too. Empty = behaviour byte-identical to before.
    meta_page_apps: str = Field(default="")
    # Agency CRM outcomes for Meta (CRM `ads_contract.v_agency_outbox`, 14.12.2026): which dataset receives an
    # organization's events and which app's System User sends them. Entries "organization_id=dataset_id:app_id",
    # comma/semicolon-separated. The app must be one of META_PAGE_APPS (the organization's own app) and the dataset
    # is never the primary one, so another organization's events never travel with the primary token or dataset.
    # Empty = no agency events are sent (they stay unprocessed until configured).
    meta_agency_datasets: str = Field(default="")
    meta_app_token_dir: str = Field(default="/opt/facebook-ads/secrets")

    # Bootstrap tokens (primary copies live encrypted in meta.oauth_tokens).
    meta_system_user_token: SecretStr = Field(default=SecretStr(""))
    meta_page_token: SecretStr = Field(default=SecretStr(""))

    # ─── Service secrets ─────────────────────────────────────────────
    fb_token_encryption_key: SecretStr = Field(default=SecretStr(""))
    fb_ingest_hmac_secret: SecretStr = Field(default=SecretStr(""))

    # ─── Database + CRM handoff ──────────────────────────────────────
    fb_database_url: str = Field(default="postgresql+psycopg://localhost/meta_dev")
    crm_ingest_url: str = Field(default="https://crm.kvadra.me/api/ads/meta/lead-ingest")

    # ─── Mutation safety ─────────────────────────────────────────────
    fb_allow_mutations: bool = False
    fb_dry_run_default: bool = True

    # ─── Local creatives (pipeline A reads from disk) ────────────────
    creative_source_dirs: str = Field(default="")  # ';'-separated paths

    # ─── IG auto-boost (worker job ig_boost) ─────────────────────────
    fb_ig_boost_enabled: bool = False
    fb_ig_user_id: str = Field(default="")  # IG professional-account user id
    # Caption lint gate. Default OFF — user decision 2026-07-10 (D-11):
    # boost EVERYTHING published, no filters of ours.
    fb_ig_boost_lint_enabled: bool = False

    # ─── Lead reconciliation (worker job lead_poll) ──────────────────
    # Safety net for leadgen webhooks that never arrive. Meta keeps leads
    # retrievable for 90 days, so a miss is recoverable — but only if something
    # actually looks.
    fb_lead_poll_enabled: bool = True
    # Routine window per form. Wide enough to cover a webhook Meta retried and
    # gave up on, narrow enough that each poll returns almost nothing.
    fb_lead_poll_lookback_hours: int = 24
    # When Meta's leads_count exceeds ours, scan the newest pages with no time
    # filter instead — leads come back newest-first, so a small gap surfaces at
    # once however old it is.
    fb_lead_poll_deep_pages: int = 2
    fb_lead_poll_max_pages: int = 5
    # Recorded failures are re-tried until this many attempts, then left alone
    # for a human (they stay visible as crm_lead_id IS NULL).
    fb_lead_poll_max_attempts: int = 5
    fb_lead_poll_retry_limit: int = 25

    # ─── Telegram ────────────────────────────────────────────────────
    telegram_bot_token: SecretStr = Field(default=SecretStr(""))
    telegram_fb_chat_id: str = Field(default="")

    # ─── App ─────────────────────────────────────────────────────────
    fb_log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    fb_timezone: str = "Europe/Podgorica"

    @property
    def graph_base(self) -> str:
        return f"https://graph.facebook.com/{self.meta_api_version}"

    @property
    def meta_configured(self) -> bool:
        return bool(
            self.meta_app_id
            and self.meta_app_secret.get_secret_value()
            and self.meta_ad_account_id
            and self.meta_page_id
        )

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token.get_secret_value() and self.telegram_fb_chat_id)

    @property
    def creative_dirs(self) -> list[Path]:
        return [Path(p.strip()) for p in self.creative_source_dirs.split(";") if p.strip()]

    @model_validator(mode="after")
    def _page_apps_are_valid(self) -> "Settings":
        # Fail when settings load (worker start), never later inside the lead loop,
        # where a bad value would stall every Page's queue, the primary one included.
        _ = self.page_apps
        _ = self.agency_datasets
        return self

    @property
    def primary_page_ids(self) -> list[str]:
        """Pages of the primary app (primary + META_EXTRA_PAGE_IDS): the only Pages
        whose token may be minted from the primary System User."""
        out: list[str] = []
        for pid in [self.meta_page_id, *re.split(r"[;,]", self.meta_extra_page_ids)]:
            pid = pid.strip()
            if pid and pid not in out and pid not in self.page_apps:
                out.append(pid)
        return out

    @property
    def page_apps(self) -> dict[str, str]:
        """META_PAGE_APPS as {page_id: app_id}. A malformed pair fails loudly:
        silently dropping it would read that Page with the primary token."""
        out: dict[str, str] = {}
        for pair in re.split(r"[;,]", self.meta_page_apps):
            pair = pair.strip()
            if not pair:
                continue
            m = re.fullmatch(r"(\d{1,32})\s*=\s*(\d{1,32})", pair)
            if not m:
                raise ValueError(f"META_PAGE_APPS: malformed pair {pair!r} (want page_id=app_id)")
            if m.group(1) == self.meta_page_id:
                raise ValueError("META_PAGE_APPS cannot reassign the primary Page")
            out[m.group(1)] = m.group(2)
        return out

    @property
    def agency_datasets(self) -> dict[int, tuple[str, str]]:
        """META_AGENCY_DATASETS as {organization_id: (dataset_id, app_id)}. Malformed or unsafe entries fail loudly."""
        out: dict[int, tuple[str, str]] = {}
        own_apps = set(self.page_apps.values())
        for entry in re.split(r"[;,]", self.meta_agency_datasets):
            entry = entry.strip()
            if not entry:
                continue
            m = re.fullmatch(r"(\d{1,10})\s*=\s*(\d{1,32})\s*:\s*(\d{1,32})", entry)
            if not m:
                raise ValueError(f"META_AGENCY_DATASETS: malformed entry {entry!r} (want organization_id=dataset_id:app_id)")
            org, dataset, app = int(m.group(1)), m.group(2), m.group(3)
            if app not in own_apps or app == self.meta_app_id:
                raise ValueError(f"META_AGENCY_DATASETS: app {app} is not an app listed in META_PAGE_APPS")
            if dataset == self.meta_dataset_id:
                raise ValueError("META_AGENCY_DATASETS cannot use the primary dataset")
            if org in out or any(dataset == used for used, _ in out.values()):
                raise ValueError(f"META_AGENCY_DATASETS: organization {org} or dataset {dataset} is listed twice")
            out[org] = (dataset, app)
        return out

    def app_id_for_dataset(self, dataset_id: str | None) -> str | None:
        """The organization's own app that sends events to an agency dataset, or None for any other dataset."""
        return next((app for dataset, app in self.agency_datasets.values() if dataset == dataset_id), None)

    def app_id_for_page(self, page_id: str | None) -> str:
        """The Meta app a Page's leads belong to: its own app, else the primary."""
        return self.page_apps.get(page_id or "", self.meta_app_id)

    def app_token_file(self, app_id: str) -> Path:
        if not re.fullmatch(r"\d{1,32}", app_id or ""):
            raise ValueError("app id must be numeric")
        return Path(self.meta_app_token_dir) / f"system-user-{app_id}.token"

    @property
    def page_ids(self) -> list[str]:
        """Every Page the service works with: the primary + META_EXTRA_PAGE_IDS
        + the Pages of other apps (META_PAGE_APPS).

        Ordered (primary first), deduplicated. With no extras this is exactly
        [meta_page_id], so single-page installs behave as before."""
        out: list[str] = []
        for pid in [self.meta_page_id, *re.split(r"[;,]", self.meta_extra_page_ids), *self.page_apps]:
            pid = pid.strip()
            if pid and pid not in out:
                out.append(pid)
        return out


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
