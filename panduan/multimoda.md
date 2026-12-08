# Data transportasi multimoda Darat/Laut/Udara (detail)

> Dipindah utuh dari CLAUDE.md pada 3 Des 2026 (baris 1213–1634 versi lama) agar CLAUDE.md tetap ringkas. Isi tidak diubah selain link relatif yang disesuaikan ke `../`.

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
  Logika di [road_safety.py](../road_safety.py) (juga dipakai
  `scripts/export_road_safety_kabupaten.py`), hasil di-cache 10 menit
  in-process dan di-warm saat startup (spatial join titik→kecamatan ~20s).
  **Sengaja TANPA data kecelakaan/fatalitas** (`anev_laka_lantas_*` hanya
  level POLDA, tidak bisa diturunkan ke kab/kota); sel kosong = data tidak
  tersedia, bukan nol; tidak ada skor komposit (kerangka tidak menetapkan bobot).
- **Prioritas Pendampingan RAK LLAJ** (30 Sep 2026, skema `docs/30092026/
  Skema Prioritas Pendampingan RAK LLAJ Daerah.pptx`): Darat button
  "Prioritas RAK LLAJ" → `GET /api/rak-llaj/{preview,export/xlsx}`, logic in
  [rak_llaj.py](../rak_llaj.py). It **shares the Urban & Darat modal**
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
  `q`). Logika di [urban_darat.py](../urban_darat.py), memakai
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
  [static/js/program-ijd.js](../static/js/program-ijd.js), loaded after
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

