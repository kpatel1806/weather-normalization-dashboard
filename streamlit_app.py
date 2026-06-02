"""
Streamlit dashboard for the weather-normalization backend.

Run:
    pip install -r requirements.txt
    streamlit run streamlit_app.py

Geocoding uses the public Nominatim server (prototype / low-volume use only).
Set a contact User-Agent via the NOMINATIM_USER_AGENT environment variable.
"""
from __future__ import annotations

import datetime as dt

import streamlit as st

from weather_normalization import (
    GeoLocator,
    InMemoryCache,
    OpenMeteoArchiveClient,
    WeatherNormalizationError,
    compute_weather_normalization,
)

# Selectbox label -> backend model id (era5_land first => default).
MODEL_OPTIONS = {
    "ERA5-Land — recommended for building-level normalization": "era5_land",
    "ERA5 — long-term climate consistency / research comparison": "era5",
}

st.set_page_config(page_title="Weather Normalization Dashboard", page_icon="🌡️", layout="wide")


@st.cache_resource(show_spinner=False)
def get_backend():
    """Process-wide geocoder + weather client sharing one in-memory cache.

    Cached across reruns so repeated queries are served from cache and the
    Nominatim 1 req/s limit is respected by reusing one rate-limited geocoder.
    Swap InMemoryCache for a Redis/DB CacheBackend in production.
    """
    shared_cache = InMemoryCache()
    return GeoLocator(cache=shared_cache), OpenMeteoArchiveClient(cache=shared_cache)


def _slug(text: str) -> str:
    """Filesystem-safe slug for download filenames."""
    cleaned = "".join(c if c.isalnum() else "-" for c in text.strip().lower())
    return cleaned.strip("-") or "location"


# --------------------------------------------------------------------------- #
# Sidebar -- input form (batched: no rerun until "Calculate")
# --------------------------------------------------------------------------- #
with st.sidebar:
    st.header("Parameters")
    with st.form("inputs"):
        location_query = st.text_input(
            "Location",
            value="Edmonton, AB",
            placeholder="City, address, US ZIP, or Canadian postal code",
            help="e.g. 'Edmonton, AB', '90210', or 'M5V 2L7'.",
        )

        col_start, col_end = st.columns(2)
        start_date = col_start.date_input("Start date", value=dt.date(2025, 1, 1))
        end_date = col_end.date_input("End date", value=dt.date(2025, 12, 31))

        model_label = st.selectbox("Weather model", list(MODEL_OPTIONS), index=0)

        base_override = st.number_input(
            "Base temperature override (°C)",
            value=None,
            step=0.1,
            format="%.2f",
            help=(
                "Optional. The backend's canonical unit is **Celsius** — enter the "
                "balance point in °C. Leave blank to use the country default "
                "(US 65°F = 18.33°C; Canada 18.3°C)."
            ),
        )
        st.caption("US tip: 65°F = 18.33°C")

        strict_day_count = st.checkbox(
            "Strict day-count validation",
            value=False,
            help=(
                "If checked, the run fails when the number of returned days does "
                "not match the expected inclusive billing days."
            ),
        )

        submitted = st.form_submit_button(
            "Calculate Degree Days", type="primary", width="stretch"
        )

    st.caption(
        "Geocoding via public Nominatim (prototype use only). "
        "Set `NOMINATIM_USER_AGENT` for a real contact."
    )


# --------------------------------------------------------------------------- #
# Compute on submit -> persist in session_state (survives download reruns)
# --------------------------------------------------------------------------- #
if submitted:
    st.session_state.pop("result", None)
    st.session_state.pop("error", None)

    if not location_query.strip():
        st.session_state["error"] = ("user", "Please enter a location.", "")
    elif start_date > end_date:
        st.session_state["error"] = ("user", "Start date must be on or before the end date.", "")
    else:
        geolocator, weather_client = get_backend()
        try:
            with st.spinner("Geocoding, fetching weather, and computing degree days…"):
                report = compute_weather_normalization(
                    location_query.strip(),
                    start_date.isoformat(),
                    end_date.isoformat(),
                    weather_model=MODEL_OPTIONS[model_label],
                    base_celsius_override=base_override,  # None when blank
                    strict_day_count=strict_day_count,
                    geolocator=geolocator,
                    weather_client=weather_client,
                )
            st.session_state["result"] = {
                "payload": report.to_payload(),
                "daily_df": report.display_dataframe,
                "json": report.to_json(),
            }
        except WeatherNormalizationError as exc:
            # Known, user-facing failure (bad location, API error, day-count, ...).
            st.session_state["error"] = ("user", str(exc), "")
        except Exception as exc:  # noqa: BLE001 - last-resort guard
            st.session_state["error"] = (
                "generic",
                "Something went wrong while computing the report. Please retry; "
                "if it persists, check the location and date range.",
                f"{type(exc).__name__}: {exc}",
            )


# --------------------------------------------------------------------------- #
# Main -- title + results
# --------------------------------------------------------------------------- #
st.title("Weather Normalization Dashboard")
st.caption("Heating & Cooling Degree Days from the Open-Meteo archive (ERA5 / ERA5-Land).")

error = st.session_state.get("error")
result = st.session_state.get("result")

if error:
    kind, message, details = error
    st.error(message)
    if kind == "generic" and details:
        with st.expander("Technical details"):
            st.code(details)

if not result:
    if not error:
        st.info("Set parameters in the sidebar and click **Calculate Degree Days**.")
    st.stop()

payload = result["payload"]
daily_df = result["daily_df"]
json_str = result["json"]
loc = payload["location"]
params = payload["parameters"]
summary = payload["summary"]
dq = payload["data_quality"]
unit = summary["degree_day_unit"]

# --- KPI cards ----------------------------------------------------------- #
k1, k2, k3, k4 = st.columns(4)
k1.metric(f"Total HDD ({unit})", f"{summary['total_hdd']:,.1f}")
k2.metric(f"Total CDD ({unit})", f"{summary['total_cdd']:,.1f}")
k3.metric("Billing days", f"{summary['billing_days']:,}")
k4.metric("Weather model", params["weather_model"])
st.caption(
    f"Base temperature: {params['base_temperature_display']} {params['display_symbol']} "
    f"(canonical {params['base_temperature_celsius']} °C)  ·  "
    f"display unit: {params['display_unit']}  ·  "
    f"range: {params['start_date']} → {params['end_date']}"
)

st.divider()

# --- Location metadata --------------------------------------------------- #
st.subheader("Location")
st.markdown(f"**{loc['resolved_address']}**")
m1, m2, m3, m4 = st.columns(4)
m1.metric("Latitude", f"{loc['latitude']:.4f}")
m2.metric("Longitude", f"{loc['longitude']:.4f}")
m3.metric("Country", loc["country_code"])
m4.metric("Timezone", params["timezone"])

st.divider()

# --- Data-quality panel (all data_quality fields) ------------------------ #
st.subheader("Data quality")
if dq["day_count_ok"]:
    st.success(
        f"Day-count OK — returned {dq['returned_days']:,} of "
        f"{dq['expected_days']:,} expected day(s)."
    )
else:
    st.warning(
        f"Day-count mismatch — returned {dq['returned_days']:,} of "
        f"{dq['expected_days']:,} expected day(s)."
    )

q1, q2, q3, q4, q5, q6 = st.columns(6)
q1.metric("Hourly records", f"{dq['hourly_records']:,}")
q2.metric("Missing hourly", f"{dq['missing_hourly_values']:,}")
q3.metric("Interpolated", f"{dq['interpolated_hourly_values']:,}")
q4.metric("Expected days", f"{dq['expected_days']:,}")
q5.metric("Returned days", f"{dq['returned_days']:,}")
q6.metric("Partial days", f"{dq['partial_days']:,}")

st.caption(
    f"weather_model: `{dq['weather_model']}`  ·  timezone: `{dq['timezone']}`  ·  "
    f"day_count_ok: `{dq['day_count_ok']}`"
)
if dq["partial_day_dates"]:
    st.write("**Partial day dates:** " + ", ".join(dq["partial_day_dates"]))
else:
    st.caption("Partial day dates: none")

st.divider()

# Common slug for download filenames.
file_stub = f"degree_days_{_slug(loc['query'])}_{params['start_date']}_{params['end_date']}"

# --- Daily table + CSV --------------------------------------------------- #
st.subheader("Daily breakdown")
st.dataframe(daily_df, width="stretch", hide_index=True)
st.download_button(
    "Download daily CSV",
    # utf-8-sig so the °C / °F column headers render correctly in Excel.
    data=daily_df.to_csv(index=False).encode("utf-8-sig"),
    file_name=f"{file_stub}.csv",
    mime="text/csv",
)

st.divider()

# --- JSON export --------------------------------------------------------- #
st.subheader("Raw JSON payload")
with st.expander("Show JSON payload"):
    st.json(payload)
st.download_button(
    "Download JSON payload",
    data=json_str,
    file_name=f"{file_stub}.json",
    mime="application/json",
)
