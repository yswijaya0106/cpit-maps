# Permintaan deck 7 Okt & rapat 26 Nov 2026 (detail)

> Dipindah utuh dari CLAUDE.md pada 3 Des 2026 (baris 950–1149 versi lama) agar CLAUDE.md tetap ringkas. Isi tidak diubah selain link relatif yang disesuaikan ke `../`.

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
  and NPR). Formulas are in [cer_awp1.py](../cer_awp1.py), from deck slides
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
    `#btnUsulanExportCer`, [static/js/cer-awp1.js](../static/js/cer-awp1.js),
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
  - [static/js/layer-label.js](../static/js/layer-label.js) adds a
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
- **Resizable dialogs** (butir 14, [static/js/dialog-ukur.js](../static/js/dialog-ukur.js), loaded after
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

