"""Live/cache-first EU Automotive (DE/FR/GB) paid social & Google Trends Bronze ingestion.

Safe default is `--dry-run`. Live multi-brand execution requires `--execute-live`
after `--pilot` has created `<lakehouse>/bronze/raw_cache/_pilot_verified.json`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import logging
import os
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.parquet as pq
import requests
from dotenv import load_dotenv
from intel_core.media import compute_phash_hex, infer_aspect_ratio
from intel_core.schemas import records_to_arrow
from PIL import Image, ImageDraw

from social_intel_sources.apify import ApifyCreditGuard, ApifyMetaAdLibrarySource, ApifyTikTokSource
from social_intel_sources.google_trends import GoogleTrendsOutcomeSource

logger = logging.getLogger(__name__)

BRANDS = ["BMW", "Mercedes-Benz", "Audi", "Porsche"]
COUNTRIES = ["DE", "FR", "GB"]
TIKTOK_PROFILES = {
    "BMW": "https://www.tiktok.com/@bmw",
    "Mercedes-Benz": "https://www.tiktok.com/@mercedesbenz",
    "Audi": "https://www.tiktok.com/@audi",
    "Porsche": "https://www.tiktok.com/@porsche",
}
TRENDS_KEYWORDS = ["BMW", "Mercedes-Benz", "Audi", "Porsche"]


def _slug(name: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "_" for ch in name).strip("_")


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False, engine="pyarrow")
    os.replace(tmp, path)


def _merge_asset_context(context_path: Path, updates: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    existing: dict[str, dict[str, Any]] = {}
    if context_path.exists():
        try:
            loaded = json.loads(context_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}
    merged = {**existing, **updates}
    _atomic_write_json(context_path, merged)
    return merged


def _render_fallback_card(
    target_path: Path,
    *,
    asset_id: str,
    brand: str,
    ad_copy: str,
    aspect_ratio: str = "4:5",
) -> str:
    palette = {
        "BMW": (22, 88, 168),
        "Mercedes-Benz": (46, 56, 72),
        "Audi": (153, 27, 45),
        "Porsche": (132, 98, 28),
    }.get(brand, (51, 65, 85))
    w, h = (480, 270) if aspect_ratio == "16:9" else ((320, 568) if aspect_ratio == "9:16" else (360, 450))
    img = Image.new("RGB", (w, h), color=palette)
    draw = ImageDraw.Draw(img)
    draw.rectangle([12, 12, w - 12, h - 12], outline=(226, 232, 240), width=2)
    lines = [
        f"BRAND: {brand}",
        f"ASSET: {asset_id[:16]}...",
        "",
        *textwrap.wrap((ad_copy or "Text-only / Fallback Creative Card")[:200], width=32)[:8],
    ]
    y = 28
    for line in lines:
        draw.text((24, y), line, fill=(248, 250, 252))
        y += 26
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_path.with_suffix(".jpg.tmp")
    img.save(tmp, format="JPEG", quality=88)
    os.replace(tmp, target_path)
    return aspect_ratio


def stage_thumbnail(
    asset_id: str,
    thumbnail_url: str | None,
    media_dir: Path,
    *,
    brand: str,
    ad_copy: str = "",
    default_aspect_ratio: str = "4:5",
    allow_network: bool = True,
    refresh: bool = False,
    existing_context: dict[str, Any] | None = None,
    http_get: Callable[..., Any] | None = None,
) -> tuple[str, str, str | None, bool]:
    """Stages thumbnail atomically to `<media_dir>/<asset_id>.jpg` with conditional pHash."""
    media_dir.mkdir(parents=True, exist_ok=True)
    rel_uri = f"media/{asset_id}.jpg"
    dest = media_dir / f"{asset_id}.jpg"

    if dest.exists() and not refresh:
        try:
            with Image.open(dest) as im:
                w, h = im.size
                ar = infer_aspect_ratio(w, h)
                is_fallback = bool((existing_context or {}).get("is_fallback_card", False))
                phash = None if is_fallback else compute_phash_hex(im)
                return rel_uri, ar, phash, is_fallback
        except Exception:
            pass

    if thumbnail_url and allow_network:
        getter = http_get or requests.get
        try:
            resp = getter(thumbnail_url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            status_code = getattr(resp, "status_code", 200)
            if status_code >= 400:
                raise RuntimeError(f"HTTP {status_code}")
            content = getattr(resp, "content", b"")
            with Image.open(io.BytesIO(content)) as raw_im:
                rgb = raw_im.convert("RGB")
                rgb.thumbnail((640, 640), Image.Resampling.LANCZOS)
                w, h = rgb.size
                ar = infer_aspect_ratio(w, h)
                phash = compute_phash_hex(rgb)
                tmp = dest.with_suffix(".jpg.tmp")
                rgb.save(tmp, format="JPEG", quality=88)
                os.replace(tmp, dest)
            return rel_uri, ar, phash, False
        except Exception as exc:
            logger.debug("Thumbnail download failed for %s (%s); rendering fallback card.", asset_id, exc)

    ar = _render_fallback_card(
        dest,
        asset_id=asset_id,
        brand=brand,
        ad_copy=ad_copy,
        aspect_ratio=default_aspect_ratio,
    )
    return rel_uri, ar, None, True


def _load_or_fetch_meta_scope(
    *,
    brand: str,
    country_iso: str,
    raw_cache_dir: Path,
    source: ApifyMetaAdLibrarySource | None,
    refresh_cache: bool,
    allow_live_fetch: bool,
) -> list[dict[str, Any]]:
    cache_file = raw_cache_dir / f"meta_{_slug(brand)}_{country_iso}.json"
    if cache_file.exists() and not refresh_cache:
        return list(json.loads(cache_file.read_text(encoding="utf-8")))
    if not allow_live_fetch or source is None:
        return []
    raw_items = source.fetch_raw_for_scope(brand, country_iso)
    if raw_items:
        _atomic_write_json(cache_file, raw_items)
    return raw_items


def _load_or_fetch_tiktok_scope(
    *,
    brand: str,
    profile_url: str,
    raw_cache_dir: Path,
    source: ApifyTikTokSource | None,
    refresh_cache: bool,
    allow_live_fetch: bool,
) -> list[dict[str, Any]]:
    cache_file = raw_cache_dir / f"tiktok_{_slug(brand)}.json"
    if cache_file.exists() and not refresh_cache:
        return list(json.loads(cache_file.read_text(encoding="utf-8")))
    if not allow_live_fetch or source is None:
        return []
    raw_items = source.fetch_raw_for_scope("EU", profile_url)
    if raw_items:
        _atomic_write_json(cache_file, raw_items)
    return raw_items


def run_ingestion(
    *,
    lakehouse_dir: str | Path,
    mode: str = "dry-run",
    refresh_cache: bool = False,
    allow_large_scrape: bool = False,
    max_budget_usd: float = 2.00,
    max_meta_items: int = 12,
    max_tiktok_items: int = 8,
    trends_csv_dir: str | Path | None = None,
    apify_client: Any | None = None,
    http_get: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Runs EU Auto ingestion in `dry-run`, `pilot`, or `execute-live` mode."""
    root = Path(lakehouse_dir).resolve()
    bronze_dir = root / "bronze"
    raw_cache_dir = bronze_dir / "raw_cache"
    media_dir = root / "media"
    ledger_path = root / "apify_ledger.csv"
    pilot_marker = raw_cache_dir / "_pilot_verified.json"
    context_path = bronze_dir / "asset_context.json"

    if mode not in {"dry-run", "pilot", "execute-live"}:
        raise ValueError(f"Unsupported mode: {mode!r}")

    target_brands = ["BMW"] if mode == "pilot" else list(BRANDS)
    target_countries = ["DE"] if mode == "pilot" else list(COUNTRIES)

    if mode == "dry-run":
        cached_meta = [
            f"{b}_{c}"
            for b in BRANDS
            for c in COUNTRIES
            if (raw_cache_dir / f"meta_{_slug(b)}_{c}.json").exists()
        ]
        cached_trends = [
            c for c in COUNTRIES if (raw_cache_dir / f"trends_{c}.json").exists()
        ]
        return {
            "status": "DRY_RUN",
            "lakehouse_dir": str(root),
            "pilot_verified": pilot_marker.exists(),
            "cached_meta_scopes": cached_meta,
            "cached_trends_countries": cached_trends,
            "max_budget_usd": max_budget_usd,
            "estimated_live_apify_calls": (len(BRANDS) * len(COUNTRIES)) + len(BRANDS),
        }

    if mode == "execute-live" and not pilot_marker.exists():
        raise RuntimeError(
            f"Live multi-brand execution blocked: missing pilot verification marker {pilot_marker}. "
            "Run `--pilot` first to verify schema, reach, and media staging within $0.08."
        )

    apify_token = os.environ.get("APIFY_TOKEN", "").strip()
    allow_live_apify = bool(apify_token or apify_client is not None)
    if mode == "pilot" and not allow_live_apify and not (raw_cache_dir / "meta_bmw_DE.json").exists():
        raise ValueError(
            "APIFY_TOKEN is required for live --pilot execution when "
            f"{raw_cache_dir / 'meta_bmw_DE.json'} is absent."
        )
    guard = ApifyCreditGuard(
        ledger_path=ledger_path,
        max_total_usd=max_budget_usd,
        default_per_call_cap_usd=0.08 if mode == "pilot" else 0.14,
        max_items_cap=25,
        timeout_secs=300,
        memory_mbytes=1024,
    )

    meta_items_limit = 5 if mode == "pilot" else max_meta_items
    meta_cap = 0.08 if mode == "pilot" else 0.12
    meta_source: ApifyMetaAdLibrarySource | None = None
    if apify_token or apify_client is not None:
        meta_source = ApifyMetaAdLibrarySource(
            token=apify_token or "injected-client",
            search_terms=target_brands,
            countries=target_countries,
            max_items=meta_items_limit,
            credit_guard=guard,
            per_call_cap_usd=meta_cap,
            allow_large_scrape=allow_large_scrape,
            client=apify_client,
        )
    else:
        # Offline helper for normalizing cached Meta raw JSON without a live token
        meta_source = ApifyMetaAdLibrarySource(
            token="offline-cache-only",
            search_terms=target_brands,
            countries=target_countries,
            max_items=meta_items_limit,
            client=object(),
        )

    existing_ctx: dict[str, dict[str, Any]] = {}
    if context_path.exists():
        try:
            existing_ctx = json.loads(context_path.read_text(encoding="utf-8"))
        except Exception:
            existing_ctx = {}

    normalized_rows: list[dict[str, Any]] = []
    ctx_updates: dict[str, dict[str, Any]] = {}

    for brand in target_brands:
        for iso in target_countries:
            raw_ads = _load_or_fetch_meta_scope(
                brand=brand,
                country_iso=iso,
                raw_cache_dir=raw_cache_dir,
                source=meta_source if allow_live_apify else None,
                refresh_cache=refresh_cache,
                allow_live_fetch=allow_live_apify,
            )
            for raw_ad in raw_ads:
                rows = meta_source.normalize_record(raw_ad, query_term=brand, country_iso=iso)
                for row in rows:
                    aid = str(row["asset_id"])
                    thumb_url = row.pop("thumbnail_url", None)
                    platform_url = str(row.pop("platform_url", row["media_uri"]))
                    ad_copy = str(row.pop("ad_copy", ""))
                    page_name = str(row.pop("page_name", brand))

                    rel_uri, ar, phash, is_fallback = stage_thumbnail(
                        aid,
                        thumb_url,
                        media_dir,
                        brand=str(row["brand_raw"]),
                        ad_copy=ad_copy,
                        default_aspect_ratio="4:5",
                        allow_network=True,
                        refresh=refresh_cache and aid not in ctx_updates,
                        existing_context=ctx_updates.get(aid) or existing_ctx.get(aid),
                        http_get=http_get,
                    )
                    row["media_uri"] = rel_uri
                    row["aspect_ratio"] = ar
                    row["phash"] = phash
                    if is_fallback and row["media_type"] == "image":
                        row["media_type"] = "image"
                    normalized_rows.append(row)
                    ctx_updates[aid] = {
                        "ad_copy": ad_copy,
                        "channel_group": "meta_paid",
                        "platform_url": platform_url,
                        "page_name": page_name,
                        "is_fallback_card": is_fallback,
                    }

    if mode == "execute-live":
        tt_source: ApifyTikTokSource | None = None
        if allow_live_apify:
            tt_source = ApifyTikTokSource(
                token=apify_token or "injected-client",
                profiles=TIKTOK_PROFILES,
                oldest_post_date="180 days",
                max_items=max_tiktok_items,
                credit_guard=guard,
                per_call_cap_usd=0.08,
                allow_large_scrape=allow_large_scrape,
                client=apify_client,
            )
        else:
            tt_source = ApifyTikTokSource(
                token="offline-cache-only",
                profiles=TIKTOK_PROFILES,
                max_items=max_tiktok_items,
                client=object(),
            )
        for brand in target_brands:
            profile_url = TIKTOK_PROFILES[brand]
            raw_tt = _load_or_fetch_tiktok_scope(
                brand=brand,
                profile_url=profile_url,
                raw_cache_dir=raw_cache_dir,
                source=tt_source if allow_live_apify else None,
                refresh_cache=refresh_cache,
                allow_live_fetch=allow_live_apify,
            )
            for item in raw_tt:
                for iso in target_countries:
                    row = tt_source.normalize_record(item, brand_id=brand, country_iso=iso)
                    if row is None:
                        continue
                    aid = str(row["asset_id"])
                    thumb_url = row.pop("thumbnail_url", None)
                    platform_url = str(row.pop("platform_url", row["media_uri"]))
                    ad_copy = str(row.pop("ad_copy", ""))
                    page_name = str(row.pop("page_name", brand))
                    rel_uri, ar, phash, is_fallback = stage_thumbnail(
                        aid,
                        thumb_url,
                        media_dir,
                        brand=brand,
                        ad_copy=ad_copy,
                        default_aspect_ratio="9:16",
                        allow_network=True,
                        refresh=refresh_cache and aid not in ctx_updates,
                        existing_context=ctx_updates.get(aid) or existing_ctx.get(aid),
                        http_get=http_get,
                    )
                    row["media_uri"] = rel_uri
                    row["aspect_ratio"] = ar
                    row["phash"] = phash
                    normalized_rows.append(row)
                    ctx_updates[aid] = {
                        "ad_copy": ad_copy,
                        "channel_group": "tiktok_paid",
                        "platform_url": platform_url,
                        "page_name": page_name,
                        "is_fallback_card": is_fallback,
                    }

    # Google Trends outcomes per target country
    outcomes_rows: list[dict[str, Any]] = []
    for iso in target_countries:
        trends_cache = raw_cache_dir / f"trends_{iso}.json"
        csv_candidate = Path(trends_csv_dir) / f"trends_{iso}.csv" if trends_csv_dir else None
        trends_src = GoogleTrendsOutcomeSource(
            keywords=TRENDS_KEYWORDS,
            country=iso,
            timeframe="today 12-m",
            cache_path=trends_cache,
            csv_path=csv_candidate,
            apify_token=apify_token or None,
            apify_credit_guard=guard if allow_live_apify else None,
            apify_client=apify_client,
            refresh_cache=refresh_cache,
        )
        outcomes_rows.extend(trends_src.fetch_data())

    # Atomic Parquet & asset_context.json outputs
    paid_parquet_path = raw_cache_dir / "paid_occurrences.parquet"
    if normalized_rows:
        paid_df = pd.DataFrame(normalized_rows)
        paid_df = paid_df.sort_values("snapshot_ts", ascending=False).drop_duplicates(
            subset=["occurrence_id"]
        ).reset_index(drop=True)
    else:
        paid_df = pd.DataFrame(
            columns=[
                "occurrence_id",
                "event_date",
                "country_raw",
                "brand_raw",
                "candidate_brand_ids",
                "asset_id",
                "phash",
                "media_type",
                "media_uri",
                "aspect_ratio",
                "duration_sec",
                "source_connector",
                "channel_group",
                "publisher_name",
                "campaign_id",
                "raw_impressions",
                "raw_reach_est",
                "raw_eu_total_reach",
                "snapshot_ts",
                "is_weekly_interpolated",
                "raw_spend_local",
                "currency",
                "is_spend_modeled",
            ]
        )
    _atomic_write_parquet(paid_df, paid_parquet_path)

    outcomes_path = bronze_dir / "business_outcomes.parquet"
    outcomes_tbl = records_to_arrow("fct_business_outcomes_weekly", outcomes_rows)
    outcomes_tmp = outcomes_path.with_suffix(".parquet.tmp")
    outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(outcomes_tbl, outcomes_tmp)
    os.replace(outcomes_tmp, outcomes_path)

    _merge_asset_context(context_path, ctx_updates)

    if mode == "pilot":
        if paid_df.empty:
            raise RuntimeError("Pilot fetched 0 Meta ads; refusing to write _pilot_verified.json.")
        _atomic_write_json(
            pilot_marker,
            {
                "verified_at_utc": dt.datetime.now(dt.UTC).isoformat(),
                "mode": "pilot",
                "paid_rows": int(len(paid_df)),
                "unique_assets": int(paid_df["asset_id"].nunique()) if not paid_df.empty else 0,
                "outcomes_rows": int(len(outcomes_rows)),
                "apify_committed_usd": float(guard.committed_usd()),
                "sample_occurrence": paid_df.head(1).to_dict(orient="records"),
            },
        )

    return {
        "status": "SUCCESS",
        "mode": mode,
        "lakehouse_dir": str(root),
        "paid_occurrences_path": str(paid_parquet_path),
        "paid_rows": int(len(paid_df)),
        "unique_assets": int(paid_df["asset_id"].nunique()) if not paid_df.empty else 0,
        "outcomes_path": str(outcomes_path),
        "outcomes_rows": int(len(outcomes_rows)),
        "apify_committed_usd": float(guard.committed_usd()),
        "pilot_marker": str(pilot_marker),
    }


def _load_env_defaults() -> None:
    workspace_root = Path(__file__).resolve().parents[2]
    repo_root = Path(__file__).resolve().parents[1]
    for candidate in (workspace_root / ".env", repo_root / ".env"):
        if candidate.exists():
            load_dotenv(dotenv_path=candidate, override=False)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    _load_env_defaults()
    parser = argparse.ArgumentParser(description="Real EU Auto Bronze ingestion with ApifyCreditGuard")
    parser.add_argument(
        "--lakehouse-dir",
        default=str(Path(__file__).resolve().parents[2] / "data" / "real_eu_auto_lakehouse"),
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview scope and cache without network calls (default)")
    parser.add_argument("--pilot", action="store_true", help="Run 5-ad BMW DE pilot ($0.08 max) + Trends DE")
    parser.add_argument("--execute-live", action="store_true", help="Run full DE/FR/GB ingestion (requires --pilot marker)")
    parser.add_argument("--refresh-cache", action="store_true", help="Bypass raw_cache JSONs and re-fetch")
    parser.add_argument("--allow-large-scrape", action="store_true")
    parser.add_argument("--max-budget-usd", type=float, default=2.00)
    parser.add_argument("--max-meta-items", type=int, default=12)
    parser.add_argument("--max-tiktok-items", type=int, default=8)
    parser.add_argument("--trends-csv-dir", default=None)
    args = parser.parse_args()

    mode = "dry-run"
    if args.pilot:
        mode = "pilot"
    elif args.execute_live:
        mode = "execute-live"
    elif args.dry_run:
        mode = "dry-run"

    res = run_ingestion(
        lakehouse_dir=args.lakehouse_dir,
        mode=mode,
        refresh_cache=args.refresh_cache,
        allow_large_scrape=args.allow_large_scrape,
        max_budget_usd=args.max_budget_usd,
        max_meta_items=args.max_meta_items,
        max_tiktok_items=args.max_tiktok_items,
        trends_csv_dir=args.trends_csv_dir,
    )
    print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
    main()
