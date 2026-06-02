#!/usr/bin/env python3
"""
weather_normalization.py
========================

Automated collection of historical weather data and computation of
weather-normalization metrics -- Heating Degree Days (HDD) and Cooling Degree
Days (CDD) -- for any location in the United States or Canada.

The tool is split into loosely-coupled layers so each concern can be unit-tested
and reused on its own:

    1. Geocoding Layer        -> GeoLocator
    2. Weather Fetching Layer -> OpenMeteoArchiveClient
    3. Aggregation Layer      -> aggregate_daily_mean_temperature()
    4. Degree-Day Calc Layer  -> calculate_degree_days()
    *  Caching hooks          -> CacheBackend / InMemoryCache (pluggable)

`compute_weather_normalization()` orchestrates the layers and returns a
`WeatherNormalizationReport` exposing a JSON-ready payload and tidy DataFrames.

Data sources (both free, no API key required):
    * Geocoding : OpenStreetMap Nominatim, via geopy
    * Weather   : Open-Meteo Historical Archive API (ERA5 / ERA5-Land reanalysis)
                  https://archive-api.open-meteo.com/v1/archive

Key design decisions:

    * CANONICAL CELSIUS. All internal storage and arithmetic is in degrees
      Celsius (and Celsius degree-days), for EVERY country -- the API is always
      queried with temperature_unit=celsius. US output is converted to
      Fahrenheit only at the display/serialization boundary. A temperature
      *difference* converts with the 9/5 factor and NO +32 offset, so a Celsius
      degree-day scales to Fahrenheit by x 9/5.

    * EXPLICIT WEATHER MODEL. We never silently ride the Open-Meteo "best match"
      model (which blends IFS-HRES + ERA5 + ERA5-Land and can vary by location /
      period). The default is ERA5-Land (~11 km land-surface resolution) -- the
      better fit for BUILDING-LEVEL normalization. Use weather_model="era5" for
      long-term climate-consistency / research comparisons. Override via
      `weather_model`.

    * timezone=auto. The archive is pinned to the location's LOCAL timezone so
      each 24-hour window groups by the local calendar day (UTC would split days
      at UTC midnight and smear degree-days across calendar boundaries).

    * Daily mean = sum/count (true hourly integration via groupby().mean()).
      For a complete day count == 24; it also stays correct on the 23-/25-hour
      daylight-saving changeover days and on partial range edges.

Configuration via environment:
    NOMINATIM_USER_AGENT   Override the geocoder User-Agent (see note below).

Dependencies:
    pip install requests pandas geopy
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any, Optional

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from geopy.geocoders import Nominatim
from geopy.extra.rate_limiter import RateLimiter
from geopy.exc import GeocoderTimedOut, GeocoderServiceError, GeocoderUnavailable


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
logger = logging.getLogger("weather_normalization")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(
        logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
    )
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)


# --------------------------------------------------------------------------- #
# Unit conversions (all arithmetic; work elementwise on pandas Series too)
# --------------------------------------------------------------------------- #
def fahrenheit_to_celsius(value: float) -> float:
    """Convert an absolute temperature from Fahrenheit to Celsius."""
    return (value - 32.0) * 5.0 / 9.0


def celsius_to_fahrenheit(value: float) -> float:
    """Convert an absolute temperature from Celsius to Fahrenheit."""
    return value * 9.0 / 5.0 + 32.0


def celsius_degree_days_to_fahrenheit(value: float) -> float:
    """Convert a degree-day *difference* from Celsius to Fahrenheit (x 9/5,
    no +32 offset -- it is a temperature interval, not an absolute reading)."""
    return value * 9.0 / 5.0


def _iso(value: Any) -> str:
    """Serialize a date-like value to an ISO string."""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
ARCHIVE_API_URL = "https://archive-api.open-meteo.com/v1/archive"

# Reanalysis model -- passed EXPLICITLY so results never silently depend on the
# variable Open-Meteo "best match" blend (which can switch source by location /
# period and is therefore unfit for reproducible normalized reporting).
#
# Default ERA5-Land: 0.1 deg (~11 km) land-surface resolution -- the better fit
# for BUILDING-LEVEL normalization, where the local land surface drives the
# site's heating/cooling load more than the coarse synoptic grid does. It is
# land-masked, so an offshore/coastal grid cell can return gaps (repaired by
# interpolation; fall back to "era5" if a coastal site comes back sparse).
#
# Use "era5" (0.25 deg / ~25 km, 1940+, the canonical global reference) for
# long-term climate-consistency work and research comparisons.
DEFAULT_WEATHER_MODEL = "era5_land"
SUPPORTED_ARCHIVE_MODELS = (
    "era5_land",       # 0.1 deg (~11 km), 1950+, land-surface  (DEFAULT)
    "era5",            # 0.25 deg (~25 km), 1940+, global reference reanalysis
    "era5_seamless",   # ERA5 + ERA5-Land blended
    "era5_ensemble",
    "cerra",           # 5.5 km, Europe only
    "ecmwf_ifs",
    "ecmwf_ifs_analysis_long_window",
)

# Nominatim User-Agent.
#
# PUBLIC NOMINATIM IS FOR LOW-VOLUME / PROTOTYPE USE ONLY. The public server
# (nominatim.openstreetmap.org) enforces <= 1 request/second and an absolute
# usage policy; it is not suitable for production/bulk geocoding. For that,
# self-host Nominatim or use a commercial geocoder, and cache aggressively
# (see CacheBackend below).
#
# Set the User-Agent via the NOMINATIM_USER_AGENT env var or the `user_agent`
# arg. IMPORTANT (verified against the live server): the public instance
# BLOCKLISTS the placeholder domain "example.com" and the bare
# "python-requests/x.y" default, returning HTTP 403 "Access denied". A real
# contact is best practice; a descriptive app name with no e-mail is accepted.
NOMINATIM_USER_AGENT_ENV = "NOMINATIM_USER_AGENT"
DEFAULT_NOMINATIM_USER_AGENT = "weather-normalization-tool/1.0 (HDD-CDD energy-modeling)"

# Canonical balance-point ("base") temperatures, stored in CELSIUS for every
# country. US convention is 65 degF exactly (== 18.33... degC); the Canadian
# convention used here is 18.3 degC. (Environment Canada often publishes against
# an 18.0 degC base -- pass base_celsius_override=18.0 to match their series.)
DEFAULT_BASE_CELSIUS = {
    "US": fahrenheit_to_celsius(65.0),  # 18.333... degC
    "CA": 18.3,
}
DISPLAY_UNIT = {
    "US": "fahrenheit",
    "CA": "celsius",
}
DISPLAY_SYMBOL = {
    "US": "°F",
    "CA": "°C",
}

# Input-format detection.
_US_ZIP_RE = re.compile(r"^\d{5}(?:-\d{4})?$")
_CA_POSTAL_RE = re.compile(r"^[A-Za-z]\d[A-Za-z][ -]?\d[A-Za-z]\d$")

_DATE_FORMAT = "%Y-%m-%d"

# A complete day carries 24 hourly samples (23/25 on the DST changeover). Fewer
# than this threshold flags a clipped range edge or a genuine archive gap.
_MIN_SAMPLES_PER_FULL_DAY = 23


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #
class WeatherNormalizationError(Exception):
    """Base class for every error raised by this module."""


class GeocodingError(WeatherNormalizationError):
    """An input string could not be resolved to coordinates."""


class UnsupportedCountryError(WeatherNormalizationError):
    """A geocoded location falls outside the supported US / Canada region."""


class WeatherAPIError(WeatherNormalizationError):
    """The weather archive request failed or returned unusable data."""


# --------------------------------------------------------------------------- #
# Caching hooks (pluggable: swap InMemoryCache for Redis/DB later)
# --------------------------------------------------------------------------- #
class CacheBackend(ABC):
    """Minimal key/value cache interface.

    Implementations should treat values as opaque but JSON-serializable
    (dicts / lists / primitives), so a Redis or database backend can store them
    with `json.dumps` / `json.loads` and an optional TTL. Keys are strings.
    """

    @abstractmethod
    def get(self, key: str) -> Optional[Any]:
        """Return the cached value, or None on miss/expiry."""

    @abstractmethod
    def set(self, key: str, value: Any, ttl_seconds: Optional[float] = None) -> None:
        """Store `value` under `key`, optionally expiring after `ttl_seconds`."""


class InMemoryCache(CacheBackend):
    """Process-local dict cache with optional per-entry TTL.

    Drop-in for development. A production swap (same get/set signature):
        * Redis  -> SET key json.dumps(value) [EX ttl]; GET + json.loads
        * RDBMS  -> upsert (key, json, expires_at); select where not expired
    """

    def __init__(self) -> None:
        self._store: dict[str, tuple[Any, Optional[float]]] = {}

    def get(self, key: str) -> Optional[Any]:
        item = self._store.get(key)
        if item is None:
            return None
        value, expires_at = item
        if expires_at is not None and time.time() >= expires_at:
            self._store.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any, ttl_seconds: Optional[float] = None) -> None:
        expires_at = time.time() + ttl_seconds if ttl_seconds else None
        self._store[key] = (value, expires_at)


def _normalize_query(text: str) -> str:
    """Canonicalize a location string for stable cache keys."""
    return re.sub(r"\s+", " ", text.strip()).upper()


# --------------------------------------------------------------------------- #
# Data containers
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class GeocodeResult:
    """Structured output of the geocoding layer (flat -> cache/JSON friendly)."""

    query: str
    latitude: float
    longitude: float
    country_code: str            # ISO-3166-1 alpha-2, upper-case: "US" or "CA"
    resolved_address: str


@dataclass(frozen=True)
class CountryProfile:
    """Per-country display/unit settings with a CANONICAL CELSIUS base.

    Internal computation always uses `base_celsius`; `display_unit` only governs
    how values are presented (Fahrenheit for the US, Celsius for Canada).
    """

    country_code: str
    display_unit: str            # "fahrenheit" | "celsius"
    display_symbol: str          # "°F" | "°C"
    base_celsius: float          # canonical balance point, always Celsius

    @classmethod
    def for_country(
        cls, country_code: str, base_celsius_override: Optional[float] = None
    ) -> "CountryProfile":
        cc = country_code.upper()
        if cc not in DISPLAY_UNIT:
            raise UnsupportedCountryError(f"Unsupported country code: {country_code!r}")
        base_c = (
            DEFAULT_BASE_CELSIUS[cc]
            if base_celsius_override is None
            else float(base_celsius_override)
        )
        return cls(cc, DISPLAY_UNIT[cc], DISPLAY_SYMBOL[cc], base_c)

    @property
    def unit_letter(self) -> str:
        """ASCII unit letter for log lines: 'F' or 'C'."""
        return "F" if self.display_unit == "fahrenheit" else "C"

    def temperature_to_display(self, celsius_value):
        """Convert an absolute Celsius temperature into the display unit."""
        if self.display_unit == "fahrenheit":
            return celsius_to_fahrenheit(celsius_value)
        return celsius_value

    def degree_days_to_display(self, celsius_degree_days):
        """Convert Celsius degree-days into the display unit."""
        if self.display_unit == "fahrenheit":
            return celsius_degree_days_to_fahrenheit(celsius_degree_days)
        return celsius_degree_days

    @property
    def base_display(self) -> float:
        """Balance-point temperature in the display unit (rounded)."""
        return round(float(self.temperature_to_display(self.base_celsius)), 2)


@dataclass
class AggregationStats:
    """Data-quality counters produced by the aggregation layer."""

    hourly_records: int
    missing_hourly_values: int
    interpolated_hourly_values: int
    partial_days: int
    partial_day_dates: list[str]


@dataclass
class DataQuality:
    """Data-quality metadata attached to the final report payload."""

    hourly_records: int
    missing_hourly_values: int
    interpolated_hourly_values: int
    expected_days: int
    returned_days: int
    partial_days: int
    weather_model: str
    timezone: str
    # Derived/extra detail (kept after the required fields):
    day_count_ok: bool = True
    partial_day_dates: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Layer 1 -- Geocoding
# --------------------------------------------------------------------------- #
def _resolve_user_agent(explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    return os.environ.get(NOMINATIM_USER_AGENT_ENV, DEFAULT_NOMINATIM_USER_AGENT)


class GeoLocator:
    """Geocoding layer: free-text / postal code -> (lat, lon, country).

    Pass a `cache` (any CacheBackend) to memoize lookups across calls.
    """

    def __init__(
        self,
        user_agent: Optional[str] = None,
        timeout: float = 10.0,
        min_delay_seconds: float = 1.0,
        cache: Optional[CacheBackend] = None,
        cache_ttl_seconds: Optional[float] = None,
    ) -> None:
        self._user_agent = _resolve_user_agent(user_agent)
        self._cache = cache
        self._cache_ttl = cache_ttl_seconds
        self._geocoder = Nominatim(user_agent=self._user_agent, timeout=timeout)
        # Nominatim allows <= 1 request/second. RateLimiter enforces the delay
        # and transparently retries transient timeouts.
        self._geocode = RateLimiter(
            self._geocoder.geocode,
            min_delay_seconds=min_delay_seconds,
            max_retries=2,
            error_wait_seconds=2.0,
            swallow_exceptions=False,
        )

    @staticmethod
    def detect_input_country(query: str) -> Optional[str]:
        """Guess the country purely from the *format* of the input string.

        Returns "US", "CA", or None (free-form city/region text).
        """
        text = query.strip()
        if _US_ZIP_RE.match(text):
            return "US"
        if _CA_POSTAL_RE.match(text):
            return "CA"
        return None

    def _try_geocode(self, text: str, country_codes: list[str]):
        """Single Nominatim lookup. Returns a geopy Location or None.

        Translates geopy transport errors into our GeocodingError so callers
        catch a single exception type.
        """
        try:
            return self._geocode(
                text,
                addressdetails=True,
                country_codes=country_codes,
                exactly_one=True,
            )
        except (GeocoderTimedOut, GeocoderUnavailable) as exc:
            raise GeocodingError(
                f"Geocoder timed out / unavailable for '{text}': {exc}"
            ) from exc
        except GeocoderServiceError as exc:
            raise GeocodingError(f"Geocoder service error for '{text}': {exc}") from exc

    def geocode(self, query: str) -> GeocodeResult:
        """Resolve `query` to coordinates and a US/CA country code."""
        if not query or not query.strip():
            raise GeocodingError("Empty location query.")

        text = query.strip()
        cache_key = f"geocode:{_normalize_query(text)}"
        if self._cache is not None:
            cached = self._cache.get(cache_key)
            if cached is not None:
                logger.info("Geocode cache hit for '%s'.", query)
                return GeocodeResult(**cached)

        hinted = self.detect_input_country(text)
        # Bias the search for a better hit-rate; constrain free text to US+CA.
        country_codes = [hinted.lower()] if hinted else ["us", "ca"]

        location = self._try_geocode(text, country_codes)

        # OpenStreetMap's Canadian full-postal-code coverage is sparse (Canada
        # Post data is not open). Fall back to the Forward Sortation Area (the
        # first three characters), which resolves to a regional centroid.
        if location is None and hinted == "CA":
            fsa = re.sub(r"\s+", "", text)[:3].upper()
            logger.warning(
                "Full postal code '%s' not found; retrying with FSA '%s'.", text, fsa
            )
            location = self._try_geocode(fsa, ["ca"])

        if location is None:
            raise GeocodingError(
                f"Could not resolve '{query}' to a location. "
                "Check the postal code / spelling."
            )

        address = location.raw.get("address", {}) if hasattr(location, "raw") else {}
        country_code = (address.get("country_code") or "").upper()
        if not country_code and hinted:
            country_code = hinted  # fall back to the format hint

        if country_code not in ("US", "CA"):
            raise UnsupportedCountryError(
                f"'{query}' resolved to country '{country_code or 'unknown'}'; "
                "only US and CA are supported."
            )

        result = GeocodeResult(
            query=query,
            latitude=float(location.latitude),
            longitude=float(location.longitude),
            country_code=country_code,
            resolved_address=location.address,
        )
        if self._cache is not None:
            self._cache.set(cache_key, asdict(result), ttl_seconds=self._cache_ttl)
        logger.info(
            "Geocoded '%s' -> (%.4f, %.4f) [%s] %s",
            query,
            result.latitude,
            result.longitude,
            country_code,
            result.resolved_address,
        )
        return result


# --------------------------------------------------------------------------- #
# Layer 2 -- Weather fetching
# --------------------------------------------------------------------------- #
def _validate_date_range(start_date: str, end_date: str) -> tuple[date, date]:
    """Parse + validate the range; return (start, end) as date objects.

    Raises WeatherAPIError on a bad format or a reversed range.
    """
    try:
        start = datetime.strptime(start_date, _DATE_FORMAT).date()
        end = datetime.strptime(end_date, _DATE_FORMAT).date()
    except (TypeError, ValueError) as exc:
        raise WeatherAPIError(
            f"Dates must be 'YYYY-MM-DD' strings; got {start_date!r}..{end_date!r}."
        ) from exc
    if start > end:
        raise WeatherAPIError(
            f"start_date ({start_date}) is after end_date ({end_date})."
        )
    return start, end


def inclusive_day_count(start_date: str, end_date: str) -> int:
    """Number of inclusive calendar days in [start_date, end_date]."""
    start, end = _validate_date_range(start_date, end_date)
    return (end - start).days + 1


def _safe_reason(response: requests.Response) -> str:
    """Best-effort extraction of Open-Meteo's error message from a response."""
    try:
        return str(response.json().get("reason", response.text[:200]))
    except ValueError:
        return response.text[:200]


class OpenMeteoArchiveClient:
    """Weather fetching layer: hourly temperature_2m from the Open-Meteo archive.

    Always queries in Celsius (the canonical backend unit). Pass a `cache` to
    memoize raw payloads keyed by (lat, lon, dates, model).
    """

    def __init__(
        self,
        base_url: str = ARCHIVE_API_URL,
        timeout: float = 30.0,
        max_retries: int = 3,
        cache: Optional[CacheBackend] = None,
        cache_ttl_seconds: Optional[float] = None,
    ) -> None:
        self._base_url = base_url
        self._timeout = timeout
        self._cache = cache
        self._cache_ttl = cache_ttl_seconds
        self._session = requests.Session()
        # Automatic retry with exponential backoff for transient failures.
        retry = Retry(
            total=max_retries,
            backoff_factor=1.0,
            status_forcelist=(429, 500, 502, 503, 504),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

    def fetch_hourly_temperature(
        self,
        latitude: float,
        longitude: float,
        start_date: str,
        end_date: str,
        model: str = DEFAULT_WEATHER_MODEL,
    ) -> dict:
        """Return the raw Open-Meteo JSON payload for hourly temperature_2m
        (always in Celsius), for the given reanalysis `model`."""
        _validate_date_range(start_date, end_date)

        cache_key = (
            f"weather:{latitude:.4f}:{longitude:.4f}:"
            f"{start_date}:{end_date}:{model}:celsius"
        )
        if self._cache is not None:
            cached = self._cache.get(cache_key)
            if cached is not None:
                logger.info(
                    "Weather cache hit for (%.4f, %.4f) %s..%s [model=%s].",
                    latitude, longitude, start_date, end_date, model,
                )
                return cached

        params = {
            "latitude": latitude,
            "longitude": longitude,
            "start_date": start_date,
            "end_date": end_date,
            "hourly": "temperature_2m",
            "temperature_unit": "celsius",   # canonical backend unit, always
            "models": model,                 # explicit -- never silent best-match
            # Pin to the location's local time so days group by local midnight.
            "timezone": "auto",
        }
        logger.info(
            "Requesting Open-Meteo archive: (%.4f, %.4f) %s..%s model=%s unit=celsius",
            latitude, longitude, start_date, end_date, model,
        )

        try:
            response = self._session.get(
                self._base_url, params=params, timeout=self._timeout
            )
        except requests.exceptions.Timeout as exc:
            raise WeatherAPIError(
                f"Weather API request timed out after {self._timeout}s."
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise WeatherAPIError(f"Weather API request failed: {exc}") from exc

        # Open-Meteo signals bad input with HTTP 400 + {"error": true, "reason": ...}.
        if response.status_code != 200:
            raise WeatherAPIError(
                f"Weather API returned HTTP {response.status_code}: "
                f"{_safe_reason(response)}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise WeatherAPIError("Weather API returned a non-JSON response.") from exc

        if payload.get("error"):
            raise WeatherAPIError(
                f"Weather API error: {payload.get('reason', 'unknown reason')}"
            )

        hourly = payload.get("hourly") or {}
        if not hourly.get("time") or "temperature_2m" not in hourly:
            raise WeatherAPIError(
                "Weather API payload contained no hourly temperature data."
            )

        logger.info("Received %d hourly records.", len(hourly["time"]))
        if self._cache is not None:
            self._cache.set(cache_key, payload, ttl_seconds=self._cache_ttl)
        return payload


# --------------------------------------------------------------------------- #
# Layer 3 -- Aggregation  (Celsius in, Celsius out)
# --------------------------------------------------------------------------- #
def aggregate_daily_mean_temperature(payload: dict) -> tuple[pd.DataFrame, AggregationStats]:
    """Collapse the hourly payload to one true mean Celsius temperature per day.

    Steps:
        1. Load hourly time + temperature_2m into a DataFrame.
        2. Safety patch: repair missing hourly readings via linear interpolation.
        3. Integrate each calendar day (sum / count) to the daily mean.

    Returns (daily_df, stats) where daily_df has columns ['date', 't_mean_c'].
    """
    hourly = payload["hourly"]
    df = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(hourly["time"]),
            # Coerce non-numeric / JSON-null sentinels to NaN so we can repair them.
            "temperature_2m": pd.to_numeric(hourly["temperature_2m"], errors="coerce"),
        }
    )
    hourly_records = len(df)

    # --- Safety patch: repair missing hourly readings ----------------------- #
    missing_before = int(df["temperature_2m"].isna().sum())
    if missing_before:
        logger.warning(
            "%d of %d hourly values missing; repairing via linear interpolation.",
            missing_before, hourly_records,
        )
        # limit_direction="both" also fills leading/trailing gaps (which plain
        # linear interpolation leaves as NaN).
        df["temperature_2m"] = df["temperature_2m"].interpolate(
            method="linear", limit_direction="both"
        )
    missing_after = int(df["temperature_2m"].isna().sum())
    interpolated = missing_before - missing_after

    if hourly_records == 0 or missing_after == hourly_records:
        raise WeatherAPIError(
            "Hourly temperature series is empty / all-missing after interpolation."
        )

    # --- Daily integration --------------------------------------------------- #
    df["date"] = df["timestamp"].dt.date
    grouped = df.groupby("date")["temperature_2m"]
    daily = pd.DataFrame(
        {
            "t_mean_c": grouped.mean(),   # sum / count -> true integrated mean
            "_hours": grouped.count(),    # samples per day (data-quality only)
        }
    ).reset_index()

    partial_mask = daily["_hours"] < _MIN_SAMPLES_PER_FULL_DAY
    partial_day_dates = [_iso(d) for d in daily.loc[partial_mask, "date"].tolist()]
    partial_days = int(partial_mask.sum())
    if partial_days:
        preview = partial_day_dates[:5] + (["..."] if partial_days > 5 else [])
        logger.warning(
            "%d day(s) had < %d hourly samples (partial period?): %s",
            partial_days, _MIN_SAMPLES_PER_FULL_DAY, preview,
        )

    stats = AggregationStats(
        hourly_records=hourly_records,
        missing_hourly_values=missing_before,
        interpolated_hourly_values=interpolated,
        partial_days=partial_days,
        partial_day_dates=partial_day_dates,
    )
    return daily[["date", "t_mean_c"]], stats


# --------------------------------------------------------------------------- #
# Layer 4 -- Degree-day calculation  (Celsius)
# --------------------------------------------------------------------------- #
def calculate_degree_days(daily: pd.DataFrame, base_celsius: float) -> pd.DataFrame:
    """Add per-day Celsius HDD/CDD columns relative to `base_celsius`.

        HDD_c = max(0, base_celsius - t_mean_c)
        CDD_c = max(0, t_mean_c - base_celsius)
    """
    out = daily.copy()
    out["hdd_c"] = (base_celsius - out["t_mean_c"]).clip(lower=0.0)
    out["cdd_c"] = (out["t_mean_c"] - base_celsius).clip(lower=0.0)
    return out


# --------------------------------------------------------------------------- #
# Report container
# --------------------------------------------------------------------------- #
@dataclass
class WeatherNormalizationReport:
    """Final result. Canonical values are Celsius; display values are derived.

    Attributes:
        daily_celsius: canonical per-day DataFrame
                       (columns: date, t_mean_c, hdd_c, cdd_c).
    """

    location: GeocodeResult
    profile: CountryProfile
    start_date: str
    end_date: str
    daily_celsius: pd.DataFrame
    data_quality: DataQuality
    total_hdd_celsius: float
    total_cdd_celsius: float
    billing_days: int

    @property
    def total_hdd_display(self) -> float:
        return float(self.profile.degree_days_to_display(self.total_hdd_celsius))

    @property
    def total_cdd_display(self) -> float:
        return float(self.profile.degree_days_to_display(self.total_cdd_celsius))

    def to_payload(self) -> dict:
        """JSON-ready dict. Degree-days/temperatures are in the display unit;
        canonical Celsius totals are retained alongside."""
        prof = self.profile
        sym = prof.display_symbol
        return {
            "location": {
                "query": self.location.query,
                "resolved_address": self.location.resolved_address,
                "latitude": round(self.location.latitude, 6),
                "longitude": round(self.location.longitude, 6),
                "country_code": self.location.country_code,
            },
            "parameters": {
                "start_date": self.start_date,
                "end_date": self.end_date,
                "weather_model": self.data_quality.weather_model,
                "timezone": self.data_quality.timezone,
                "canonical_unit": "celsius",
                "display_unit": prof.display_unit,
                "display_symbol": sym,
                "base_temperature_display": prof.base_display,
                "base_temperature_celsius": round(prof.base_celsius, 4),
            },
            "summary": {
                "total_hdd": round(self.total_hdd_display, 2),
                "total_cdd": round(self.total_cdd_display, 2),
                "total_hdd_celsius": round(self.total_hdd_celsius, 2),
                "total_cdd_celsius": round(self.total_cdd_celsius, 2),
                "billing_days": self.billing_days,
                "degree_day_unit": f"{sym}-day",
            },
            "data_quality": asdict(self.data_quality),
            "daily_breakdown": [
                {
                    "date": _iso(row.date),
                    "t_mean": round(float(prof.temperature_to_display(row.t_mean_c)), 2),
                    "hdd": round(float(prof.degree_days_to_display(row.hdd_c)), 2),
                    "cdd": round(float(prof.degree_days_to_display(row.cdd_c)), 2),
                }
                for row in self.daily_celsius.itertuples(index=False)
            ],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_payload(), indent=indent)

    @property
    def display_dataframe(self) -> pd.DataFrame:
        """Daily breakdown in the display unit (tidy, human-readable)."""
        prof = self.profile
        sym = prof.display_symbol
        src = self.daily_celsius
        out = pd.DataFrame(
            {
                "Date": src["date"],
                f"T_mean ({sym})": prof.temperature_to_display(src["t_mean_c"]),
                "Daily_HDD": prof.degree_days_to_display(src["hdd_c"]),
                "Daily_CDD": prof.degree_days_to_display(src["cdd_c"]),
            }
        )
        return out.round({f"T_mean ({sym})": 2, "Daily_HDD": 2, "Daily_CDD": 2})


# --------------------------------------------------------------------------- #
# Orchestrator
# --------------------------------------------------------------------------- #
def compute_weather_normalization(
    location_query: str,
    start_date: str,
    end_date: str,
    *,
    weather_model: str = DEFAULT_WEATHER_MODEL,
    base_celsius_override: Optional[float] = None,
    strict_day_count: bool = False,
    geolocator: Optional[GeoLocator] = None,
    weather_client: Optional[OpenMeteoArchiveClient] = None,
) -> WeatherNormalizationReport:
    """Run the full pipeline: geocode -> fetch -> aggregate -> degree-days.

    Args:
        location_query:        US ZIP, Canadian postal code, or "City, State".
        start_date / end_date: Inclusive range bounds, "YYYY-MM-DD".
        weather_model:         Open-Meteo reanalysis model (default "era5_land";
                               use "era5" for climate-consistency comparisons).
        base_celsius_override: Balance-point temperature in CELSIUS. If None, the
                               country default is used (65 degF for US, 18.3 degC
                               for CA). For a custom Fahrenheit base, pass
                               fahrenheit_to_celsius(value).
        strict_day_count:      If True, raise when the returned day count differs
                               from the inclusive expected count; else warn.
        geolocator / weather_client: Optional pre-built layers (inject a shared
                               cache, reuse sessions, or supply test doubles).

    Returns:
        WeatherNormalizationReport (canonical Celsius + display conversions).

    Raises:
        GeocodingError, UnsupportedCountryError, WeatherAPIError.
    """
    geolocator = geolocator or GeoLocator()
    weather_client = weather_client or OpenMeteoArchiveClient()

    start, end = _validate_date_range(start_date, end_date)
    expected_days = (end - start).days + 1

    # 1. Geocode -------------------------------------------------------------- #
    location = geolocator.geocode(location_query)

    # 2. Resolve country profile + fetch weather (Celsius, explicit model) ---- #
    profile = CountryProfile.for_country(location.country_code, base_celsius_override)
    logger.info(
        "Country=%s -> display_unit=%s, base=%.3fC, model=%s",
        profile.country_code, profile.display_unit, profile.base_celsius, weather_model,
    )
    payload = weather_client.fetch_hourly_temperature(
        location.latitude, location.longitude, start_date, end_date, model=weather_model
    )

    # 3. Aggregate to daily mean (Celsius) ----------------------------------- #
    daily, agg = aggregate_daily_mean_temperature(payload)

    # 4. Degree days (Celsius) ----------------------------------------------- #
    daily = calculate_degree_days(daily, profile.base_celsius)

    # --- Expected vs returned day-count validation -------------------------- #
    returned_days = int(len(daily))
    day_count_ok = returned_days == expected_days
    if not day_count_ok:
        message = (
            f"Day-count mismatch: expected {expected_days} inclusive day(s) for "
            f"{start_date}..{end_date}, got {returned_days}."
        )
        if strict_day_count:
            raise WeatherAPIError(message)
        logger.warning("%s Continuing; pass strict_day_count=True to enforce.", message)

    timezone = str(payload.get("timezone") or "auto")
    data_quality = DataQuality(
        hourly_records=agg.hourly_records,
        missing_hourly_values=agg.missing_hourly_values,
        interpolated_hourly_values=agg.interpolated_hourly_values,
        expected_days=expected_days,
        returned_days=returned_days,
        partial_days=agg.partial_days,
        weather_model=weather_model,
        timezone=timezone,
        day_count_ok=day_count_ok,
        partial_day_dates=agg.partial_day_dates,
    )

    report = WeatherNormalizationReport(
        location=location,
        profile=profile,
        start_date=start_date,
        end_date=end_date,
        daily_celsius=daily,
        data_quality=data_quality,
        total_hdd_celsius=float(daily["hdd_c"].sum()),
        total_cdd_celsius=float(daily["cdd_c"].sum()),
        billing_days=returned_days,
    )
    # ASCII-only log line (a stray degree sign can crash a misconfigured console).
    logger.info(
        "Done: %d days | HDD=%.1f / CDD=%.1f %s-days "
        "(canonical C: HDD=%.1f / CDD=%.1f) [model=%s, tz=%s]",
        report.billing_days,
        report.total_hdd_display, report.total_cdd_display, profile.unit_letter,
        report.total_hdd_celsius, report.total_cdd_celsius,
        weather_model, timezone,
    )
    return report


# --------------------------------------------------------------------------- #
# Example runtime execution
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    import sys

    # Make the console UTF-8 so the "°C"/"°F" column headers render correctly
    # on Windows (the default cp1252 console garbles them). Degrades gracefully.
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass

    # One shared cache wired into both layers (swap for Redis/DB in production).
    shared_cache = InMemoryCache()
    demo_geolocator = GeoLocator(cache=shared_cache)
    demo_client = OpenMeteoArchiveClient(cache=shared_cache)

    # Two demo locations exercising both code paths:
    #   * Canadian postal code -> Celsius display, base 18.3 C
    #   * US ZIP code          -> Fahrenheit display, base 65 F (18.33 C canonical)
    # Range = full calendar year 2024 (safely inside the ERA5 archive).
    DEMOS = [
        ("M5V 2L7", "2024-01-01", "2024-12-31"),  # Toronto, ON, Canada
        ("90210", "2024-01-01", "2024-12-31"),    # Beverly Hills, CA, USA
    ]

    for demo_query, demo_start, demo_end in DEMOS:
        print("\n" + "=" * 78)
        print(f"  WEATHER NORMALIZATION  |  '{demo_query}'  |  {demo_start} .. {demo_end}")
        print("=" * 78)
        try:
            demo_report = compute_weather_normalization(
                demo_query, demo_start, demo_end,
                geolocator=demo_geolocator, weather_client=demo_client,
            )
        except WeatherNormalizationError as exc:
            logger.error("Failed for '%s': %s", demo_query, exc)
            continue
        except Exception as exc:  # noqa: BLE001 - last-resort guard for the demo only
            logger.exception("Unexpected error for '%s': %s", demo_query, exc)
            continue

        demo_payload = demo_report.to_payload()

        print("\n--- JSON summary + parameters + data quality ---")
        print(
            json.dumps(
                {
                    "location": demo_payload["location"],
                    "parameters": demo_payload["parameters"],
                    "summary": demo_payload["summary"],
                    "data_quality": demo_payload["data_quality"],
                },
                indent=2,
            )
        )

        demo_df = demo_report.display_dataframe
        print(f"\n--- Daily breakdown ({len(demo_df)} days; first & last 5) ---")
        with pd.option_context("display.width", 100, "display.max_columns", 10):
            print(pd.concat([demo_df.head(5), demo_df.tail(5)]).to_string(index=False))

    # Re-run the first location to demonstrate the cache (watch for the
    # "cache hit" log lines -- no network calls this time).
    print("\n" + "=" * 78)
    print("  CACHE DEMONSTRATION  |  re-running first location (expect cache hits)")
    print("=" * 78)
    cached_report = compute_weather_normalization(
        DEMOS[0][0], DEMOS[0][1], DEMOS[0][2],
        geolocator=demo_geolocator, weather_client=demo_client,
    )
    print(
        f"Served '{DEMOS[0][0]}' again: "
        f"HDD={cached_report.total_hdd_display:.1f}, "
        f"CDD={cached_report.total_cdd_display:.1f} "
        f"({cached_report.profile.display_symbol}-days)"
    )
