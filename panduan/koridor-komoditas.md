# Koridor komoditas / rantai pasok (detail)

> Dipindah utuh dari CLAUDE.md pada 3 Des 2026 (baris 1175–1212 versi lama) agar CLAUDE.md tetap ringkas. Isi tidak diubah selain link relatif yang disesuaikan ke `../`.

## Koridor Komoditas / rute rantai pasok (6 Nov 2026, pilot Sumut)

Experimental, from `docs/VfM koridor/` (kajian + checklist; deck IRCIP AWP 1.1 CER
slide #3). Feeds no score yet.
- [rantai_pasok.py](../rantai_pasok.py) builds a road graph in pure Python (no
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
  `#rpPanel` / [static/js/rantai-pasok.js](../static/js/rantai-pasok.js), map clicks via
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

