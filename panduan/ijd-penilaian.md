# Skor IJD, NPR, prioritas & penilaian (detail)

> Dipindah utuh dari CLAUDE.md pada 3 Des 2026 (baris 211–578 versi lama) agar CLAUDE.md tetap ringkas. Isi tidak diubah selain link relatif yang disesuaikan ke `../`.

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
  `#btnLogicFrame`, [static/js/logic-frame.js](../static/js/logic-frame.js);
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
