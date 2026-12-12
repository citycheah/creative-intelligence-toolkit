"""Google Trends weekly search interest proxy outcome connector (`google_trends_proxy`)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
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


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _coerce_trend_value(val: Any) -> float | None:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return None
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned:
            return None
        if cleaned == "<1":
            return 0.5
        return float(cleaned)
    return float(val)


class GoogleTrendsOutcomeSource(BaseSource):
    """Fetches or parses weekly Google Trends interest-over-time as a proxy outcome (`google_trends_index`)."""

    APIFY_TRENDS_ACTOR = "apify/google-trends-scraper"

    def __init__(
        self,
        *,
        keywords: list[str],
        country: str = "DE",
        timeframe: str = "today 12-m",
        fixture_payload: dict[str, Any] | pd.DataFrame | None = None,
        cache_path: str | Path | None = None,
        csv_path: str | Path | None = None,
        apify_token: str | None = None,
        apify_credit_guard: Any | None = None,
        apify_client: Any | None = None,
        max_retries: int = 3,
        base_backoff_sec: float = 2.0,
        sleep_fn: Callable[[float], None] | None = None,
        refresh_cache: bool = False,
    ):
        self.keywords = list(keywords)
        self.country_iso = normalize_country_iso(country)
        self.timeframe = timeframe
        self.fixture_payload = fixture_payload
        self.cache_path = Path(cache_path) if cache_path else None
        self.csv_path = Path(csv_path) if csv_path else None
        self.apify_token = apify_token
        self.apify_credit_guard = apify_credit_guard
        self.apify_client = apify_client
        self.max_retries = int(max_retries)
        self.base_backoff_sec = float(base_backoff_sec)
        self._sleep = sleep_fn or time.sleep
        self.refresh_cache = bool(refresh_cache)

    def parse_dataframe(self, df: pd.DataFrame) -> list[dict[str, Any]]:
        """Normalizes a pytrends/CSV interest-over-time DataFrame to `FctBusinessOutcomesWeekly` dicts."""
        if df.empty:
            return []
        work = df.copy()
        if "date" not in work.columns and "Week" not in work.columns and "Date" not in work.columns:
            work = work.reset_index()
        date_col = next(
            (c for c in ("date", "Date", "Week", "week") if c in work.columns),
            work.columns[0],
        )

        col_lookup = {str(c).strip().lower(): c for c in work.columns}
        rows: list[dict[str, Any]] = []
        for kw in self.keywords:
            matched_col = kw if kw in work.columns else col_lookup.get(kw.strip().lower())
            if matched_col is None:
                continue
            brand_id = canonicalize_brand_id(kw) or kw
            for _, rec in work.iterrows():
                raw_date = str(rec[date_col])[:10]
                if not re.match(r"^\d{4}-\d{2}-\d{2}$", raw_date):
                    continue
                val = _coerce_trend_value(rec[matched_col])
                if val is None:
                    continue
                wk_start = iso_week_start(raw_date)
                iso_week = wk_start.isocalendar()[1]
                macro_seasonality = round(math.sin(2.0 * math.pi * iso_week / 52.0), 6)
                model = FctBusinessOutcomesWeekly(
                    week_start=wk_start,
                    country_iso=self.country_iso,
                    brand_id=brand_id,
                    outcome_metric_name="google_trends_index",
                    outcome_value=val,
                    outcome_source="google_trends_proxy",
                    promo_flag=0,
                    holiday_flag=0,
                    price_index=1.0,
                    macro_seasonality=macro_seasonality,
                )
                rows.append(model.model_dump(mode="python"))
        return rows

    @staticmethod
    def _extract_point_date_iso(point: dict[str, Any]) -> str | None:
        raw_time = point.get("time")
        if raw_time is not None and str(raw_time).strip().lstrip("-").isdigit():
            return dt.datetime.fromtimestamp(int(str(raw_time).strip()), tz=dt.UTC).date().isoformat()
        raw_date = point.get("date") or point.get("formattedAxisTime")
        if not raw_date:
            return None
        text = str(raw_date).strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", text[:10]):
            return text[:10]
        parsed = pd.to_datetime(text, errors="coerce")
        if pd.isna(parsed):
            return None
        return parsed.date().isoformat()

    def parse_timeline_json(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Parses Google Trends API / captured Serp/pytrends JSON timeline payloads."""
        records: list[dict[str, Any]] = []
        timeline = payload.get("default", {}).get("timelineData") or payload.get("timeline_data") or []
        for point in timeline:
            date_iso = self._extract_point_date_iso(point)
            if not date_iso:
                continue
            vals = point.get("value") or []
            row: dict[str, Any] = {"date": date_iso}
            for kw, val in zip(self.keywords, vals, strict=False):
                row[kw] = _coerce_trend_value(val)
            records.append(row)
        return self.parse_dataframe(pd.DataFrame(records))

    def parse_csv(self, path: str | Path) -> list[dict[str, Any]]:
        """Parses a Google Trends UI CSV export (skipping preamble lines & `: (...)` column suffixes)."""
        csv_file = Path(path)
        lines = csv_file.read_text(encoding="utf-8-sig").splitlines()
        header_idx = next(
            (idx for idx, line in enumerate(lines) if line.startswith("Week,") or line.startswith("Date,") or line.startswith("date,")),
            None,
        )
        if header_idx is None:
            raise ValueError(f"Could not find Week/Date header in Google Trends CSV: {csv_file}")
        df = pd.read_csv(csv_file, skiprows=header_idx)
        renamed: dict[str, str] = {}
        for col in df.columns:
            col_str = str(col)
            if ":" in col_str:
                renamed[col_str] = col_str.split(":", 1)[0].strip()
        if renamed:
            df = df.rename(columns=renamed)
        return self.parse_dataframe(df)

    def _parse_cached_payload(self, payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, list):
            return [FctBusinessOutcomesWeekly.model_validate(r).model_dump(mode="python") for r in payload]
        if isinstance(payload, dict):
            if "records" in payload and isinstance(payload["records"], list):
                return self.parse_dataframe(pd.DataFrame(payload["records"]))
            if "default" in payload or "timeline_data" in payload:
                return self.parse_timeline_json(payload)
        raise ValueError(f"Unsupported cached Google Trends payload format in {self.cache_path}")

    def _save_records_cache(self, df: pd.DataFrame) -> None:
        if self.cache_path is None:
            return
        work = df.copy()
        if "date" not in work.columns:
            work = work.reset_index()
        if "isPartial" in work.columns:
            work = work.drop(columns=["isPartial"])
        if "date" in work.columns:
            work["date"] = pd.to_datetime(work["date"]).dt.strftime("%Y-%m-%d")
        _atomic_write_json(self.cache_path, {"records": work.to_dict(orient="records")})

    def _fetch_via_apify(self) -> list[dict[str, Any]]:
        from social_intel_sources.apify import ApifyClient, _get_dataset_id

        client = self.apify_client
        if client is None:
            if ApifyClient is None or not self.apify_token:
                raise ImportError("apify-client and apify_token are required for Apify Trends fallback.")
            client = ApifyClient(self.apify_token)

        def _invoke(cap: Any, timeout_secs: int, memory_mbytes: int) -> dict[str, Any]:
            from decimal import Decimal

            terms_input = (
                [", ".join(self.keywords[:5])]
                if len(self.keywords) > 1
                else list(self.keywords[:5])
            )
            allowed_ranges = {
                "",
                "now 1-H",
                "now 4-H",
                "now 1-d",
                "now 7-d",
                "today 1-m",
                "today 3-m",
                "today 5-y",
                "all",
            }
            apify_time_range = (
                self.timeframe
                if self.timeframe in allowed_ranges
                else ("" if self.timeframe == "today 12-m" else "today 5-y")
            )
            run = client.actor(self.APIFY_TRENDS_ACTOR).call(
                run_input={
                    "searchTerms": terms_input,
                    "isMultiple": len(self.keywords) > 1,
                    "geo": self.country_iso,
                    "timeRange": apify_time_range,
                },
                max_total_charge_usd=cap if isinstance(cap, Decimal) else Decimal(str(cap)),
                run_timeout=dt.timedelta(seconds=timeout_secs),
                memory_mbytes=memory_mbytes,
            )
            ds_id = _get_dataset_id(run)
            items = (
                list(client.dataset(ds_id).iterate_items())
                if ds_id
                else (list(run.get("items", [])) if isinstance(run, dict) else [])
            )
            return {"run": run, "items": items}

        res = self.apify_credit_guard.reserve_and_call(
            self.APIFY_TRENDS_ACTOR,
            f"trends_{self.country_iso}",
            _invoke,
        )
        items = res.get("items", [])
        timeline_items = [
            it for it in items if isinstance(it, dict) and "interestOverTime_timelineData" in it
        ]
        if timeline_items:
            first_tl = timeline_items[0].get("interestOverTime_timelineData") or []
            first_vals = (first_tl[0].get("value") or []) if first_tl and isinstance(first_tl[0], dict) else []
            is_comparison_payload = (
                len(timeline_items) == 1
                and (len(first_vals) >= len(self.keywords) or not timeline_items[0].get("searchTerm"))
            )
            if is_comparison_payload:
                timeline_payload = {"timeline_data": first_tl}
                rows = self.parse_timeline_json(timeline_payload)
                if self.cache_path is not None:
                    _atomic_write_json(self.cache_path, timeline_payload)
                return rows

            kw_by_norm: dict[str, str] = {}
            for kw in self.keywords:
                kw_by_norm[kw.strip().lower()] = kw
                canon = canonicalize_brand_id(kw)
                if canon:
                    kw_by_norm[canon.strip().lower()] = kw

            merged_by_date: dict[str, dict[str, Any]] = {}
            for it in timeline_items:
                term_raw = str(it.get("searchTerm") or it.get("inputUrlOrTerm") or "").strip()
                matched_kw = kw_by_norm.get(term_raw.lower())
                if matched_kw is None and term_raw:
                    canon_term = canonicalize_brand_id(term_raw)
                    if canon_term:
                        matched_kw = kw_by_norm.get(canon_term.strip().lower())
                if matched_kw is None:
                    continue
                for pt in it.get("interestOverTime_timelineData") or []:
                    date_iso = self._extract_point_date_iso(pt)
                    if not date_iso:
                        continue
                    vals = pt.get("value") or []
                    val = _coerce_trend_value(vals[0]) if vals else None
                    if val is None:
                        continue
                    merged_by_date.setdefault(date_iso, {"date": date_iso})[matched_kw] = val

            if merged_by_date:
                merged_records = [merged_by_date[d] for d in sorted(merged_by_date)]
                df = pd.DataFrame(merged_records)
                self._save_records_cache(df)
                return self.parse_dataframe(df)

        records: list[dict[str, Any]] = []
        for item in items:
            if isinstance(item, dict) and ("date" in item or "Week" in item):
                records.append(item)
        if records:
            df = pd.DataFrame(records)
            self._save_records_cache(df)
            return self.parse_dataframe(df)
        raise RuntimeError(f"Apify Google Trends actor returned no parseable timeline rows for {self.country_iso}")

    def fetch_data(self) -> list[dict[str, Any]]:
        if self.fixture_payload is not None:
            if isinstance(self.fixture_payload, pd.DataFrame):
                return self.parse_dataframe(self.fixture_payload)
            return self.parse_timeline_json(self.fixture_payload)

        if not self.refresh_cache and self.cache_path is not None and self.cache_path.exists():
            cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return self._parse_cached_payload(cached)

        if self.csv_path is not None and self.csv_path.exists():
            rows = self.parse_csv(self.csv_path)
            if self.cache_path is not None:
                _atomic_write_json(self.cache_path, [
                    {**r, "week_start": r["week_start"].isoformat() if hasattr(r["week_start"], "isoformat") else str(r["week_start"])}
                    for r in rows
                ])
            return rows

        if (self.apify_token or self.apify_client) and self.apify_credit_guard is not None:
            try:
                return self._fetch_via_apify()
            except Exception as exc:
                from social_intel_sources.apify import ApifyBudgetExceededError

                if isinstance(exc, ApifyBudgetExceededError):
                    raise
                logger.warning("Apify Google Trends failed (%s); falling back to pytrends.", exc)

        try:
            from pytrends.request import TrendReq  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ImportError(
                "pytrends is required for live Google Trends queries (install `[trends]` or pass fixture_payload/cache_path/csv_path)."
            ) from exc

        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                pytrends = TrendReq(hl="en-US", tz=0)
                pytrends.build_payload(
                    self.keywords[:5],
                    cat=0,
                    timeframe=self.timeframe,
                    geo=self.country_iso,
                )
                iot_df = pytrends.interest_over_time()
                if "isPartial" in iot_df.columns:
                    iot_df = iot_df.drop(columns=["isPartial"])
                self._save_records_cache(iot_df)
                return self.parse_dataframe(iot_df)
            except Exception as exc:
                last_err = exc
                if attempt >= self.max_retries:
                    break
                delay = self.base_backoff_sec * (2**attempt)
                logger.warning("Google Trends fetch failed (%s); retrying in %.1fs...", exc, delay)
                self._sleep(delay)
        assert last_err is not None
        raise last_err
