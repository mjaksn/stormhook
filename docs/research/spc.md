# Storm Prediction Center products

Fetch window 2026-12-04 01:06Z to about 01:25Z (2026-12-03 US evening). Test point Norman, OK (35.2226, -97.4395). 49 requests, UA weather-research-client/0.1, none refused. Tornado Watch 707 and MDs 2483, 2484 were active. Raw responses were kept outside the repository.

## Conclusions
1. Primary source: per-day GeoJSON. `https://www.spc.noaa.gov/products/outlook/day{1,2,3}otlk_{cat,torn,wind,hail,cigtorn,cigwind,cighail}.{lyr,nolyr}.geojson` (Day 3: cat, prob, cigprob), and `day{4..8}otlk_prob.{lyr,nolyr}.geojson`. 0.4 to 6 KB. CloudFront, `Cache-Control: max-age=120`, CORS open, ETag and Last-Modified; If-None-Match and If-Modified-Since both returned 304.
2. Use `.lyr` (wedding cake, verified nested) and take the max at the point. `.nolyr` are donuts or C shapes with real holes.
3. Categorical DN: TSTM 2, MRGL 3, SLGT 4, ENH 5, MDT 6 (UNCONFIRMED live), HIGH 8 (UNCONFIRMED live; from GIS page shapefile DN table). Match on LABEL or an explicit table. Probabilistic DN = percent, LABEL "0.15", LABEL2 "15% Wind Risk".
4. Properties verbatim: `{"DN": 4, "VALID": "202612040100", "EXPIRE": "202612041200", "ISSUE": "202612040051", "VALID_ISO": "2026-12-04T01:00:00+00:00", "EXPIRE_ISO": "2026-12-04T12:00:00+00:00", "ISSUE_ISO": "2026-12-04T00:51:00+00:00", "FORECASTER": "Broyles", "LABEL": "SLGT", "LABEL2": "Slight Risk", "stroke": "#DDAA00", "fill": "#FFE066"}`. Coordinates [lon, lat]. `.lyr` always MultiPolygon.
5. Identity of a period = (product, EXPIRE at 12Z); version = ISSUE. Files from one issuance are not written atomically (cat lyr 00:55:04, nolyr 00:55:10, cigtorn 00:55:07): check ISSUE agrees across files.
6. Empty product: one feature, empty GeometryCollection, DN 0, LABEL "" (Day 4-8: LABEL "Predictability Too Low"). Still carries ISSUE/VALID/EXPIRE. No-thunder has no polygon.
7. CIG1/CIG2/CIG3 (conditional intensity groups) replace the old SIGN hatching; CIG1 DN 2 seen, CIG2/3 DN UNCONFIRMED. Seen again 2026-12-05 about 19:40Z: Day 1 tornado and hail and Day 2 tornado and wind each one CIG1 MultiPolygon, `LABEL` "CIG1", `LABEL2` e.g. "Tornado Conditional Intensity Group 1 Risk"; empty files as conclusion 6; still no CIG2 or CIG3.
8. Even-odd ray casting is enough: max 167 vertices, outer rings clockwise (reverse of RFC 7946), near-duplicate vertices, no antimeridian.
9. NWS ArcGIS MapServer `https://mapservices.weather.noaa.gov/vector/rest/services/outlooks/SPC_wx_outlks/MapServer` is official (linked from SPC GIS page), supports point query (`layer/query?geometry=lon,lat&geometryType=esriGeometryPoint&inSR=4326&spatialRel=esriSpatialRelIntersects&outFields=*&returnGeometry=false&f=json`), serves non-layered geometry, lags SPC by about 4 minutes, returns no metadata when the point is in nothing. Fallback only.
10. Terms: public domain (weather.gov/disclaimer), no implied endorsement, NWS name and logo trademarked; "If a Web Service isn't available users should limit the number of retries to 1 minute intervals"; may block IPs; "Timely delivery ... is not guaranteed". No SPC User-Agent rule found.

## Schedule (spc.noaa.gov/misc/about.html)
- "Day 1 Convective Outlook - 0600Z, 1300Z, 1630Z, 2000Z, and 0100Z"; "Day 2 ... 100 AM (CST and CDT) and 1730Z"; "Day 3 ... 230 AM (CST and CDT) and 1930Z"; "Day 4-8 ... 400 AM (CST and CDT)".
- Day 1 valid from issuance (06Z issuance from 12Z) to 12Z next day; Day 2 is 12Z to 12Z.
- Conflicts: a 2129Z Day 4-8 issuance existed as well as 1000 UTC (docs say once daily; UNCONFIRMED whether routine). MapServer description gives other times. ISSUE is earlier than nominal (1730Z run ISSUE 1711, file at 17:38:16). Do not poll on a fixed clock; poll with conditional GET.

## "Tomorrow" for a US Central user
- The period for local date T is VALID 12Z T to EXPIRE 12Z T+1, i.e. 06:00 CST T to 06:00 CST T+1 (07:00 CDT). Local midnight to 06:00 belongs to the previous period.
- "Tomorrow" (EXPIRE 12Z T+2) is in the day2 file from about 01:00 local to midnight, and in the day3 file from 00:00 to about 01:00 local.
- Rule: fetch day1, day2, day3 cat; select the one whose EXPIRE is 12Z on (target local date + 1).

## Probability to category tables (about/outlooks), columns no CIG / CIG1 / CIG2 / CIG3
- Tornado: 2% MRGL MRGL SLGT -; 5% SLGT SLGT ENH -; 10% SLGT ENH ENH ENH; 15% ENH ENH MDT MDT; 30% ENH MDT HIGH HIGH; 45% ENH MDT HIGH HIGH; 60% ENH HIGH HIGH HIGH.
- Wind: 5% MRGL MRGL SLGT -; 15% SLGT SLGT ENH -; 30% SLGT ENH ENH -; 45% ENH ENH MDT HIGH; 60/75/90% ENH MDT HIGH HIGH.
- Hail and Day 3 total: 5% MRGL MRGL SLGT; 15% SLGT SLGT ENH; 30% SLGT ENH ENH; 45% ENH ENH MDT; 60% ENH MDT MDT.

## Mesoscale discussions
- Text at `products/md/mdNNNN.html`: "Areas affected...", "Concerning...Tornado Watch 707...", "Valid 040021Z - 040145Z", "LAT...LON 31489058 ..." (LLLLOOOO, lat/100, lon -(x/100); west of 100W UNCONFIRMED).
- No GeoJSON. Polygons via `products/md/ActiveMD.kmz` (NetworkLinks to MDnnnn.kmz), the LAT...LON block, or MapServer `.../outlooks/spc_mesoscale_discussion/MapServer` ("Within 15 minutes a MD or MCD is issued"; point query UNTESTED).
- Watch probability wording: "WATCH UNLIKELY (5 or 20%)", "WATCH POSSIBLE (40 or 60%)", "WATCH LIKELY (80 or 95%)", "WATCH NEEDED SOON (95%)". Exact "Probability of Watch Issuance" line UNCONFIRMED.

## Watches
- Official definition is the WOU county list ("the official watch is defined by the counties in WOU"); parallelogram KMZ (`ActiveWW.kmz` -> `WW0707_SAW.kmz`) is approximate. WOU carries VTEC `/O.NEW.KWNS.TO.A.0707.261203T2030Z-261204T0400Z/`, updated at least hourly. WWP gives "PROB OF 2 OR MORE TORNADOES : 50%", "PARTICULARLY DANGEROUS SITUATION : NO". Use NWS API county alerts for "in a watch". RSS: spcwwrss.xml, spcpdswwrss.xml, spcmdrss.xml, spcrss.xml (hint only).

## Catalogue
- Storm reports: `climo/reports/today.csv`, `yesterday.csv` (+ filtered/raw/torn/hail/wind variants), three header sections, preliminary, 12Z to 1159Z. Rows UNCONFIRMED.
- Fire weather: `products/fire_wx/day{1,2}fw_{windrh,dryt}.{lyr,nolyr}.geojson`, Day 3-8 under `products/exper/fire_wx/`; DN 5 Elevated, 8 Critical, 10 Extreme; dry thunder 5 Isolated, 8 Scattered. Not fetched.
- Thunderstorm Outlooks (4 or 8 hour, 10/40/70%): machine form UNCONFIRMED. PWO issued for MDT/HIGH driven by tornado or wind.

## Triggers this source could support
Tomorrow's category at or above a level; upgrade/downgrade of the same period between issuances; hazard probability crossings; conditional intensity group at my point; an MD covering my point (optionally watch likely); SPC watch parallelogram (prefer NWS county alert); PWO issued with my point in MDT/HIGH; a storm report within N km today; fire weather Elevated/Critical/Extreme or dry thunder.

## Open questions
MDT/HIGH and CIG2/3 DN values live; afternoon Day 4-8 routine?; cat file with no thunder anywhere; archive naming beyond Day 3 (Day 3 verified: `products/outlook/archive/2026/day3otlk_20261203_1930_cat.lyr.geojson`); MD watch probability line; MD LAT...LON west of 100W; MD number reset; storm report rows; fire GeoJSON properties; MapServer geometry and outage behaviour; odd FORECASTER strings.
