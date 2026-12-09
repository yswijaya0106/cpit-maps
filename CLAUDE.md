# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Keep this file short (target
< 250 lines): it is loaded into every session. Put feature detail in
[panduan/](panduan/) and link it from the index below.

# analytic-maps (The Next - SiJalan)

FastAPI backend + vanilla JS frontend. Route planning on Google Maps, route
analysis, export to GIS formats, browsing/scoring of Inpres Jalan Daerah (IJD)
road proposals, multimodal transport data, and an AI chat assistant.
UI/user-facing strings, code comments, and docstrings are in Indonesian.

Other references: `CONTRIBUTING.md` (change recipes); the
`ijd-scoring-parameter` skill (`.claude/skills/`) before touching IJD scoring;
`docs/analisis_keadilan_kemanfaatan_skoring.md` for deliberate scoring
trade-offs (not bugs); `docs/verifikasi_*.md` for the hand-verification
pattern. `docs/` is gitignored (domain source material), so those files only
exist on machines that have them. `docs/ARCHITECTURE.md` / `docs/MEMORY.md`
are cited in older notes but are not in this checkout.

## Panduan index (read the file before working in that area)

| Area | File |
|---|---|
| Run, `.env` vars, login gate, roles `admin`/`user`/`umum`, SiJalan vs Sikon landing | [panduan/run-dan-auth.md](panduan/run-dan-auth.md) |
| IJD score A–E (official v2 scorers, history of each rule decision), bulk/export/dashboard, NPR, prioritas nasional, pagu, Logic Frame, Laporan Prioritas, penilaian Bappenas | [panduan/ijd-penilaian.md](panduan/ijd-penilaian.md) |
| Other endpoints: config, export, cetak peta, road classification, Data viewer, Dalam Angka, BPS subjek, penduduk | [panduan/api-umum.md](panduan/api-umum.md) |
| Chat assistant: providers, tools, client actions, SQL safety, datasets, guardrails, memory, attachments | [panduan/chat-asisten.md](panduan/chat-asisten.md) |
| Map overlay `/api/maps/*` (PostGIS `map_layers`), per-provinsi split + LOD, SHP export, BATAS KECAMATAN | [panduan/peta-overlay.md](panduan/peta-overlay.md) |
| Deck 7 Oct 2026 & rapat 26 Nov 2026 requests (legend, road classes, dashed lines, CER AWP-1, toll plan, UI panels…) | [panduan/permintaan-deck-rapat.md](panduan/permintaan-deck-rapat.md) |
| Koridor komoditas / rantai pasok (pilot Sumut) | [panduan/koridor-komoditas.md](panduan/koridor-komoditas.md) |
| Multimodal Darat/Laut/Udara, Road Safety, RAK LLAJ, Urban & Darat, riwayat usulan, tren biaya, Program IJD, `ref_wilayah`, pelabuhan, PSC 119, perlintasan KA | [panduan/multimoda.md](panduan/multimoda.md) |
| Every `scripts/` importer / spatial join / extractor, uji_chat | [panduan/data-pipeline.md](panduan/data-pipeline.md) |
| SharedCache (multi-worker caches) and other conventions | [panduan/konvensi-cache.md](panduan/konvensi-cache.md) |

## Run

Windows: the bare `python` resolves to the Microsoft Store stub unless the
venv is active — run `.venv\Scripts\Activate.ps1` first (PowerShell may need
`Set-ExecutionPolicy -Scope Process RemoteSigned`). macOS/Linux:
`source .venv/bin/activate`. Then `python app.py` (uvicorn with reload, port
from `.env`, default 8000).

`.env` (copy `.env.example`): `GOOGLE_MAPS_API_KEY` is mandatory
(`/api/config` 500s without it, which breaks the whole frontend); `PG_*` for
PostgreSQL (db `route_gis`; route planning/export work without it; locally
`.env` points at the staging DB through an SSH tunnel on port 5433, so
imports write to staging); chat keys are optional (`CLOUDE_API_KEY` is the
Anthropic key, spelled with OU on purpose). Accounts live in the `users`
table (`scripts/manage_users.py`); `APP_USERNAME`/`APP_PASSWORD` only seed
the first admin. Full detail: [panduan/run-dan-auth.md](panduan/run-dan-auth.md).

Deps: `requirements.txt` (server), `requirements-dev.txt` (ruff, pytest).
Run `pip install -r requirements.txt` on staging after it changes.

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
- [chat_kuota.py](chat_kuota.py) — chat cost estimates and per-user/per-question
  limits; [chat_keluaran.py](chat_keluaran.py) — chat file outputs (PDF/MD
  reports, chart PNGs, multi-sheet Excel, SHP); [chat_tugas.py](chat_tugas.py) —
  chat questions as background jobs with live steps; [places_google.py](places_google.py) —
  Google Places search (display-only). All in [panduan/chat-asisten.md](panduan/chat-asisten.md).
- [db.py](db.py) — the `db_cursor()` contextmanager, backed by a per-process
  `psycopg_pool` pool since 3 Dec 2026 (see "Database" under Must-know).
- [auth.py](auth.py) — password hashing + signed session tokens (see login
  gate under Run). [road_safety.py](road_safety.py) /
  [urban_darat.py](urban_darat.py) — Darat-moda profile builders (logic only;
  routes stay in app.py, see "Multi-modal transport data").
- Other logic-only modules (the route stays in app.py, same pattern):
  `map_print.py` (cetak peta PDF/DOCX), `cer_awp1.py` (experimental CER
  AWP-1), `rantai_pasok.py` (koridor komoditas), `rak_llaj.py` (partial RAK
  LLAJ score), `chat_dataset.py` / `chat_unggahan.py` (chat datasets and
  attachments), `shared_cache.py` (SharedCache), `shp_kolom.py` (DBF-safe
  column names), `wilayah_id.py` / `wilayah_pulau.py` (BPS region refs,
  island groups). Each is covered in the matching panduan file.
- Checks: `python -m pytest` (unit tests in [tests/](tests/), no DB needed;
  one test: `python -m pytest tests/test_ijd_score.py -k <name>`),
  `ruff check --select E9,F .`, and `.github/workflows/ci.yml` (Python 3.12;
  compileall, lint, test with `PG_PORT=1` so a test that touches the DB fails,
  gitleaks) on every PR/push. Beyond that, verify by hitting endpoints or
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


## Must-know rules (details in panduan/)

**Process**
- Before claiming done: `python -m pytest` and `ruff check --select E9,F .`
  must pass (CI runs both plus gitleaks). A PostToolUse hook runs ruff on every
  edited `.py` (`.claude/hooks/ruff_check.sh`).
- Never weaken a test (delete, skip, loosen an assertion, change an expected
  value) to make it pass. If a rule truly changed, say so and get approval.
- The repo is **public**. Never commit secrets, `.env`, keys, or `maps.md`
  (it holds a hardcoded Google Maps key). `docs/gcp_id_rsa` must stay untracked.

**Database**
- `db_cursor()` = one transaction from a per-process pool (`PG_POOL_MAX`
  default 10, `PG_POOL_TIMEOUT` 1 s, then it falls back to a direct
  connection, so nesting can't deadlock). Connections are reused: only use
  `SET LOCAL` / `SET TRANSACTION`, never a plain session `SET`.
- Background threads open their own `db_cursor()`, never a request's cursor.

**IJD scoring** ([panduan/ijd-penilaian.md](panduan/ijd-penilaian.md))
- Weights/values are data in `ijd_scoring_rules` (seed
  `scripts/schema_ijd_scoring_2026.sql`), not code. A new policy year = new seed.
- Official scorers (`_IJD_SCORERS`): A `_ijd_score_tematik_v2`, B
  `_ijd_score_kemantapan_v2`, C `_ijd_score_kemanfaatan_v2`, D
  `_ijd_score_koridor_v2`, E `_ijd_score_penuntasan`. Old versions stay in the
  code as history only. Each rule was confirmed by the kaidah owner — don't
  "fix" one without reading its history (tests in `tests/test_ijd_score.py`
  lock B/D/E and the normalization).
- Missing data → `"tersedia": false` with a reason, never 0; normalization is
  against `bobot_tersedia`. Ranking uses NPR, not the A–E score.
- `_ijd_bulk_cache` is a SharedCache with a 10-minute TTL: CLI data changes
  show up within ~10 min; import endpoints `.clear()` it.
- Keep "perkiraan/parsial/eksperimental/draf AI" labels on approximate or AI
  output.

**Data**
- `usulan_inpres` is the 2026 pull only; 2023–2025 live in
  `usulan_inpres_riwayat`. Never key a ruas across years on `kode_ruas` alone.
- After an usulan reimport run `scripts/sync_usulan_pipeline.py` (KML →
  kecamatan → kecamatan multi → koridor radius); columns like
  `kode_kecamatan`, `koridor_radius_50m` are not set by the xlsx import.
- DELETE+INSERT importers wipe the uniform `kode_provinsi/kabupaten/kecamatan`
  columns → rerun `scripts/isi_kode_wilayah.py`. Source region codes are often
  Kemendagri order or 98xx (Papua Barat Daya): derive BPS codes from names or
  points (`wilayah_cocok.PencocokKabupaten`).
- After reimporting a flat national overlay bucket, rerun
  `scripts/build_map_layer_wilayah.py`; restart to drop in-memory layer caches.

**Backend / frontend**
- New penilaian routes must be added to the `_PATH_PENILAIAN` regex (role
  `umum` must not see them).
- Chat: `CLIENT_ACTION_TOOLS` keys must match `CHAT_CLIENT_ACTIONS` in
  chat.js; never remove `SET TRANSACTION READ ONLY` from the SQL tool; deploy
  `chat_pengetahuan/` together with chat_providers.py.
- New tables for the Data viewer go in `DATA_TABLES`; new SharedCache values
  must be picklable.
- SHP export: `TemporaryDirectory` + `pyogrio`, zip sidecars in memory.
