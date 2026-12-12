"""Tests for ApifyCreditGuard, ApifyMetaAdLibrarySource, ApifyTikTokSource, GoogleTrends fallbacks, and real EU Auto ingestion."""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from intel_core.schemas import compute_asset_id, validate_records
from PIL import Image

from scripts.ingest_real_eu_auto import run_ingestion, stage_thumbnail
from social_intel_sources.apify import (
    ApifyBudgetExceededError,
    ApifyCreditGuard,
    ApifyMetaAdLibrarySource,
    ApifyTikTokSource,
)
from social_intel_sources.google_trends import GoogleTrendsOutcomeSource


class _FakeDataset:
    def __init__(self, items: list[dict[str, Any]]):
        self._items = items

    def iterate_items(self) -> list[dict[str, Any]]:
        return list(self._items)


class _FakeActor:
    def __init__(self, actor_id: str, items: list[dict[str, Any]], usage_usd: float = 0.04):
        self.actor_id = actor_id
        self._items = items
        self._usage_usd = usage_usd
        self.calls: list[dict[str, Any]] = []

    def call(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {
            "id": f"run_{self.actor_id.replace('/', '_')}_{len(self.calls)}",
            "defaultDatasetId": f"ds_{len(self.calls)}",
            "usageTotalUsd": self._usage_usd,
        }


class _FakeApifyClient:
    def __init__(self, actor_items: dict[str, list[dict[str, Any]]], usage_usd: float = 0.04):
        self.actor_items = actor_items
        self.usage_usd = usage_usd
        self.actors: dict[str, _FakeActor] = {}
        self.call_count = 0

    def actor(self, actor_id: str) -> _FakeActor:
        if actor_id not in self.actors:
            self.actors[actor_id] = _FakeActor(
                actor_id, self.actor_items.get(actor_id, []), usage_usd=self.usage_usd
            )
        self.call_count += 1
        return self.actors[actor_id]

    def dataset(self, dataset_id: str) -> _FakeDataset:
        for act in self.actors.values():
            if act._items:
                return _FakeDataset(act._items)
        return _FakeDataset([])


def test_apify_credit_guard_pre_reserve_reconcile_and_abort(tmp_path: Path) -> None:
    ledger = tmp_path / "apify_ledger.csv"
    guard = ApifyCreditGuard(ledger_path=ledger, max_total_usd=2.00, default_per_call_cap_usd=0.25)

    seen_pending_during_call: list[str] = []

    def _ok_call(cap: Decimal, timeout_secs: int, memory_mbytes: int) -> dict[str, Any]:
        assert cap == Decimal("0.25")
        assert timeout_secs == 120
        assert memory_mbytes == 512
        with ledger.open("r", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        seen_pending_during_call.append(rows[-1]["status"])
        return {"id": "run_1", "usageTotalUsd": 0.045, "items": [{"a": 1}, {"a": 2}]}

    guard.reserve_and_call("apify/facebook-ads-scraper", "BMW_DE", _ok_call)
    assert seen_pending_during_call == ["PENDING"]
    assert guard.committed_usd() == Decimal("0.045000")

    def _boom_call(cap: Decimal, timeout_secs: int, memory_mbytes: int) -> dict[str, Any]:
        raise RuntimeError("network timeout")

    with pytest.raises(RuntimeError, match="network timeout"):
        guard.reserve_and_call("apify/facebook-ads-scraper", "Audi_DE", _boom_call, per_call_cap_usd=0.20)
    assert guard.committed_usd() == Decimal("0.245000")

    # Seed ledger at $1.90 RESERVED and verify $0.25 cap raises BEFORE call_fn
    with ledger.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "timestamp_utc",
                "actor_id",
                "scope_key",
                "status",
                "reserved_usd",
                "actual_usd",
                "items_fetched",
                "run_id",
            ],
        )
        writer.writeheader()
        writer.writerow(
            {
                "timestamp_utc": "2026-12-11T00:00:00+00:00",
                "actor_id": "apify/facebook-ads-scraper",
                "scope_key": "seed",
                "status": "RESERVED",
                "reserved_usd": "1.90",
                "actual_usd": "",
                "items_fetched": "0",
                "run_id": "",
            }
        )

    called = False

    def _never_called(cap: Decimal, timeout_secs: int, memory_mbytes: int) -> dict[str, Any]:
        nonlocal called
        called = True
        return {}

    with pytest.raises(ApifyBudgetExceededError):
        guard.reserve_and_call("apify/facebook-ads-scraper", "Porsche_DE", _never_called, per_call_cap_usd=0.25)
    assert called is False

    with pytest.raises(ValueError, match="exceeds safety cap 50"):
        guard.validate_max_items(55, allow_large_scrape=False)
    assert guard.validate_max_items(55, allow_large_scrape=True) == 55


def test_apify_meta_ad_library_normalization_permalink_and_spend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ENABLE_EXPERIMENTAL_SCRAPERS", "true")
    raw_ad = {
        "adArchiveID": "9988776655",
        "pageName": "BMW Deutschland",
        "startDateFormatted": "2026-11-02",
        "endDateFormatted": "2026-11-03",
        "aaa_info": {"eu_total_reach": 100000},
        "snapshot": {
            "body": {"text": "Neue Klasse BMW iX3: 800V Schnellladen."},
            "images": [
                {"resized_image_url": "https://scontent.fbcdn.net/v/t39.30808-6/ad.jpg?oe=675ABC"}
            ],
        },
        "publisherPlatform": ["instagram"],
    }

    fake_client = _FakeApifyClient({"apify/facebook-ads-scraper": [raw_ad]}, usage_usd=0.05)
    guard = ApifyCreditGuard(ledger_path=tmp_path / "apify_ledger.csv")
    src = ApifyMetaAdLibrarySource(
        token="dummy",
        search_terms=["BMW"],
        countries=["DE"],
        max_items=5,
        credit_guard=guard,
        client=fake_client,
    )
    rows = src.fetch_data()
    assert len(rows) == 1
    row = rows[0]
    expected_permalink = "https://www.facebook.com/ads/library/?id=9988776655"
    assert row["asset_id"] == compute_asset_id(expected_permalink)
    assert row["brand_raw"] == "BMW"
    assert row["source_connector"] == "meta_ad_lib_eu"
    assert row["channel_group"] == "meta_paid"
    assert row["raw_reach_est"] == 100000
    assert row["raw_impressions"] == round(100000 * 1.35)
    assert row["raw_spend_local"] == round((row["raw_impressions"] / 1000.0) * 8.5, 2)
    assert row["is_spend_modeled"] is True
    assert row["is_weekly_interpolated"] is False


def test_apify_tiktok_source_hardening_and_permalink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    raw_tt = {
        "id": "7412345678901234567",
        "text": "Porsche Taycan Turbo GT track clip #porsche",
        "createTimeISO": "2026-11-10T10:00:00Z",
        "playCount": 42000,
        "authorMeta": {"name": "porsche"},
        "videoMeta": {
            "duration": 22,
            "coverUrl": "https://p16-sign.tiktokcdn.com/obj/cover.jpg?x-expires=1735000000",
        },
    }
    fake_client = _FakeApifyClient({"clockworks/tiktok-profile-scraper": [raw_tt]}, usage_usd=0.03)
    guard = ApifyCreditGuard(ledger_path=tmp_path / "apify_ledger.csv")
    src = ApifyTikTokSource(
        token="dummy",
        profiles={"Porsche": "https://www.tiktok.com/@porsche"},
        max_items=8,
        credit_guard=guard,
        client=fake_client,
    )
    monkeypatch.delenv("ENABLE_EXPERIMENTAL_SCRAPERS", raising=False)
    with pytest.raises(RuntimeError, match="ENABLE_EXPERIMENTAL_SCRAPERS"):
        src.fetch_data()

    monkeypatch.setenv("ENABLE_EXPERIMENTAL_SCRAPERS", "true")
    fetched = src.fetch_data()
    assert len(fetched) == 1
    call_kwargs = fake_client.actors["clockworks/tiktok-profile-scraper"].calls[0]
    assert call_kwargs["run_input"]["shouldDownloadVideos"] is False
    assert call_kwargs["run_input"]["shouldDownloadSlideshowImages"] is False
    assert call_kwargs["run_timeout"] == dt.timedelta(seconds=120)
    assert call_kwargs["memory_mbytes"] == 512

    norm = src.normalize_record(raw_tt, brand_id="Porsche", country_iso="DE")
    assert norm["asset_id"] == compute_asset_id("https://www.tiktok.com/@porsche/video/7412345678901234567")
    assert norm["source_connector"] == "tiktok_cc"
    assert norm["channel_group"] == "tiktok_paid"
    assert norm["is_spend_modeled"] is True


def test_stage_thumbnail_403_fallback_and_valid_jpeg_phash(tmp_path: Path) -> None:
    media_dir = tmp_path / "media"

    class _Resp403:
        status_code = 403
        content = b""

    rel_fb, ar_fb, phash_fb, is_fb = stage_thumbnail(
        "asset_403",
        "https://scontent.fbcdn.net/expired.jpg?oe=123",
        media_dir,
        brand="BMW",
        ad_copy="BMW 800V range ad",
        http_get=lambda *args, **kwargs: _Resp403(),
    )
    assert rel_fb == "media/asset_403.jpg"
    assert (media_dir / "asset_403.jpg").exists()
    assert phash_fb is None
    assert is_fb is True

    buf = io.BytesIO()
    Image.new("RGB", (1200, 960), color=(20, 90, 180)).save(buf, format="JPEG")

    class _Resp200:
        status_code = 200
        content = buf.getvalue()

    rel_ok, ar_ok, phash_ok, is_fb_ok = stage_thumbnail(
        "asset_200",
        "https://cdn.example.com/ok.jpg",
        media_dir,
        brand="BMW",
        http_get=lambda *args, **kwargs: _Resp200(),
    )
    assert rel_ok == "media/asset_200.jpg"
    assert phash_ok is not None and len(phash_ok) == 16
    assert is_fb_ok is False
    with Image.open(media_dir / "asset_200.jpg") as im:
        assert max(im.size) <= 640


def test_google_trends_cache_csv_and_macro_seasonality(tmp_path: Path) -> None:
    csv_path = tmp_path / "trends_DE.csv"
    csv_path.write_text(
        "Category: All categories\n\n"
        "Week,BMW: (Germany),Porsche: (Germany)\n"
        "2026-01-04,74,52\n"
        "2026-01-11,81,<1\n",
        encoding="utf-8",
    )
    cache_path = tmp_path / "trends_DE.json"
    src = GoogleTrendsOutcomeSource(
        keywords=["BMW", "Porsche"],
        country="DE",
        cache_path=cache_path,
        csv_path=csv_path,
    )
    rows = src.fetch_data()
    assert len(rows) == 4
    assert cache_path.exists()
    validate_records("fct_business_outcomes_weekly", rows)

    first_wk = rows[0]["week_start"]
    iso_wk = first_wk.isocalendar()[1]
    assert rows[0]["macro_seasonality"] == round(math.sin(2.0 * math.pi * iso_wk / 52.0), 6)
    porsche_low = [r for r in rows if r["brand_id"] == "Porsche"][1]
    assert porsche_low["outcome_value"] == 0.5

    # Cache-first read works even after CSV is deleted
    csv_path.unlink()
    cached_rows = GoogleTrendsOutcomeSource(
        keywords=["BMW", "Porsche"],
        country="DE",
        cache_path=cache_path,
    ).fetch_data()
    assert len(cached_rows) == 4


def test_ingest_real_eu_auto_dry_run_pilot_gate_and_cache_idempotency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ENABLE_EXPERIMENTAL_SCRAPERS", "true")
    lh = tmp_path / "real_eu_auto"

    dry = run_ingestion(lakehouse_dir=lh, mode="dry-run")
    assert dry["status"] == "DRY_RUN"
    assert not (lh / "apify_ledger.csv").exists()

    with pytest.raises(RuntimeError, match="missing pilot verification marker"):
        run_ingestion(lakehouse_dir=lh, mode="execute-live")

    raw_cache = lh / "bronze" / "raw_cache"
    raw_cache.mkdir(parents=True, exist_ok=True)
    # Pre-populate trends cache for DE so pilot needs 0 live pytrends calls
    (raw_cache / "trends_DE.json").write_text(
        json.dumps(
            {
                "records": [
                    {"date": "2026-10-05", "BMW": 70, "Mercedes-Benz": 60, "Audi": 55, "Porsche": 45},
                    {"date": "2026-10-12", "BMW": 74, "Mercedes-Benz": 62, "Audi": 58, "Porsche": 48},
                ]
            }
        ),
        encoding="utf-8",
    )

    sample_meta_ad = {
        "adArchiveID": "111222333",
        "pageName": "BMW",
        "startDateFormatted": "2026-10-05",
        "endDateFormatted": "2026-10-12",
        "aaa_info": {"eu_total_reach": 50000},
        "snapshot": {"body": {"text": "BMW iX3 test"}, "images": []},
    }
    fake_client = _FakeApifyClient({"apify/facebook-ads-scraper": [sample_meta_ad]}, usage_usd=0.04)

    pilot_res = run_ingestion(
        lakehouse_dir=lh,
        mode="pilot",
        apify_client=fake_client,
    )
    assert pilot_res["status"] == "SUCCESS"
    assert (raw_cache / "_pilot_verified.json").exists()
    assert pilot_res["paid_rows"] == 2
    assert fake_client.call_count == 1

    # Cache-hit re-run incurs 0 additional Apify calls and 0 duplicates
    # Populate remaining cached JSONs so execute-live reads purely from raw_cache
    for b in ("BMW", "Mercedes-Benz", "Audi", "Porsche"):
        for c in ("DE", "FR", "GB"):
            p = raw_cache / f"meta_{b.lower().replace('-', '_')}_{c}.json"
            if not p.exists():
                p.write_text("[]", encoding="utf-8")
        tp = raw_cache / f"tiktok_{b.lower().replace('-', '_')}.json"
        if not tp.exists():
            tp.write_text("[]", encoding="utf-8")
    for c in ("FR", "GB"):
        (raw_cache / f"trends_{c}.json").write_text(
            json.dumps(
                {
                    "records": [
                        {"date": "2026-10-05", "BMW": 65, "Mercedes-Benz": 58, "Audi": 52, "Porsche": 40},
                    ]
                }
            ),
            encoding="utf-8",
        )

    calls_before = fake_client.call_count
    live1 = run_ingestion(lakehouse_dir=lh, mode="execute-live", apify_client=fake_client)
    live2 = run_ingestion(lakehouse_dir=lh, mode="execute-live", apify_client=fake_client)
    assert fake_client.call_count == calls_before
    assert live1["paid_rows"] == live2["paid_rows"] == 2
    assert pd.read_parquet(live2["paid_occurrences_path"])["occurrence_id"].is_unique


def test_google_trends_timeline_coercion_and_apify_cache_persistence(tmp_path: Path) -> None:
    timeline_items = [
        {
            "interestOverTime_timelineData": [
                {"time": "1791072000", "formattedAxisTime": "2026-10-05", "value": ["<1", 42]},
                {"time": "1791676800", "formattedAxisTime": "2026-10-12", "value": [None, 55]},
            ]
        }
    ]
    fake_client = _FakeApifyClient({"apify/google-trends-scraper": timeline_items}, usage_usd=0.02)
    guard = ApifyCreditGuard(ledger_path=tmp_path / "apify_ledger.csv")
    cache_path = tmp_path / "trends_DE.json"

    src1 = GoogleTrendsOutcomeSource(
        keywords=["BMW", "Porsche"],
        country="DE",
        cache_path=cache_path,
        apify_token="dummy",
        apify_credit_guard=guard,
        apify_client=fake_client,
    )
    rows1 = src1.fetch_data()
    assert cache_path.exists()
    assert fake_client.call_count == 1
    assert any(r["brand_id"] == "BMW" and r["outcome_value"] == 0.5 for r in rows1)
    assert len(rows1) == 3  # None value skipped cleanly, <1 coerced to 0.5

    rows2 = GoogleTrendsOutcomeSource(
        keywords=["BMW", "Porsche"],
        country="DE",
        cache_path=cache_path,
        apify_token="dummy",
        apify_credit_guard=guard,
        apify_client=fake_client,
    ).fetch_data()
    assert fake_client.call_count == 1
    assert len(rows2) == 3


def test_google_trends_epoch_time_and_multi_item_merge(tmp_path: Path) -> None:
    src = GoogleTrendsOutcomeSource(keywords=["BMW", "Porsche"], country="DE")
    # 1688169600 -> 2023-07-01 UTC; must take precedence over non-ISO formattedAxisTime
    rows = src.parse_timeline_json(
        {
            "timeline_data": [
                {"time": "1688169600", "formattedAxisTime": "Jul 1, 2023", "value": [72, 45]},
            ]
        }
    )
    assert len(rows) == 2
    assert all(r["week_start"].isoformat() == "2023-06-26" for r in rows)

    multi_items = [
        {
            "searchTerm": "BMW",
            "interestOverTime_timelineData": [
                {"time": "1688169600", "formattedAxisTime": "Jul 1, 2023", "value": [80]},
            ],
        },
        {
            "searchTerm": "Porsche",
            "interestOverTime_timelineData": [
                {"time": "1688169600", "formattedAxisTime": "Jul 1, 2023", "value": [44]},
            ],
        },
    ]
    fake_client = _FakeApifyClient({"apify/google-trends-scraper": multi_items}, usage_usd=0.02)
    guard = ApifyCreditGuard(ledger_path=tmp_path / "apify_ledger.csv")
    cache_path = tmp_path / "trends_multi_DE.json"
    merged_rows = GoogleTrendsOutcomeSource(
        keywords=["BMW", "Porsche"],
        country="DE",
        cache_path=cache_path,
        apify_token="dummy",
        apify_credit_guard=guard,
        apify_client=fake_client,
    ).fetch_data()
    assert {r["brand_id"] for r in merged_rows} == {"BMW", "Porsche"}
    call_input = fake_client.actors["apify/google-trends-scraper"].calls[0]["run_input"]
    assert call_input["isMultiple"] is True
    assert call_input["searchTerms"] == ["BMW, Porsche"]


def test_meta_ad_details_nested_reach_ad_archive_id_and_run_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ENABLE_EXPERIMENTAL_SCRAPERS", "true")
    raw_ad = {
        "adArchiveId": "5544332211",
        "pageName": "BMW Deutschland",
        "startDateFormatted": "2026-11-02",
        "endDateFormatted": "2026-11-02",
        "ad_details": {"aaa_info": {"eu_total_reach": 64000}},
        "snapshot": {"body": {"text": "BMW i5 Touring"}},
    }
    fake_client = _FakeApifyClient({"apify/facebook-ads-scraper": [raw_ad]}, usage_usd=0.03)
    src = ApifyMetaAdLibrarySource(
        token="dummy",
        search_terms=["BMW"],
        countries=["DE"],
        max_items=5,
        credit_guard=ApifyCreditGuard(ledger_path=tmp_path / "apify_ledger.csv"),
        client=fake_client,
    )
    rows = src.fetch_data()
    assert len(rows) == 1
    assert rows[0]["raw_eu_total_reach"] == 64000
    assert rows[0]["asset_id"] == compute_asset_id("https://www.facebook.com/ads/library/?id=5544332211")
    run_input = fake_client.actors["apify/facebook-ads-scraper"].calls[0]["run_input"]
    assert "startUrls" in run_input
    assert run_input["resultsLimit"] == 5
    assert run_input["isDetailsPerAd"] is True


def test_pilot_refuses_empty_ads_without_writing_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ENABLE_EXPERIMENTAL_SCRAPERS", "true")
    lh = tmp_path / "real_eu_auto"
    raw_cache = lh / "bronze" / "raw_cache"
    raw_cache.mkdir(parents=True, exist_ok=True)
    (raw_cache / "trends_DE.json").write_text(
        json.dumps({"records": [{"date": "2026-10-05", "BMW": 70, "Mercedes-Benz": 60, "Audi": 55, "Porsche": 45}]}),
        encoding="utf-8",
    )
    fake_client = _FakeApifyClient({"apify/facebook-ads-scraper": []}, usage_usd=0.01)
    with pytest.raises(RuntimeError, match="Pilot fetched 0 Meta ads"):
        run_ingestion(lakehouse_dir=lh, mode="pilot", apify_client=fake_client)
    assert not (raw_cache / "_pilot_verified.json").exists()
    assert not (raw_cache / "meta_bmw_DE.json").exists()


def test_trends_timerange_mapping_and_apify_timeout_error_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ENABLE_EXPERIMENTAL_SCRAPERS", "true")
    timeline_items = [
        {
            "interestOverTime_timelineData": [
                {"time": "1791072000", "formattedAxisTime": "2026-10-05", "value": [70, 40]},
            ]
        }
    ]
    trends_client = _FakeApifyClient({"apify/google-trends-scraper": timeline_items}, usage_usd=0.01)
    guard = ApifyCreditGuard(ledger_path=tmp_path / "apify_ledger.csv")
    GoogleTrendsOutcomeSource(
        keywords=["BMW", "Porsche"],
        country="DE",
        timeframe="today 12-m",
        cache_path=tmp_path / "trends_DE.json",
        apify_token="dummy",
        apify_credit_guard=guard,
        apify_client=trends_client,
    ).fetch_data()
    trends_input = trends_client.actors["apify/google-trends-scraper"].calls[0]["run_input"]
    assert trends_input["timeRange"] == ""

    class _TimedOutActor:
        def call(self, **kwargs: Any) -> dict[str, Any]:
            return {"id": "run_to", "defaultDatasetId": "ds_to", "status": "TIMED-OUT", "usageTotalUsd": 0.0}

    class _TimedOutClient:
        def actor(self, actor_id: str) -> _TimedOutActor:
            return _TimedOutActor()

        def dataset(self, dataset_id: str) -> _FakeDataset:
            return _FakeDataset([])

    src = ApifyMetaAdLibrarySource(
        token="dummy",
        search_terms=["BMW"],
        countries=["DE"],
        max_items=5,
        credit_guard=guard,
        client=_TimedOutClient(),
    )
    with pytest.raises(RuntimeError, match="status=TIMED-OUT and 0 items"):
        src.fetch_raw_for_scope("BMW", "DE")


def test_tiktok_no_video_stub_skipped_in_normalization_and_ingestion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ENABLE_EXPERIMENTAL_SCRAPERS", "true")
    stub_item = {
        "authorMeta": {"id": "7524", "name": "audi", "video": 0},
        "input": "https://www.tiktok.com/@audi",
        "note": "Profile has no videos (or is behind a login wall)",
    }
    src = ApifyTikTokSource(token="dummy", profiles={"Audi": "https://www.tiktok.com/@audi"}, client=object())
    assert src.normalize_record(stub_item, brand_id="Audi", country_iso="DE") is None

    lh = tmp_path / "real_eu_auto"
    raw_cache = lh / "bronze" / "raw_cache"
    raw_cache.mkdir(parents=True, exist_ok=True)
    (raw_cache / "_pilot_verified.json").write_text('{"mode":"pilot"}', encoding="utf-8")
    for c in ("DE", "FR", "GB"):
        (raw_cache / f"trends_{c}.json").write_text(
            json.dumps({"records": [{"date": "2026-10-05", "BMW": 70, "Mercedes-Benz": 60, "Audi": 55, "Porsche": 45}]}),
            encoding="utf-8",
        )
        for slug in ("bmw", "mercedes_benz", "audi", "porsche"):
            (raw_cache / f"meta_{slug}_{c}.json").write_text("[]", encoding="utf-8")
    for slug in ("bmw", "mercedes_benz", "porsche"):
        (raw_cache / f"tiktok_{slug}.json").write_text("[]", encoding="utf-8")
    (raw_cache / "tiktok_audi.json").write_text(json.dumps([stub_item]), encoding="utf-8")

    fake_client = _FakeApifyClient({}, usage_usd=0.01)
    res = run_ingestion(lakehouse_dir=lh, mode="execute-live", apify_client=fake_client)
    assert res["paid_rows"] == 0
    assert fake_client.call_count == 0


def test_same_run_multi_week_fallback_preserves_null_phash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ENABLE_EXPERIMENTAL_SCRAPERS", "true")
    lh = tmp_path / "real_eu_auto"
    raw_cache = lh / "bronze" / "raw_cache"
    raw_cache.mkdir(parents=True, exist_ok=True)
    (raw_cache / "trends_DE.json").write_text(
        json.dumps(
            {
                "records": [
                    {"date": "2026-10-05", "BMW": 70, "Mercedes-Benz": 60, "Audi": 55, "Porsche": 45},
                    {"date": "2026-10-12", "BMW": 74, "Mercedes-Benz": 62, "Audi": 58, "Porsche": 48},
                ]
            }
        ),
        encoding="utf-8",
    )

    multi_week_ad = {
        "adArchiveID": "777888999",
        "pageName": "BMW Deutschland",
        "startDateFormatted": "2026-10-05",
        "endDateFormatted": "2026-10-12",
        "aaa_info": {"eu_total_reach": 40000},
        "snapshot": {
            "body": {"text": "BMW i4 multi-week test"},
            "images": [{"resized_image_url": "https://cdn.example.com/403.jpg"}],
        },
    }
    fake_client = _FakeApifyClient({"apify/facebook-ads-scraper": [multi_week_ad]}, usage_usd=0.04)

    class _Resp403:
        status_code = 403
        content = b""

    res = run_ingestion(
        lakehouse_dir=lh,
        mode="pilot",
        apify_client=fake_client,
        http_get=lambda *args, **kwargs: _Resp403(),
    )
    assert res["paid_rows"] == 2
    paid_df = pd.read_parquet(res["paid_occurrences_path"])
    assert paid_df["phash"].isna().all()
    aid = compute_asset_id("https://www.facebook.com/ads/library/?id=777888999")
    ctx = json.loads((lh / "bronze" / "asset_context.json").read_text(encoding="utf-8"))
    assert ctx[aid]["is_fallback_card"] is True


def test_google_trends_refresh_cache_preserves_cache_on_failure_and_non_dict_run(
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "trends_DE.json"
    original_payload = {"records": [{"date": "2026-10-05", "BMW": 70, "Porsche": 45}]}
    cache_path.write_text(json.dumps(original_payload), encoding="utf-8")

    class _RunModel:
        id = "run_pydantic_empty"
        default_dataset_id = None
        usage_total_usd = 0.01

    class _ActorNonDict:
        def call(self, **kwargs: Any) -> _RunModel:
            return _RunModel()

    class _ClientNonDict:
        def actor(self, actor_id: str) -> _ActorNonDict:
            return _ActorNonDict()

        def dataset(self, dataset_id: str) -> _FakeDataset:
            return _FakeDataset([])

    guard = ApifyCreditGuard(ledger_path=tmp_path / "apify_ledger.csv")
    src = GoogleTrendsOutcomeSource(
        keywords=["BMW", "Porsche"],
        country="DE",
        cache_path=cache_path,
        apify_token="dummy",
        apify_credit_guard=guard,
        apify_client=_ClientNonDict(),
        refresh_cache=True,
    )
    with pytest.raises(RuntimeError, match="no parseable timeline rows"):
        src._fetch_via_apify()
    assert json.loads(cache_path.read_text(encoding="utf-8")) == original_payload
