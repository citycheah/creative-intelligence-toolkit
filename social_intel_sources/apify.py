from __future__ import annotations

import csv
import datetime as dt
import logging
import os
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from intel_core.schemas import (
    canonicalize_brand_id,
    compute_asset_id,
    iso_week_start,
    normalize_country_iso,
)

from .base import BaseSource

try:
    from apify_client import ApifyClient
except ImportError:
    ApifyClient = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_LEDGER_FIELDNAMES = [
    "timestamp_utc",
    "actor_id",
    "scope_key",
    "status",
    "reserved_usd",
    "actual_usd",
    "items_fetched",
    "run_id",
]


class ApifyBudgetExceededError(RuntimeError):
    """Raised before making an Apify call when committed + reserved spend would exceed budget."""


def _require_experimental_scrapers_enabled() -> None:
    if os.environ.get("ENABLE_EXPERIMENTAL_SCRAPERS", "false").strip().lower() != "true":
        raise RuntimeError(
            "Third-party Apify/Playwright scrapers are disabled by default. "
            "Set ENABLE_EXPERIMENTAL_SCRAPERS=true and install the `[scrape]` extra to run."
        )


def _get_dataset_id(run_result: Any) -> str | None:
    if not run_result:
        return None
    if isinstance(run_result, dict):
        return run_result.get("defaultDatasetId") or run_result.get("default_dataset_id")
    return getattr(run_result, "default_dataset_id", getattr(run_result, "defaultDatasetId", None))


def _extract_attr_or_key(obj: Any, *keys: str) -> Any:
    if obj is None:
        return None
    for key in keys:
        if isinstance(obj, dict) and key in obj:
            return obj[key]
        if hasattr(obj, key):
            return getattr(obj, key)
    return None


def _extract_run_telemetry(result: Any) -> tuple[Decimal | None, str, int]:
    """Extracts (actual_usd, run_id, items_fetched) from Apify run/wrapper return values."""
    run_obj = result.get("run") if isinstance(result, dict) and "run" in result else result
    raw_usage = _extract_attr_or_key(run_obj, "usageTotalUsd", "usage_total_usd")
    if raw_usage is None and isinstance(result, dict):
        raw_usage = _extract_attr_or_key(result, "usageTotalUsd", "usage_total_usd")
    actual_usd = Decimal(str(raw_usage)) if raw_usage is not None and str(raw_usage) != "" else None

    raw_run_id = _extract_attr_or_key(run_obj, "id", "run_id")
    if not raw_run_id and isinstance(result, dict):
        raw_run_id = _extract_attr_or_key(result, "id", "run_id")
    run_id = str(raw_run_id or "")

    items_fetched = 0
    if isinstance(result, dict):
        if result.get("items_fetched") is not None:
            items_fetched = int(result["items_fetched"])
        elif isinstance(result.get("items"), list):
            items_fetched = len(result["items"])
    elif isinstance(result, list):
        items_fetched = len(result)
    return actual_usd, run_id, items_fetched


class ApifyCreditGuard:
    """Atomic pre-reservation + post-reconciliation spend guard for Apify actors."""

    def __init__(
        self,
        ledger_path: str | Path,
        max_total_usd: float = 2.00,
        default_per_call_cap_usd: float = 0.25,
        max_items_cap: int = 25,
        timeout_secs: int = 120,
        memory_mbytes: int = 512,
    ):
        self.ledger_path = Path(ledger_path)
        self.max_total_usd = float(max_total_usd)
        self.default_per_call_cap_usd = float(default_per_call_cap_usd)
        self.max_items_cap = int(max_items_cap)
        self.timeout_secs = int(timeout_secs)
        self.memory_mbytes = int(memory_mbytes)

    def _read_rows(self) -> list[dict[str, str]]:
        if not self.ledger_path.exists():
            return []
        with self.ledger_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            return [dict(row) for row in reader]

    def _write_rows_atomic(self, rows: list[dict[str, str]]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.ledger_path.with_suffix(".csv.tmp")
        with tmp_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=_LEDGER_FIELDNAMES)
            writer.writeheader()
            for row in rows:
                writer.writerow({k: str(row.get(k, "")) for k in _LEDGER_FIELDNAMES})
        os.replace(tmp_path, self.ledger_path)

    def committed_usd(self) -> Decimal:
        total = Decimal("0")
        for row in self._read_rows():
            status = str(row.get("status", "")).strip().upper()
            reserved = str(row.get("reserved_usd", "")).strip() or "0"
            actual = str(row.get("actual_usd", "")).strip()
            if status in {"PENDING", "RESERVED"}:
                total += Decimal(reserved)
            elif status in {"COMPLETED", "ERROR"}:
                total += Decimal(actual if actual else reserved)
        return total

    def validate_max_items(self, max_items: int, *, allow_large_scrape: bool = False) -> int:
        if max_items <= 0:
            raise ValueError(f"max_items must be > 0, got {max_items}")
        if max_items > 50 and not allow_large_scrape:
            raise ValueError(
                f"max_items={max_items} exceeds safety cap 50 without allow_large_scrape=True"
            )
        return max_items if allow_large_scrape else min(max_items, self.max_items_cap)

    def reserve_and_call(
        self,
        actor_id: str,
        scope_key: str,
        call_fn: Callable[[Decimal, int, int], Any],
        *,
        per_call_cap_usd: float | None = None,
    ) -> Any:
        cap = Decimal(
            str(self.default_per_call_cap_usd if per_call_cap_usd is None else per_call_cap_usd)
        )
        if cap <= 0:
            raise ValueError(f"per_call_cap_usd must be positive, got {cap}")
        committed = self.committed_usd()
        max_limit = Decimal(str(self.max_total_usd))
        if committed + cap > max_limit:
            raise ApifyBudgetExceededError(
                f"Apify budget exceeded for {actor_id} ({scope_key}): "
                f"committed=${committed:.4f} + cap=${cap:.4f} > max=${max_limit:.4f}"
            )

        rows = self._read_rows()
        row_idx = len(rows)
        rows.append(
            {
                "timestamp_utc": dt.datetime.now(dt.UTC).isoformat(),
                "actor_id": actor_id,
                "scope_key": scope_key,
                "status": "PENDING",
                "reserved_usd": f"{cap:.6f}",
                "actual_usd": "",
                "items_fetched": "0",
                "run_id": "",
            }
        )
        self._write_rows_atomic(rows)

        final_status = "ERROR"
        actual_usd = cap
        items_fetched = 0
        run_id = ""
        try:
            result = call_fn(cap, self.timeout_secs, self.memory_mbytes)
            parsed_actual, parsed_run_id, parsed_items = _extract_run_telemetry(result)
            if parsed_actual is not None:
                actual_usd = parsed_actual
            run_id = parsed_run_id
            items_fetched = parsed_items
            final_status = "COMPLETED"
            return result
        finally:
            latest_rows = self._read_rows()
            if 0 <= row_idx < len(latest_rows):
                latest_rows[row_idx]["status"] = final_status
                latest_rows[row_idx]["actual_usd"] = f"{actual_usd:.6f}"
                latest_rows[row_idx]["items_fetched"] = str(items_fetched)
                latest_rows[row_idx]["run_id"] = run_id
                self._write_rows_atomic(latest_rows)


class ApifyBaseSource(BaseSource):
    """Base class for all Apify-powered sources (gated behind `[scrape]` + `ENABLE_EXPERIMENTAL_SCRAPERS`)."""

    def __init__(self, token: str, brand_label: str | None = None, client: Any | None = None):
        if not token:
            raise ValueError("Apify token is required")
        if client is not None:
            self.client = client
        else:
            if ApifyClient is None:
                raise ImportError(
                    "apify-client is not installed. Install with `uv sync --extra scrape`."
                )
            self.client = ApifyClient(token)
        self.brand_label = brand_label


def _parse_date_value(raw: Any, fallback: dt.date) -> dt.date:
    if raw is None or raw == "":
        return fallback
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 1e12:
            val /= 1000.0
        return dt.datetime.fromtimestamp(val, tz=dt.UTC).date()
    text = str(raw).strip()
    if text.isdigit():
        val = float(text)
        if val > 1e12:
            val /= 1000.0
        return dt.datetime.fromtimestamp(val, tz=dt.UTC).date()
    return dt.date.fromisoformat(text[:10])


def _extract_meta_thumbnail(raw_ad: dict[str, Any]) -> tuple[str | None, bool]:
    snap = raw_ad.get("snapshot") if isinstance(raw_ad.get("snapshot"), dict) else {}
    has_video = False

    videos = snap.get("videos") or raw_ad.get("videos") or []
    if isinstance(videos, list) and videos:
        has_video = True
        first_vid = videos[0] if isinstance(videos[0], dict) else {}
        for k in ("video_preview_image_url", "videoPreviewImageUrl", "thumbnail_url", "thumbnailUrl"):
            if first_vid.get(k):
                return str(first_vid[k]), True

    images = snap.get("images") or raw_ad.get("images") or []
    if isinstance(images, list) and images:
        first_img = images[0] if isinstance(images[0], dict) else {}
        for k in ("resized_image_url", "original_image_url", "resizedImageUrl", "originalImageUrl", "url"):
            if first_img.get(k):
                return str(first_img[k]), has_video

    cards = snap.get("cards") or raw_ad.get("cards") or []
    if isinstance(cards, list) and cards:
        first_card = cards[0] if isinstance(cards[0], dict) else {}
        for k in ("resized_image_url", "original_image_url", "video_preview_image_url", "image_url"):
            if first_card.get(k):
                return str(first_card[k]), has_video

    for k in ("imageUrl", "thumbnailUrl", "thumbnail_url", "image_url"):
        if raw_ad.get(k):
            return str(raw_ad[k]), has_video
    return None, has_video


def _extract_meta_copy(raw_ad: dict[str, Any]) -> str:
    snap = raw_ad.get("snapshot") if isinstance(raw_ad.get("snapshot"), dict) else {}
    body = snap.get("body")
    if isinstance(body, dict) and body.get("text"):
        return str(body["text"]).strip()
    if isinstance(body, str) and body.strip():
        return body.strip()
    if snap.get("title"):
        return str(snap["title"]).strip()
    bodies = raw_ad.get("ad_creative_bodies") or []
    if isinstance(bodies, list) and bodies:
        return " ".join(str(b).strip() for b in bodies if b).strip()
    if isinstance(bodies, str) and bodies.strip():
        return bodies.strip()
    cards = snap.get("cards") or []
    if isinstance(cards, list) and cards and isinstance(cards[0], dict) and cards[0].get("body"):
        return str(cards[0]["body"]).strip()
    return ""


def _extract_meta_eu_reach(raw_ad: dict[str, Any]) -> int | None:
    aaa = raw_ad.get("aaa_info") if isinstance(raw_ad.get("aaa_info"), dict) else {}
    reach_est = raw_ad.get("reachEstimate") if isinstance(raw_ad.get("reachEstimate"), dict) else {}
    ad_details = raw_ad.get("ad_details") if isinstance(raw_ad.get("ad_details"), dict) else {}
    ad_details_aaa = ad_details.get("aaa_info") if isinstance(ad_details.get("aaa_info"), dict) else {}
    candidates = [
        aaa.get("eu_total_reach"),
        aaa.get("euTotalReach"),
        ad_details_aaa.get("eu_total_reach"),
        ad_details_aaa.get("euTotalReach"),
        ad_details.get("eu_total_reach"),
        ad_details.get("euTotalReach"),
        raw_ad.get("eu_total_reach"),
        raw_ad.get("euTotalReach"),
        reach_est.get("euTotalReach"),
        reach_est.get("eu_total_reach"),
    ]
    for cand in candidates:
        if cand is not None and str(cand).strip() != "":
            try:
                return max(0, int(cand))
            except (TypeError, ValueError):
                continue
    return None


class ApifyMetaAdLibrarySource(ApifyBaseSource):
    """Scrapes Meta Ad Library EU DSA transparency ads via `apify/facebook-ads-scraper`."""

    ACTOR_ID = "apify/facebook-ads-scraper"

    def __init__(
        self,
        token: str,
        *,
        search_terms: list[str] | None = None,
        countries: list[str] | None = None,
        start_urls: list[str] | None = None,
        max_items: int = 25,
        estimated_cpm_eur: float = 8.5,
        credit_guard: ApifyCreditGuard | None = None,
        per_call_cap_usd: float | None = None,
        allow_large_scrape: bool = False,
        client: Any | None = None,
        brand_label: str | None = None,
    ):
        super().__init__(token=token, brand_label=brand_label, client=client)
        self.search_terms = list(search_terms or [])
        self.countries = [normalize_country_iso(c) for c in (countries or ["DE"])]
        self.start_urls = list(start_urls or [])
        self.max_items = int(max_items)
        self.estimated_cpm_eur = float(estimated_cpm_eur)
        self.credit_guard = credit_guard
        self.per_call_cap_usd = per_call_cap_usd
        self.allow_large_scrape = bool(allow_large_scrape)

    @staticmethod
    def build_search_url(search_term: str, country_iso: str) -> str:
        iso = normalize_country_iso(country_iso)
        return (
            "https://www.facebook.com/ads/library/"
            f"?active_status=all&ad_type=all&country={iso}&q={quote_plus(search_term)}&search_type=keyword_unordered"
        )

    def normalize_record(
        self,
        raw_ad: dict[str, Any],
        *,
        query_term: str,
        country_iso: str,
        snapshot_ts: dt.datetime | None = None,
    ) -> list[dict[str, Any]]:
        snap_dt = snapshot_ts or dt.datetime.now(dt.UTC)
        iso = normalize_country_iso(country_iso)
        ad_id = str(
            raw_ad.get("adArchiveID")
            or raw_ad.get("adArchiveId")
            or raw_ad.get("ad_archive_id")
            or raw_ad.get("id")
            or ""
        ).strip()
        if not ad_id:
            return []

        platform_url = f"https://www.facebook.com/ads/library/?id={ad_id}"
        asset_id = compute_asset_id(platform_url)

        snap = raw_ad.get("snapshot") if isinstance(raw_ad.get("snapshot"), dict) else {}
        page_name = str(
            raw_ad.get("pageName")
            or raw_ad.get("page_name")
            or snap.get("page_name")
            or query_term
        ).strip()
        brand = (
            canonicalize_brand_id(page_name)
            or canonicalize_brand_id(query_term)
            or (canonicalize_brand_id(self.brand_label) if self.brand_label else None)
            or page_name
        )

        thumbnail_url, has_video = _extract_meta_thumbnail(raw_ad)
        media_type = "video" if has_video else ("image" if thumbnail_url else "text")
        ad_copy = _extract_meta_copy(raw_ad)
        eu_reach_int = _extract_meta_eu_reach(raw_ad)

        start_raw = (
            raw_ad.get("startDate")
            or raw_ad.get("startDateFormatted")
            or raw_ad.get("ad_delivery_start_time")
        )
        stop_raw = (
            raw_ad.get("endDate")
            or raw_ad.get("endDateFormatted")
            or raw_ad.get("ad_delivery_stop_time")
        )
        start_d = _parse_date_value(start_raw, snap_dt.date())
        stop_d = _parse_date_value(stop_raw, snap_dt.date())
        if stop_d < start_d:
            stop_d = start_d

        start_wk = iso_week_start(start_d)
        stop_wk = iso_week_start(stop_d)
        num_weeks = max(1, ((stop_wk - start_wk).days // 7) + 1)
        if num_weeks > 52:
            start_wk = stop_wk - dt.timedelta(weeks=51)
            num_weeks = 52

        is_interpolated = num_weeks > 1 and raw_ad.get("reach_delta") is None
        total_reach = int(
            raw_ad.get("reach_delta")
            if raw_ad.get("reach_delta") is not None
            else (eu_reach_int or 0)
        )
        weekly_reach = max(0, int(round(total_reach / num_weeks)))
        weekly_impr = int(round(weekly_reach * 1.35))
        modeled_spend_eur = round((weekly_impr / 1000.0) * self.estimated_cpm_eur, 2)

        platforms = raw_ad.get("publisherPlatform") or raw_ad.get("publisher_platforms") or ["Facebook"]
        pub_name = str(platforms[0]).capitalize() if isinstance(platforms, list) and platforms else str(platforms).capitalize()

        rows: list[dict[str, Any]] = []
        for w_idx in range(num_weeks):
            wk_date = start_wk + dt.timedelta(weeks=w_idx)
            rows.append(
                {
                    "occurrence_id": f"meta_{ad_id}_{iso}_{wk_date.isoformat()}",
                    "event_date": wk_date.isoformat(),
                    "country_raw": iso,
                    "brand_raw": brand,
                    "candidate_brand_ids": [brand],
                    "asset_id": asset_id,
                    "phash": None,
                    "media_type": media_type,
                    "media_uri": platform_url,
                    "platform_url": platform_url,
                    "thumbnail_url": thumbnail_url,
                    "aspect_ratio": "4:5",
                    "duration_sec": None,
                    "source_connector": "meta_ad_lib_eu",
                    "channel_group": "meta_paid",
                    "publisher_name": pub_name,
                    "campaign_id": f"meta_apify_{ad_id}",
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

    def fetch_raw_for_scope(self, search_term: str, country_iso: str) -> list[dict[str, Any]]:
        _require_experimental_scrapers_enabled()
        iso = normalize_country_iso(country_iso)
        if self.credit_guard is not None:
            capped_items = self.credit_guard.validate_max_items(
                self.max_items, allow_large_scrape=self.allow_large_scrape
            )
        else:
            if self.max_items <= 0 or (self.max_items > 50 and not self.allow_large_scrape):
                raise ValueError(f"Invalid max_items={self.max_items}")
            capped_items = self.max_items

        url = self.build_search_url(search_term, iso)

        def _invoke(cap: Decimal, timeout_secs: int, memory_mbytes: int) -> dict[str, Any]:
            run_result = self.client.actor(self.ACTOR_ID).call(
                run_input={
                    "startUrls": [{"url": url}],
                    "resultsLimit": capped_items,
                    "isDetailsPerAd": True,
                },
                max_items=capped_items,
                max_total_charge_usd=cap,
                run_timeout=dt.timedelta(seconds=timeout_secs),
                memory_mbytes=memory_mbytes,
            )
            dataset_id = _get_dataset_id(run_result)
            items: list[dict[str, Any]] = []
            if dataset_id:
                items = list(self.client.dataset(dataset_id).iterate_items())
            elif isinstance(run_result, dict) and isinstance(run_result.get("items"), list):
                items = list(run_result["items"])
            run_status = str(_extract_attr_or_key(run_result, "status") or "").upper()
            if run_status in {"TIMED-OUT", "FAILED", "ABORTED"} and not items:
                raise RuntimeError(
                    f"Apify actor {self.ACTOR_ID} ended with status={run_status} and 0 items"
                )
            return {"run": run_result, "items": items}

        if self.credit_guard is not None:
            res = self.credit_guard.reserve_and_call(
                self.ACTOR_ID,
                f"{search_term}_{iso}",
                _invoke,
                per_call_cap_usd=self.per_call_cap_usd,
            )
        else:
            res = _invoke(Decimal(str(self.per_call_cap_usd or 0.25)), 120, 512)
        return list(res.get("items", []))

    def fetch_data(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for term in self.search_terms:
            for iso in self.countries:
                raw_items = self.fetch_raw_for_scope(term, iso)
                for item in raw_items:
                    rows.extend(self.normalize_record(item, query_term=term, country_iso=iso))
        return rows


class ApifyFacebookSource(ApifyBaseSource):
    """Scrapes Facebook posts via Apify actor 'apify/facebook-posts-scraper'."""

    def __init__(
        self,
        token: str,
        start_urls: list[str] | list[dict] | dict[str, str],
        only_newer_than: str = "1 day",
        brand_label: str | None = None,
    ):
        super().__init__(token=token, brand_label=brand_label)
        self.only_newer_than = only_newer_than

        if isinstance(start_urls, dict):
            self.start_urls = [{"url": url} for url in start_urls.values()]
        elif isinstance(start_urls, list):
            self.start_urls = [{"url": u} if isinstance(u, str) else u for u in start_urls]
        else:
            self.start_urls = []

    def fetch_data(self) -> list[dict]:
        data_points = []
        logger.info("Checking Apify: Facebook Posts Scraper...")
        try:
            facebook_posts = self.client.actor("apify/facebook-posts-scraper").call(
                run_input={
                    "startUrls": self.start_urls,
                    "onlyPostsNewerThan": self.only_newer_than,
                }
            )
            dataset_id = _get_dataset_id(facebook_posts)
            if not dataset_id:
                logger.warning("No dataset_id returned from Facebook scraper.")
                return data_points
            for item in self.client.dataset(dataset_id).iterate_items():
                post_id = item.get("postId") or item.get("id")
                link = item.get("url") or item.get("postUrl")
                text = item.get("text") or item.get("message")

                if not (post_id or link or text):
                    continue

                extracted_media = {}
                images = []
                for i, m in enumerate(item.get("media", [])):
                    if isinstance(m, dict):
                        media_type = m.get("__typename") or m.get("__isMedia")
                        if i == 0 and m.get("thumbnail"):
                            extracted_media["thumbnail"] = m.get("thumbnail")
                        if media_type == "Photo":
                            image_uri = m.get("image", {}).get("uri")
                            if image_uri:
                                images.append(image_uri)
                        elif media_type == "Video":
                            video_delivery = m.get("videoDeliveryLegacyFields", {})
                            video_url = video_delivery.get("browser_native_sd_url") or m.get("permalink_url")
                            if video_url:
                                extracted_media["video_url"] = video_url
                if images:
                    extracted_media["images"] = images

                dp = {
                    "source": "Facebook",
                    "market": "Global",
                    "id": post_id,
                    "link": link,
                    "media": extracted_media,
                    "published": item.get("time") or item.get("date"),
                    "text": text,
                }
                if self.brand_label:
                    dp["brand"] = self.brand_label
                data_points.append(dp)
        except Exception as e:
            logger.warning(f"Failed to scrape Facebook: {e}")
        return data_points


class ApifyInstagramSource(ApifyBaseSource):
    """Scrapes Instagram posts via Apify actor 'apify/instagram-post-scraper'."""

    def __init__(
        self,
        token: str,
        handles: dict[str, str] | list[str],
        only_newer_than: str = "1 day",
        brand_label: str | None = None,
    ):
        super().__init__(token=token, brand_label=brand_label)
        self.only_newer_than = only_newer_than

        if isinstance(handles, list):
            self.handles = {f"Market_{i + 1}": h for i, h in enumerate(handles)}
        else:
            self.handles = handles

    def fetch_data(self) -> list[dict]:
        data_points = []
        for market, handle in self.handles.items():
            logger.info(f"Checking Apify: Instagram Post Scraper for {market} ({handle})...")
            try:
                username_url = handle if handle.startswith("http") else f"https://www.instagram.com/{handle}/"
                result = self.client.actor("apify/instagram-post-scraper").call(
                    run_input={
                        "username": [username_url],
                        "skipPinnedPosts": True,
                        "onlyPostsNewerThan": self.only_newer_than,
                    }
                )
                dataset_id = _get_dataset_id(result)
                if not dataset_id:
                    logger.warning(f"No dataset_id returned from Instagram scraper for {market}.")
                    continue
                for item in self.client.dataset(dataset_id).iterate_items():
                    post_id = item.get("id") or item.get("shortCode")
                    link = item.get("url")
                    caption = item.get("caption")

                    if not (post_id or link or caption):
                        continue

                    extracted_media = {}
                    if item.get("displayUrl"):
                        extracted_media["thumbnail"] = item.get("displayUrl")
                    if item.get("images"):
                        extracted_media["images"] = item.get("images")
                    if item.get("videoUrl"):
                        extracted_media["video_url"] = item.get("videoUrl")

                    dp = {
                        "source": "Instagram",
                        "market": market,
                        "id": post_id,
                        "link": link,
                        "media": extracted_media,
                        "published": item.get("timestamp"),
                        "text": caption,
                    }
                    if self.brand_label:
                        dp["brand"] = self.brand_label
                    data_points.append(dp)
            except Exception as e:
                logger.warning(f"Failed to scrape Instagram for {market}: {e}")
        return data_points


class ApifyTikTokSource(ApifyBaseSource):
    """Scrapes TikTok profiles via Apify actor 'clockworks/tiktok-profile-scraper'."""

    ACTOR_ID = "clockworks/tiktok-profile-scraper"

    def __init__(
        self,
        token: str,
        profiles: dict[str, str] | list[str],
        oldest_post_date: str = "1 day",
        brand_label: str | None = None,
        *,
        max_items: int = 20,
        credit_guard: ApifyCreditGuard | None = None,
        per_call_cap_usd: float | None = None,
        allow_large_scrape: bool = False,
        client: Any | None = None,
        timeout_secs: int = 120,
        memory_mbytes: int = 512,
        estimated_cpm_eur: float = 6.5,
    ):
        super().__init__(token=token, brand_label=brand_label, client=client)
        self.oldest_post_date = oldest_post_date
        self.max_items = int(max_items)
        self.credit_guard = credit_guard
        self.per_call_cap_usd = per_call_cap_usd
        self.allow_large_scrape = bool(allow_large_scrape)
        self.timeout_secs = int(timeout_secs)
        self.memory_mbytes = int(memory_mbytes)
        self.estimated_cpm_eur = float(estimated_cpm_eur)

        if isinstance(profiles, list):
            self.profiles = {f"Market_{i + 1}": p for i, p in enumerate(profiles)}
        else:
            self.profiles = profiles

    def normalize_record(
        self,
        raw_item: dict[str, Any],
        *,
        brand_id: str,
        country_iso: str,
        snapshot_ts: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        snap_dt = snapshot_ts or dt.datetime.now(dt.UTC)
        iso = normalize_country_iso(country_iso)
        video_id = str(raw_item.get("id") or "").strip()
        web_url = str(raw_item.get("webVideoUrl") or "").strip()
        if not video_id and not web_url:
            return None
        author_meta = raw_item.get("authorMeta") if isinstance(raw_item.get("authorMeta"), dict) else {}
        handle = str(author_meta.get("name") or raw_item.get("author") or brand_id).lstrip("@").strip()
        if video_id:
            platform_url = f"https://www.tiktok.com/@{handle}/video/{video_id}"
        else:
            platform_url = web_url or f"https://www.tiktok.com/@{handle}"
        asset_id = compute_asset_id(platform_url)

        canon_brand = canonicalize_brand_id(brand_id) or brand_id
        pub_raw = raw_item.get("createTimeISO") or raw_item.get("createTime")
        pub_date = _parse_date_value(pub_raw, snap_dt.date())
        wk_date = iso_week_start(pub_date)

        video_meta = raw_item.get("videoMeta") if isinstance(raw_item.get("videoMeta"), dict) else {}
        thumbnail_url = video_meta.get("coverUrl") or raw_item.get("coverUrl")
        duration_sec = video_meta.get("duration")
        play_count = raw_item.get("playCount") or raw_item.get("plays") or 0
        raw_impressions = max(1000, int(play_count))
        raw_reach_est = int(round(raw_impressions / 1.25))
        raw_spend_local = round((raw_impressions / 1000.0) * self.estimated_cpm_eur, 2)
        ad_copy = str(raw_item.get("text") or "").strip()

        return {
            "occurrence_id": f"tt_{video_id or asset_id[:12]}_{iso}_{wk_date.isoformat()}",
            "event_date": wk_date.isoformat(),
            "country_raw": iso,
            "brand_raw": canon_brand,
            "candidate_brand_ids": [canon_brand],
            "asset_id": asset_id,
            "phash": None,
            "media_type": "video",
            "media_uri": platform_url,
            "platform_url": platform_url,
            "thumbnail_url": str(thumbnail_url) if thumbnail_url else None,
            "aspect_ratio": "9:16",
            "duration_sec": float(duration_sec) if duration_sec is not None else 15.0,
            "source_connector": "tiktok_cc",
            "channel_group": "tiktok_paid",
            "publisher_name": "TikTok",
            "campaign_id": f"tt_apify_{video_id or asset_id[:12]}",
            "raw_impressions": raw_impressions,
            "raw_reach_est": raw_reach_est,
            "raw_eu_total_reach": None,
            "snapshot_ts": snap_dt.isoformat(),
            "is_weekly_interpolated": False,
            "raw_spend_local": raw_spend_local,
            "currency": "EUR",
            "is_spend_modeled": True,
            "ad_copy": ad_copy,
            "page_name": f"@{handle}",
        }

    def fetch_raw_for_scope(self, market: str, profile: str) -> list[dict[str, Any]]:
        _require_experimental_scrapers_enabled()
        if self.credit_guard is not None:
            capped_items = self.credit_guard.validate_max_items(
                self.max_items, allow_large_scrape=self.allow_large_scrape
            )
        else:
            if self.max_items <= 0 or (self.max_items > 50 and not self.allow_large_scrape):
                raise ValueError(f"Invalid max_items={self.max_items}")
            capped_items = self.max_items

        def _invoke(cap: Decimal, timeout_secs: int, memory_mbytes: int) -> dict[str, Any]:
            result = self.client.actor(self.ACTOR_ID).call(
                run_input={
                    "profiles": [profile],
                    "excludePinnedPosts": True,
                    "oldestPostDateUnified": self.oldest_post_date,
                    "resultsPerPage": capped_items,
                    "shouldDownloadVideos": False,
                    "shouldDownloadSlideshowImages": False,
                },
                max_items=capped_items,
                max_total_charge_usd=cap,
                run_timeout=dt.timedelta(seconds=timeout_secs),
                memory_mbytes=memory_mbytes,
            )
            dataset_id = _get_dataset_id(result)
            items: list[dict[str, Any]] = []
            if dataset_id:
                items = list(self.client.dataset(dataset_id).iterate_items())
            elif isinstance(result, dict) and isinstance(result.get("items"), list):
                items = list(result["items"])
            run_status = str(_extract_attr_or_key(result, "status") or "").upper()
            if run_status in {"TIMED-OUT", "FAILED", "ABORTED"} and not items:
                raise RuntimeError(
                    f"Apify actor {self.ACTOR_ID} ended with status={run_status} and 0 items"
                )
            return {"run": result, "items": items}

        if self.credit_guard is not None:
            res = self.credit_guard.reserve_and_call(
                self.ACTOR_ID,
                f"{market}_{profile}",
                _invoke,
                per_call_cap_usd=self.per_call_cap_usd,
            )
        else:
            res = _invoke(Decimal(str(self.per_call_cap_usd or 0.25)), self.timeout_secs, self.memory_mbytes)
        return list(res.get("items", []))

    def fetch_data(self) -> list[dict]:
        data_points = []
        for market, profile in self.profiles.items():
            logger.info(f"Checking Apify: TikTok Profile Scraper for {market} ({profile})...")
            for item in self.fetch_raw_for_scope(market, profile):
                video_id = item.get("id")
                link = item.get("webVideoUrl")
                text = item.get("text")

                if not (video_id or link or text):
                    continue

                extracted_media = {}
                video_meta = item.get("videoMeta", {})
                if isinstance(video_meta, dict) and video_meta.get("coverUrl"):
                    extracted_media["thumbnail"] = video_meta.get("coverUrl")

                dp = {
                    "source": "TikTok",
                    "market": market,
                    "id": video_id,
                    "link": link,
                    "media": extracted_media,
                    "published": item.get("createTimeISO"),
                    "text": text,
                }
                if self.brand_label:
                    dp["brand"] = self.brand_label
                data_points.append(dp)
        return data_points


class ApifyYouTubeSource(ApifyBaseSource):
    """Scrapes YouTube channels via Apify actor 'streamers/youtube-channel-scraper'."""

    def __init__(
        self,
        token: str,
        channels: dict[str, str] | list[str],
        oldest_post_date: str = "1 day",
        brand_label: str | None = None,
    ):
        super().__init__(token=token, brand_label=brand_label)
        self.oldest_post_date = oldest_post_date

        if isinstance(channels, list):
            self.channels = {f"Market_{i + 1}": c for i, c in enumerate(channels)}
        else:
            self.channels = channels

    def fetch_data(self) -> list[dict]:
        data_points = []
        for market, channel in self.channels.items():
            logger.info(f"Checking Apify: YouTube Scrapers for {market} ({channel})...")
            try:
                result = self.client.actor("streamers/youtube-scraper").call(
                    run_input={
                        "startUrls": [{"url": channel}],
                        "oldestPostDate": self.oldest_post_date,
                        "lengthFilter": "under4",
                        "maxResults": 10,
                    }
                )
                dataset_id = _get_dataset_id(result)
                if not dataset_id:
                    logger.warning(f"No dataset_id returned from YouTube scraper for {market}.")
                    continue
                for item in self.client.dataset(dataset_id).iterate_items():
                    item_type = item.get("type")
                    if item_type and item_type != "video":
                        continue

                    video_id = item.get("id")
                    video_url = item.get("url")
                    title = item.get("title")
                    text = item.get("text")

                    if not (video_id or title):
                        continue

                    extracted_media = {}
                    if item.get("thumbnailUrl"):
                        extracted_media["thumbnail"] = item.get("thumbnailUrl")

                    dp = {
                        "source": "YouTube",
                        "market": market,
                        "id": video_id,
                        "link": video_url,
                        "media": extracted_media,
                        "published": item.get("date"),
                        "title": title,
                        "text": text,
                    }
                    if self.brand_label:
                        dp["brand"] = self.brand_label
                    data_points.append(dp)
            except Exception as e:
                logger.warning(f"Failed to scrape YouTube for {market}: {e}")
        return data_points
