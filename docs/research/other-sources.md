# Other public sources: a catalogue

Fetched 2026-12-04 about 01:00 to 01:15Z. UA weather-research-client/0.1, Norman, Oklahoma test point. Raw responses were kept outside the repository.

## Licence problems
- **Blitzortung: unusable.** contact.php verbatim: "It is not allowed to use our lightning data for storm warning systems ... even if the data are not obtained directly from our site but from third-party websites." Raw data "allowed only to the participants of the project"; compendium: "A commercial use of data from Blitzortung.org is prohibited." Rules out lightningmaps and mirrors.
- **Open-Meteo:** free tier "You may only use the free API services for non-commercial purposes", under 10,000 calls/day, 5,000/hour, 600/minute, CC BY 4.0 attribution ("Weather data by Open-Meteo.com"). Server is AGPLv3 (self-hostable).
- **AirNow:** API needs free key (401 without). Keyless `https://files.airnowtech.org/airnow/today/reportingarea.dat` (1.4 MB, pipe-delimited, lat/lon per reporting area). Data Exchange Guidelines PDF (Aug 2025): data "should be considered preliminary"; "should not be altered in any way"; displays/products "must indicate that these data are preliminary"; credit source agencies; signed form to dmc@airnowtech.org; "contact information must be kept current". Whether a personal relay needs the form: UNCONFIRMED.
- **PurpleAir:** key plus paid points (1M free on signup); ToS JS-rendered, UNCONFIRMED.
- **NASA FIRMS:** free MAP_KEY, "5000 transactions / 10-minute interval"; terms UNCONFIRMED.
- **USGS legacy WaterServices decommissioned 2027-02-22** (bulletin 2026-09-17: degradation from Nov 2026, outages Jan 2027; migrate to api.waterdata.usgs.gov). Do not build on it.
- General NOAA: weather.gov/disclaimer public domain, no implied endorsement, trademarked name/logo, retries at 1 minute intervals. NODD (AWS): "open to the public and can be used as desired", attribution requested. USGS: public domain. Per-product terms for SWPC, NHC, CO-OPS, HMS, NWPS not fetched (assumed).

## Summary table
| Source | Example trigger | Access | Auth | Point lookup | Lifecycle |
|---|---|---|---|---|---|
| WPC Excessive Rainfall Outlook D1-5 | Slight or higher ERO at my point Day 1 | ArcGIS `mapservices.weather.noaa.gov/vector/rest/services/hazards/wpc_precip_hazards/MapServer` layers 0-4 (point query confirmed: Day 3 "Marginal (At Least 5%)" at Norman); GeoJSON `wpc.ncep.noaa.gov/exper/eromap/geojson/Day{1..5}_Latest.geojson` | none | ArcGIS point query or local PIP | good; nested polygons (take max, UNCONFIRMED) |
| WPC WSSI / WSSI-P | WSSI Day 1 overall Moderate or worse | ArcGIS `vector/.../outlooks/wpc_wssi`, `wpc_wssi_p`; WSSI every 2 h, WSSI-P 4x daily | none | ArcGIS point query (positive hit not seen) | good |
| WPC PWPF, QPF | P(4 in snow) high; Day 1 QPF >= 2 in | ArcGIS `precip/wpc_prob_winter_precip`, `precip/wpc_qpf` | none | ArcGIS | scalar |
| NWS HeatRisk (experimental) | tomorrow HeatRisk >= 3 | ArcGIS ImageServer `experimental/rest/services/NWS_HeatRisk/ImageServer`; GeoTIFF/KML Day 1-7 | none | pixel identify (Day 2-7 selection UNCONFIRMED) | scalar per day |
| NHC | cone or TS-wind probability covers my point | `nhc.noaa.gov/CurrentStorms.json` (empty off season; schema from 2023 sample only), ArcGIS `tropical/.../NHC_tropical_weather/MapServer` (wind prob layers 395-397) | none | distance or ArcGIS point query | excellent (storm id, advNum) |
| NWPS gauges | nearest forecast gauge forecast to reach Minor | `api.water.noaa.gov/nwps/v1/` (`/gauges?bbox...`, `/gauges/{id}`, stageflow); NRCO2 categories action 93 minor 94 moderate 96 major 99 ft | none | bbox then nearest suitable gauge; many gauges `fcst_not_current` or `not_defined` | good (category state) |
| USGS Water Data (new) | stage above X ft | `api.waterdata.usgs.gov/ogcapi/v0/collections/latest-continuous` (self link says v1) | none; key for more | bbox then nearest | scalar |
| AirNow | AQI reaches USG | API or reportingarea.dat | key / none | lat/lon or nearest area | scalar, category as state |
| NDGD smoke/PM2.5/ozone forecast | smoke above X next 24 h | ArcGIS raster `air_quality/ndgd_smoke_sfc_1hr_avg_time` etc., 48 h hourly, 6Z and 12Z | none | pixel identify (untested) | scalar series |
| HMS smoke polygons | heavy smoke polygon over me | daily KML/shapefile at satepsanone.nesdis.noaa.gov | none | local PIP (includes smoke aloft) | weak |
| GOES GLM lightning | flashes within 10 km in 10 min | netCDF every 20 s on AWS `noaa-goes19` | none | distance filter | event stream, quiet-timer end; heavy for a Pi |
| SWPC | OVATION >= 10 at my cell; Kp forecast >= 6; G3 watch | `services.swpc.noaa.gov/products/noaa-planetary-k-index(-forecast).json` (now arrays of objects, `Kp` vs `kp`), `products/alerts.json` (serials, supersedes), `json/ovation_aurora_latest.json` (lon 0-359) | none | grid cell | alerts good; Kp scalar |
| EPA UV | UV >= 8 today | `data.epa.gov/efservice/getEnvirofactsUVDAILY/ZIP/{zip}/JSON` (ZIP, not lat/lon; hourly 404 at night) | none | ZIP | daily scalar, UV_ALERT boolean |
| NIFC WFIGS fires | wildfire within 25 km | ArcGIS FeatureServer `WFIGS_Incident_Locations_Current`, `WFIGS_Interagency_Perimeters_Current`; refreshed every 5 min, fall-off rules | none | distance query | excellent (UniqueFireIdentifier) |
| USGS earthquakes | M3+ within 150 km | FDSN query / GeoJSON feeds | none | radius | excellent; not weather (scope) |
| NOAA CO-OPS | water level above NWS minor | datagetter + floodlevels.json (datum UNCONFIRMED) | none | nearest station | coastal only |
| CPC 6-10/8-14, Hazards Outlook | Day 3-7 hazard over me | ArcGIS (point query confirmed) | none | ArcGIS | low value |
| Open-Meteo | gust > 50 mph next 12 h | JSON by lat/lon | none (non-commercial) | direct | scalar |
| MRMS MESH | radar hail >= 1 in | GRIB2 on AWS | none | grid cell | heavy (eccodes) |

## Open questions
ArcGIS mapservices vs product files as the long-term contract (rate limits, stability undocumented); ERO GeoJSON under /exper/; HeatRisk day selection and cadence; NWPS cadence and usage policy; USGS v0 vs v1 and keyless limit; AirNow form for personal use; PurpleAir ToS; lightning in scope (GLM heavy, Blitzortung excluded); EPA UV hourly; Open-Meteo non-commercial in distributed software; NHC live schema; earthquakes and CO-OPS scope. Not checked: InciWeb, HRRR-Smoke, commercial lightning, Pirate Weather, MET Norway.
