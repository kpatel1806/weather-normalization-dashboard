# Weather Normalization (HDD / CDD)

Collects historical hourly temperatures for any U.S. or Canadian location and
computes Heating and Cooling Degree Days for weather normalization. Geocoding
uses OpenStreetMap **Nominatim** (via `geopy`); weather uses the free
**Open-Meteo Historical Archive API** (no API key required).

All internal calculations are stored in **Celsius** (canonical), for every
country; U.S. output is converted to Fahrenheit only at the display boundary.

## Quick start

```bash
pip install -r requirements.txt
python weather_normalization.py     # built-in demo (Toronto + Beverly Hills)
pytest -q                           # test suite (offline; no network)
```

```python
from weather_normalization import compute_weather_normalization

# Default model is era5_land (see below)
report = compute_weather_normalization("Edmonton, AB", "2024-01-01", "2024-12-31")
print(report.to_json())             # JSON payload incl. data_quality block
df = report.display_dataframe       # daily breakdown in the display unit
```

## Web dashboard (Streamlit)

A point-and-click frontend over the same backend lives in `streamlit_app.py`.

```bash
pip install -r requirements.txt
streamlit run streamlit_app.py
```

It opens in your browser and provides:

- **Inputs** (sidebar form): location, start/end dates, weather-model selector
  (ERA5-Land default, ERA5 option), an optional Celsius base-temperature
  override, and a strict day-count toggle.
- **Results**: KPI cards (Total HDD, Total CDD, billing days, model), location
  metadata, a full **data-quality** panel, the daily breakdown table, and
  **CSV + JSON downloads**.

The dashboard reuses the backend's caching hooks (a shared `InMemoryCache` wired
into the geocoder and weather client), so repeated queries are served from
cache. Set `NOMINATIM_USER_AGENT` to a real contact before any non-trivial use
(see the Nominatim note below).

## Weather model selection

The reanalysis model is **always sent explicitly** — this tool never rides
Open-Meteo's silent "best match".

### Why `era5_land` is the default

The default is **ERA5-Land** (~11 km / 0.1° land-surface resolution). This tool
performs *building-level* weather normalization, where a site's heating and
cooling load is driven by the **local land surface** — terrain, urban land,
coastal gradients — far more than by the broad synoptic grid. ERA5-Land resolves
that surface ~2.3× finer than ERA5 (0.25° / ~25 km), so the degree-days track
the actual building location more faithfully.

> **Caveat — land mask.** ERA5-Land only covers land. A grid cell that happens to
> fall offshore (some coastal sites) can return gaps; the tool repairs sporadic
> gaps with linear interpolation, but if a coastal location comes back sparse,
> rerun it with `weather_model="era5"`.

### When to use `era5` instead

Pass **`weather_model="era5"`** for:

- **Long-term climate-consistency** work and multi-decade trends — ERA5 covers
  **1940+**, ERA5-Land starts 1950.
- **Research comparisons** that must cite the canonical global reference
  reanalysis, or that compare against existing ERA5-based baselines.
- **Coastal/offshore** cells where the ERA5-Land land mask leaves gaps.

ERA5 is coarser (~25 km) but is the longest, most uniformly available, and most
widely cited record.

### Why `best_match` must not be used for final normalized reporting

Open-Meteo's default `best_match` **blends** IFS-HRES + ERA5 + ERA5-Land and can
select a **different source per location and per period**. That is convenient for
a quick look but disqualifying for normalization: a degree-day baseline must be
**reproducible and source-consistent**, or year-over-year and site-to-site
comparisons get contaminated by silent model switches. Choose `era5_land` or
`era5` explicitly — never `best_match` — for any reported figure.

## Geocoding (Nominatim): prototype vs. production

Geocoding hits the **public** OpenStreetMap Nominatim server through `geopy`.

**Prototype / low-volume use only.** The public endpoint enforces a strict usage
policy:

- **≤ 1 request/second** (the tool rate-limits to comply).
- A required, identifying **User-Agent**. Set it via the `NOMINATIM_USER_AGENT`
  environment variable. The public server returns **HTTP 403 "Access denied"**
  for the `example.com` placeholder domain and for the bare `python-requests`
  default — use a real contact or a descriptive app name.
- No SLA; bulk or heavy use will be rate-limited or blocked.

**For production**, do one or more of:

- **Self-host Nominatim**, or use a commercial geocoder with an SLA.
- **Cache aggressively.** Pass a `CacheBackend` (the bundled `InMemoryCache`, or
  a Redis/database implementation of the same `get` / `set` interface) to both
  the `GeoLocator` and the `OpenMeteoArchiveClient`. Geocode results and
  historical weather for a fixed past range are effectively immutable, so they
  cache extremely well.

```python
from weather_normalization import GeoLocator, OpenMeteoArchiveClient, InMemoryCache

cache = InMemoryCache()
geo = GeoLocator(cache=cache)              # User-Agent from $NOMINATIM_USER_AGENT
wx  = OpenMeteoArchiveClient(cache=cache)
```
