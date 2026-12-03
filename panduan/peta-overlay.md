# Overlay peta /api/maps (detail)

> Dipindah utuh dari CLAUDE.md pada 3 Des 2026 (baris 837–949 versi lama) agar CLAUDE.md tetap ringkas. Isi tidak diubah selain link relatif yang disesuaikan ke `../`.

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

