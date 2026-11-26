# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# analytic-maps (The Next - SiJalan)

FastAPI backend + vanilla JS frontend. Route planning on Google Maps, route
analysis, export to GIS formats, browsing/scoring of Inpres Jalan Daerah (IJD)
road proposals, and an AI chat assistant. UI/user-facing strings, code
comments, and docstrings are in Indonesian.

This file covers the file map and run instructions. For design rationale
and reusable patterns, see `docs/ARCHITECTURE.md`; for change recipes, see
`CONTRIBUTING.md`; for hard-won gotchas, see `docs/MEMORY.md`; for adding an
IJD scoring parameter specifically, use the `ijd-scoring-parameter` skill
(`.claude/skills/`). For the known fairness/data-quality trade-offs of the
scoring methodology itself (not implementation bugs), see
`docs/analisis_keadilan_kemanfaatan_skoring.md` before "fixing" something
that's actually a documented, deliberate trade-off. `docs/verifikasi_*.md`
are manual hand-computed verifications of specific usulan against the DB —
the pattern to follow when asked to re-verify a score end-to-end.

## Run

Windows: the bare `python` command resolves to the Microsoft Store alias
stub unless the venv is activated first — activate before running anything:

```
.venv\Scripts\Activate.ps1         # PowerShell; may need Set-ExecutionPolicy -Scope Process RemoteSigned first
python app.py                      # uvicorn with reload, port from .env (default 8000)
```

Requires `.env` (copy from `.env.example`):

- `GOOGLE_MAPS_API_KEY` — mandatory. `/api/config` returns 500 without it,
  which breaks the whole frontend (the Maps JS SDK is loaded dynamically via
  that endpoint, see static/index.html).
- `APP_USERNAME`/`APP_PASSWORD` — optional login gate in front of the entire
  app (static files + every `/api/*` route). **21 Aug 2026: credentials
  moved to a `users` table** (`scripts/schema_users.sql`, role
  `admin`|`user`, password hashed via `auth.py`'s stdlib `pbkdf2_hmac`, no
  new dependency) — these two env vars are now only a one-time seed for the
  first admin account, read by `_seed_initial_admin_user()` on startup when
  `users` is still empty. Manage accounts afterward with
  `scripts/manage_users.py` (add/passwd/role/list/remove), not `.env`. Auth
  is disabled (same as leaving both blank used to do) whenever the `users`
  table is empty/unreachable — same "no login prompt without explicit
  config" default as before. Role `user` is view-only: `_require_admin()`
  gates `POST /api/usulan-inpres/import` (403 for non-admin); the frontend
  hides the "Import XLSX" button for that role too (`state.auth` populated
  from `GET /api/auth/me`, `applyAuthRestrictions()` in state.js).
  **4 Oct 2026: third role `umum`** (deck "20261002 Preparation,
  Implementation and Validation of IJD" p. 5). It can see data, including IJD
  usulan, Riwayat Program and Tren Biaya, but not penilaian results:
  - `auth_middleware` returns 403 for `_PATH_PENILAIAN` (IJD score, NPR,
    prioritas nasional, pagu/alokasi, laporan-daerah-prioritas,
    penilaian-bappenas, biaya acuan, `data/penilaian_bappenas_ai`). Add new
    penilaian routes to that regex.
  - Chat refuses `hitung_skor_ijd_usulan` and SQL on `penilaian_bappenas_ai`
    via the `_PERAN` ContextVar in chat_providers.py.
  - Existing `user` accounts are deliberately unchanged; assign `umum` with
    `manage_users.py role <u> umum`. No CHECK constraint, so no migration.

  **Same day, landing page SiJalan vs Sikon** (`#modeOverlay`, state.js
  `bukaPilihanMode`/`pilihMode`/`setAppMode`), following the deck p. 5 mockup:
  - It shows BEFORE login. Each card's "Login" button opens the login form for
    that app; the mode is kept in `sessionStorage` across the post-login
    reload.
  - Background is `static/img/login-bg.jpg`, a compressed copy of root
    `bg.png`. The login form uses a light card on the same background.
  - SiJalan is IJD penilaian, with the moda select locked to IJD. Sikon covers
    all sectors and hides penilaian UI client-side (`aksesPenilaian()`).
  - Role `umum` can only pick Sikon.
  - `usulanToolbarSync()` sets toolbar visibility per moda, then
    `applyAuthRestrictions()` only hides.
  **Same
  day: HTTP Basic Auth's native browser popup replaced with a custom login
  form** (`#loginOverlay` in index.html) — `auth_middleware` in app.py
  (renamed from `basic_auth_middleware`) now gates only `/api/*` (static
  files, including index.html itself, are always reachable so the SPA
  shell can load and show the form pre-auth), verifies a signed session
  cookie (`auth.create_session_token`/`verify_session_token`, HMAC-SHA256,
  12h TTL, `SESSION_SECRET` env var — falls back to a random per-process
  value if unset, meaning sessions don't survive a restart unless it's
  set) set by `POST /api/auth/login`, and deliberately omits
  `WWW-Authenticate` on 401 so the browser's native popup doesn't layer on
  top of the custom form. A Basic Auth header is still accepted as a
  fallback (`_resolve_identity()`) for script/curl callers. `POST
  /api/auth/logout` clears the cookie; `GET /api/auth/me` is exempt from
  the gate (always answers, `{username, role, auth_required}`) so the
  frontend can check login state before authenticating.
- `PG_HOST/PORT/USER/PASS/DB` — PostgreSQL connection (default db
  `route_gis`). Usulan-Inpres browsing, IJD scoring, the Data viewer, chat
  DB tools, and the `Maps/` overlay layers (`map_layers`/`map_layer_meta`)
  all need it; route planning/export works without it. Migrated from MySQL
  24 Jul 2026 (see `docs/migrasi_mysql_ke_postgresql.md`) — `MYSQL_*` vars
  are legacy/unused, kept in `.env` only as a fallback pointer to the old
  MySQL instance during the post-migration grace period.
- Chat provider keys, all optional: `GROQ_API_KEY`, `GROK_API_KEY`,
  `OPEN_AI_API_KEY`, `CLOUDE_API_KEY` (Anthropic — yes, spelled with OU;
  don't "fix" the name without migrating existing `.env` files),
  `DEEPSEEK_API_KEY` (+ optional `DEEPSEEK_MODEL`), `GEMINI_API_KEY`.
  `/api/chat` tries them in the `_chat_providers` order until one succeeds
  (see `_call_chat`); with zero keys the chat panel is dead but the rest of
  the app works.

Deps: `requirements.txt`, venv at `.venv/` (already gitignored).

## Architecture (near-single-file backend + PostgreSQL, no ORM)

- [app.py](app.py) — the backend. FastAPI app, all routes, all GIS logic,
  IJD scoring. Still the file to start reading in — don't go looking for a
  `routers/` or `services/` dir. A few pieces have been extracted into their
  own modules (see below) but nothing resembling a framework of packages;
  when in doubt, the code you're looking for is in app.py.
- [chat_providers.py](chat_providers.py) — chat assistant LLM-provider logic
  (Groq/Grok/OpenAI/Claude/Gemini calls, `_call_chat` fallback chain, the
  read-only DB tool functions). Extracted out of app.py; the `POST /api/chat`
  route itself stays in app.py and just calls
  `chat_providers._call_chat(...)`. Imports from app.py (usulan_inpres CRUD
  helpers) are done lazily inside functions, not at module top-level, to
  avoid a circular import — app.py imports `chat_providers` at top-level.
- [db.py](db.py) — the `db_cursor()` contextmanager (see below).
- [auth.py](auth.py) — password hashing + signed session tokens (see login
  gate under Run). [road_safety.py](road_safety.py) /
  [urban_darat.py](urban_darat.py) — Darat-moda profile builders (logic only;
  routes stay in app.py, see "Multi-modal transport data").
- No test suite and no linter/build step: verify by hitting endpoints, or
  `scripts/smoke_check.py --save` / `--check` for a before/after diff.
- [map_layer_labels.py](map_layer_labels.py) — `MAP_LAYER_LABELS` /
  `_map_layer_label`, shared between app.py and
  `scripts/import_maps_to_postgis.py`.
- Database: PostgreSQL via `psycopg` (v3), raw parameterized SQL through the
  `db_cursor()` contextmanager in [db.py](db.py) — `%s` placeholders (same
  as the old MySQL driver, unchanged). Schemas live in PostgreSQL itself
  (created by `scripts/migrate_pg_01_schema.py`, introspected from the old
  MySQL schema); the `scripts/schema_*.sql` files under
  [scripts/](scripts/) are now historical column documentation only — not
  executed by any live code path. Tables are populated by the import/
  extract scripts there, not by the app (exception: the app upserts via
  `/api/usulan-inpres/import` and caches fetched KML into
  `usulan_inpres.geom_geojson`). Migrated from MySQL 24 Jul 2026 — see
  `docs/migrasi_mysql_ke_postgresql.md` for the conversion checklist and
  MySQL-idiom rewrites (`ON DUPLICATE KEY UPDATE`→`ON CONFLICT`, `IN %s`
  tuple-expansion→`= ANY(%s)`+list, `DIV`→`/`, etc.) — useful context if a
  script still shows MySQL-flavored SQL in a comment/docstring.
- [static/index.html](static/index.html) — one page, no build step, no framework.
- [static/js/](static/js/) — frontend logic, split into plain `<script>` files
  (no bundler, no ES modules) loaded in dependency order from index.html:
  `state.js` (global `state` object, toast/status) → `utils.js` (formatting
  helpers) → `data-viewer.js` (topbar "Data" table browser; independent of
  Google Maps) → `map-bootstrap.js` (Maps init, geocoding) → `points.js`
  (origin/destination/waypoints, markers) → `routing.js` (Directions calls,
  route computation) → `drawing.js` (polylines, hover) → `maps-overlay.js`
  (topbar layer picker; toggles reference SHP layers from `Maps/` on/off as
  `google.maps.Data` overlays) → `map-tools.js` (ArcGIS-style identify/
  select/measure tools + overlay legend) → `route-list.js` (result list +
  analysis panel) → `analysis.js` (admin region / road classification
  panels) → `usulan-inpres.js` (Inpres match + browse/detail) →
  `usulan-pilihan.js` (summary + numbered badges for the multi-selected
  usulan, hooked from the end of `renderUsulanMultiBar()`; Rp/km uses
  `panjang_penanganan_pemda`, and ruas length/kemantapan count each ruas
  once across packages) → `dalam-angka.js` (topbar "Dalam Angka" BPS publication search/preview
  panel; independent of Google Maps, same pattern as data-viewer.js) →
  `program-ijd.js` → `logic-frame.js` (both after usulan-inpres.js, they reuse
  its helpers) → `chat.js` (chat panel, grounded in the currently viewed route) →
  `export.js` → `print-map.js` (toolbar "Cetak peta" dialog, see
  `POST /api/peta/cetak`) → `layer-label.js` (right-click layer menu: labels,
  label/icon size) → `main.js` (reset, top-level event binding, and the
  mobile "..." topbar dropdown — `.topbar-more`, `display:contents` on
  desktop so it's visually a no-op there, collapses secondary nav buttons
  into a dropdown under 900px). All files share the same global
  scope — add a new script tag in index.html (in the right position relative
  to its dependencies) rather than reintroducing a single monolithic file.
- [static/css/style.css](static/css/style.css)
- Static files are served by mounting `StaticFiles` at `/` — **must stay the
  last route registered** in app.py, or it will shadow `/api/*` routes.

## API endpoints (all in app.py)

- `GET /api/config` — hands the Google Maps API key to the frontend.
- `POST /api/export` — dispatches on `format` (geojson/csv/gpx/wkt/shp) to
  `_build_*` helper functions. Add a new export format by adding a helper +
  a branch here.
- `POST /api/peta/cetak` — print the current map view to PDF (reportlab) or
  DOCX (python-docx); logic in [map_print.py](map_print.py). The frontend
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
- `GET /api/usulan-inpres/{id}/ijd-score?tahun=` — "Prioritisasi Teknokratik"
  scoring per the IJD policy document (default `tahun=2026`, `2025` also
  available). Weights/values are **data, not code**: rows in the
  `ijd_scoring_rules` table (`schema_ijd_scoring.sql` for 2025,
  `schema_ijd_scoring_2026.sql` for 2026 — a new policy year means a new
  seed file + `INSERT`, not a code change) keyed by `tahun_berlaku`. The set
  of parameters shown is `set(rules) | set(IJD_PENDING_PARAMETERS)` for that
  year, not a hardcoded A-F loop — this is why F (present in 2025) cleanly
  disappears in 2026 instead of showing as "belum tersedia". 2026 computes
  A (A1 tematik + A2 konektivitas + A3 kawasan tematik via `kawasan_tematik`
  (kabupaten-level, works without `kode_kecamatan`) **and**
  `kecamatan_data_turunan.potensi_*` (kecamatan-level, needs
  `usulan_inpres.kode_kecamatan` — silently falls back to the kabupaten-level
  match alone when it's NULL, which lowers A3/A without marking A
  `"tersedia": false`) + A4 data dukung), B, C, D, and E; F was removed
  from the 2026 policy. **A (`_ijd_score_tematik_v2`) promoted to official
  29 Jul 2026** (explicit user/kaidah-owner confirmation, during a
  technocratic-score validation report exercise, see `docs/validation-
  report/`): `_IJD_SCORERS["A"]` now points to `_ijd_score_tematik_v2`, not
  the older `_ijd_score_tematik` (kept in code as reference/history, no
  longer called). The only behavioral change is A1/A2 (the single-column
  thematic-category lookup, weighted 40%/30% respectively): confirmed
  policy is that A1 "TEMATIK SiTIA" and A2 "TEMATIK KONEKTIVITAS" read
  **only** `usulan_inpres.tematik_kawasan_kompetensi` — the 27.7.26
  KERANGKA PENGGUNAAN DATA UNTUK APLIKASI CPIT.xlsx source document says
  literally "Kesesuaian Tematik diambil dari SiTIA pada kolom AL" with no
  mention of any fallback. The old `_ijd_score_tematik` additionally fell
  back to `tematik_kawasan_balai` then `tematik_kawasan_pemda` when
  `_kompetensi` was empty — that fallback is now confirmed **not** to be
  policy-sanctioned for A1/A2 and is no longer used in production. **A3
  (tematik tambahan, `kawasan_tematik`/`kecamatan_data_turunan.potensi_*`)
  and A4 (data dukung, `jenis_data_dukung_tematik_kompetensi`) are
  completely unaffected** — neither ever used the Balai/Pemda fallback
  to begin with, so this promotion changes nothing about their logic.
  National impact: 1,229/3,072 usulan (40%) have `tematik_kawasan_
  kompetensi` NULL and previously scored A1/A2 via Balai (302) or Pemda
  (927) fallback under the old function; those now report A entirely
  `"tersedia": false`. **A3/A4 do NOT independently rescue A** — both
  functions `return` immediately once A1/A2 fails to resolve, before the
  A3/A4 lookup code is ever reached (verified against all 370 sampled
  records in the validation report, zero exceptions) — there is no path
  where A scores off A3/A4 alone while A1/A2 is unresolved. **`_ijd_bulk_cache`
  is stale after this change** (in-process, same limitation as always —
  see below) — restart the server to pick up new scores; exports
  generated before the restart still reflect the old fallback-enabled A.
  **A1/A3 per-category tiered weighting confirmed intentional, NOT a bug
  (30 Jul 2026)**: the 27.7.26 KERANGKA doc's rule "opsi penilaian hanya
  bisa bobot maks atau 0" was initially misread as "every matched category
  scores the same full parameter weight" — briefly applied as a data-only
  `UPDATE ijd_scoring_rules SET nilai = <full weight>` for the 4 A1
  sub-categories (`Kawasan Industri Prioritas`, `Kawasan Transmigrasi`,
  `Swasembada Pangan - Kawasan Mendukung Program MBG`, legacy `Kawasan
  Strategis Daerah`) and 3 A3 sub-categories (`A3_KI_PRIORITAS`,
  `A3_TRANSMIGRASI`, `A3_PKPN`) that carry a reduced per-category weight
  (e.g. A3 Kawasan Industri Prioritas = 50, PKPN = 25, out of a 100-point
  in-parameter scale). **Reverted the same session** after being shown the
  source sheet's actual A3 table: the differing weights (100/75/50/25 per
  category) are the sheet's own deliberate scheme, not worked-example
  filler — confirmed by the sheet's own tie-break instruction ("gunakan
  Kawasan Industri karena nilai bobotnya (50) lebih besar dari PKPN dengan
  nilai bobot (25)"), which explicitly compares those *different* numbers
  to pick a winner among multiple matching categories. The correct reading
  of "bobot maks atau 0" is per-category: a given category contributes
  either its own fixed weight or 0, never an interpolated value — which is
  exactly what the code already did before this investigation. `nilai`/
  `kondisi_label` for all 7 affected `ijd_scoring_rules` rows were restored
  to their original tiered values.
  **B (`_ijd_score_kemantapan_v2`) promoted to official 29 Jul 2026**
  (same session, explicit user/kaidah-owner confirmation): `_IJD_SCORERS
  ["B"]` now points to `_ijd_score_kemantapan_v2`, not the older
  `_ijd_score_kemantapan` (kept in code as reference/history, no longer
  called). Formula unchanged in shape (`(kondisi_baik_km +
  kondisi_sedang_km) / denominator × 100`, <60%→TIDAK_MANTAP(100),
  ≥60%→MANTAP(60)) — the only change is the **denominator**: confirmed to
  be `panjang_ruas_km` (the ruas's own official SITIA length), not
  `kondisi_baik_km + _sedang_km + _ringan_km + _berat_km` (sum of the
  four self-reported condition columns) as the old function used. The
  27.7.26 KERANGKA PENGGUNAAN DATA UNTUK APLIKASI CPIT.xlsx source states
  the rule as "(panjang baik + panjang sedang) / panjang ruas total ×
  100" — "panjang ruas total" is now confirmed to mean `panjang_ruas_km`.
  `pct_mantap` is clamped to 100% (a handful of rows report condition
  lengths that sum past their own official ruas length — a genuine
  source-data inconsistency, same clamp pattern as `_kemantapan_ruas_
  fakta`). Nationwide (rechecked 29 Jul 2026 against the current
  3,072-usulan dataset), this reclassifies 23/2,068 comparable usulan
  (1.1%) between MANTAP/TIDAK_MANTAP, and clamps 37 usulan whose raw
  `pct_mantap` would exceed 100% — small in volume but a real behavior
  change for those rows. **Far more consequential**:
  `_ijd_score_kemantapan_v2` requires `kondisi_baik_km`/
  `kondisi_sedang_km` to be **non-NULL** (not just non-zero) to report
  available, stricter than the old function's `float(x or 0)` coercion
  (which only failed when *all four* condition columns were null/zero).
  This alone pushes B-unavailable from 226/3,072 (7.4%) under the old
  formula to **794/3,072 (25.8%)** under the new one — B is now
  unavailable for roughly 1 in 4 usulan nationally, not 1 in 14. Every
  downstream consumer of "Kelengkapan Data Skor Teknokratis" (bulk
  export, dashboard, `docs/validation-report/`) needs to be read against
  this new baseline, not the pre-29-Jul-2026 one.
  **C (`_ijd_score_kemanfaatan`) is 3 independently-
  gated subs, not all-or-nothing** (changed 2026-07-22): A1 Kepadatan
  (35%) prefers kecamatan-level `kecamatan_data_turunan` via
  `usulan_inpres.kode_kecamatan`, and — **with explicit user sign-off,
  not the default pattern for new sub-parameters** — falls back to a
  labelled kabupaten-average proxy (`SUM(jumlah_penduduk) /
  SUM(luas_km2_derived)` across `bps_kecamatan_demografi`, always tagged
  "PROKSI kabupaten" in `keterangan` since it's not literal policy-doc
  wording, Table 4 is explicitly per-kecamatan for A1) when
  `kode_kecamatan` is NULL; A2 Produktivitas/IP (23%,
  `bps_kabupaten_padi` + `bps_kabupaten_indeks_penanaman`) and A3
  Kendaraan/km (30%, `bps_kabupaten_kendaraan` ÷ `bps_kabupaten_jalan`)
  are genuinely kabupaten-level and resolve `kode_kab` via the same
  `kab_by_wilayah`/`wilayah_mapping` fallback as A3 above and NPR
  (`_bappenas_kode_kab`) — no proxy caveat needed there, they're already
  at the right granularity. C only reports `"tersedia": false` when
  *none* of its subs resolved (nationally ~0.4% of usulan, vs. 100%
  before the 2026-07-22/23 changes). Every
  component that lacks a data source reports `"tersedia": false` with a
  specific reason instead of contributing 0 — `skor_ternormalisasi_100`
  is normalized against `bobot_tersedia`, not 100.
  **`usulan_inpres.kode_kecamatan` / `lanjutan_ijd_2025` / `geom_geojson`
  are NOT backfilled by the xlsx import** — they're set by
  `spatial_join_kecamatan.py` (after `fetch_kml_massal.py`) and
  `import_dpp_ijd_2025.py` respectively; if a fresh reimport of
  `usulan_inpres` leaves those columns NULL nationally, rerun that
  pipeline (see `docs/MEMORY.md` for the exact order and for the
  `sitia.binamarga.pu.go.id` reachability gotcha that can block the
  KML-fetch step) before treating a nationwide drop in A1/A3 (not C as a
  whole anymore) as a scoring bug —
  `docs/verifikasi_ijd_ciparay_cikumpay.md` and
  `docs/verifikasi_npr_ciparay_cikumpay.md` both hit and document this
  exact scenario (22 Jul 2026 re-validation).
  **C (`_ijd_score_kemanfaatan_v2`) promoted to official 29 Jul 2026**
  (same session, explicit user request): `_IJD_SCORERS["C"]` now points
  to `_ijd_score_kemanfaatan_v2`, not the older `_ijd_score_kemanfaatan`
  described in the paragraph above (kept in code as reference/history, no
  longer called). Whole-formula replacement, not a tweak: v2 sums 5
  independently-gated sub-scores — C1 Jumlah Penduduk (35%, total
  penduduk YANG DILALUI RUTE across every kecamatan in
  `usulan_kecamatan_dilalui`, **not** kepadatan/km² of one dominant
  kecamatan), C2 Indeks Penanaman (11%, kabupaten IP as a ratio to the
  national max IP), C2 Produksi (12%, `bps_kabupaten_padi.produksi_ton`
  — a sub the old function never had at all), C2 Luas Lahan (12%,
  `bps_kabupaten_indeks_penanaman.lahan_baku_sawah_ha` — also never
  existed in the old function), C3 Kepemilikan Kendaraan/km (30%, same
  ratio metric as before) — every sub scored via the CPIT 27.7.26 sheet's
  "Equal Interval Range dibagi rata jadi 4" quadrant method (25/50/75/100)
  instead of the old function's fixed Tabel 4 PDF thresholds. C1 and C3
  are quadrant-per-**provinsi**; C2 Produksi and C2 Luas Lahan are
  quadrant-per-**nasional** (no per-provinsi qualifier in the sheet note
  for those two rows) — asymmetric on purpose, confirmed 27 Jul 2026.
  **C1's quadrant boundaries are NOT stable over time** — they're
  recomputed from the current min/max of total-penduduk-dilalui across
  *all* usulan in the same province every time the score runs (not a
  cached constant), so one usulan's C score can shift purely because a
  *different* usulan in the same province got new routing/population data
  — a real behavioral difference from every other promoted parameter
  (A/B/D/E), which are all stable absolute-threshold/flag formulas.
  Accepted knowingly at promotion time (explicit user confirmation after
  being shown this caveat), not an oversight — don't "fix" it into a
  fixed threshold without being asked. C2 Produksi/Luas Lahan's national-
  quadrant reading and their exact source columns are still flagged
  "asumsi pembacaan kerangka, belum dikonfirmasi ulang pemilik kaidah" in
  their own docstrings even after promotion — the promotion is about
  which formula runs in production, not a claim that every reading
  ambiguity is resolved. Bulk/export path (`_ijd_score_bulk_rows`)
  batches all 5 subs' national/per-provinsi ranges and per-kabupaten raw
  values into `ctx` once per request (`c1_total_penduduk_dilalui`,
  `c1_kuadran_by_provinsi`, `c2_ip_by_kab`, `produksi_kuadran_nasional`,
  `c2_produksi_by_kab`, `luas_lahan_kuadran_nasional`,
  `c2_luas_lahan_by_kab`, `c3_kuadran_by_provinsi`, reusing the existing
  `kendaraan_per_km_by_kab` for C3) — same "batch instead of per-row
  query" pattern as every other bulk ctx key, avoids N+1 across ~3,000
  usulan. **`_ijd_bulk_cache` is stale after this change** (same
  in-process limitation as always) — restart the server to pick up the
  new C formula; exports/previews generated before the restart still
  reflect the old Tabel-4 C. The per-case A-E breakdown tables already
  written into `docs/validation-report/*_5_ruas_per_provinsi_ijd2026.md`
  (and the two main EN/ID validation reports) were generated **before**
  this promotion and still show the old C formula's Total C/kontribusi
  values — only the reference-only "C2 — Produksi/Luas Lahan
  (eksperimental)" rows added afterward already reflect v2's numbers.
  **D (`_ijd_score_koridor_v2`) promoted to official 28 Jul 2026** (explicit
  user request, same session that added the "PETA KORIDOR" map overlay
  layer above): `_IJD_SCORERS["D"]` now points to `_ijd_score_koridor_v2`,
  not the older `_ijd_score_koridor` (kept in code as reference/history,
  no longer called). Adds a 4th tier "koridor tidak langsung" (75, DB
  sub_kode `TIDAK_LANGSUNG` seeded into `ijd_scoring_rules` — sourced from
  the CPIT framework doc, not PDF Tabel 5, kept transparent in the SQL
  comment) on top of the existing 100/50/0: usulan route within 50m of
  `map_layers` layer `'PETA KORIDOR'` geometry, checked after the exact
  `kode_koridor`→`bappenas_koridor` match and before the old Balai/proxy
  fallback chain. **Radius check is PRECOMPUTED, not a live query**
  (settled 28 Jul 2026, same session, after two rounds of query
  optimization — 280s → ~53s via `ST_DWithin(geometry,...)` planar +
  batched `MATERIALIZED` spatial JOIN — still wasn't good enough since it
  re-ran on every cold `_ijd_bulk_cache` miss). `scripts/spatial_join_
  koridor_radius.py` fills `usulan_inpres.koridor_radius_50m` (TEXT,
  nullable — nearest `PETA KORIDOR` `NO_KORIDOR` within 50m, or NULL) ONCE,
  same pattern as `kode_kecamatan`/`spatial_join_kecamatan.py`.
  `_ijd_score_koridor_v2` just reads that column now — **zero spatial
  query at scoring time**, national bulk went from ~53s to ~5s. Re-run the
  script (idempotent, only fills NULLs; `--force` recomputes everything)
  after `fetch_kml_massal.py`/reimporting `usulan_inpres`/reimporting the
  PETA KORIDOR layer, or the column stays stale for new/changed rows —
  same "rerun the pipeline" caveat `kode_kecamatan` already has. Full
  detail: `docs/checklist_implementasi_cpit.md` §"D Koridor 'tidak
  langsung' ... DIPROMOSIKAN RESMI". `@app.on_event("startup")`
  `_warm_ijd_bulk_cache_nasional()` (near the top of app.py) still
  pre-computes the nasional/2026 bulk result in a background thread on
  boot so even that ~5s never hits a real user, though it matters much
  less now than when it was written against the ~53s number — server
  itself stays responsive to other requests immediately (<5s), only that
  cache slot warms in the background. A request landing before warm-up
  finishes still computes normally (race, not a bug) — restart re-triggers
  warm-up (cache is in-process, lost on restart same as always).
  **`_ijd_bulk_cache` invalidation is narrow** — only `POST /api/usulan-
  inpres/import` (added same session), `POST /api/bappenas-lokus-a/import`,
  and the penilaian-bappenas AI-narasi endpoints call `.clear()`. Data
  changes made OUTSIDE the running app process — any `scripts/*.py` run
  from the CLI (`import_maps_to_postgis.py`, `import_peta_koridor_to_
  postgis.py`, `spatial_join_kecamatan*.py`, `fetch_kml_massal.py`, etc.) —
  **cannot** reach into the live process's in-memory dict to invalidate it;
  there is no cross-process signal for that.
  **`_IJD_BULK_CACHE_TTL_DETIK` (added 30 Jul 2026, explicit user request)
  closes this gap with a 600s (10 min) expiry**, not a cross-process
  signal: entries are stored as `(result, timestamp)`, and a lookup past
  the TTL is treated as a miss and recomputed — so a CLI-side data change
  is visible to every endpoint within at most 10 minutes without needing a
  server restart, no matter which script touched the data. This was
  motivated by a real incident (29-30 Jul 2026): staging's
  `bps_kabupaten_padi` was resynced via `psql` directly (not through the
  app), and the running server kept serving pre-sync IJD scores
  indefinitely since nothing ever called `.clear()`. TTL is a deliberate
  trade-off over a DB-backed version counter (rejected: would need
  touching a dozen+ import/spatial-join scripts to stay correct, and
  missing even one silently reintroduces this exact bug) — 10 minutes
  balances "staff don't need a manual restart to see new data" against
  "repeated preview/export navigation in one working session still hits
  the cache" (national bulk is tens of seconds uncached, see
  `_ijd_score_bulk_rows` docstring). Same limitation still applies to
  `_map_layer_geojson_cache` (not touched by this change) — TTL wasn't
  requested there.
  See `.claude/skills/ijd-scoring-parameter/` before touching this.
  `GET /api/usulan-inpres/ijd-score/preview` / `.../export/xlsx`
  (`_ijd_score_bulk_rows`) rank usulan nationally and per-provinsi via
  `_ijd_ranking_sort_key()`. **Ranking basis changed 22 Jul 2026 (explicit
  user request): sorts by NPR score descending** (the alternative/
  experimental model below, `_compute_npr`), **not** `skor_ternormalisasi_100`
  A-E teknokratis anymore — before that, it briefly used a "complete-data
  usulan first" rule on the teknokratis score (see
  `docs/verifikasi_ijd_ciparay_cikumpay.md`), which is now superseded; don't
  reintroduce it without checking `_ijd_ranking_sort_key()`'s current
  docstring first. The teknokratis score is still fully computed and shown
  (see columns below), just no longer the sort key. `provinsi`
  is a repeatable query param (`?provinsi=A&provinsi=B`, multi-select in the
  UI) normalized/cache-keyed by `_normalisasi_provinsi_multi()` — empty is
  nasional, one or more names filter to those provinces (`WHERE provinsi IN
  %s`). The export also carries a `Kelengkapan Data Skor Teknokratis` column
  (which A-E parameters, if any, are missing — **still teknokratis-based**,
  unrelated to the NPR ranking change above), a `Temuan Data Quality — Outlier
  Produksi Kecamatan` column (`IJD_OUTLIER_PRODUKSI_AMBANG`: flags
  `bps_kecamatan_potensi_tematik` production values that are implausibly
  large — a known, still-unfixed `extract_dalam_angka.py` parser bug, see
  `docs/verifikasi_npr_ciparay_cikumpay.md` §3), a `PENILAIAN PRIORITASI
  USULAN NASIONAL` + `RANKING NASIONAL` column pair (the `skor-prioritas-
  nasional` formula below, batched via `spn_by_id`/`spn_rank_by_score`
  rather than queried per row — same reasoning as the teknokratis ctx
  batching above), and — added 22 Jul 2026 alongside the ranking-basis
  change, so the old basis stays legible — a `Skor Teknokratis A-E
  (Ternormalisasi 0-100)` column plus `Skor NPR (Eksperimental...)` /
  `Kategori NPR (Eksperimental)` columns (NPR total only; the full 27-column
  SI/SC breakdown stays exclusive to `/npr/export/xlsx` below). Only the
  checked (`[v]`) checklist lines are kept in the Aspek A/Aspek B export
  columns — unmatched criteria are dropped, not listed as `[ ]`.
  `GET /api/usulan-inpres/ijd-score/dashboard` — KPI/top-10/komposisi
  summary reusing `_ijd_score_bulk_rows`, behind the navbar "Dashboard Skor
  IJD" button. `avg_total`/komposisi/`cakupan_komponen` still use
  `skor_tertimbang` sum of available teknokratis components (deliberately
  not `skor_ternormalisasi_100` — renormalizing would let a sparse-but-lucky
  usulan outrank a fully-scored one). **`top10` was switched to NPR-score
  ranking 22 Jul 2026** to stay consistent with the export's ranking-basis
  change above — it's the one exception in this endpoint that isn't
  teknokratis-based.
- `GET /api/usulan-inpres/{id}/skor-prioritas-nasional` /
  `GET /api/prioritas-nasional` — national priority score (70% teknokratis +
  10% PU + 10% Bappenas + 10% Kemenko per the 14072026 document) and the
  national ranking; Bappenas/Kemenko indication columns are imported but
  still empty in the 15 Juli snapshot, so they currently score 0.
- `GET /api/pagu-provinsi` / `GET /api/alokasi-2-lapis` — provincial
  indicative budget (partial score: A1 road-length + A2 road unsoundness
  `kemantapan_ijd_2026` + A3 kawasan pangan (proxied by ATR/BPN sawah area,
  `si_lahan_sawah_provinsi`) + A4 fiscal capacity, renormalized shares;
  only A5 Indeks Kemahalan Konstruksi still missing, no source found yet)
  and the two-layer allocation simulation on top of the national ranking.
  Both label themselves "perkiraan/parsial" — keep that.
- `GET /api/logic-frame?tahun=` — the "Logic Frame IJD" modal (button
  `#btnLogicFrame`, [static/js/logic-frame.js](static/js/logic-frame.js);
  deck "20261002 ..." p. 2 & 4). It shows Input → Proses → Output.
  - Inputs are `_LF_INPUT` (table + optional `usulan_inpres` filter). Each
    input's status (tersedia/parsial/kosong/belum) is counted live from the
    DB, never hardcoded.
  - Proses are `_LF_PROSES`. A–E labels and weights come from
    `ijd_scoring_rules`. Cakupan per parameter is parsed from the
    "Kelengkapan Data" column of the cached national bulk score.
  - Outputs are `_LF_OUTPUT` and open the existing views.
  - Add an entry there when a new data source or score is added.
  - Its second tab is the first UI for `/api/pagu-provinsi` (Pagu Provinsi,
    optional alokasi nasional in Rp T). That tab is hidden without penilaian
    access.
- `GET /api/usulan-inpres/{id}/npr` / `GET /api/usulan-inpres/npr/preview` /
  `GET /api/usulan-inpres/npr/export/xlsx` —
  NPR (Nilai Prioritas Ruas), an **alternative/experimental** scoring model
  from `docs/kajian_metodologi_skala_prioritas_ruas.md`, not an official
  policy and entirely separate from the IJD Prioritisasi Teknokratik A-E
  score above. 70% Skor Intensitas (population + kuintil-nasional
  perkebunan production) + 30% Skor Cakupan (6 kawasan-tematik/lokus/simpul
  categories, reusing `kawasan_tematik`/`bappenas_lokus_a`/
  `simpul_transportasi`). The `/preview` bulk endpoint must go through
  `_npr_bulk_ctx()` to batch the per-row DB lookups instead of querying per
  usulan — same pattern as `_ijd_score_bulk_rows`'s ctx.
- `GET /api/bappenas-lokus-a/kriteria` / `POST .../import` — list the Aspek
  A Bappenas lokus criteria (`bappenas_lokus_a` table, ~13 kriteria: LOKPRI,
  PKPN, PKSN, KI Prioritas, BBM 1 Harga, KPP_DESA, etc.) with row counts,
  and let a user re-upload the source xlsx for one criterion (DELETE+INSERT
  for that `kriteria` only). Parsing logic lives once in
  `scripts/import_bappenas_lokus_a.py` (`KRITERIA_SOURCES`); this endpoint
  imports that module rather than duplicating the per-sheet regex/matching
  rules. Browsed via the navbar "Lokus Bappenas" button (separate from the
  generic "Data" viewer, `data-viewer.js` `dataViewerOpenLokusBappenas()`).
- `GET /api/laporan-daerah-prioritas/{dashboard,distribusi,preview,
  export/xlsx}` / `GET .../detail/{kode_kab}` — "Laporan Prioritas" navbar
  button: per-kabupaten/kota (not per-usulan) aggregate of Aspek A (15
  Bappenas lokus checklist criteria from `bappenas_lokus_a` +
  `kawasan_tematik`, `LAPORAN_ASPEK_A`) + Aspek B (Daya Ungkit Ekonomi,
  reworked 2026-07-21 to reuse NPR's Skor Intensitas/Skor Cakupan
  0-100 scoring and its `_npr_kelas_cache` verbatim via
  `LAPORAN_ASPEK_B`/`_LAPORAN_ASPEK_B_SI_SOURCE` so the two features stay
  consistent from one source). The combined "total" (`_LAPORAN_MAKS_TOTAL`
  = 15 + 100) sums two different scales as-is — a deliberate rough
  Tinggi/Sedang/Rendah bucketing, not a normalized single score. `/export/xlsx`
  follows the official `docs/docs/Laporan Prioritas.xlsx` column layout
  exactly (`_laporan_export_template_cols`) and Aspek B is intentionally
  dropped from that export (still shown in the UI Dashboard/Checklist tabs).
- `GET`/`POST /api/usulan-inpres/{id}/penilaian-bappenas` — AI-generated
  draft of the Bappenas qualitative assessment (aspek A/B points + narrative,
  cached in `penilaian_bappenas_ai`). Uses `_llm_plain()` — the tool-less
  provider fallback chain. Always labelled as an AI draft in the UI; keep it
  that way. Aspek A/B checklist scoring itself is rule-based (not LLM),
  cached in `aspek_a_checklist`/`aspek_a_total_kriteria` and
  `aspek_b_checklist`/`aspek_b_total_indikator` — the LLM only writes the
  narrative prose (`aspek_b_narasi_ai`), fed by `_bappenas_fakta_pendukung()`
  which assembles kecamatan/kabupaten BPS figures plus four dedicated fakta
  helpers: `_kemantapan_ruas_fakta` (% tidak mantap = `(kondisi_ringan_km +
  kondisi_berat_km) / panjang_ruas_km` — a different denominator than the
  official IJD parameter B score, by explicit user request, clamped to
  100%), `_konektivitas_jalan_fakta` (from `usulan_konektivitas_jalan`, the
  same table NPR's "Konektivitas Jaringan Jalan" uses), `_simpul_transportasi_fakta`
  (nearest airport/port + distance from `simpul_transportasi_kecamatan_radius`,
  kecamatan-level with actual `jarak_km` — finer-grained than the kabupaten
  ada/tidak used elsewhere), and `_kecamatan_dilalui_fakta` (every kecamatan
  the route crosses via `usulan_kecamatan_dilalui`, not just the single
  dominant `kode_kecamatan`, plus their combined population). Each helper
  returns `None` when its source table has no row for that usulan, so the
  prompt never fabricates a fact. `POST .../penilaian-bappenas/bulk` drives
  this per-provinsi in small batches (`_PENILAIAN_BULK_BATCH = 5` — shrunk
  repeatedly from 30 after audits found larger batches made the model skip
  per-usulan checklist items; resume-able unless `force=true`), one LLM call
  per request, frontend polls until `sisa=0`.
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
- `POST /api/chat` — chat assistant, logic lives in `chat_providers.py`
  (route/dispatch stays in app.py, `chat()` returns `{"reply", "actions"}` —
  see below for `actions`). Providers are tried in order
  Claude → DeepSeek → Groq → Grok → OpenAI → Gemini depending on which API
  keys exist (`_llm_plain` in app.py has its own order: Groq → Grok →
  OpenAI → Claude → DeepSeek → Gemini).
  The model gets a compact context of the currently viewed route plus
  `CHAT_TOOLS`: three original fixed read-only helpers (search/detail/
  KML-geometry of usulan, calling existing parameterized-query functions)
  **plus**, added 27 Jul 2026 on explicit user request (superseding the old
  "never give the model free-form SQL" stance):
  - `daftar_tabel_database` — schema introspection (list tables, or columns
    of one table).
  - `jalankan_query_sql` — arbitrary single-statement `SELECT`/`WITH` across
    every table in `public`, capped at 200 rows, 8s `statement_timeout`.
    Genuinely free-form SQL, not a query builder — the safety model is two
    independent layers, not "trust the regex": (1) text validation rejects
    multiple statements and any DDL/DML keyword anywhere in the string
    (`_SQL_KEYWORD_TERLARANG`), but (2) the real backstop is
    `SET TRANSACTION READ ONLY` issued before the query runs, which
    PostgreSQL itself enforces against every write path — including a
    data-modifying CTE smuggled inside a syntactically-SELECT statement
    (`WITH x AS (DELETE ... RETURNING *) SELECT * FROM x`) that would slip
    past a keyword-only filter. Verified directly: same statement run
    without the keyword-regex layer still gets rejected by Postgres with
    `ReadOnlySqlTransaction`. Don't remove the `SET TRANSACTION READ ONLY`
    call thinking the regex alone is sufficient.
  - `hitung_skor_ijd_usulan` — IJD teknokratik score isn't stored anywhere
    (computed on-the-fly by a weighted multi-component formula), so
    `jalankan_query_sql` can't answer score questions at all; this calls
    `usulan_inpres_ijd_score`/`_compute_ijd_score` directly instead of
    letting the model guess at replicating the algorithm via SQL.
  - `daftar_layer_peta_overlay` / `analisa_spasial_usulan` — spatial
    questions against the map overlay layers (`map_layers`, real PostGIS
    geometry) for a given usulan's route: nearest-N features + distance +
    intersection test, via `ST_GeomFromGeoJSON` cast (done in SQL, not
    Python/shapely, so none of the shapely/numpy MultiPolygon-from-dict bugs
    elsewhere in this codebase apply here) and a KNN `<->` ORDER BY so it
    uses `idx_map_layers_geom` instead of a full scan. Usulan route geometry
    itself (`usulan_inpres.geom_geojson`) is plain JSON text, not a native
    geometry column — that's why this needs its own tool rather than being
    answerable through `jalankan_query_sql`. `daftar_layer_peta_overlay`
    exists because the model needs the exact `(provinsi, kabupaten, layer)`
    triple first (reuses `maps_provinces`/`maps_kabupaten`/`maps_layers`
    directly) — **gotcha**: national flat buckets (`BANDARA`, `JALAN
    NASIONAL`, `BATAS PROVINSI`, etc.) have `kabupaten=""` as their one
    real, non-omittable value, not "no kabupaten yet" — the tool
    distinguishes this by checking `kabupaten is None` (not given) vs
    `kabupaten == ""` (given, flat bucket), not a truthiness check; a
    truthiness check silently gets stuck one level too shallow, which is
    the exact bug this was fixed from. In practice this 3-hop discovery
    (list buckets → list sub-wilayah → list layers → query) is only
    reliably chained by stronger models — observed gpt-4o-mini give up and
    report "no data" without ever calling `analisa_spasial_usulan` for the
    empty-kabupaten case, consistent with the same-model checklist-skipping
    behavior already documented for the bulk Bappenas narrative above.
  - `tampilkan_usulan_di_peta` — **not** in `CHAT_TOOL_DISPATCH`, registered
    in `CLIENT_ACTION_TOOLS` instead: this is the first "AI can act, not
    just answer" tool (27 Jul 2026). When the model calls a
    `CLIENT_ACTION_TOOLS` name, `_run_tool_call` records
    `{"nama", "argumen"}` into a per-request `actions` list (created fresh
    inside each `_call_openai_compatible`/`_call_openai_responses`/
    `_call_gemini`/`_call_claude` — deliberately NOT a module-level global,
    since FastAPI serves concurrent `/api/chat` requests) instead of
    dispatching server-side, and feeds the model a synthetic
    `{"status": "diteruskan_ke_frontend_untuk_dieksekusi"}` result so it
    still composes a normal closing sentence. `_call_chat` now returns
    `(text, actions)`; the `/api/chat` route returns both; `chat.js`'s
    `CHAT_CLIENT_ACTIONS` dispatch table (keys **must** stay in sync with
    `CLIENT_ACTION_TOOLS`) executes them — currently just
    `loadUsulanDetail(id)` (draws the route + opens its attribute panel,
    reusing the same function the "Jelajahi Usulan Inpres" browse panel
    already uses). Add new UI-facing tools by: adding the tool schema to
    `CHAT_TOOLS`, adding its name to `CLIENT_ACTION_TOOLS`, and adding a
    matching entry to `CHAT_CLIENT_ACTIONS` in chat.js — no other provider
    code needs to change, they all thread `actions` generically.
  - `tampilkan_layer_batas_administratif_usulan` — second UI-action tool
    (27 Jul 2026), but a different shape than `tampilkan_usulan_di_peta`:
    it's a **hybrid**, registered in both `CHAT_TOOL_DISPATCH` (runs
    server-side first) and `_TOOLS_NEED_ACTIONS_PARAM` (also gets the
    `actions` list passed in as a kwarg so it can append to it itself).
    Added because letting the model resolve the map-overlay `(provinsi,
    kabupaten, layer)` triple itself via `daftar_layer_peta_overlay` before
    calling a plain client-action tool was exactly the 3-hop chain
    `analisa_spasial_usulan` already struggles with — this tool takes
    `(id, level)` where `level ∈ {kecamatan, kabupaten, provinsi}`, resolves
    the usulan's own provinsi/kabupaten_kota from `usulan_inpres` and
    matches it against `map_layer_meta` server-side (ILIKE, handles the
    `KABUPATEN`/`KOTA` prefix stripping the same way
    `import_batas_administrasi_kecamatan.py`'s `kabupaten_label()` produces
    it), then appends a **generically-named** `tampilkan_layer_peta_overlay`
    action (not `tampilkan_layer_batas_administratif_usulan` — the tool name
    the model calls and the action name the frontend executes are
    deliberately different here) with the already-resolved, guaranteed-valid
    triple. `chat.js`'s handler for it just calls the existing
    `showMapLayer(provinsi, kabupaten, layer)` from maps-overlay.js — same
    function the overlay tree checkboxes use, works whether or not that
    panel is currently open. `BATAS PROVINSI` (flat national bucket,
    `kabupaten=""`, one layer) needs no resolution at all.
  OpenAI additionally gets `web_search_preview`; the system prompt tells the
  model whether web search is available.
  **Analytic mode (28 Sep 2026, see `docs/kajian_chat_analitik_kebutuhan_biaya.md`):**
  every `jalankan_query_sql` result is stored in full (≤20,000 rows) as a
  *dataset* by [chat_dataset.py](chat_dataset.py) on disk under
  `.cache/chat_dataset/` (not in memory: staging runs 2 uvicorn workers, so
  a download can land on the other worker), 7-day expiry. The model only sees
  a 40-row preview plus `dataset_id`. Hybrid tools `tampilkan_tabel` /
  `buat_grafik` / `tampilkan_di_peta` / `buat_laporan` validate the dataset
  server-side and emit UI actions that chat.js renders as cards (table,
  Chart.js chart, `google.maps.Data` layer, Word download). Download routes
  are `GET /api/chat/dataset/{id}[/geojson|/export?format=xlsx|csv|geojson]`
  and `/api/chat/file/{id}`. Chat replies are rendered with marked +
  DOMPurify (CDN), with `renderMarkdownLite` as the fallback. Claude is now
  **first** in `_chat_providers` (default `claude-opus-5`).
  **DeepSeek (7 Oct 2026)** is second: OpenAI-compatible
  (`api.deepseek.com/chat/completions`) via `_call_openai_compatible`, default
  `deepseek-v4-pro` (`deepseek-flash` is cheaper). Thinking mode is on by
  default; assistant messages carry `reasoning_content` and the tool loop
  already sends them back whole. Both models passed the SAR multi-step
  example that gpt-4o-mini failed while Claude/Grok credit was empty.
  **Transparent gateway (7 Oct 2026, Tahap 1 of
  `docs/kajian_agentic_workflow_fitur_ai.md`):**
  - `_chat_providers()` now returns `(nama, model, fn)`.
  - `_call_chat` returns `(teks, actions, meta)`. `meta` holds the provider and
    model that answered, `cadangan` (a provider ahead of it failed) and
    `gagal_sebelumnya` (short reasons from `_ringkas_alasan`, e.g. "saldo/kredit
    habis"), plus duration, tokens, tools and SQL. The per-request trace lives
    in ContextVar `_JEJAK`.
  - Provider failures are printed to the server log instead of being
    swallowed. The 502 detail uses the short reasons.
  - `/api/chat` returns `meta` (without tools/SQL). chat.js shows "dijawab
    oleh <model>" and a "model cadangan" badge.
  - Every question is logged to `chat_log` (`scripts/schema_chat_log.sql`),
    which the app creates on first use. Rows are pruned after 180 days at
    startup. Logging failures never fail the answer. `chat_log` is blocked
    from the chat SQL tool, like `users`.
  - `GET /api/chat/status-provider` (admin; `?paksa=1` bypasses the 5-min
    cache) pings each provider with a tiny request. In chat.js it's the
    activity icon in the chat header, shown to admin only.
  **Guardrails, all motivated by observed gpt-4o-mini failures while the
  Claude API balance was empty:**
  (1) a "PETA DATA" cheat-sheet (which table or `map_layers` group holds
  pelabuhan, bandara, Basarnas, KA, koridor, jalan) because weak models skip
  the catalog tool and guess. **Since 7 Oct 2026 (Tahap 4a)** it lives in
  [chat_pengetahuan/](chat_pengetahuan/), one `*.md` per topic with
  `kata_kunci` frontmatter. `_pilih_catatan` inserts at most 3 notes whose
  keywords appear in the question (only titles when none match). For Claude
  they go outside the cached system block. The folder must be deployed with
  chat_providers.py, or the model silently loses every note.
  **Tahap 4b (8 Oct 2026), learning loop:**
  - `_pengetahuan()` reloads notes when a file changes, so no restart is
    needed.
  - Unmatched notes are listed as `judul [nama]`, and the model can fetch one
    with the tool `baca_catatan_pengetahuan`.
  - `chat_log` gains `catatan`, `direvisi`, `sql_galat`, plus 👍/👎 from
    `POST /api/chat/umpan-balik`. Only the asker can rate a row. The answer
    text is stored only for 👎.
  - `scripts/belajar_catatan_chat.py` collects failed cases (chat_log +
    uji_chat `.json`). A DeepSeek agent checks the DB read-only and writes
    drafts to `chat_pengetahuan/_usulan/` with `status: usulan`, which chat
    never reads. Evidence SQL is re-run by the script into `.bukti.md`.
  - A human promotes a draft with `--terima <draf>`, then reruns uji_chat;
  **Conversation context (8 Oct 2026):**
  - Each answer gets a `memori` (tool + SQL + 5 preview rows per step, ≤4,000
    chars, built by `_langkah_ringkas` from `_JEJAK["langkah"]`). `/api/chat`
    returns it top-level.
  - chat.js stores it on the message and sends it back as a `<memori>` block
    for the last 3 answers only. History is capped at 20 messages.
  - `_call_chat` seeds `_HASIL_TOOL` with those blocks, so reused numbers
    aren't flagged as a fabricated table. It also strips any `<memori>` the
    model echoes.
  - The header button `#chatBaru` starts a new conversation. The
    conversation is kept per tab in `sessionStorage`.
  - Context chips (`#chatKonteks`, `chatKonteksBagian`) show what is sent:
    rute, the opened usulan and active layers. A clicked chip is not sent.
  - The "Asisten AI" callout (`#chatInfoAi`) shows after **every login**
    (9 Oct 2026; it used to show once per user per browser).
    `handleLoginSubmit` sets the `sessionStorage` flag `CHAT_INFO_AI_KUNCI`
    before its reload, and `chatTampilkanInfoAi` consumes it once. Plain
    reloads and mode switches don't re-show it. With auth disabled, it shows
    once per tab.
  - Chat map results (`state.chatLayers`) are NOT in `state.mapLayers.active`
    (that drives LOD refetch from `/api/maps/layer`). They join the legend via
    `chatLayerTampil()` in `updateMapLegend` and the print dialog via
    `printCollectChat`. A new `tampilkan_di_peta` hides earlier chat layers;
    before, "10 rute teratas" was drawn on top of every route from the
    previous answer.
  (2) `_periksa_tabel_karangan` flags markdown tables whose text cells don't
  appear in any tool result from that request (a fabricated "Pelabuhan 1 |
  Lokasi 1" table was observed);
  (3) `_rapikan_jawaban` strips invented image/link markdown and auto-adds a
  table card when the model forgets `tampilkan_tabel`;
  (4) `users` / `psc119_layanan` are blocked in SQL.
  **Road routing in chat (8 Oct 2026):** hybrid tool `rute_jalan(asal, tujuan[≤5])`.
  - The server gets road km and minutes (car, no traffic) from the public OSRM demo
    server (`_OSRM_RUTE`), plus the straight-line distance. Those numbers go to the
    model.
  - It emits `tampilkan_rute_jalan`, which carries the OSRM geometry. chat.js
    `chatTampilkanRuteJalan` draws it with Google Directions (`directionsRequest`,
    routing.js) and falls back to the OSRM line. So the popup's numbers (Google)
    can differ slightly from the answer's (OSRM).
  - The result is a chat layer, so it shows in the legend and print. The card
    links to Google Maps and OSM directions.
  - System prompt point 5 no longer says "no routing engine".
    `_periksa_jawaban` asks for a revision when a route question gets no
    `tampilkan_rute_jalan`.
  - Chat points (routes and `tampilkan_di_peta`) use the overlay glyph icons
    (`chatGlyphTeks` → `POINT_GLYPH_RULES`), picked from the label value, then the
    label column name, then the title. Points get permanent labels when there are
    ≤80 of them.
- `GET /api/maps/provinces` / `GET /api/maps/kabupaten` / `GET /api/maps/layers`
  / `GET /api/maps/layer` — drive the topbar reference-map overlay. **As of
  24 Jul 2026 these query PostGIS (`map_layers`/`map_layer_meta` tables,
  `scripts/schema_map_layers_postgis.sql`), not the `Maps/` folder on disk**
  — `Maps/` itself is untouched (still the source of truth, gitignored,
  ~2.1GB) but is only read directly anymore by
  `scripts/import_maps_to_postgis.py` and the older `scripts/spatial_join_*.py`
  / `scripts/import_*.py` pipeline scripts that predate this migration
  (`_resolve_map_dir`/`MAPS_DIR`/`_batas_kec_shp` in app.py stay file-based
  on purpose, for those scripts' `from app import ...`). `map_layers` is one
  generic table (`provinsi`, `kabupaten`, `layer`, `attrs JSONB`, `geom
  geometry(Geometry,4326)`) rather than one table per layer, because every
  RBI `.shp`'s attribute columns differ — app.py never depended on specific
  column names anyway (`maps_layer()` just re-serializes `attrs` as GeoJSON
  `properties`), so this changes nothing observable. `map_layer_meta` is a
  fast provinsi/kabupaten/layer listing index (feature_count, size_mb,
  source_shp) so `maps_provinces`/`maps_kabupaten`/`maps_layers` don't have
  to scan the geometry table. `_map_layer_label` (now in `map_layer_labels.py`,
  shared with the import script) derives an Indonesian display name from the
  RBI code prefix via `MAP_LAYER_LABELS` (extend that dict for new layer
  codes). Geometry is simplified server-side (`ST_SimplifyPreserveTopology`)
  for layers with >3000 features (`feature_count` from `map_layer_meta`,
  cheaper than a live count) and the assembled GeoJSON is cached in-memory
  per (provinsi, kabupaten, layer) in `_map_layer_geojson_cache` — restart
  the server to pick up a re-import. `Maps/JALAN PROVINSI/` and
  `Maps/JALAN TOL/` are flat (no kabupaten subfolder) national road layers —
  imported with `kabupaten=""`, same fallback `maps_kabupaten` already used
  pre-migration; prefer flattening a new source to the plain
  provinsi/kabupaten shape over adding a special case (see `docs/MEMORY.md`
  §"Maps/ overlay").
  **Per-provinsi split + zoom LOD (3 Oct 2026, map speed, Tahap 1):**
  - National flat buckets (JALAN NASIONAL, PELABUHAN, TITIK POTONG, ...) now
    show "Seluruh Indonesia" + one entry per provinsi in the tree. The provinsi
    name works as a *virtual kabupaten* (key `(bucket, "Aceh", layer)`), so
    mapLayerKey, print and SHP export need no changes.
  - `scripts/build_map_layer_wilayah.py` fills `map_layers.wilayah_provinsi
    text[]` from BATAS PROVINSI polygons. A line crossing a border goes to
    every provinsi it touches and is not clipped. Points just offshore get the
    nearest provinsi within ~11 km; the rest get `'{}'`.
  - `_map_layer_sumber()` resolves real and virtual keys. A bucket that still
    has NULL rows falls back to national-only. **Rerun the script after
    reimporting any flat bucket.**
  - Only the tree asks for the split (`per_provinsi=1`). The chat tool
    `daftar_layer_peta_overlay` still sees the flat bucket as-is.
  - `/api/maps/layer?lod=0|1|2`: heavy line/polygon layers (≥50k vertices)
    are simplified to 0.01° / 0.002° at zoom ≤6 / 7–9. maps-overlay.js swaps
    features on `idle` (`refreshMapLayerLod`), skipping layers with an active
    identify/selection. Other layers always get lod 2 with
    `lod_tersedia:false`, so the client never refetches them.
  - Jalan Nasional nasional: 1.71 → 0.59 MB gz at lod 0. Wilayah SAR:
    3.48 → 0.03 MB.
  **`GET /api/maps/layer/export/shp`** (28 Sep 2026) — download button (icon,
  `.maplayer-download`) added next to every layer row in the Overlay Peta
  tree (`maps-overlay.js`): zips a SHP of that one layer's FULL-resolution
  geometry (no `ST_SimplifyPreserveTopology`, unlike the on-screen
  `/api/maps/layer`) plus every attribute column from `attrs` JSONB, apa
  adanya. Shapefile's DBF format caps field names at 10 characters and one
  geometry type per file — `_shp_nama_kolom_aman()` truncates/dedupes names
  (`KAMUS_KOLOM.txt` inside the zip maps them back to the original attribute
  name, same convention as the `KAMUS_KOLOM.txt` files written by
  `import_*_to_postgis.py` scripts), and rows are forced via
  `ST_CollectionExtract` to whichever geometry dimension (point/line/polygon)
  is most common in that layer — a handful of layers (e.g. `SUBKLASTER`) have
  a few stray `GeometryCollection` rows left over from a `dissolve()`/`union()`
  step at import time; those rows are silently dropped rather than failing
  the whole export (count is reported in `KAMUS_KOLOM.txt`: "N dari M").
  Frontend: the download button sits inside the same `<label>` that wraps the
  layer's visibility checkbox, so its click listener is bound directly to the
  button (not delegated to the tree container) and calls
  `preventDefault()`/`stopPropagation()` there — a listener delegated to an
  ANCESTOR of the `<label>` fires too late to stop the browser's native
  label→checkbox click-forwarding.
  The "BATAS KECAMATAN" overlay (provinsi bucket fixed to that literal
  string, `BATAS_KEC_DIRNAME` in app.py) is sourced from
  `Maps/BATAS_ADMINISTRASI.gdb` (BIG file geodatabase, layer
  `ADMINISTRASI_KECAMATAN_AR`, 7283 definitive kecamatan polygons — replaced
  the old Dukcapil Dec 2019 SHP 26 Jul 2026), imported by
  `scripts/import_batas_administrasi_kecamatan.py`. Unlike every other
  `map_layers` source, this one has real per-polygon province/kabupaten
  attributes (`WADMPR`/`WADMKK`), so the import script writes them straight
  into the `kabupaten`/`layer` DB columns (kabupaten=real provinsi name,
  layer=real kabupaten/kota name) instead of stuffing them into `attrs` —
  the generic `maps_provinces`/`maps_kabupaten`/`maps_layers`/`maps_layer`
  endpoints then serve the provinsi→kabupaten→kecamatan-polygon hierarchy
  with **zero special-casing**, unlike the old SHP (no province/kabupaten
  columns at all, forced a virtual-hierarchy hack with name-matching against
  `penduduk_kecamatan` and a homonym-disambiguation heuristic — both gone
  now that the source carries ground truth). `KODE_KECAMATAN` (used by the
  identify popup's DB join) is still matched by name against
  `penduduk_kecamatan` at import time — the source's own `KDCPUM` column is
  a *Kemendagri* code, not BPS (verified 0% direct overlap with
  `kode_kecamatan`), so name-matching (now scoped per real kabupaten, ~96.6%
  hit rate, better than the old ~89-96%) is still required, just no longer
  ambiguous across regions. Geometry is `.simplify()`d at import time (not
  read time): the per-kabupaten feature counts here never cross the
  `maps_layer()` "simplify if >3000 features" threshold, but this source is
  far more vertex-dense than the old SHP, so it needs simplification
  regardless to stay light client-side. `_batas_kec_index()`/
  `_batas_kec_layer_geojson()` still exist in app.py (now just plain
  DB-column queries, no Python-side geometry surgery) purely for
  `scripts/import_indeks_penanaman_raster.py`'s reuse — not called by the
  maps endpoints anymore. `_batas_kec_shp()` (the *old* Dukcapil SHP, read
  straight off disk) is untouched and still feeds
  `spatial_join_kecamatan*.py`/`spatial_join_simpul_transportasi.py` (which
  set `usulan_inpres.kode_kecamatan`/`usulan_kecamatan_dilalui`, feeding IJD
  scoring) — that pipeline is deliberately a separate decision from the map
  overlay swap above and hasn't been repointed at the new gdb source.
  Kecamatan crossed by the currently displayed usulan route are recolored
  client-side (`updateKecamatanLintasan` in maps-overlay.js, now keyed off
  the `"BATAS KECAMATAN::"` layer-key prefix rather than a `BATASKEC__` raw
  layer name), and the identify popup joins the feature to DB tables via
  `GET /api/kecamatan/{kode}/data?tabel=` (whitelist `KECAMATAN_JOIN_TABLES`).

## Deck "20261007 PENAMBAHAN PENYEMPURNAAN SIJALAN" (7 Oct 2026)

Requests from `docs/07102026/` (deck + downloaded `VfM-koridor-kirim
bappenas.xlsx`, `Jalan Tol/`). Done and browser-verified:
- **Legend scroll:** `.map-legend-pilihan` now shrinks/scrolls inside the 70vh
  legend. It used to overflow the panel with 30 selected usulan.
- **% mantap per ruas:** `usulanKemantapan()` in usulan-inpres.js mirrors
  `_ijd_score_kemantapan_v2` exactly ((baik+sedang)/panjang_ruas_km, cap 100,
  <60 = tidak mantap; 2,068/2,068 match). It appears in the detail panel, the
  line popup and the print attributes. 91 usulan have all four kondisi = 0;
  those get a note.
- **Lulus/tidak lulus palette:** multi-select colors come from
  `USULAN_MULTI_WARNA_LULUS` (cool) vs `_TIDAK_LULUS` (warm), keyed on
  `seleksi_sistem`. The legend shows the counts.
- **Print icons:** point icons (pesawat, jangkar, …) are rasterized to PNG in
  the browser (`printSiapkanIkon`, print-map.js) and sent once per unique
  icon in `CetakPetaRequest.ikon`. map_print.py pastes them on the map and in
  the PDF/DOCX legend. Circles remain the fallback.
- **Road hierarchy + visibility:** `JALAN_KELAS` in maps-overlay.js colors
  tol red, nasional green, provinsi blue, kab/kota yellow and desa grey.
  zIndex is 3–8, above polygons (0) and the crossed-kecamatan highlight (now
  1), but below usulan lines (20–30). Kab/kota road layers are classified per
  ruas: status column first, then RBI fungsi (jalan lain/setapak/lingkungan
  = desa). This was verified against Kota Tasikmalaya attrs. PETA KORIDOR is
  magenta.
- **Dashed corridor/plan lines (12 Oct 2026, slide 3):** `google.maps.Data` has
  no line patterns, so maps-overlay.js draws them itself:
  - Which lines: every PETA KORIDOR and Koridor AWP-1 line, every layer whose
    name starts with "Rencana" (except the toll master plan), and any line whose
    `Status Pembangunan`/`Status Jaringan`/`Status` is "Rencana"
    (`garisPutusFitur`). Toll: 225/362 ruas.
  - How: `applyLayerStyle` makes those Data lines transparent (`strokeOpacity:
    0`, so identify/select still work) and adds `_putus` to the style.
    `gambarGarisPutus` draws a `google.maps.Polyline` with a repeated dash
    symbol for features in the viewport only, rebuilt on `idle` and after a LOD
    swap. Above `GARIS_PUTUS_MAKS` (2,500) features in view, the layer falls
    back to solid until you zoom in.
  - Legend: `legendaGarisSwatch` on screen; `garis_putus` legend type in print.
    Print reads `_putus` → `CetakGaya.dash` → `map_print._garis_putus`.
  - **Gotcha fixed before release:** the first `_garis_putus` recomputed the
    dash phase with float modulo and could stall on ~0-length steps (114M
    `d.line` calls, the print request never returned and pinned a uvicorn
    worker at 100% CPU). It now carries dash/gap state forward.
- **NPR vs NPRwa:** `/npr` now returns `benchmark_kabupaten`. It is the NPR
  weighted by `panjang_penanganan_pemda` across all usulan in the same
  kab/kota. The deck doesn't name the weight, so this is an assumption,
  stated in `dasar`. Verified against the bulk path on 3 kab. NPR
  categories still use the code labels (Menengah, Belum Prioritas), not the
  deck's (Sedang, Sangat Rendah). Per-year NPR history is not computable:
  NPR exists for 2026 only.
- **Program IJD map indicators:** these are `_program_indikator_jalan()`:
  kemantapan, alokasi tipikal, kepadatan (km/km²) and kerapatan (km/1,000
  jiwa), each with `indeks_* = nilai ÷ nasional`. The sources are:
  - road length and mantap: `kemantapan_ijd_2026`, jalan daerah, **2026
    only**, so the year filter doesn't apply to them;
  - area: BATAS KABUPATEN polygons;
  - population: `penduduk_kecamatan`.

  Its 98xx Papua Barat Daya codes map to master by jenis+name (its code order
  also differs from BPS). Classes are fixed thresholds for kemantapan
  (40/67/80) and quartiles for the rest.
- **CER "Analisis Skoring Jalan AWP-1"** (experimental, separate from IJD A–E
  and NPR). Formulas are in [cer_awp1.py](cer_awp1.py), from deck slides
  10–20. `scripts/import_cer_awp1.py` recomputes every corridor from the
  Excel inputs and **refuses to write unless TOT/C/CER match the values
  stored in the Excel**. All 8,076/8,076 match; slide 19/21/22 figures
  reproduce exactly.
  - Outputs: the `cer_awp1_koridor` table (Data menu, geo-filterable) and
    the pink overlay bucket `KORIDOR AWP-1` (one layer per provinsi).
  - The overlay is copied in SQL from PETA KORIDOR ruas joined on
    `ID_KORIDOR`. Don't join on `no_koridor`: 227 codes span several
    kab/kota.
  - 2,565/2,692 corridors have geometry. 131 have 0 km length (flagged in
    `catatan_data`).
  - Rerun after a new Excel version.
  - **Preview & Export Skor CER** (14 Oct 2026, for corridor-selection
    review, same shape as Export Skor IJD): toolbar button
    `#btnUsulanExportCer`, [static/js/cer-awp1.js](static/js/cer-awp1.js),
    `GET /api/cer-awp1/{provinsi,preview,export/xlsx}` (`provinsi`
    repeatable, `urut=cer|tot`). Columns, rounding and the xlsx (grouped
    header + "Keterangan" sheet with formulas and review caveats) live in
    `cer_awp1.EXPORT_KOLOM`/`tulis_xlsx`. It reads the stored scores, never
    recomputes. Per-provinsi rank is over the whole provinsi, before
    filtering. `cer-awp1` is in `_PATH_PENILAIAN`.
- **Toll master plan:** `scripts/import_jalan_tol_rencana_umum.py` loads
  `JBHRENCUM_28022023` (national toll master plan, 28 Feb 2023, RAR v5
  extracted with bsdtar/unrar).
  - It becomes the layer "Rencana Umum Jalan Tol (JBH 2023)" in the flat
    `JALAN TOL` bucket, beside the old 48-segment `Jalan_Tol`, which is left
    untouched.
  - 362 segments: Operasi 3,508 km, Operasi Sebagian 587, Konstruksi 1,512,
    Rencana 12,949, and 487 km with no status.
  - Colors are per status via `_warna`; `TOL_STATUS_LEGEND` must match
    `STATUS_GAYA`. "Rencana" is dark violet because light pink disappeared
    into the OSM basemap's road color.
  - The script reruns `build_map_layer_wilayah.py` for the new rows.
- **Papua Selatan regency roads:** `scripts/import_jalan_kabupaten_papua_selatan.py`
  loads Pemda SHPs for Merauke (1,643 ruas), Boven Digoel (940), Mappi (373)
  and Asmat (127 Pemda + 133 RBI). They go into the `PAPUA SELATAN` bucket,
  layer "JALAN KABUPATEN (PEMDA)" (Asmat also gets "(RBI DJJ 2018)").
  - The Drive folder codes are pre-split 94xx; BPS is 9501–9504.
  - Each source maps its attributes to standard keys. Status is NOT
    invented where the source lacks it: Boven Digoel's RBI `NAMA_UNSUR`
    becomes "Fungsi", so Jalan Lain/Setapak classify as desa (460/940).
  - Dropped: Boven Digoel runway lines ("Landas Pacu") and degenerate lines
    that `make_valid` turns into points.
- **NPR category labels** now follow the deck (slide 2): Sangat Tinggi /
  Tinggi / Sedang / Rendah / Sangat Rendah, using the old 80/70/60/50
  thresholds. The deck states no thresholds. "Belum Tersedia" stays
  separate.
- **Map usability for slide decks (user request, 7 Oct):**
  - The basemap toggle cycles Google → OSM → **"Tanpa label"**
    (`StyledMapType` "polos": every label off, OSM-like colors).
  - Print basemap **"alami"** is Esri World_Ocean_Base. It's the only
    keyless source with no labels at all, but it has real tiles only up to
    z10 (`maxz` 10). CARTO `*_nolabels` returns "API KEY REQUIRED", and
    "terang" (Light Gray Base) still shows faint provinsi names.
  - Point icon size is **zoom-dynamic** (`skalaIkonZoom`, 0.55× at z≤5),
    times a per-layer slider (`state.mapLayers.iconScale`, tree row
    `.maplayer-iconsize`). Print follows via `icon.scaledSize`. The same
    slider sets **line width** on line layers. `applyLayerStyle` wraps every
    line style and multiplies `strokeWeight`. `layerJenisSkala()` decides
    whether a row shows it (titik/garis yes, polygon no). Both sliders live on a
    second row under the layer name (`.maplayer-kontrol`). On one row they
    squeezed the name into a vertical column of letters. Under 900px the
    Overlay panel flows inside the "…" dropdown instead of floating; before,
    it overflowed and was clipped on the left.
  - [static/js/layer-label.js](static/js/layer-label.js) adds a
    **right-click menu**: on a feature, a legend row, or an active tree row.
    It has show/hide label, label field, label size (zoom-dynamic), icon
    size and opacity.
  - Point labels use the Data style `label` (`labelTitik`). Line/polygon
    labels are text Markers at the feature midpoint: viewport only, max 400,
    collision-avoided in screen space (also against other layers' labels),
    rebuilt on `idle`.
  - The chosen field becomes the print dialog's default label field.
- **"Analisis Kabupaten X" chat tool:** `analisis_kabupaten` is a hybrid tool
  in chat_providers.py.
  - The server resolves the name with `PencocokKabupaten`. A bare twin name
    becomes the Kab, with a note only when a same-named Kota exists.
  - It returns: profile, road indicators with national index (reusing
    `_program_indikator_jalan`), usulan summary + NPRwa, spatial
    connectivity (features intersecting the kab polygon), Program IJD
    history and CER.
  - It emits `tampilkan_layer_peta_overlay` with exact `map_layer_meta`
    names (batas kecamatan, kab roads, PETA KORIDOR, Jalan Nasional per
    provinsi), plus `tampilkan_usulan_kabupaten` and `zoom_ke_bbox`
    (handlers in chat.js).
  - NPR/CER are hidden for role `umum`.
  - `_periksa_tabel_karangan` skips number+unit cells (`_SEL_SATUAN`) and
    aggregate labels (`_SEL_UMUM`). It accepts a multi-word paraphrased
    label when ALL its 4+ letter words appear in the tool data; single-word
    labels ("Pelabuhan 1") must still match whole. Found by `uji_chat.py`.
    It now normalizes `_` and long dashes on both
    sides. Before, model-written row labels ("Kepadatan jalan") vs JSON keys
    (`kepadatan_jalan`) triggered false "tabel karangan" warnings.

## Rapat 26 Nov 2026 (`docs/26112026/`)

Analysis of every meeting point is in `docs/26112026/analisa_requirement_26112026.md`. Done
(maps-overlay.js unless noted; not yet browser-verified):
- **Left panel collapse** (desktop): `#btnSidebarCollapse` tab, `.layout.sidebar-collapsed`
  (main.js, localStorage `sidebarTertutup`). Mobile keeps the hamburger.
- **Overlay panel drag/resize**: drag by header, native CSS `resize` corner, double-click header
  resets (`bindGeserUkurPanelOverlay`, localStorage `overlayPanelGeometri`). Disabled ≤900px.
  On open, `bukaPohonSesuaiAktif()` expands category→provinsi→kab nodes holding active layers;
  this needs `renderTreeNode({kunci})` (`cat:`/`prov:`/`kab:`).
- **Active-layer history** (butir 7): `#mapLayerRiwayat` with "Pulihkan layer sesi terakhir" and
  "Terakhir dipakai" (≤10). Per browser, localStorage `overlaySesiLayer`/`overlayLayerTerakhir`.
  An empty set ("Hapus semua") never overwrites the saved session.
- **Old pelabuhan layers hidden** (butir 1, tahap 1, UI only): `SEMBUNYIKAN_PELABUHAN_LAMA`
  hides buckets PELABUHAN / PELABUHAN LAUT / PELABUHAN PENUMPANG / PELABUHAN TERSUS/TUKS and
  pelabuhan layers in KONEKTIVITAS SIMPUL TRANSPORTASI, keeping penyeberangan and PELABUHAN RIPN
  (whose own TERSUS/TUKS layer replaces the old, identical-count 1,978-point one). The client
  confirmed 26 Nov 2026 that the Drive "Database Pelabuhan Laut" Excel (= `import_pelabuhan_ripn.py`
  source) is the replacement; the old sources sit in that Drive's OBSOLETE folder. DB rows are NOT
  deleted: Skor Urgensi Pelabuhan, `simpul_transportasi_kecamatan_radius`, Urban & Darat and chat
  still use them. The current Drive copy adds 2 kinerja-only ports (Arar, Tehoru) that aren't in
  the RIPN list, so `import_pelabuhan_ripn.py` rejects it as-is; not re-imported.
- **Bandara Kemenhub per pengelola** (butir 5): `BANDARA_PENGELOLA` colours the layer's points
  InJourney (Angkasa Pura) orange, UPT Ditjen Hubud blue, others teal; the legend and print follow.
- **Per-layer colour picker**: `<input type=color class="maplayer-warna" data-key>` in each
  layer's `.maplayer-kontrol`, stored in `state.mapLayers.warnaPilihan[key]` (`setLayerWarna`,
  `warnaLayer`). It overrides ALL of that layer's colours, including category `_warna`, road
  class, bandara pengelola and stasiun status, but not the crossed-kecamatan highlight. Category
  sub-legends are hidden on screen and in print while it's set. A reset button restores the
  default. It is saved with the layer session. The input uses `data-key`, not `data-provinsi`, so
  `listCheckboxFor()` doesn't match it.
- **Resizable dialogs** (butir 14, [static/js/dialog-ukur.js](static/js/dialog-ukur.js), loaded after
  utils.js): every `.datatable-modal`/`.print-modal`/`.pdf-modal` gets class `.dialog-ukur` (CSS
  `resize: both`, capped to the viewport), a full-screen button `.dialog-max-btn` inserted before the
  header's ✕ (double-click on the header toggles too, right-click the button resets). Dragged size is
  saved per overlay id in localStorage `dialogUkuran`. Dynamic modals are picked up by a
  MutationObserver, so new modals need no extra code. Resize is off at ≤720px.
- **Draggable/resizable map panels** (same file, `PANEL_GESER_UKUR`): floating panels inside the
  map area (currently the Koridor Komoditas `#rpPanel`) can be dragged by their header and
  resized from the corner; double-click the header resets. Position/size saved per panel in
  localStorage (`rpPanelGeometri`); `.panel-diubah` lifts the 260px table cap once enlarged. Off at
  ≤900px. Add another panel by adding `{id, kunci}` to `PANEL_GESER_UKUR` plus its CSS `resize`.

## Chat attachments (26 Nov 2026, [chat_unggahan.py](chat_unggahan.py))

Users attach SHP (.zip, or .shp+.dbf+.shx+.prj together), GeoJSON/KML/KMZ/GPKG, Excel/CSV or PDF
in the chat panel (📎 button or drag & drop; 50 MB per upload).
- `POST /api/chat/unggah` / `DELETE /api/chat/unggah/{id}`.
- **Tables and spatial data become real PostgreSQL tables** in schema `unggahan_chat`
  (`u_<id>[_<n>]`, one per sheet/layer, `geom geometry(Geometry,4326)`, reprojected; Excel lat/lon
  columns also get `geom`). The model analyses them with the existing `jalankan_query_sql`, so
  spatial joins with `map_layers`/`usulan_inpres` and table/chart/map/xlsx output come for free.
- Excel header row = first row of the top 30 that's mostly text, so report title rows are skipped.
  Column names are simplified; the original header is kept as `asli`.
- PDF text is stored per page in `.cache/chat_unggahan/<id>.json.gz` and read through the tool
  `baca_dokumen_lampiran` (page range or keyword search). PyMuPDF is used if installed, else
  `pypdf` (added to requirements). Scanned PDFs have no text, and that is reported.
- The registry is `unggahan_chat.daftar`, with the owner = username. chat.js sends only
  `context.lampiran` ids; app.py `/api/chat` builds `lampiran_pengguna` (columns, sample rows,
  usage notes) for that user's files only, then calls `chat_providers.atur_lampiran()`.
- `_cek_akses_unggahan` rejects SQL that touches any `unggahan_chat` name not attached to this
  conversation, including the registry and `information_schema` lookups. It also rejects
  dynamic-SQL functions (`query_to_xml`, `table_to_xml`, `dblink`, `set_config`) for every query.
- Expiry is 7 days (tables dropped on first upload after a restart, PDFs deleted). "Chat baru" and
  the chip ✕ delete immediately.
- The DB user needs `CREATE` on the database for the schema. Run `pip install -r requirements.txt`
  on staging for `pypdf`.

## Koridor Komoditas / rute rantai pasok (6 Nov 2026, pilot Sumut)

Experimental, from `docs/VfM koridor/` (kajian + checklist; deck IRCIP AWP 1.1 CER
slide #3). Feeds no score yet.
- [rantai_pasok.py](rantai_pasok.py) builds a road graph in pure Python (no
  pgRouting/scipy) from Jalan Nasional/Provinsi/Tol, Sumut kab/kota road layers and
  PETA KORIDOR. Every route edge is tagged `sitia` (PETA KORIDOR, or another road
  ≤30 m from one), `jalan_lain`, or `tanpa_data` (gap connector / point access,
  straight line). Speeds per road class are a model, not measured.
- `TEMPLAT` holds the chain per komoditas as data (padi: penggilingan → gudang →
  pasar; perikanan: TPI → cold storage → pasar|pelabuhan; sawit: PKS → pelabuhan;
  …). A stage with no simpul is reported, never invented.
- Simpul: `scripts/import_simpul_rantai_pasok.py` → table `simpul_rantai_pasok` +
  bucket `SIMPUL RANTAI PASOK`, from cached OSM (`docs/VfM koridor/sumber/`), existing
  layers (Pasar, Pelabuhan Perikanan, Pelabuhan Umum RIPN) and an instansi CSV. OSM
  has almost no penggilingan/PKS/cold storage; that CSV is the fix.
- `GET /api/rantai-pasok/{templat,rute}` (in `_PATH_PENILAIAN`), panel
  `#rpPanel` / [static/js/rantai-pasok.js](static/js/rantai-pasok.js), map clicks via
  `state.mapTool = "rantai-pasok"` (hooks in map-bootstrap.js and the overlay click
  handler). Graph is cached in `SharedCache("rantai_pasok_graf")` keyed by data
  version; ~16 s to build on staging. Stored as stdlib `array`s (CSR adjacency, grid-hash snap
  instead of a shapely STRtree): ~40 MB per worker once loaded, down from ~330 MB (6 Nov 2026,
  75 test routes byte-identical).
- Ruas assessment (simplified 6 Nov 2026, kajian §7): only SITIA ruas are assessed, with two
  separate numbers and no composite index: commodity value crossing the ruas (origin volume ×
  `price` sheet harga, split per branch) and condition benefit per rupiah (ΔBOK ÷ standard cost
  per km, `cer_awp1.hitung_komponen`). An earlier 6-component log-scaled "CER usulan" was removed:
  the constant pangan term divided by cost ranked already-good ruas on top (top 30 averaged 99%
  mantap). WT/GRK are not separate (rank-identical to BOK); PFA/accident per ruas have no data.
  Non-SITIA ruas are listed as "kandidat usulan baru". `pembanding` lists SITIA corridors used
  (km ÷ length + official AWP-1 CER). `templat_siap()` disables a commodity unless more than half
  its stages have simpul (jagung, bawang merah off for now). Origin volume is auto-filled from the
  origin kecamatan for sawit/perikanan (`SUMBER_VOLUME`). Export: 3 sheets.
- `scripts/build_rekap_koridor_rantai_pasok.py` routes from every kecamatan per komoditas
  → `rantai_pasok_rekap_koridor` (which SITIA corridors no supply chain uses), read by
  `GET /api/rantai-pasok/rekap`; skips (and clears) commodities `templat_siap()` rejects. Rerun
  after reimporting simpul, roads or PETA KORIDOR.

## Multi-modal transport data (Darat/Laut/Udara)

A second, independent feature area (added 20 Aug 2026 from a `docs/New/`
Google Drive dump) layers Darat/Laut/Udara transport reference data on top
of the same app — separate from IJD scoring, no shared code path except
the UI "moda" pattern below. `docs/kajian_data_baru_docs_new.md` is the
overlap-vs-new dataset assessment that drove the import order;
`docs/update_staging_data_baru_docs_new.md` tracks rolling the resulting
scripts/tables/layers out to staging.

- **"Moda" UI pattern**: `LAPORAN_MODA_TABLE` in `static/js/usulan-inpres.js`
  maps `Udara→bps_data_bandara`, `Darat→angkutan_perintis`,
  `Laut→bps_kinerja_pelabuhan` (IJD has no entry, stays on the existing
  `usulan_inpres` flow). Two independent panels both switch on this same
  constant when the user picks a non-IJD moda: the "Lokasi Prioritas" modal
  (hides checklist/distribusi/dashboard tabs, renders the mapped table
  generically via `/api/data/{table}`) and the "Jelajahi Usulan Inpres"
  panel (also hides kabupaten/search filters, since these tables' geography
  columns are free-text and inconsistent row-to-row, and filters province
  via `provinsi_text` ILIKE rather than exact BPS-code matching). The same
  `LAPORAN_MODA_TABLE` is also reused by the Data viewer's Lokus Bappenas
  panel (`data-viewer.js`, `dataViewerSetupModa`) as a third moda selector.
- **`GET /api/maps/cari-titik?jenis=&nama=`** — resolves a free-text
  bandara/pelabuhan name to a lat/lon by fuzzy-matching (`ILIKE`,
  shortest-match-wins) against SHP overlay points already in `map_layers`,
  since `angkutan_perintis`/`bps_kinerja_pelabuhan` rows carry no
  coordinates of their own. `angkutan_perintis`'s SHP geometry
  (`import_angkutan_perintis_geometri.py`, `map_layers` with
  `provinsi="ANGKUTAN PERINTIS"`) is deliberately **not** joined to the
  `angkutan_perintis` table — its `trayek_id`/`lintas_id` use the SHP's own
  internal numbering scheme, confirmed (manual check) to have no reliable
  join key back to the xlsx-sourced `no_koridor_trayek` column (mostly
  NULL). It's a standalone visual overlay; this endpoint's name-matching is
  the fallback for placing those rows on the map.
- **`GET /api/kantor-sar/data?nama_kantor=&tabel=`** — identify-popup join
  from a Kantor SAR/Pos SAR map point to `basarnas_alut`/
  `basarnas_rescuer_potensi`/`basarnas_ops_sar` (`KANTOR_SAR_JOIN_TABLES`),
  best-effort city-name text match since each source table spells the same
  city inconsistently (e.g. "AMBON" vs "Ambon" vs "KANTOR PENCARIAN DAN
  PERTOLONGAN AMBON") — not 100% reliable by design.
- **`GET /api/kantor-sar/wilayah?nama_kantor=`** (24 Sep 2026) — klik titik
  Kantor SAR/Pos SAR di peta (mode Identify) → poligon wilayah tanggung
  jawabnya digambar otomatis (layer `google.maps.Data` khusus di map-tools.js,
  dibersihkan saat popup ditutup) + tombol "Zoom ke wilayah". Kunci = nama
  kota ↔ attrs `Nama Kantor Pencarian dan Pertolongan` layer `WILAYAH TANGGUNG
  JAWAB SAR`; 43/47 Kantor SAR cocok (Banyuwangi, Surakarta, Kantor Pusat,
  Balai SDM PP tidak punya poligon → `tersedia:false`). **Sumber BASARNAS TIDAK
  memuat poligon per Pos SAR** (hanya 43 poligon milik Kantor SAR) — untuk Pos SAR
  popup menggambar wilayah kantor induknya berwarna oranye dengan catatan eksplisit,
  bukan wilayah kerja Pos itu sendiri. Poligon disederhanakan server-side (0.002°) karena aslinya
  ~20 MB total; cache per kota in-memory.
- **`GET /api/provinsi/{provinsi}/laka-lantas`** — yearly traffic-accident
  stats (`anev_laka_lantas_polda`) for a province, keyed by POLDA name via
  a hardcoded `PROVINSI_POLDA_MAP` (POLDA naming doesn't align with
  province naming, e.g. DKI Jakarta → "METRO JAYA"); Papua Selatan/Papua
  Pegunungan (2022 pemekaran provinces) are deliberately omitted, the
  source has no dedicated POLDA rows for them yet.
- **`GET /api/usulan-inpres/moda/dashboard`** — read-only aggregation
  behind the "Dashboard" button in the Darat/Laut/Udara browse panel:
  bandara counts + demand_pax vs kapasitas_eksisting_estimasi ratio (Udara),
  trayek + LHR/VCR congestion (Darat), pelabuhan counts + yearly
  cargo/passenger trend + `pelabuhan_daerah` kondisi/kewenangan breakdown
  (Laut), and the national accident trend — no IJD scoring involved.
- New reference tables (all non-spatial except the `map_layers` overlay
  noted above), one importer each in `scripts/import_*.py` with a matching
  `scripts/schema_*.sql`: `bps_data_bandara` (Udara, per-airport
  runway/apron/terminal/capacity detail; **gotchas**, see
  `docs/kajian_data_udara_bandara.md`:
  - `kode_kabupaten`/`kode_provinsi` are the source KD/KP as-is, which
    silently join to the WRONG kab for Papua Tengah/Pegunungan
    (Kemendagri order) and use 98xx for Papua Barat Daya. Join on
    `kode_kabupaten_bps`/`kode_provinsi_bps` instead, which are derived from
    the point.
  - `demand_pax` has mixed units across airports, so never sum or compare
    it. For actual traffic use `bandara_kemenhub.lalu_lintas_penumpang`,
    which the moda dashboard now does.
  - Corrections and flags are in `catatan_data`.
  ); `angkutan_perintis` (Darat,
  perintis route service categories), `bps_lhr_ruas_nasional` (Darat, 2024
  AADT/LHR per national road segment — matches `map_layers` `LINKID` 1:1
  but kept as its own table), `anev_laka_lantas_polda` (Darat, 2020-2025
  POLDA accident stats), `rekap_penumpang_ka_nasional` (Darat, national
  train passenger counts), `od_lrt_jabodebek` (Darat, LRT Jabodebek OD
  matrix); `bps_kinerja_pelabuhan` (Laut, annual port
  traffic/passenger/cargo), `pelabuhan_daerah` (Laut, 1008-row local/
  regional port database, most coordinates parsed from a free-text
  "Titik Koordinat Lokasi" source column), `list_lokpri_kawasan` (Laut
  folder but cross-sector, priority-area kabupaten list); `basarnas_alut`,
  `basarnas_rescuer_potensi`, `basarnas_ops_sar`, `basarnas_diklat_rekap`,
  `basarnas_puslat_fasilitas` (BASARNAS SAR equipment/personnel/ops/
  training); `psc119_layanan` (emergency-service survey, PII stripped at
  import).
- **Profil Road Safety per kab/kota** (24 Sep 2026, kerangka `docs/24092026/
  Kerangka Berpikir - Road Safety.pptx`, kajian `docs/kajian_road_safety_
  ketersediaan_data.md`): tombol "Preview Road Safety" (hanya moda Darat) di
  panel Jelajahi Usulan Inpres → modal preview + export xlsx, endpoint
  `GET /api/road-safety/kabupaten/{preview,export/xlsx}` (`provinsi`, `q`).
  Logika di [road_safety.py](road_safety.py) (juga dipakai
  `scripts/export_road_safety_kabupaten.py`), hasil di-cache 10 menit
  in-process dan di-warm saat startup (spatial join titik→kecamatan ~20s).
  **Sengaja TANPA data kecelakaan/fatalitas** (`anev_laka_lantas_*` hanya
  level POLDA, tidak bisa diturunkan ke kab/kota); sel kosong = data tidak
  tersedia, bukan nol; tidak ada skor komposit (kerangka tidak menetapkan bobot).
- **Prioritas Pendampingan RAK LLAJ** (30 Sep 2026, skema `docs/30092026/
  Skema Prioritas Pendampingan RAK LLAJ Daerah.pptx`): Darat button
  "Prioritas RAK LLAJ" → `GET /api/rak-llaj/{preview,export/xlsx}`, logic in
  [rak_llaj.py](rak_llaj.py). It **shares the Urban & Darat modal**
  (`udPreviewOpen(provinsi, base)`), so both endpoints must keep the same
  `{sheet, sheets, label, columns, rows}` contract.
  - **Provinsi only, PARSIAL:** aspects a (RF100/RF10K/Skor Risiko) and e
    (Tren) come from `anev_laka_lantas_polda`, 50% of the weight. b (Status
    RAK) and d (Kelembagaan) have no data and show "belum tersedia", never 0.
  - Method decisions (user-approved, labelled "ilustratif" as in slide 9):
    - ratio-to-national bands 25/50/75/100;
    - 2025 (Jan-30 Okt) annualized ×365/303;
    - level = mean 2023-25, tren = CAGR of 3-yr moving averages;
    - overlapping tren bounds resolved as 0% and -5% = stabil.
  - **Tanah Papua gotcha:** POLDA Papua Tengah and Papua Barat Daya have
    0/NULL for 2020-24 (new POLDAs), and Papua/Papua Barat drop in 2025
    because of the split. `POLDA_GRUP`/`PROVINSI_TANPA_POLDA` merge them
    into two regions with summed numerators and denominators. Without that,
    Papua Barat ranked #1 at 2× national RF100.
  - `scripts/validasi_laka_lantas.py` runs the same checks as the "Validasi
    Data" sheet.
  - The Road Safety kab/kota profile also gained "Kapasitas Fiskal (IKFD,
    SITIA)", covering 502/514 kab/kota, taken from `usulan_inpres.
    kapasitas_fiskal` of bupati/walikota usulan (context only).
  - R3 (a template and import for RAK and Forum LLAJ status, to fill b/d) is
    NOT built: it waits on whether the RUNK Secretariat will supply that
    data.
- **Profil Urban & Darat** (24 Sep 2026, kerangka `docs/24092026/Kerangka
  Berpikir Tim Urban dan Darat.pptx`, kajian `docs/kajian_tim_urban_darat_
  ketersediaan_data.md`): tombol "Preview Urban & Darat" (hanya moda Darat)
  di sebelah tombol Road Safety → modal dgn `<select>` sheet + export xlsx,
  endpoint `GET /api/urban-darat/{preview,export/xlsx}` (`sheet`, `provinsi`,
  `q`). Logika di [urban_darat.py](urban_darat.py), memakai
  `road_safety.load_wilayah`/`points_by_kab`; cache 10 menit + warm saat
  startup (~22s). Sheet: Penyeberangan (per pelabuhan), Perintis Kab-Kota,
  Integrasi Antarmoda (per kab/kota, **tanpa indeks komposit** — bobot tak
  ditetapkan di deck), Terminal Tipe A, Ketersediaan Data, Keterangan.
  Tipologi 3TP/KSPEAN dari atribut layer `Wilayah Prioritas` (provinsi
  ANGKUTAN PERINTIS) + lokus `bappenas_lokus_a`; **Wilayah Metropolitan tidak
  ada delineasinya** (perlu daftar dari pemilik kerangka). Jarak antarsimpul
  = haversine garis lurus, bukan jarak tempuh.
  **Tahap A (29 Sep 2026)** adds slide-8 key indicators per kab/kota to the
  Integrasi Antarmoda sheet (`_indikator_tahap_a`, `KOLOM_TAHAP_A`), plus a
  new sheet "Indikator Slide 8" that maps all 15 framework indicators to a
  column or status. They are proxies only: median inter-mode transfer
  distance, simpul terpadu ≤1 km, population coverage via kecamatan
  representative points, national-road MST (data for only ±1/3 of length)
  and IRI kemantapan, perintis points per 100k population. Still no
  index/weights. The 3T proxy no longer uses LOKPRI RPJMN, because that set
  also holds kawasan perkotaan/metropolitan and was labelling Surabaya and
  Bandung "3T".
  **Gotcha fixed at the same time:** `BATAS KECAMATAN` polygons for all of
  DKI Jakarta have a null `KODE_KECAMATAN` (the source uses Kemendagri
  codes), and `road_safety._norm_prov` didn't strip "Daerah Khusus Ibukota",
  so Jakarta simpul/kecamatan never mapped to a kab. Now
  `road_safety.kode_kec_dari_nama` gives a name fallback (shared with the
  Road Safety profile).
  Next stages: B = WM delineation draft (the RPJMN source names WM Jakarta,
  Medan, Palembang, Makassar, but its kab/kota column is misaligned, so it
  needs owner confirmation); C = keterpaduan index (needs weights); D =
  headway/tarif/O-D (external data).
- **Riwayat usulan Inpres 2023-2026** (24 Sep 2026, ekspor SITIA di `docs/
  24092026/Jalan/`, kajian `docs/kajian_usulan_inpres_jalan_2023_2026.md`):
  tabel **`usulan_inpres_riwayat`** (kunci `tahun, id`, kolom slim untuk riwayat
  ruas & tren) diisi `scripts/import_usulan_riwayat.py` — **sengaja terpisah
  dari `usulan_inpres`**, karena ~30 query di app.py + puluhan skrip menganggap
  seluruh baris `usulan_inpres` = tarikan 2026 dan tak satu pun memfilter
  `tahun_usulan`; jangan memuat 2023-2025 ke tabel itu tanpa memfilter semuanya
  dulu. `GET /api/usulan-inpres/{id}/riwayat-ruas` (kunci `kode_ruas`) + blok
  "Riwayat Pengusulan Ruas" di panel detail. Reimpor tarikan 2026 tetap lewat
  `import_usulan_inpres.py` (script ini tidak memuat `.env` sendiri: jalankan
  dengan `PG_*` di environment). Temuan Parameter E: flag `Penuntasan IJD
  Sebelumnya` (154) dan `lanjutan_ijd_2025` (155) hanya beririsan 84 usulan
  — belum dikonfirmasi sumber mana yang benar.
- **Tren Biaya Konstruksi per provinsi (30 Sep 2026)**: the IJD toolbar button
  "Tren Biaya Konstruksi" opens small multiples for 2023-2026, served by
  `GET /api/biaya-konstruksi/tren?sumber=&jenis=&statistik=`. The data comes
  from `usulan_inpres_riwayat`. The value is alokasi ÷
  `panjang_penanganan_pemda`, in Rp miliar/km. The defaults are the median
  per usulan and road work without jembatan. A point with n<5 is marked
  "tipis". This is the proposal value, not the contract realization. It was
  built from a Bappenas slide whose method **couldn't be reproduced** from
  the same SITIA export: the closest combination is still ≈0.6 Rp M/km off
  per point. So the method is made explicit and adjustable, and it's not a
  bug when the numbers differ from the slide. The Y axis is shared across
  panels by default, starting at 0; the slide used a separate scale per
  panel.
  **Same day, from "Kerangka Berpikir Jalan" (`docs/30092026/`):**
  (1) **Kode Ruas changes format every year** (e.g. 26PUVL8 → 26D2D2R →
  34-00-101). `riwayat-ruas` now matches on kode OR `kode_kabupaten` +
  normalized name (`_ruas_nama_kunci`), and reports `dasar_cocok` per row.
  2026 usulan with history went from ~518 to 1,385. Never key a ruas across
  years on `kode_ruas` alone.
  (2) `usulan_inpres_riwayat` now stores `panjang_penanganan_balai`/
  `_kompetensi` and `kondisi_*_km` (2024-26). Before that, the Balai/
  Kompetensi costs in the trend dashboard were wrongly divided by the Pemda
  length. Each `sumber` now divides by its own stage's length
  (`_BIAYA_SUMBER`).
  (3) The dashboard tab "Acuan & Penilaian Usulan 2026" is
  `GET /api/biaya-konstruksi/acuan`, and the detail block is
  `GET /api/usulan-inpres/{id}/biaya-acuan`. The benchmark is the weighted
  mean of the Kompetensi basis over 2025-26 per provinsi (national when
  n<5). Usulan cost is Pemda alokasi ÷ Pemda panjang, and the framework's
  ±15% band gives Mahal/Murah. That band flags about 70% of 2026 usulan
  (Mahal 959, Wajar 864, Murah 1,072). This is the framework's own rule,
  kept as stated. Suggest a wider band or a per-jenis benchmark to the
  owner rather than changing it silently.
  (4) The tab "Riwayat Lolos Kompetensi" is
  `GET /api/usulan-riwayat/lolos-kompetensi`. It builds union-find ruas
  entities (kab + name OR kab + kode). It reproduces the slide within
  ~1%, and its totals per ruas match exactly.
  **3 Okt 2026, Program IJD (DPP final):** the trend dashboard has a
  `sumber=program` option. It reads `program_ijd_riwayat`, filled by
  `scripts/import_program_ijd_riwayat.py` from `docs/03102026/Data Revisi
  R1_Riwayat_IJD_2023-2026_Gabungan.xlsx`. That file holds 2,083 kegiatan
  (Rp48.8 T), the funded programme, not proposals. It is the source of the
  Oct 2026 Bappenas deck: with `jenis=preservasi|pembangunan` and
  `statistik=rasio|rata`, the deck's per-provinsi numbers reproduce exactly.
  Jenis options differ per source (`_BIAYA_JENIS_PROGRAM`, `data-sumber` in
  index.html). The importer does DELETE+INSERT. It re-derives kode wilayah
  from the NAME, because the source codes are often provinsi-level (xx00),
  Banten 3600, Papua Barat Daya 98xx, or in Kemendagri order for Papua
  Tengah/Pegunungan. It flags anomalies in `catatan_data` and does not drop
  them. It links 2026 rows to `usulan_inpres` (633/659) only when the
  Kompetensi alokasi matches exactly and the match is unique.
  The IJD score export/preview also gets two trailing columns that are
  information only and feed no score or ranking (`_program_ijd_info`):
  "Diprogramkan 2026", from that link, and "Riwayat Program IJD 2023-2025",
  matched by `_program_ijd_kunci` (normalized ruas name in the same kab, or
  the same provinsi for provinsi-level kegiatan). Locally 269/3,072 usulan
  match. Parameter E still uses `penuntasan_ijd_kompetensi` /
  `lanjutan_ijd_2025`. Switching it to this history waits on the kaidah
  owner.
  **Same day, "Riwayat Program IJD" modal** (button `#btnProgramIjd`,
  [static/js/program-ijd.js](static/js/program-ijd.js), loaded after
  usulan-inpres.js because it reuses `laporanKpiTile`/`laporanHBar`/
  `biayaFmt`). It implements the deck's pages 4 and 15–33 on
  `program_ijd_riwayat`. It is information only and feeds no score.
  Endpoints:
  - `GET /api/program-ijd/peta?level=provinsi|kabupaten&kode_provinsi=&tahun=&kategori=`
    returns a 3-level choropleth (Indonesia → provinsi → kab/kota) on its own
    `google.maps.Map` inside the modal.
  - `/kegiatan` lists the kegiatan for Level 3.
  - `/ringkasan` covers Barat–Timur, per pulau (deck split: Bali on its own,
    counted as Barat), ruas berulang × fiskal, and the 23 kab/kota without IJD.
  - `/rekap?tahun=` is the yearly recap. `&kode_provinsi=` adds `rincian`, the
    per-kab/kota breakdown from deck p. 33 (jalan vs jembatan count and
    alokasi, rata-rata per kegiatan, tematik). A kegiatan is jembatan when
    `panjang_jembatan_m > 0`; in the source it never coexists with
    `panjang_jalan_km`.
  - Tab "Histori Kemantapan" is `GET /api/usulan-riwayat/kemantapan`
    (deck p. 2, Tahap 3). It covers 2024-2026 only, because the SITIA 2023
    export has no kondisi columns. % mantap = (baik + sedang) ÷
    `panjang_ruas_km`, capped at 100%, the same as parameter B v2. It uses
    Pemda's self-reported kondisi, not IRI. Ruas entities come from
    `_ruas_entitas()`, shared with lolos-kompetensi. Each ruas observed ≥2
    years gets Δ poin, split by whether it was funded between the first and
    last observation; funding comes from SITIA DPP/Diprogramkan or a
    name-match in `program_ijd_riwayat`. Selection bias: a ruas is only
    observed again if it is re-proposed. The usulan detail "Riwayat
    Pengusulan Ruas" table also shows % Mantap per year.

  Gotchas:
  - Geometry comes from `BATAS PROVINSI`/`BATAS KABUPATEN` in `map_layers`,
    simplified in SQL. Tiny islands are dropped, but the largest part of each
    region is always kept. This takes the provinsi layer from ~940k vertices
    to ~0.8 MB. It is cached in-process (`_program_geom_cache`) and warmed on
    startup, because the first build takes ~11 s.
  - `KODE_*` is null in that gdb for DIY, DKI and Kep. Sitaro. These match
    by name instead (`_program_nama_kunci`).
  - Kab. Nunukan, Kapuas Hulu and Madiun have no polygon at all. They stay in
    the table with a "tanpa peta" tag.
  - Deck page 26's "Rp/km (tanpa jembatan)" is actually Σ all alokasi
    (including bridge kegiatan) ÷ Σ km. Jawa Timur shows 11.62 there, but
    roads alone are 6.56. Both are shown, labelled "semua" and "jalan".
  - Ruas berulang uses exact normalized names (`_program_ijd_kunci`) and
    gives 246 ruas / Rp14.5 T. The deck's fuzzy matching gives 275 / Rp16.5 T.
  - Fiskal comes from SITIA `kapasitas_fiskal` (deck: KFD PMK 97/2025), so
    the counts per class differ slightly from the deck.
  (5) `scripts/validasi_usulan_sitia.py [--xlsx out.xlsx]` is a read-only
  report of checks V1-V10: extreme cost/km, panjang > ruas, Kompetensi >
  1.5× Pemda, kondisi > ruas, kode/panjang drift across years, unmatched
  lokus rows, and bare twin-name lokus rows resolved by convention.
- **Referensi wilayah berbasis ID (`ref_wilayah`, 24 Sep 2026)**: tabel
  `ref_wilayah` (kode_provinsi/kode_kabupaten/kode_kecamatan + nama, dari
  `penduduk_kecamatan`, 38 prov/514 kab/7.288 kec) + view `ref_wilayah_kabupaten`/
  `ref_wilayah_provinsi`, dibangun `scripts/build_ref_wilayah.py` (logika di
  `wilayah_id.py`). `usulan_inpres` dan `usulan_inpres_riwayat` kini punya
  `kode_provinsi`/`kode_kabupaten` (diisi otomatis oleh importer, dari
  `wilayah_mapping`) — **scorer IJD belum memakainya** (masih nama →
  `wilayah_mapping` di ±11 titik app.py; peralihan menunggu keputusan, lihat
  `docs/kajian_validasi_id_wilayah.md` §4). `scripts/validasi_id_wilayah.py`
  memeriksa kode semua tabel pendukung terhadap ref (exit 1 bila ada temuan
  baru). Temuan penting: Papua Barat Daya memakai **98xx** di `kemantapan_ijd_2026`,
  `bps_kabupaten_indeks_penanaman`, `bps_data_bandara` tapi **92xx** di master
  (17 usulan PBD kehilangan Indeks Penanaman); 111 usulan punya kabupaten
  nama ≠ kabupaten geometri; `pelabuhan_daerah.kode_kecamatan` berformat
  desimal "kab.kec". **Gotcha**: di query yang membandingkan tabel dgn
  `ref_wilayah`, kualifikasi nama tabel pada kolom `kode_kabupaten` (nama
  sama di kedua sisi → subquery membandingkan ref dengan dirinya sendiri,
  selalu cocok, orphan tampak 0 padahal ada).
  **8 Oct 2026, ID columns everywhere:** `scripts/isi_kode_wilayah.py` gives
  every table that stores provinsi/kab/kec names a uniform INTEGER
  `kode_provinsi`/`kode_kabupaten`/`kode_kecamatan`. That covers 24 tables:
  bandara_kemenhub, bps_lhr_ruas_nasional, psc119, the bps_* tables with CHAR
  `kode_kab`, kemantapan (98xx → 92xx), and others.
  - Source columns are never changed. Tables whose existing codes aren't BPS
    get `*_bps` columns instead: `pelabuhan_daerah` (like
    `bps_data_bandara`).
  - Matching tries the name first (`PencocokKabupaten`, plus kecamatan inside
    its kab with number prefixes stripped and a unique ≥0.88 fuzzy match). A
    source code is used only as a fallback.
  - LHR ruas spanning several kab have `kode_kabupaten` NULL; the list is in
    `kode_kabupaten_semua INTEGER[]`.
  - **Importers DELETE+INSERT and wipe these columns**, so rerun the script
    after any reimport. `validasi_id_wilayah.py` section E flags empty
    columns.
  - The chat assistant's join rule (system prompt point 10, plus note
    `chat_pengetahuan/analisis_lintas_tabel.md`) depends on them.
  - One pre-existing column was filled too:
    `bps_kecamatan_potensi_tematik.kode_kecamatan` went from 12 to 6,291 of
    6,425 rows. The IJD export column "Temuan Data Quality — Outlier
    Produksi Kecamatan" and the Aspek B production facts (app.py
    `potensi_produksi_by_kec`) look rows up by it, so since 8 Oct 2026 they
    find data for many more usulan. This was approved by the user. Scores
    A–E and NPR are unaffected (they read `kode_kab`).
  - The script was run against the staging DB: local `.env` is an SSH
    tunnel to staging.
- **Skor Urgensitas Penanganan Pelabuhan (Laut, DRAF) — ruas jalan terdekat**
  (24 Sep 2026): kolom "Ruas IJD Terdekat" di preview/export diganti **ruas jalan
  terdekat dari SEMUA jaringan** (nasional, provinsi, tol, dan 202 layer jalan
  kab/kota) + kode ruas + nama jalan + klasifikasi jalan + jarak, di-precompute
  `scripts/spatial_join_pelabuhan_urgensi.py --hanya-jalan` ke kolom
  `pelabuhan_daerah.jalan_terdekat_*` (radius ~55 km; 654/701 pelabuhan
  berkoordinat terisi). Atribut layer kab/kota sangat beragam (nama ruas di
  20-an nama kolom) — best-effort; kode status huruf selain K/P/N ditampilkan
  apa adanya. **Skor Akses TIDAK berubah**: tetap dari kondisi/lebar ruas
  usulan IJD terdekat (`ruas_ijd_*`, satu-satunya sumber kondisi jalan;
  header kolomnya kini berlabel "ruas usulan IJD"). Skor Kedekatan
  (jarak sehirarki terdekat) tidak berubah: < ambang → 0, ≥ ambang → skala 0-10
  min-max per hirarki, makin jauh makin tinggi (diverifikasi terhadap data);
  min/max per hirarki + kolom "Dasar Skor Kedekatan" (rumus terisi) ikut
  ditampilkan (27 Sep 2026). Kolom "Ruas Jalan Terdekat" = kode + nama
  (`_pelabuhan_ruas_jalan_label`), BUKAN kode saja — mayoritas ruas kab/kota
  di SHP tak punya kode; sel kosong diberi alasan. **Koordinat**: 216
  pelabuhan laut "Tidak input data" di xlsx sumber; `spatial_join_pelabuhan_
  urgensi.py` kini mengisi 31 di antaranya dari titik layer PELABUHAN
  PENUMPANG / Pelabuhan Nasional (cocok nama + provinsi, kandidat ganda
  berjauhan >5 km dilewati), ditandai kolom `koordinat_sumber` (kolom
  "Sumber Koordinat" di preview/export); sisa 185 tetap kosong.
  `import_pelabuhan_daerah.py` (DELETE+INSERT) menghapusnya — jalankan ulang
  skrip spatial join setelah reimpor.
  DB baru wajib menjalankan skrip itu (SELECT app.py membaca kolom baru).
  **11 Okt 2026, RIPN as comparator (user request):**
  - `sql_sehirarki_terdekat()` compares against `pelabuhan_ripn` umum
    (official, 634 with coordinates). Where RIPN's hierarki differs from the
    old register, RIPN wins (Pacitan PL→PP, Tanjung Pakis, Sinjai).
  - Old PELABUHAN PENUMPANG points are kept only when no RIPN port lies
    within 5 km.
  - "Same port" exclusion now also accepts names contained in one another,
    because "Sikabaluan" matched its own RIPN point "Sikabaluan / Pokai"
    6.3 km away.
  - The RIPN layer is the first coordinate source (11 more ports; 496/670
    have coordinates).
  - `--banding` prints old-vs-RIPN nearest without writing.
  - The rerun also applied the 8 Oct register fix, which had never been
    run with `--force` on this DB (Meulaboh was still 522 km).
  - Net effect: 211/670 totals changed, 19 by more than 10 points; top-50
    overlap is 37/50. Parameter #3 nearest changed for 107 rows (8 Oct
    fix) and 115 rows (RIPN).
- **PSC 119 lokasi** (3 Okt 2026): `scripts/import_psc119_lokasi_to_postgis.py`
  loads `docs/Konektivitas/8. KESELAMATAN/Data Lokasi PSC 119.xlsx` (207 PSC)
  as map layer `PSC 119` in a new flat bucket `KESELAMATAN`. The tree
  category "Keselamatan & Layanan Darurat" in `MAP_LAYER_CATEGORIES`
  holds it. PIC name, phone, and VDN/Station/Login ID are deliberately
  NOT imported. About 9% of the source coordinates are broken:
  - Thousand-separator and trailing-comma formats are fixed automatically.
  - Points outside Indonesia, more than 3 km offshore, or in a different
    kab than the name (checked against BATAS KABUPATEN polygons via
    `wilayah_cocok.PencocokKabupaten`) are NOT drawn.
  - Kab PSC offices inside a same-name Kota (Blitar, Madiun) are kept
    with a `Catatan data` note.
  Result: 194 drawn, 13 rejected and listed (`--laporan out.csv`). Points
  whose kab has exactly one `psc119_layanan` survey row get that survey
  summary in the popup (118). DELETE+reinsert; restart the server after a
  rerun. The Road Safety profile (`road_safety.py`) uses this layer to
  compute the straight-line distance from each LRK/Blackspot/SS KA point
  to the nearest PSC, which may be in another kab. It adds a PSC point
  count, mean/max distance per kab, and a "> 30 km" count (`PSC_JAUH_KM`,
  a marker, not a standard). The point sheet gets the nearest PSC and its
  distance. This is not travel time. The other xlsx in that folder are identical to the
  `docs/New/8. KESELAMATAN` copies already imported. The LHR file there is
  the pre-`lhr_spatial_join.py` original.
- **Perlintasan KA per BTP** (3 Okt 2026): `scripts/import_perlintasan_btp_to_postgis.py`
  turns the BTP crossing inventories in `docs/Konektivitas/4. KERETA (KA)/`
  into 3,831 points. Sources are Bandung, Medan, Padang, Semarang,
  Surabaya, and Palembang. BTP Jakarta has no coordinates and is skipped.
  They go into layer `Perlintasan KA (Data BTP)` in bucket `PERLINTASAN
  SEBIDANG KA`. Every BTP file has a different layout, so the parser is
  generic, with only sheet and first-header-row config per BTP:
  - Header levels are joined into a column label. A merged cell fills
    right ONLY while the upper header group is the same; otherwise
    Padang's "Tidak Dijaga" leaked into the road-name columns.
  - Data starts at the first row with a sequence number plus text. Do
    NOT use "first row with coordinates": Surabaya/Bojonegoro's first row
    is an underpass without coordinates, and it became a header label.
  - Status (text column or resmi/liar × penjaga tick boxes) is normalised
    to Kategori/Legalitas/Penjagaan and a colour in `_warna`. Points now
    honour `_warna` in `applyLayerStyle`.
  - The legend is `PERLINTASAN_BTP_LEGEND`, in map-tools and print-map;
    its colours must match `WARNA` in the script.
  - Enrichment adds the kab/kota from the BATAS KABUPATEN polygon and
    whether a TITIK POTONG JALAN-REL point is within 100 m (1,284/3,831).
  The KAI Pusat list of 3,674 crossings (no coordinates) is NOT imported
  yet.
- `scripts/lhr_spatial_join.py` — ad-hoc (not part of the rerun-safe
  pipeline) spatial join of each LHR ruas against BATAS KECAMATAN polygons,
  writing provinsi/kabupaten/kecamatan directly into the source LHR xlsx.

## Data pipeline (scripts/)

CLI scripts (venv active, PostgreSQL creds `PG_*` from `.env`) that verify
their target table exists (created by `migrate_pg_01_schema.py`) and
upsert, so they're safe to re-run:

- `import_usulan_inpres.py` — SITIA xlsx (in `docs/`) ↔ `usulan_inpres`
  table; `--export` regenerates an import-compatible xlsx.
- `import_penduduk_kecamatan.py` — BPS kode-wilayah + population per
  kecamatan master (basis for IJD score C.A1).
- `import_dpp_ijd_2025.py` — DPP IJD TA 2025 program list (646 kegiatan) +
  deterministic name/region matching that sets
  `usulan_inpres.lanjutan_ijd_2025`, the source of IJD parameter E.
- `build_wilayah_mapping.py` — SITIA region names → BPS codes
  (`wilayah_mapping` table, 100% coverage); rerun after each new usulan
  import. Rows with `metode='MANUAL'` are never overwritten.
- `build_kecamatan_turunan.py` — per-kecamatan derived table
  (`kecamatan_data_turunan`: density for IJD C.A1, vehicle counts with
  `kendaraan_estimasi=1` marking kab→kec proportional estimates); rerun
  after adding provinces to `dalam_angka/`.
- `fetch_kml_massal.py` — bulk-caches usulan route geometry into
  `geom_geojson` (SITIA uploads are a mix of KML/KMZ/nested-KMZ/zipped SHP —
  `_parse_usulan_geometry` handles all); resume-able, rerun for new tarikan.
- `spatial_join_kecamatan.py` — route geometry × `Maps/BATAS KECAMATAN`
  polygons → fills `usulan_inpres.kode_kecamatan` (basis of IJD C.A1);
  manual entries are never overwritten. Run after fetch_kml_massal.
- `spatial_join_kecamatan_multi.py` — complement to `spatial_join_kecamatan.py`
  (which only keeps the single dominant kecamatan): records **every**
  kecamatan a route crosses into `usulan_kecamatan_dilalui`, without
  touching `usulan_inpres.kode_kecamatan`. Reuses `norm`/`sample_points`
  from `spatial_join_kecamatan.py` rather than duplicating them, but samples
  much denser (~1 point/1.5km, min 20) so short kecamatan clipped only at a
  route's tail end still get caught. Feeds the chat/narrative
  "kecamatan dilalui" fact (`_kecamatan_dilalui_fakta` in app.py).
- `spatial_join_simpul_transportasi.py` — fills in coverage gaps for all 4
  transport-node SHP layers (`Maps/BANDARA/`, `Maps/KONEKTIVITAS SIMPUL
  TRANSPORTASI/{pelabuhan,Pelabuhan Penyeberangan,Pelabuhan Laut}/`) into
  `simpul_transportasi_kecamatan_radius` (fixed 30km radius, actual
  `jarak_km` per node per kecamatan — finer-grained than the kabupaten-level
  ada/tidak in `simpul_transportasi`). Point-in-polygon spatial join against
  `Maps/BATAS KECAMATAN` is the *only* method for the two layers with no
  usable text attributes (Bandara, Pelabuhan Laut); for the two layers
  `import_simpul_transportasi.py` already text-matches, it's a fallback for
  rows that failed text-match only. Reuses that script's
  `norm`/`_match_kabupaten`/`build_master_index` rather than rewriting them.
  See `docs/kajian_overlay_kecamatan_simpul_jalan.md`.
- `spatial_join_koridor_radius.py` — fills `usulan_inpres.koridor_
  radius_50m` (TEXT, nullable) with the `NO_KORIDOR` of the nearest `PETA
  KORIDOR` layer geometry within 50m (or NULL) via a batched `ST_DWithin`
  spatial JOIN, since both sides already live in PostGIS (unlike
  `spatial_join_kecamatan.py`, no geopandas/shapely needed here — the join
  runs entirely in SQL). Feeds IJD parameter D's "koridor tidak langsung"
  tier (`_ijd_score_koridor_v2` in app.py) — precomputed so scoring itself
  does zero spatial queries (~53s → ~5s for the national bulk score, see
  the `GET /api/usulan-inpres/{id}/ijd-score` entry above). Idempotent
  (only fills NULL rows unless `--force`) — rerun after `fetch_kml_massal.py`,
  reimporting `usulan_inpres`, or reimporting the PETA KORIDOR layer
  (`import_peta_koridor_to_postgis.py`) or the column goes stale, same
  caveat as `kode_kecamatan`.
- `sync_usulan_pipeline.py` — thin orchestration wrapper (subprocess, no
  new logic) that runs `import_usulan_inpres.py` (xlsx arg optional — skip
  if already imported via the browser) → `fetch_kml_massal.py` →
  `spatial_join_kecamatan.py` → `spatial_join_kecamatan_multi.py` →
  `spatial_join_koridor_radius.py` in the right order, stopping at the
  first failing step. Added so re-syncing everything after a usulan
  reimport/geometry refresh doesn't require remembering the 5-step order —
  safe to rerun anytime, each underlying script's own idempotency (or lack
  thereof, `spatial_join_kecamatan_multi.py` always fully recomputes) is
  unchanged.
- `import_maps_to_postgis.py` — one-way migration of every `.shp` under
  `Maps/` into PostGIS (`map_layers`/`map_layer_meta`), the source of
  `/api/maps/*` since 24 Jul 2026 (see above). Walks the same
  provinsi/[kabupaten]/*.shp structure the old file-based endpoints used to
  walk directly. Resumable per (provinsi, kabupaten, layer) — safe to rerun,
  skips what's already in `map_layer_meta` unless `--force`; `--provinsi`
  (repeatable) runs it province-by-province. Deliberately skips
  `Maps/IP2019-2024/` (rasters, has its own
  `import_indeks_penanaman_raster.py`) and `Maps/JALAN (mentah, belum
  diproses)/` (explicitly unprocessed staging data, duplicate of the already-
  imported `Maps/JALAN NASIONAL/`) — `--include-mentah` overrides the latter.
  Geometry read/cleanup is deliberately per-feature, not vectorized
  (`gdf.geometry.is_valid`, `shapely.force_2d(array)`) — a handful of source
  `.shp` files have degenerate geometry (e.g. a 1-point "LineString") that
  makes the *vectorized* GEOS call itself raise and take out every feature in
  the file, not just the bad one; `on_invalid="ignore"` on `gpd.read_file`
  covers the subset of cases where GDAL raises during parsing, before
  geopandas ever hands back a GeoDataFrame. One source file (`SULAWESI
  SELATAN/Kabupaten Barru/JALANLINE.shp`) is genuinely corrupt (bad `.shx`
  record length) and is skipped permanently, logged as `GAGAL` — not
  fixable from the read side.
- `build_map_layer_wilayah.py` — tags every feature of the national flat
  overlay buckets with the provinsi it touches (`map_layers.wilayah_provinsi`,
  ~40 s, only NULL rows unless `--force`). This drives the per-provinsi split
  of the Overlay Peta tree. It also bumps `map_layer_meta.imported_at`, which
  invalidates the layer disk cache. Rerun after reimporting any flat bucket.
- `import_batas_administrasi_kecamatan.py` — replaces the whole "BATAS
  KECAMATAN" `map_layers` bucket (DELETE + reinsert, not incremental) from
  `Maps/BATAS_ADMINISTRASI.gdb` (layer `ADMINISTRASI_KECAMATAN_AR`, BIG file
  geodatabase — needs `engine="pyogrio"` in `gpd.read_file`, the default
  `fiona` engine hits the same shapely/numpy MultiPolygon-from-dict bug
  described under `_batas_kec_layer_geojson` above). Separate from
  `import_maps_to_postgis.py` because the source is a `.gdb` (not a `.shp`
  under `Maps/<provinsi>/<kabupaten>/`) and needs name-matching against
  `penduduk_kecamatan` for `KODE_KECAMATAN` (see the app.py architecture
  note above for why). Does **not** touch `Maps/BATAS KECAMATAN/` (the old
  SHP) or re-run `spatial_join_kecamatan*.py` — rerun those separately and
  deliberately if the goal is also updating `usulan_inpres.kode_kecamatan`
  itself, not just the map overlay.
- `import_batas_administrasi_kabupaten_provinsi.py` — sibling to
  `import_batas_administrasi_kecamatan.py`, same `Maps/BATAS_ADMINISTRASI.gdb`
  source but layer `Area_Batas_Wilayah_Administrasi`, adding two more
  `map_layers` overlays: "BATAS KABUPATEN" (one layer per provinsi holding
  all its kabupaten/kota polygons) and "BATAS PROVINSI" (one national flat
  layer, `kabupaten=""`). The source has no clean one-row-per-provinsi
  layer — provinsi polygons are built here via `geopandas` `dissolve()`
  over every row (`TIPADM` 4=kabupaten/5=kota/6=unassigned island
  fragments) grouped by `WADMPR`; skipping `TIPADM=6` would drop small
  islands from the dissolved provinsi shape.
  **Fixed 3 Oct 2026:** before this, Nunukan, Kapuas Hulu and Kab. Madiun had
  no polygon and 12 polygons (all DKI, all DIY, Sitaro) had no
  `KODE_KABUPATEN`. There were three importer bugs:
  - Nunukan and Kapuas Hulu have a blank `TIPADM` in the gdb, so the 4/5
    filter dropped them.
  - Madiun is an invalid geometry in the source and was discarded; it's now
    repaired with `make_valid`.
  - The old matcher missed "Kota Administrasi …" and "Daerah Istimewa …";
    matching now uses `wilayah_cocok.PencocokKabupaten`.

  The layer now has 520 polygons, all coded, covering 514/514 master kab.
  Other scripts derive kode kabupaten from coordinates through this layer
  (BPSDM, bandara, validasi_id_wilayah). Don't use the gdb's `KDPKAB`: it
  is in Kemendagri order, which differs from BPS for Papua.
- `import_peta_koridor_to_postgis.py` — imports the "PETA KORIDOR" overlay
  layer (per-ruas geometry of Koridor IJD proposals, 11,612 features/506
  kabupaten/37 provinsi — all except DKI Jakarta) into `map_layers`/
  `map_layer_meta`, one `layer="PETA KORIDOR"` row per (provinsi,
  kabupaten) — **not** one layer per koridor. Source is deliberately
  `Maps/PETA KORIDOR/GABUNGAN_KORIDOR_SELURUH_INDONESIA/
  seluruh_ruas_koridor_indonesia.shp`, a single pre-merged national file
  (verified clean: 0 null/empty geometry, 0 null `NO_KORIDOR`, 0 duplicate
  `(NO_KORIDOR, ID_RUAS)`), **not** the ~10,624 per-koridor `.shp` files
  under `Maps/PETA KORIDOR/<provinsi>/<kabupaten>/SHP_PER_KORIDOR/<nama
  koridor>/` (same data, split apart one koridor at a time — walking those
  would need 3 extra directory levels beyond what `import_maps_to_postgis.py`
  handles and would blow up the layer picker to thousands of entries per
  kabupaten if imported 1:1). `RUAS_KML_KMZ/*.kml` (raw per-ruas upload) and
  the per-koridor `.gpkg` duplicates are intentionally skipped — the merged
  national `.shp` is already the processed/validated version. `attrs->>
  'NO_KORIDOR'` on each feature is the same code format as
  `usulan_inpres.kode_koridor` / `bappenas_koridor.no_koridor` (e.g.
  `"11-KG-002"`) — this overlay is the first place actual koridor geometry
  (not just a text code) is queryable, useful groundwork for a future
  spatial (not just text-match) version of parameter D's `kode_koridor`
  validation, though that's not implemented yet. `size_mb` in
  `map_layer_meta` is an estimate of the per-kabupaten payload actually
  stored (JSON attrs + WKB), not `source_shp`'s file size — unlike every
  other `import_*_to_postgis.py` script, one shared source file here maps
  to hundreds of layer rows, so the source file's total size would be
  misleading per-row. Resumable per (provinsi, kabupaten) via
  `map_layer_meta`, `--force` to reimport, `--provinsi` (repeatable) to
  scope a run.
- `build_koridor_simpul_terdekat.py` — jarak terdekat tiap koridor PETA
  KORIDOR (per `NO_KORIDOR` x kabupaten, 2.482 baris) ke bandara (`BANDARA/
  Bandara`) dan pelabuhan (`PELABUHAN/Pelabuhan Nasional`) → tabel
  `koridor_simpul_terdekat`, menu "Data" (filter Nasional / **Pulau** /
  Provinsi / Kabupaten; filter Pulau baru: `DATA_TABLE_PULAU_COL` +
  `wilayah_pulau.py`, param `pulau`). Jarak geodesik garis lurus dari
  geometri koridor yg disederhanakan ~50 m (~65 dtk); DELETE + reinsert,
  rerun setelah PETA KORIDOR/simpul diimpor ulang. Pelabuhan penyeberangan
  (`PELABUHAN PENYEBRANGAN/PP`) ikut dihitung (kolom `penyeberangan_terdekat`).
- `import_arus_irio_provinsi.py` (+ parser `irio_arus_parse.py`) — arus
  perdagangan domestik antar provinsi dari xlsx IRIO 34 provinsi x 52 industri
  (`docs/24092026/tabel-inter-regional-...`, 34 sheet "Penjualan <Provinsi>":
  blok juta Rp, blok ton, persentase moda). Menulis SHP polyline
  (`Maps/ARUS PERDAGANGAN ANTAR PROVINSI/`, ketebalan `LEBAR_PX` skala log per
  rupiah / per ton) + CSV detail industri, dan layer overlay PostGIS
  (bucket flat `ARUS PERDAGANGAN ANTAR PROVINSI`, 2 layer x (kabupaten "Seluruh Indonesia" 1.122 garis + 34 entri per provinsi = arus keluar/masuk provinsi itu), garis lengkung
  antar **ibu kota** provinsi, bukan centroid). Popup identify = atribut
  lengkap; `applyLayerStyle` (maps-overlay.js) membaca properti
  `Ketebalan garis (px)`. Persentase moda di sumber hanya terisi ~40 dari 1.156
  pasangan -> ditampilkan bila ada, tidak diekstrapolasi. "Pembelian Aceh" =
  hanya permintaan antara (subset Penjualan). Sheet1/KOnversi = HS ekspor-impor
  luar negeri, tidak dipakai utk garis. Idempotent; butuh xlsx lokal. Kategori tree sendiri (`arus-perdagangan` di
  `MAP_LAYER_CATEGORIES`, sebelum catch-all "jalan" — kalau tidak, bucket ini
  nyasar ke "Peta Koridor"); legenda skala ketebalan + filter Pulau/Provinsi/
  Arah/"Hanya antar pulau" (`renderArusLegend/Controls` di map-tools.js,
  `arusFilter` di maps-overlay.js); atribut berawalan `_` disembunyikan dari popup.
- `import_iri_ruas_nasional.py` — rekap kondisi/kemantapan jalan nasional hasil
  survei IRI (`docs/250820206/Data_rekap_iri_centerline_km_mean_sk_Semua
  Provinsi_2026_1_05-08-2026.xlsx`, status Juli 2026) → tabel
  `iri_ruas_nasional` (kunci `linkid`, 3.306 ruas; paved/unpaved/total x
  Baik/Sedang/RR/RB/Mantap/TM km+%, rata-rata IRI; menu Data) **dan** atribut
  ringkas (nilai TOTAL: "IRI rata-rata", "Kondisi Baik (km)/(%)", dst.) digabung ke
  `map_layers.attrs` semua fitur ber-`LINKID` di bucket `JALAN NASIONAL` ("Jalan
  Nasional" + 6 layer `LN_JALAN_NASIONAL_PULAU_*`, 100% LINKID cocok) via
  `attrs || jsonb`. **Restart server setelah rerun** (`_map_layer_geojson_cache`).
  File `Data_rekap_iri_provinsi_...xlsx` (ringkasan per provinsi) sengaja TIDAK diimpor (keputusan user).
- `import_kaplin_ka.py` — Kapasitas Lintas (KAPLIN) KA per petak jalan dari
  `docs/24092026/Data Kapasitas KA.xlsx` (sheet KAPLIN SUMATERA / KAPLIN JAWA;
  sheet "koridor utama" Jawa dipakai utk kolom koridor utama + layer
  `KAPLIN KORIDOR UTAMA`). Sheet tanpa koordinat: titik stasiun dari layer
  "Stasiun Kereta Api" (`KODE PRASARANA`; kode ganda dipilih yg terdekat ke rel;
  `ALIAS` utk kode yg tak ada; koordinat rusak spt IB CAMBAI (0,0) diabaikan),
  garis = Dijkstra menyusuri layer `Rel Sumatera`/`Rel Jawa` (fallback garis
  lurus bila rasio panjang vs JARAK sheet di luar 0,5-2,0), stasiun tanpa
  koordinat diinterpolasi di rel antar tetangga (ditandai perkiraan); sisa
  petak yg ujungnya tak ketemu tidak digambar (Sumatera 1, Jawa ~13, tercatat
  di KAMUS_KOLOM.txt). Bucket flat `KAPASITAS LINTAS KA`, kabupaten=pulau, layer
  PETAK JALAN / KORIDOR UTAMA / STASIUN. Frontend: properti `_warna`/`_lebar`
  (garis) dan `_label` (titik, label tampil mulai zoom 9, `bindKaplinLabelZoom`)
  bersifat generik di `applyLayerStyle`; legenda di map-tools.js.
  **Perbaikan 24 Sep 2026 (garis tidak mengikuti rel)**: graf `Rel Jawa`/`Rel Sumatera`
  terputus jadi ±31 potongan → 46 petak Jawa/27 Sumatera jatuh ke garis lurus (mis.
  Jatinegara–Bekasi). Kini: (1) celah antar ujung garis ≤150 m disambung
  (`GAP_JEMBATAN_M`), (2) petak yang tetap gagal dicoba di graf LOKAL koridor petak itu
  dari layer rel cadangan (`FALLBACK_REL`: JALUR KERETA API AKTIF (BTP) → JALUR KERETA
  API → Jalur KA Perkotaan, satu layer per percobaan, rasio 0,6-1,7) — **jangan menggabung
  semua layer rel sekaligus** (diuji: garis lurus malah naik 46 → 132-169), (3) garis lurus
  hanya digambar bila panjangnya 0,3-1,5× jarak petak sheet; di luar itu berarti koordinat
  stasiun salah cocok (mis. LP–SBB 710 km) → petak TIDAK digambar. Hasil: garis lurus Jawa
  1, Sumatera 2; petak tak digambar Jawa 15, Sumatera 3. Setelah rerun, restart server
  (cache `_map_layer_geojson_cache`).
- `import_subklaster_to_postgis.py` — SHP Klaster/Subklaster Merauke
  (`docs/250820206/SHP Subklaster/`, versi 17-09-2026; klaster Tanaman
  Pangan/Tebu/Sawit/Peternakan 2026-2029) → bucket flat `KLASTER SUBKLASTER`:
  layer `SUBKLASTER` (32 poligon dissolve) + `SUBKLASTER DETAIL - <klaster>`
  (10.328 poligon per pola ruang/tutupan lahan, dipecah per klaster krn ~20 MB).
  Poligon diwarnai per klaster via properti `_warna` (generik di
  `applyLayerStyle`), legenda `KLASTER_LEGEND`. DELETE + reinsert; restart
  server setelah rerun (cache `_map_layer_geojson_cache`).
- `import_rtrw_papua_selatan_jaringan_to_postgis.py` — Jaringan Transportasi
  RTRW Papua Selatan (`docs/250820206/SHP Jaringan Jalan/Jaringan Jalan.shp`,
  115 garis). Jalan → layer `JARINGAN JALAN RTRW` di bucket provinsi/kabupaten
  ASLI (kategori "Jalan"), dipotong per poligon BATAS KABUPATEN (sumber tak
  punya kolom kabupaten; 1 ruas masuk Papua Pegunungan/Yahukimo). Alur
  pelayaran → bucket `RTRW`/`Papua Selatan`. STSJRN 1=Rencana/
  2=Eksisting (konvensi KUGI); warna via `_warna`/`_lebar`, legenda
  `RTRW_PAPSEL_LEGEND`. `Jalan Wanam - Muting.shp` sengaja dilewati (duplikat
  ruas yg sama, lebih kasar).
- `build_analisis_klaster_subklaster.py` — analisis konektivitas per
  Klaster/Subklaster Merauke (layer "SUBKLASTER", 32 poligon): bandara &
  pelabuhan terdekat (jarak garis lurus) + ruas jalan terdekat dari SEMUA
  jaringan di sekitar Merauke (Jalan Nasional dgn kondisi IRI-nya yang sudah
  digabung `import_iri_ruas_nasional.py`, `JARINGAN JALAN RTRW` Papua Selatan
  dgn Status Jaringan Rencana/Eksisting sbg proksi "kondisi" — BUKAN kondisi
  fisik, ditandai eksplisit —, Jalan Provinsi/Tol/Kabupaten-Kota tanpa data
  kondisi). Hasil: tabel `subklaster_analisis_transportasi` (menu Data) DAN
  atribut + koordinat tersembunyi (awalan `_`) digabung ke `map_layers.attrs`
  layer "SUBKLASTER" (32) dan tiap "SUBKLASTER DETAIL - <klaster>" (10.328,
  disamakan per grup Klaster+Subklaster, bukan dihitung ulang per poligon
  detail). Frontend (`attachSubklasterAnalisis`, map-tools.js): klik poligon
  (Identify) menggambar titik bandara/pelabuhan terdekat + garis rute lurus
  putus-putus dari titik itu ke poligon, dibersihkan saat popup ditutup
  (pola sama dgn `clearKantorSarWilayah`). Idempotent; restart server/rerun
  memicu bump `imported_at` sendiri (cache layer, lihat app.py `_map_layer_payload`).
  **25 Sep 2026, diperluas (permintaan user)**: sekarang juga menghitung koridor
  IJD terdekat (layer "PETA KORIDOR", didissolve per NO_KORIDOR SEKALI ke temp
  table `tmp_koridor_subklaster` di luar loop -- awalnya di dalam loop, ST_Collect
  atas ~11.612 ruas nasional 32x nyaris tak selesai dlm 280 dtk), rute jalan
  SUNGGUHAN (bukan garis lurus) ke bandara/pelabuhan/koridor terdekat via **OSRM**
  (`router.project-osrm.org`, data OpenStreetMap, server demo publik -- 8 dtk
  timeout + 0,3 dtk jeda antar panggilan, total runtime ~4 menit utk 32 subklaster
  x 3 target; 60/96 rute ditemukan pada run 25 Sep 2026, sisanya "tidak ditemukan"
  krn banyak bandara perintis Papua pedalaman memang tanpa akses jalan sama
  sekali -- ditandai eksplisit, BUKAN fallback diam ke garis lurus), dan daftar
  **SEMUA** bandara (80) + pelabuhan (26) di pulau Papua (`_semua_bandara`/
  `_semua_pelabuhan`, array jsonb tersembunyi, provinsi "Papua"/"Papua Barat" --
  label pra-pemekaran 2022 di sumber SHP RBI, sudah mencakup 6 provinsi Papua
  sekarang) dgn jarak garis lurus masing-masing, digambar sbg titik kecil
  konteks (bukan cuma yg terdekat) saat poligon diklik. **Rute jalan sungguhan
  SENGAJA cuma dihitung ke target TERDEKAT** (bandara/pelabuhan/koridor), bukan
  ke semua ~106 titik pulau x 32 subklaster (~3.400 panggilan OSRM) -- tak
  realistis ke server demo publik & sebagian besar akan gagal krn memang tak
  ada jalan. Frontend (`attachSubklasterAnalisis`): garis utuh = rute OSRM
  (`_bandara_rute`/`_pelabuhan_rute`/`_koridor_rute`, array [lon,lat]), garis
  putus-putus = fallback garis lurus (hanya kalau OSRM gagal).
- `import_kemantapan_ijd2026.py` — road-soundness per kab/kota
  (`kemantapan_ijd_2026`), the source of IJD pagu component G8.A2; also
  writes the official "Tidak mantap (%)" figure into
  `bps_kabupaten_jalan.tidak_mantap_pct_ijd` (Kab./Kota rows only, matched
  by `kode_kab`) as an independent comparison against that table's
  BPS-PDF-derived `kondisi_*_km` columns.
- `import_bappenas_koridor.py` — SITIA koridor master + Bappenas tematik/
  connectivity/priority-rank annotations (`Daftar_Koridor_Bappenas_Admin_*.xlsx`)
  → `bappenas_koridor`, keyed by `id_koridor` (the SITIA numeric ID).
  Koridor-level, not ruas-level — the source file's ruas-detail columns are
  always `"---"` at this granularity and are intentionally not imported.
- `import_kawasan_tematik.py` — thematic kawasan (Perkebunan/Perikanan/
  Transmigrasi/KI Prioritas/PKPN) from the Bappenas lokus workbook →
  `kawasan_tematik`, the source of IJD parameter A3. Since 29 Sep 2026 it
  does DELETE+INSERT per sheet. The old `ON CONFLICT` upsert duplicated rows
  whose `kecamatan_asli` is NULL on every rerun, because NULLs never
  conflict.
- `build_kawasan_tematik_layer.py` (4 Oct 2026) — draws `kawasan_tematik`,
  which has no geometry, on the map. Output is bucket `KAWASAN TEMATIK
  BAPPENAS`, one layer per kategori (~2,040 polygons). The overlay category
  is "Kawasan Tematik (Bappenas)", with fixed colours in
  `KAWASAN_TEMATIK_WARNA` (maps-overlay.js).
  - Geometry is copied from BATAS KECAMATAN polygons. Rows with only a
    kab/kota, or whose kecamatan names all fail to match, use the BATAS
    KABUPATEN polygon instead, labelled "sumber tidak merinci kecamatan".
  - Text kecamatan lists are split, abbreviations expanded (Gn/Tj/STM…),
    and names matched within the same kab against `ref_wilayah`.
  - Polygons are found by code, else by a spelling-tolerant name match
    (BPS vs the gdb: Keramat/Keuramat).
  - Kept as unmatched-name attributes, not guessed: names that are desa,
    not kecamatan (Rimo, Sungai Liput), and ~8 pemekaran kecamatan with no
    polygon.
  - `wilayah_provinsi` is set from the source polygon, so the per-provinsi
    split works without `build_map_layer_wilayah.py`.
  - DB-only and DELETE+INSERT. Rerun after `import_kawasan_tematik.py` or a
    boundary reimport.
- **Drive "Penambahan Data" 28 Sep 2026 (imported 10 Oct 2026).** All three
  importers refuse to write when the source's own totals don't reconcile. They
  are DELETE+INSERT and feed no IJD/NPR score.
  - `import_paket_ls_bina_marga.py` → `paket_ls_bina_marga`: DIPA Paket LS TA
    2021-2025, 57,123 paket × output. `jalan_daerah` marks the IJD RO (2023+).
  - `import_sbsn_djbm.py` → `sbsn_kegiatan_djbm`: SBSN paket TA 2015-2026,
    2,005 rows. Every sheet has its own layout (`KOLOM` per year); 2025-26 are
    in Rp ribu. It reconciles against satker/group subtotals and TOTAL.
    Provinsi comes first from the same satker in Paket LS of the same year:
    after the 2022 split, satker names still say "PROVINSI PAPUA
    (JAYAWIJAYA)". Run the Paket LS import first. For 2021-25, SBSN per
    provinsi × tahun equals `paket_ls_bina_marga.sbsn_rp` (158/158 cells).
  - `import_angkutan_bersubsidi.py` → `angkutan_bersubsidi_2026` (514 kab ×
    penumpang/barang) + overlay bucket `ANGKUTAN BERSUBSIDI` (status per
    sektor, Kandidat MYC tier; `ANGKUTAN_SUBSIDI_LEGEND` must match the
    script's colours). It recomputes the MYC tier rule (59/59) and checks the
    Recap sheets. Urgensi is the author's narrative, and the tiers are
    candidates not yet tested against Analisa 2's gate. Kajian:
    `docs/kajian_multimoda_infrastruktur_logistik.md`.
- **Drive Konektivitas recheck (10 Oct 2026).** Only three files were new.
  Sources are in `docs/10102026/`; SHP zips are extracted under
  `Maps/_sumber_*_2026/`. IRI/IRIO, Kerangka Berpikir, SK 1688 and the
  Subklaster SHP were byte-identical or equivalent to what's already loaded.
  - `import_pelabuhan_ripn.py` → `pelabuhan_ripn` (636 umum with hierarki +
    2017-2037 plan, 1,978 TERSUS/TUKS), `pelabuhan_kinerja` (BPS 2021-24),
    `pelabuhan_fasilitas_komponen`, and overlay bucket `PELABUHAN RIPN`.
    Identify joins via `/api/pelabuhan-ripn/data`. The join key is
    `id_ripn`, because codes SEL/SAI/PJA are shared. Source kab codes are
    in Kemendagri order, so BPS codes come from the point. The script
    refuses to write unless the recomputed Total_Ton_Bersih equals the
    source's derived sheet. "2A_Fasilitas_Ringkas" and "Database Tambahan"
    are ≤1% filled and are skipped.
  - `import_infrastruktur_2026.py` loads only the themes we lacked into
    `LOGISTIK & EKONOMI`, `SUMBER DAYA AIR`, `ENERGI & KELISTRIKAN` and
    `PERMUKIMAN & LAYANAN DASAR` (tree categories in maps-overlay.js), plus
    "Rencana Umum Jalan Nasional Non-Tol (SK 367/2023)" in `JALAN
    NASIONAL`. Irrigation polygons are simplified at import (~30 m), which
    takes 30 → 5.5 MB gzip. Rerun `build_map_layer_wilayah.py` afterwards.
    The usulan detail block "Infrastruktur di Sekitar Ruas" reads these
    through `GET /api/usulan-inpres/{id}/infrastruktur-sekitar`
    (`USULAN_INFRA_SEKITAR`, geodesic distance, information only).
  - `import_rtrw_papua_selatan_struktur_ruang.py` adds 7 layers to `RTRW` /
    "Papua Selatan": simpul, energi, permukiman, telekom, irigasi (KUGI,
    STSJRN 1 = Rencana) and the Wanam demplot irrigation CAD plan (UTM 54S).
    Deletes are per layer, because `import_subklaster_to_postgis.py` wipes
    its whole bucket.
  - Per-layer sub-legends live in `LEGENDA_PER_LAYER` (maps-overlay.js),
    with colours that must match each script.
  - `build_analisis_klaster_infrastruktur.py` (11 Oct) adds the nearest
    logistics/support infrastructure per Merauke subklaster: RIPN and RTRW
    ports, terminal khusus, fishing port, pasar, settlement centre, power,
    telecom and irrigation. Output is table
    `subklaster_infrastruktur_terdekat` plus "Terdekat - …" attrs.
    - It is additive: the OSRM script `build_analisis_klaster_subklaster.py`
      is not rerun.
    - The `_infra_terdekat` array goes on the 32 SUBKLASTER polygons only;
      detail polygons get text only (OOM precedent).
    - Types with nothing within 500 km are skipped. That's Terminal BBM: no
      point in Papua.
    - Pasar carries a coverage note: only 2 points in Papua Selatan, none
      in Merauke.
    - Distances are rechecked with shapely in UTM 54S.
    - Run it after the three importers above.
- `import_tutupan_lahan_osm.py` (7 Oct 2026) — OSM farm/plantation polygons
  (kelapa sawit, karet, kelapa, kebun lain, sawah, pertanian lain, tambak),
  which until now only showed as basemap pixels, become bucket `TUTUPAN LAHAN
  OSM` (96,094 polygons, 2,717 sawit), one layer per kategori named "… (OSM)".
  The tree category is "Tutupan Lahan (OSM, indikatif)", with colours in
  `KAWASAN_TEMATIK_WARNA`.
  - Source is the openstreetmap.fr Indonesia `.osm.pbf` (~2 GB) in
    `Maps/OSM/`. Overpass (all mirrors 504) and Geofabrik (too slow) failed.
  - `--ekstrak` filters the PBF with GDAL into `Maps/OSM/tutupan_lahan_osm.gpkg`
    (~18 min, several GB of temp space), so run it locally, never on staging.
    Without `--ekstrak` it imports that gpkg; staging was loaded this way
    through the SSH tunnel to its DB.
  - It's indicative only: OSM coverage is very uneven (Kalsel has 77 sawit
    polygons), so a missing polygon doesn't mean there's no kebun. It's never
    used in scoring, and every feature carries the ODbL attribution.
  - DELETE+INSERT; it sets `wilayah_provinsi` itself.
- `scripts/wilayah_cocok.py` (`PencocokKabupaten`) — shared source-name →
  BPS kabupaten matcher used by both lokus importers (29 Sep 2026, from the
  tester bug "Fakfak tidak terbaca"). Names are compared on letters/digits
  only, so "FAK FAK" matches FAKFAK. Kab and Kota are kept apart: the old
  index let Kota overwrite a same-named Kab, e.g. "Kab. Blitar" → Kota
  Blitar. A bare name with both Kab and Kota in the province resolves to
  the one that owns the row's kecamatan when there is one, otherwise to
  Kab. `ALIAS_NAMA` holds verified source typos. There is a national
  name-only fallback, used only when the result is unique. Reuse it for
  new region-name importers instead of another ad-hoc dict.
  **30 Sep 2026 (Bappenas LOKPRI review, "26 nama kembar"):** LOKPRI RPJMN's
  secondary free-text pass (`_match_kab_tokens_in_text`, column D "Tematik
  RPJMN") used to tick BOTH the Kab and the Kota for a twin name ("Kawasan
  Perkotaan Cilegon-Serang" → Kab. and Kota Serang). `_saring_kembar` now
  applies the same rule: an explicit "Kota"/"Kabupaten" word before the name
  wins, otherwise it resolves to the Kab. **Exception, user-confirmed the
  same day:** "Kawasan Perkotaan X" means Kota X, for every name in that
  segment. A bare twin name in column F also becomes the Kota when column D
  says "Perkotaan <that name>". Net LOKPRI moves: Kediri, Serang and Sukabumi
  go Kab→Kota, Kota Bogor gains it, and Kota Pasuruan loses it ("Mojokerto-
  Pasuruan" isn't a Perkotaan segment). Kab. Serang/Sukabumi losing LOKPRI
  deliberately differs from the Bappenas slide's reading; it was chosen
  knowingly.
- `import_bappenas_lokus_a.py` — Aspek A Bappenas lokus criteria (LOKPRI,
  PKPN, PKSN, Perbatasan, Transmigrasi, SR, Sekolah Garuda, KNMP, KDMP,
  KI Prioritas, Swasembada Pangan RPJMN, BBM 1 Harga, KPP_DESA) →
  `bappenas_lokus_a`; each criterion's parsing rule (sheet name, matching
  logic) lives in `KRITERIA_SOURCES`, shared with the
  `/api/bappenas-lokus-a/import` endpoint. Sheet names cited in the source
  "Kumpulan Data" inventory are frequently imprecise — always verify
  against the actual xlsx before trusting a citation there.
- `import_kertas_kerja.py` — Indeks Penanaman (IP) per kabupaten from
  `Kertas Kerja.xlsx` sheet "Kertas Kerja" (not the "Master Data" sheet the
  source inventory names) → `bps_kabupaten_indeks_penanaman`, the source of
  IJD C.A2 Indeks Penanaman sub-parameter; outlier-clamps IP outside
  0-500%.
- `import_ip_oplah.py` — supersedes `import_kertas_kerja.py`'s values (by
  name match, not a full replace) with `docs/docs/IP 2019-2024, OPLAH.xlsx`
  sheet "IP TOTAL" (IP 2024 column) — per
  `docs/perbandingan_ip_oplah_vs_bps_kabupaten_indeks_penanaman.md`, OPLAH
  (satellite Luas Tanam + ML) matches the primary raster source
  (`bps_kabupaten_indeks_penanaman_raster`) 84.4% of the time vs. Kertas
  Kerja's 23.6% (administrative Luas Panen, prone to false-zero rows) —
  decided/approved by the user 27 Jul 2026. Run after
  `import_kertas_kerja.py`, not instead of it.
- `import_konektivitas_jalan.py` / `import_jalan_nasional.py` /
  `spatial_konektivitas_jalan.py` — three-part "Konektivitas Jaringan
  Jalan" signal for Laporan Daerah Prioritas Aspek B
  (`konektivitas_jaringan_jalan` table), from weakest to strongest proxy.
  `import_konektivitas_jalan.py` sets `ada_jalan_daerah` per kabupaten from
  the `Maps/<provinsi>/<kabupaten>/` folder structure itself (matched by
  folder name, not shapefile attributes — those vary too much across the
  234 per-kabupaten road SHPs to be reliable). `import_jalan_nasional.py`
  adds a stronger signal, `ada_jalan_nasional`, from `Maps/JALAN
  NASIONAL/Jalan Nasional.shp`'s `CITY_ID` column (a direct BPS kabupaten
  code, no matching needed) without touching `ada_jalan_daerah` — same
  table, additive UPSERT. `spatial_konektivitas_jalan.py` is the real
  spatial check (explicit user request,
  `docs/spec/laporan prioritas.md`): per usulan with cached KML geometry,
  tests actual distance (reprojected to EPSG:3857 for meters, `STRtree`
  built from Jalan Nasional + Jalan Provinsi + Jalan Tol combined) against
  a 100m threshold (confirmed with the user 21 Jul 2026) rather than just
  "kabupaten has a mapped road."
- `extract_dalam_angka.py` — parses BPS "Kab/Kota Dalam Angka" PDFs from
  `dalam_angka/<kode> <Provinsi>/` (all 38 provinces downloaded; supports
  `--workers N` for concurrent per-province PDF parsing). Feeds IJD
  parameter C tables (`schema_bps_kemanfaatan.sql`): kecamatan density
  (C.A1), kabupaten padi productivity (C.A2), kabupaten vehicle counts
  (C.A3 proxy). Coverage varies a lot by province/table — a province having
  the province-level book doesn't guarantee a given BPS table parses
  cleanly (format drifts between provinces); see `docs/checklist_implementasi_cpit.md`
  for current per-province coverage. Also feeds
  `bps_kecamatan_produksi_komoditas` (`schema_kecamatan_produksi_komoditas.sql`,
  via `_extract_kecamatan_table_by_group`): per-kecamatan production
  **per commodity** (`jenis_tanaman` kept verbatim from the PDF header, not
  normalized — the commodity list isn't uniform across kab/kota), distinct
  from `bps_kecamatan_potensi_tematik.perkebunan_produksi_ton` which sums
  all commodities into one number. Added 2026-07-21 after a per-commodity
  cross-check surfaced the `_is_total_row` bug below.
- `extract_statistik_indonesia.py` — parses `docs/docs/00 Statistik
  Indonesia 2026.pdf` for province-level road-length/vehicle/sawah-land
  tables (`schema_statistik_indonesia.sql`: `si_panjang_jalan_provinsi`,
  `si_kendaraan_provinsi`, `si_lahan_sawah_provinsi`) — feeds Pagu
  Provinsi A1 and A3.
- `sync_dalam_angka_bps_api.py` — syncs `dalam_angka_publikasi` (link
  catalog, not the PDFs themselves) from BPS Web API (`webapi.bps.go.id`,
  needs `BPS_API_KEY` in `.env`, free registration) for every
  provinsi/kabupaten — replaces hosting the ~9.6GB `dalam_angka/` PDF corpus
  on the server. Cached `url_publikasi` tokens can expire; the app re-fetches
  a fresh one on demand (`/api/dalam-angka/preview`), this script just seeds/
  refreshes the catalog. Rerun periodically to catch newly-published years.
- `sync_kepadatan_kabupaten_bps_api.py` — kabupaten-level population density
  from BPS Web API's per-provinsi dynamic tables (`bps_api_kepadatan_kabupaten`,
  schema in `schema_bps_api_kepadatan_kabupaten.sql`) — an independent
  **cross-check** source for IJD C.A1, not a replacement for
  `kecamatan_data_turunan` (finer-grained, kecamatan-level). Coverage/
  freshness varies per province (each BPS provincial office manages its own
  dynamic-table `var_id`, some as recent as 2024, others 2016-2021, some
  missing entirely) — **not currently wired into any scoring or UI
  endpoint**, reference data only as of 24 Jul 2026.
- `uji_chat.py` + `uji_chat/pertanyaan.yaml` (7 Oct 2026, Tahap 2 of the AI
  kajian) is the chat assistant's test set. It has 24 questions with
  reference answers computed from the staging DB.
  - It runs through the real `_call_chat` with `hanya_provider=` (one
    provider, no fallback). Checks use the executed SQL/tools/actions from
    `meta`, not just the reply text.
  - The number parser handles Indonesian/English formats and units
    (triliun, juta, …).
  - Reports go to `docs/uji_chat/`. It does not write to `chat_log`. Each
    run costs ~24 paid LLM calls per provider.
  - Baseline: deepseek-v4-pro 24/24, gpt-4o-mini 14/24. After Tahap 3 the
    results are 24/24 and 17–18/24.
- **Tahap 3 observe→revise** (chat_providers.py `_periksa_jawaban`): after an
  answer, rule-based checks run (not an LLM). On failure, the SAME provider
  gets ONE revision with a specific instruction. Checks:
  - asked for confirmation without trying;
  - "tidak ada/0" with no query, or after a 0-row query (a single all-zero
    aggregate row also counts as empty);
  - a filtered count answered from `cari_usulan_inpres` only;
  - a numeric question with no number in the text;
  - a requested chart/map/report action is missing;
  - a fabricated-table flag.
  Deliberate refusals are exempt. `_JEJAK["hasil"]` records rows/errors per
  tool. `meta.direvisi` is shown as "diperiksa ulang" in chat.js. Any
  PETA DATA prompt note must be verified against the data. A wrong note
  (`penduduk_kecamatan` naming) briefly caused a regression that the suite
  caught.
  - Update the reference answers in the YAML when the data is reimported.
  - Rerun it after any prompt/tool/model change.
- `smoke_check.py` — not a test suite (see `docs/ARCHITECTURE.md`
  §"Verification without a test suite"); a reusable before/after
  structural diff (`--save`/`--check`) over a fixed list of read-only
  endpoints, meant as a safety net while incrementally refactoring app.py
  (e.g. moving functions to a new module) without changing behavior.
- `import_bpsdm_perhubungan.py` (3 Okt 2026, kajian `docs/kajian_data_bpsdm_
  perhubungan.md`) — 7 xlsx from `docs/Konektivitas/7. BPSDM PERHUBUNGAN/` → 7
  `bpsdm_*` tables (Data menu, geo-filterable) + point overlay bucket `BPSDM
  PERHUBUNGAN` (one layer per matra + "KANTOR PUSAT & PPSDM"). The identify popup
  joins via attr `Kode UPT BPSDMP` → `GET /api/bpsdm/data` (`BPSDM_JOIN_TABLES`,
  generic `attachTabelJoin` in map-tools.js).
  - The join key is the 13-digit `kode_upt` from file 1 only. Other files name
    UPTs inconsistently, "PPI" means both Madiun and Curug, and "Kode Daerah" is
    not unique per UPT. Names map through explicit rules in
    `kode_upt_dari_nama()`, and an unmapped name fails the run.
  - `kode_kabupaten` comes from the point's coordinates, not the source code (3
    UPTs were wrong; the original is kept in `kode_daerah_sumber`).
  - Aggregates are summed from prodi rows, because 8 UPT subtotals in file 5-7
    are blank.
  - File 9's broken total columns are repaired or flagged per row in
    `catatan_data`.
  - Not related to IJD scoring.
- `build_basarnas_analisis_kantor.py` — answers, per Kantor/Pos SAR, exactly
  the 13 columns requested in `docs/Requierment/Analisis Basarnas (1).xlsx`
  sheet "Lembar1" (an empty template) by aggregating existing BASARNAS data
  (`map_layers` bucket "BASARNAS" points/polygons + `basarnas_ops_sar` +
  `basarnas_rescuer_potensi`) into `basarnas_analisis_kantor`
  (`schema_basarnas_analisis_kantor.sql` documents which of the 13 columns
  are available vs. genuinely unavailable — "Termasuk Wilayah Rawan
  Bencana" has no source anywhere in the database and is always NULL; every
  operational column, e.g. "Waktu Respon Rata-Rata Operasi", is NULL for Pos
  SAR rows because those sources are recorded at Kantor granularity only).
  Kantor SAR ↔ `basarnas_ops_sar`/`basarnas_rescuer_potensi` join is by
  normalized city name (no shared ID exists); response-time uses the
  **median**, not the mean, since a handful of `waktu_tiba` rows have a
  source-data year typo (e.g. one Ambon row reads `2030`) that would
  otherwise blow the average out to thousands of minutes. Exposed in the
  navbar "Data" viewer as "Analisis Basarnas per Kantor/Pos SAR (Kelengkapan
  Data)". Idempotent (DELETE + reinsert) — rerun after any of its three
  source datasets changes.

The PDF extractors are position/regex-based (PyMuPDF) and tuned to the 2026
BPS layouts — expect to adjust them for other publication years.

Several source files under `docs/docs/` (`5_IJD 2026 - DATA...xlsx`,
`6_Usulan Lokus IJD 2026 Sektor Bappenas.xlsx`) were pulled from public
Google Sheets/Drive links embedded in file 2's "Kumpulan Data" sheet
(column E hyperlinks, not just filenames — most resolve directly via
`.../export?format=xlsx` or `embeddedfolderview?id=<id>#list` for folders,
no auth needed). See `docs/checklist_implementasi_cpit.md` Fase 9 for the
full link inventory, including a public "Dalam Angka" Drive folder (all 38
provinces now downloaded locally to `dalam_angka/`) and public SHP folders
for road/transport-node connectivity validation.

## Conventions / gotchas

- **Heavy caches are shared across workers (3 Oct 2026,
  [shared_cache.py](shared_cache.py)).** Staging runs 2 uvicorn workers. Before
  this, each worker computed its own in-process caches, and on every restart
  both ran 5 warm-ups in parallel. That meant ~9 heavy jobs on 2 cores, load
  ~9 for ~6 min, and the app felt frozen (one Road Safety request took 436 s).
  `SharedCache(nama, ttl)` now backs `_ijd_bulk_cache`, `_program_geom_cache`
  and the `get_sheets()` caches in road_safety, urban_darat and rak_llaj:
  - **Shared via disk.** Results are pickled to `.cache/shared/<nama>/`, so
    other workers load the file instead of recomputing. A per-key lock file
    stops two workers computing the same key at once.
  - **Stale-while-revalidate.** Past the TTL, the old value is still served
    while one background thread recomputes it, so users never wait for a
    recompute. Served data can be up to TTL + compute time old.
  - **`clear()` is cross-process.** It writes a generation marker that every
    worker honours, so the existing invalidation calls (import endpoints, AI
    narrative) still work across workers. After a clear, the next request
    waits for a fresh compute instead of getting the stale value.
  - **Startup warm-up runs in one worker only.** `_warm_ijd_bulk_cache_nasional`
    runs all warm-ups (IJD bulk, Road Safety, Urban & Darat, map layers,
    Program IJD geometry) sequentially, in one thread, in one worker, guarded
    by `kunci_startup()`.
  - **Rules for new caches.** Values must be picklable. Background refreshes
    must not use a request's DB cursor; open your own `db_cursor()` (see
    `_program_geom_hitung`).
  - **Forcing a recompute** from the shell: delete `.cache/shared/<nama>/`.
  - **File names start with `VERSI_KODE`**, a hash of every root `*.py`. A
    deploy that changes code computes fresh results instead of serving
    pickles whose structure may have changed. A restart with the same code
    reuses the disk cache, so warm-up finishes in about 0 s. Files from other
    code versions are deleted an hour after a newer write.
  - Still per-worker: the IJD dashboard's NPR cache (~3–4 s once per worker).
- Coordinate order and the no-test-suite verification approach are common
  trip-ups — see `docs/ARCHITECTURE.md` (§"Coordinate order",
  §"Verification without a test suite") rather than re-deriving them.
- SHP export uses a `TemporaryDirectory`, writes with `pyogrio` engine, then
  zips the sidecar files (`.shp/.dbf/.shx/.prj/.cpg`) in memory.
- `maps.md` is a design/spec doc (Indonesian), not source of truth for
  implemented behavior — cross-check against app.py before trusting it.
  **It currently contains a hardcoded Google Maps API key at the bottom —
  treat as sensitive, don't propagate it into new files.**
- `docs/` holds the domain source material (IJD scoring criteria PDFs, CPIT
  framework, SITIA export xlsx, gap analyses) — the SQL schema comments cite
  specific documents/tables there; keep those citations accurate when
  changing schemas.
