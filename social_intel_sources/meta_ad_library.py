"""Meta Ad Library (EU DSA Transparency) connector with usage throttling, cursor checkpointing & reach snapshots."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests
from intel_core.schemas import (
    canonicalize_brand_id,
    compute_asset_id,
    iso_week_start,
    normalize_country_iso,
)

from social_intel_sources.base import BaseSource

logger = logging.getLogger(__name__)


def parse_meta_usage_header(headers: dict[str, Any]) -> int:
    """Extracts peak % utilization from Meta `x-app-usage` or `x-business-use-case-usage` headers."""
    max_pct = 0
    lower_headers = {str(k).lower(): v for k, v in (headers or {}).items()}
    raw_app = lower_headers.get("x-app-usage")
    if raw_app:
        try:
            data = json.loads(raw_app) if isinstance(raw_app, str) else raw_app
            for key in ("call_count", "total_cputime", "total_time"):
                max_pct = max(max_pct, int(data.get(key, 0) or 0))
        except Exception:
            pass
    raw_buc = lower_headers.get("x-business-use-case-usage")
    if raw_buc:
        try:
            data = json.loads(raw_buc) if isinstance(raw_buc, str) else raw_buc
            if isinstance(data, dict):
                for entries in data.values():
                    if isinstance(entries, list):
                        for entry in entries:
                            for key in ("call_count", "total_cputime", "total_time"):
                                max_pct = max(max_pct, int(entry.get(key, 0) or 0))
        except Exception:
            pass
    return max_pct


class MetaAdLibrarySource(BaseSource):
    """Fetches EU DSA commercial ad archives from Meta Graph API (`/ads_archive`).

    Prerequisites:
      1. Meta Developer App with Ad Library API access enabled.
      2. EU Digital Services Act (DSA) Identity Verification completed for `META_AD_LIBRARY_ACCESS_TOKEN`.
    """

    BASE_URL = "https://graph.facebook.com/v19.0/ads_archive"

    def __init__(
        self,
        *,
        search_terms: list[str],
        countries: list[str] | None = None,
        access_token: str | None = None,
        ad_type: str = "ALL",
        limit_per_page: int = 100,
        max_pages: int = 5,
        throttle_threshold_pct: int = 80,
        throttle_sleep_sec: float = 10.0,
        cursor_checkpoint_path: str | Path | None = None,
        estimated_cpm_eur: float = 8.5,
        http_get: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ):
        self.search_terms = list(search_terms)
        self.countries = [normalize_country_iso(c) for c in (countries or ["DE"])]
        self.access_token = access_token or os.environ.get("META_AD_LIBRARY_ACCESS_TOKEN", "")
        self.ad_type = ad_type
        self.limit_per_page = limit_per_page
        self.max_pages = max_pages
        self.throttle_threshold_pct = throttle_threshold_pct
        self.throttle_sleep_sec = throttle_sleep_sec
        self.cursor_checkpoint_path = Path(cursor_checkpoint_path) if cursor_checkpoint_path else None
        self.estimated_cpm_eur = float(estimated_cpm_eur)
        self._http_get = http_get or requests.get
        self._sleep = sleep_fn or time.sleep

    def _load_checkpoints(self) -> dict[str, str]:
        if not self.cursor_checkpoint_path or not self.cursor_checkpoint_path.exists():
            return {}
        return json.loads(self.cursor_checkpoint_path.read_text(encoding="utf-8"))

    def _save_checkpoints(self, data: dict[str, str]) -> None:
        if not self.cursor_checkpoint_path:
            return
        self.cursor_checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cursor_checkpoint_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.cursor_checkpoint_path)

    def normalize_record(
        self,
        raw_ad: dict[str, Any],
        *,
        query_term: str,
        country_iso: str,
        snapshot_ts: dt.datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Normalizes one Meta Graph API `/ads_archive` payload item into Bronze occurrence rows."""
        snap_dt = snapshot_ts or dt.datetime.now(dt.UTC)
        ad_id = str(raw_ad.get("id") or "")
        page_name = str(raw_ad.get("page_name") or query_term)
        brand = canonicalize_brand_id(page_name) or canonicalize_brand_id(query_term) or page_name
        media_uri = str(raw_ad.get("ad_snapshot_url") or f"https://www.facebook.com/ads/library/?id={ad_id}")
        asset_id = compute_asset_id(media_uri)

        eu_reach = raw_ad.get("eu_total_reach")
        eu_reach_int = int(eu_reach) if eu_reach is not None else None

        start_raw = raw_ad.get("ad_delivery_start_time")
        stop_raw = raw_ad.get("ad_delivery_stop_time")
        start_d = dt.date.fromisoformat(str(start_raw)[:10]) if start_raw else snap_dt.date()
        stop_d = dt.date.fromisoformat(str(stop_raw)[:10]) if stop_raw else snap_dt.date()

        start_wk = iso_week_start(start_d)
        stop_wk = iso_week_start(stop_d)
        num_weeks = max(1, ((stop_wk - start_wk).days // 7) + 1)
        is_interpolated = num_weeks > 1 and raw_ad.get("reach_delta") is None

        # When backfilling an unpolled multi-week archive row, spread reach across active weeks and flag it.
        total_reach = int(raw_ad.get("reach_delta") if raw_ad.get("reach_delta") is not None else (eu_reach_int or 0))
        weekly_reach = max(0, int(round(total_reach / num_weeks)))
        weekly_impr = int(round(weekly_reach * 1.35))
        modeled_spend_eur = round((weekly_impr / 1000.0) * self.estimated_cpm_eur, 2)

        bodies = raw_ad.get("ad_creative_bodies") or []
        ad_copy = " ".join(str(b) for b in bodies) if isinstance(bodies, list) else str(bodies)
        platforms = raw_ad.get("publisher_platforms") or ["facebook"]

        rows: list[dict[str, Any]] = []
        for w_idx in range(num_weeks):
            wk_date = start_wk + dt.timedelta(weeks=w_idx)
            rows.append(
                {
                    "occurrence_id": f"meta_{ad_id}_{country_iso}_{wk_date.isoformat()}",
                    "event_date": wk_date.isoformat(),
                    "country_raw": country_iso,
                    "brand_raw": brand,
                    "candidate_brand_ids": [brand],
                    "asset_id": asset_id,
                    "phash": None,
                    "media_type": "image",
                    "media_uri": media_uri,
                    "aspect_ratio": "4:5",
                    "duration_sec": None,
                    "source_connector": "meta_ad_lib_eu",
                    "channel_group": "meta_paid",
                    "publisher_name": str(platforms[0]).capitalize(),
                    "campaign_id": f"meta_arch_{ad_id}",
                    "raw_impressions": weekly_impr,
                    "raw_reach_est": weekly_reach,
                    "raw_eu_total_reach": eu_reach_int if not is_interpolated else None,
                    "snapshot_ts": snap_dt.isoformat(),
                    "is_weekly_interpolated": is_interpolated,
                    "raw_spend_local": modeled_spend_eur,
                    "currency": "EUR",
                    "is_spend_modeled": True,
                    "ad_copy": ad_copy,
                    "page_name": page_name,
                }
            )
        return rows

    def fetch_from_payload(
        self,
        payload: dict[str, Any],
        *,
        query_term: str,
        country_iso: str,
        snapshot_ts: dt.datetime | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for ad in payload.get("data", []):
            rows.extend(
                self.normalize_record(
                    ad,
                    query_term=query_term,
                    country_iso=country_iso,
                    snapshot_ts=snapshot_ts,
                )
            )
        return rows

    def fetch_data(self) -> list[dict[str, Any]]:
        if not self.access_token:
            raise ValueError(
                "META_AD_LIBRARY_ACCESS_TOKEN is required for Meta Ad Library EU DSA API calls "
                "(requires Meta App + EU Identity Verification)."
            )
        checkpoints = self._load_checkpoints()
        all_rows: list[dict[str, Any]] = []
        fields = (
            "id,page_id,page_name,ad_creative_bodies,ad_creative_link_titles,"
            "ad_delivery_start_time,ad_delivery_stop_time,ad_snapshot_url,"
            "publisher_platforms,eu_total_reach,reach_by_country"
        )

        for term in self.search_terms:
            for country in self.countries:
                cp_key = f"{term}::{country}"
                after_cursor = checkpoints.get(cp_key)
                for _page in range(self.max_pages):
                    params: dict[str, Any] = {
                        "access_token": self.access_token,
                        "search_terms": term,
                        "ad_reached_countries": json.dumps([country]),
                        "ad_type": self.ad_type,
                        "fields": fields,
                        "limit": self.limit_per_page,
                    }
                    if after_cursor:
                        params["after"] = after_cursor
                    resp = self._http_get(self.BASE_URL, params=params, timeout=30)
                    resp.raise_for_status()
                    usage_pct = parse_meta_usage_header(getattr(resp, "headers", {}))
                    payload = resp.json()
                    all_rows.extend(self.fetch_from_payload(payload, query_term=term, country_iso=country))

                    paging = payload.get("paging") or {}
                    next_after = (paging.get("cursors") or {}).get("after")
                    if next_after:
                        checkpoints[cp_key] = next_after
                        self._save_checkpoints(checkpoints)
                        after_cursor = next_after
                    else:
                        break

                    if usage_pct >= self.throttle_threshold_pct:
                        logger.warning(
                            "Meta API header usage reached %d%% (>= %d%%); sleeping %.1fs.",
                            usage_pct,
                            self.throttle_threshold_pct,
                            self.throttle_sleep_sec,
                        )
                        self._sleep(self.throttle_sleep_sec)

                    if not paging.get("next"):
                        break
        return all_rows
