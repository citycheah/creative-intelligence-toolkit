"""Google Trends weekly search interest proxy outcome connector (`google_trends_proxy`)."""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd
from intel_core.schemas import (
    FctBusinessOutcomesWeekly,
    canonicalize_brand_id,
    iso_week_start,
    normalize_country_iso,
)

from social_intel_sources.base import BaseSource

logger = logging.getLogger(__name__)


class GoogleTrendsOutcomeSource(BaseSource):
    """Fetches or parses weekly Google Trends interest-over-time as a proxy outcome (`google_trends_index`)."""

    def __init__(
        self,
        *,
        keywords: list[str],
        country: str = "DE",
        timeframe: str = "today 12-m",
        fixture_payload: dict[str, Any] | pd.DataFrame | None = None,
    ):
        self.keywords = list(keywords)
        self.country_iso = normalize_country_iso(country)
        self.timeframe = timeframe
        self.fixture_payload = fixture_payload

    def parse_dataframe(self, df: pd.DataFrame) -> list[dict[str, Any]]:
        """Normalizes a pytrends/CSV interest-over-time DataFrame to `FctBusinessOutcomesWeekly` dicts."""
        work = df.copy()
        if "date" not in work.columns:
            work = work.reset_index()
        date_col = "date" if "date" in work.columns else work.columns[0]

        rows: list[dict[str, Any]] = []
        for kw in self.keywords:
            if kw not in work.columns:
                continue
            brand_id = canonicalize_brand_id(kw) or kw
            for _, rec in work.iterrows():
                wk_start = iso_week_start(str(rec[date_col])[:10])
                val = float(rec[kw])
                model = FctBusinessOutcomesWeekly(
                    week_start=wk_start,
                    country_iso=self.country_iso,
                    brand_id=brand_id,
                    outcome_metric_name="google_trends_index",
                    outcome_value=val,
                    outcome_source="google_trends_proxy",
                )
                rows.append(model.model_dump(mode="python"))
        return rows

    def parse_timeline_json(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Parses Google Trends API / captured Serp/pytrends JSON timeline payloads."""
        records: list[dict[str, Any]] = []
        timeline = payload.get("default", {}).get("timelineData") or payload.get("timeline_data") or []
        for point in timeline:
            date_str = point.get("formattedAxisTime") or point.get("date")
            if not date_str and point.get("time"):
                import datetime as dt

                date_str = dt.datetime.fromtimestamp(int(point["time"]), tz=dt.UTC).date().isoformat()
            vals = point.get("value") or []
            row: dict[str, Any] = {"date": str(date_str)}
            for kw, val in zip(self.keywords, vals, strict=False):
                row[kw] = float(val)
            records.append(row)
        return self.parse_dataframe(pd.DataFrame(records))

    def fetch_data(self) -> list[dict[str, Any]]:
        if self.fixture_payload is not None:
            if isinstance(self.fixture_payload, pd.DataFrame):
                return self.parse_dataframe(self.fixture_payload)
            return self.parse_timeline_json(self.fixture_payload)

        try:
            from pytrends.request import TrendReq  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ImportError(
                "pytrends is required for live Google Trends queries (install `[trends]` or pass fixture_payload)."
            ) from exc

        pytrends = TrendReq(hl="en-US", tz=0)
        pytrends.build_payload(self.keywords[:5], cat=0, timeframe=self.timeframe, geo=self.country_iso)
        iot_df = pytrends.interest_over_time()
        return self.parse_dataframe(iot_df)
