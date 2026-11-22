import json
from pathlib import Path

from intel_core.schemas import validate_records

from social_intel_sources.google_trends import GoogleTrendsOutcomeSource
from social_intel_sources.meta_ad_library import MetaAdLibrarySource, parse_meta_usage_header

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_meta_ad_library_eu_dsa_fixture_and_throttling(tmp_path):
    payload = json.loads((FIXTURES / "meta_ad_lib_eu_sample.json").read_text(encoding="utf-8"))
    checkpoint = tmp_path / "meta_cursor.json"
    sleeps = []

    class _FakeResp:
        headers = {"x-app-usage": json.dumps({"call_count": 85, "total_cputime": 12, "total_time": 10})}

        def raise_for_status(self):
            return None

        def json(self):
            return payload

    assert parse_meta_usage_header(_FakeResp.headers) == 85

    src = MetaAdLibrarySource(
        search_terms=["BMW"],
        countries=["DE"],
        access_token="dummy_eu_dsa_token",
        max_pages=1,
        throttle_threshold_pct=80,
        throttle_sleep_sec=2.5,
        cursor_checkpoint_path=checkpoint,
        http_get=lambda url, params, timeout: _FakeResp(),
        sleep_fn=lambda s: sleeps.append(s),
    )
    rows = src.fetch_data()
    # Ad 1 spans 1 week (non-interpolated, preserves eu_total_reach); Ad 2 spans 3 weeks (flagged interpolated)
    assert len(rows) == 4
    ad1 = [r for r in rows if r["campaign_id"] == "meta_arch_104829104910001"][0]
    assert ad1["brand_raw"] == "BMW"
    assert ad1["country_raw"] == "DE"
    assert ad1["raw_eu_total_reach"] == 145000
    assert ad1["is_weekly_interpolated"] is False
    assert ad1["is_spend_modeled"] is True

    ad2_rows = [r for r in rows if r["campaign_id"] == "meta_arch_104829104910002"]
    assert len(ad2_rows) == 3
    assert all(r["is_weekly_interpolated"] is True for r in ad2_rows)
    assert checkpoint.exists()
    assert sleeps == [2.5]


def test_google_trends_outcome_fixture_validation():
    payload = json.loads((FIXTURES / "google_trends_de_sample.json").read_text(encoding="utf-8"))
    src = GoogleTrendsOutcomeSource(keywords=["BMW", "Porsche"], country="Germany", fixture_payload=payload)
    rows = src.fetch_data()
    assert len(rows) == 4
    assert all(r["country_iso"] == "DE" for r in rows)
    assert all(r["outcome_metric_name"] == "google_trends_index" for r in rows)
    assert all(r["outcome_source"] == "google_trends_proxy" for r in rows)
    validate_records("fct_business_outcomes_weekly", rows)
