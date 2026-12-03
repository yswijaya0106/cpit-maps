# Data pipeline scripts/ (detail)

> Dipindah utuh dari CLAUDE.md pada 3 Des 2026 (baris 1635–2208 versi lama) agar CLAUDE.md tetap ringkas. Isi tidak diubah selain link relatif yang disesuaikan ke `../`.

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

