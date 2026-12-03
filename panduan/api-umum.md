# API endpoint umum (detail)

> Dipindah utuh dari CLAUDE.md pada 3 Des 2026 (baris 179–210 dan 579–626 versi lama) agar CLAUDE.md tetap ringkas. Isi tidak diubah selain link relatif yang disesuaikan ke `../`.

## API endpoints (all in app.py)

- `GET /api/config` — hands the Google Maps API key to the frontend.
- `POST /api/export` — dispatches on `format` (geojson/csv/gpx/wkt/shp) to
  `_build_*` helper functions. Add a new export format by adding a helper +
  a branch here.
- `POST /api/peta/cetak` — print the current map view to PDF (reportlab) or
  DOCX (python-docx); logic in [map_print.py](../map_print.py). The frontend
  (`print-map.js`) sends only what's inside the viewport: every active
  overlay layer's features + the *same* per-feature style its `setStyle`
  function returns on screen (so `_warna`/category colors carry over), plus
  usulan polylines (`pl.get("printInfo")`, set in usulan-inpres.js), routes
  and route markers. Server stitches an XYZ basemap (OSM / Esri Light Gray /
  Esri imagery — Google tiles can't be fetched server-side, and CARTO
  returns placeholder tiles without a registered Referer), draws vectors
  with Pillow (2x supersampled), places labels (polygon/line-rotated/point,
  simple collision check) and adds grid, north arrow, scale bar, legend,
  index map and attribute-table appendix. Label mode "nomor" numbers
  features (A1, B3…) to match the table rows. Gotcha: `ImageDraw` on an
  RGBA image *replaces* pixels instead of alpha-blending — draw semi-
  transparent things on a separate overlay then `alpha_composite`.
- `POST /api/analyze/road-classification` — samples up to 60 points along a
  route, queries OSM Overpass API (falls back across 3 mirrors, see
  `OVERPASS_MIRRORS`), nearest-way match via `shapely.strtree.STRtree`,
  classifies via `HIGHWAY_CLASSIFICATION` map. This mapping is a **best-effort
  approximation** of Indonesian road hierarchy (OSM has no official PUPR
  classification) — labelled "(perkiraan)" in the UI, keep it that way.
- `/api/usulan-inpres/*` — list/detail/nearby search, xlsx import (upsert)
  and export, per-usulan geometry and SHP export, and
  `GET .../{id}/ijd-score`. Geometry comes from the SITIA `kml_original_url`:
  fetched on first request, parsed by `_parse_kml_linestrings`, and cached in
  the `geom_geojson` column.
- `GET /api/data/tables` / `GET /api/data/{table}` — read-only paged table
  viewer behind the topbar "Data" button. Only tables whitelisted in
  `DATA_TABLES` in app.py are exposed — add new tables there.
- `GET /api/dalam-angka/list` / `.../preview` / `.../pdf` — topbar "Dalam
  Angka" panel (`static/js/dalam-angka.js`): search/browse every synced
  "\<Wilayah\> Dalam Angka \<tahun\>" BPS publication (`dalam_angka_publikasi`
  table, filled by `scripts/sync_dalam_angka_bps_api.py`, **not** whitelisted
  in `DATA_TABLES` — it has its own dedicated panel instead of the generic
  Data viewer). `/list` returns cached `url_publikasi` as-is (fast for
  hundreds of wilayah); `/preview` regenerates one fresh link on demand via
  `_dalam_angka_fresh_url()` since BPS's `download.php` token can expire.
  **`GET /api/dalam-angka/pdf` proxies the actual PDF bytes through the
  backend** rather than having the "Pratinjau" `<iframe>` embed the raw BPS
  URL directly — `webapi.bps.go.id` sits behind an Imperva/F5-style
  anti-bot WAF (`TS...` session cookies) that inconsistently blocks
  cross-origin iframe fetches but reliably allows requests carrying a normal
  browser `User-Agent` (`_BPS_DOWNLOAD_UA`, confirmed by direct testing
  24 Jul 2026: default-UA request → `403`, browser-UA request → `200`).
  The "Tab Baru" button still links directly to BPS (a top-level navigation
  behaves like a normal browser request, so it doesn't hit this issue).
- `GET /api/bps-subjek/{subcat,subject,var,{var_id}/tahun,{var_id}/turvar,
  {var_id}/turth,{var_id}/data}` — "Data per Subjek" tab inside the same
  Dalam Angka panel (still `dalam-angka.js`, not a separate frontend file):
  live drill-down through BPS's own subjek→subject→variabel→tahun hierarchy
  via the Web API dynamic-table model (`_bps_api_get`/`_bps_api_list_all` in
  app.py), independent of the `dalam_angka_publikasi` PDF catalog above.
  Requires `BPS_API_KEY` (503 without it). List responses (`subcat`/
  `subject`/`var`/`tahun`/`turvar`/`turth`) are cached forever in-memory per
  cache key (`_bps_subjek_cache`, restart to refresh); only the final
  `.../data` values call is uncached, since it's parameterized by the
  user's tahun/turvar/turth picks. `vervar.label` from BPS sometimes wraps
  province-level rows in `<b>` when one variable mixes provinsi and
  kab/kota granularity in the same table — `_bps_clean_wilayah_label`
  strips the tag and turns it into an `is_provinsi` flag rather than
  showing literal `<b>` text (frontend already HTML-escapes labels, so raw
  tags would otherwise render as visible markup, not bold).
- `GET /api/data/geo/provinces` / `GET /api/data/geo/kabupaten` — provinsi/
  kabupaten master (from `penduduk_kecamatan`, full national coverage) that
  drives the region-filter dropdowns in the generic "Data" table viewer
  (`DATA_TABLE_GEO`), separate from the IJD-specific
  `/api/usulan-inpres/provinsi` / `.../kabupaten` used by the usulan browse
  panel.
- `GET /api/usulan-inpres/{id}/dalam-angka` — resolves an usulan's
  kabupaten/kota to its BPS "Dalam Angka" publication link, so the usulan
  detail panel can offer a direct jump into the Dalam Angka viewer instead
  of the user having to search by region name themselves.
- `POST /api/penduduk-kecamatan/import` / `GET .../export/xlsx` — BPS
  population-per-kecamatan master (also loadable via the CLI script).
