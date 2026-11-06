/* The Next - SiJalan — Usulan Inpres Jalan/Jembatan: match-along-route, geometry overlay, browse & detail panel */

const USULAN_MARKER_COLORS = ["#f59e0b", "#ec4899", "#8b5cf6", "#06b6d4", "#84cc16", "#f97316"];

function sumPathLengthKm(paths) {
  const meters = paths.reduce((sum, path) => sum + google.maps.geometry.spherical.computeLength(path), 0);
  return meters / 1000;
}

async function analyzeUsulanInpres() {
  const route = state.routes[state.selectedIndex];
  const content = document.getElementById("usulanInpresContent");
  if (!route) return;

  clearUsulanPolylines();
  content.innerHTML = `<div class="adv-loading">Mencari usulan Inpres Jalan/Jembatan (SITIA Bina Marga) di sepanjang rute...</div>`;

  const samples = pickEvenSamples(route.coordinates, 8);
  const regions = [];
  for (const { value } of samples) {
    const [lat, lng] = value;
    const result = await reverseGeocode(lat, lng);
    if (!result) continue;
    const admin = extractAdminComponents(result);
    if (!admin.province && !admin.city) continue;
    const key = `${admin.province}|${admin.city}`;
    if (regions.some((r) => r._key === key)) continue;
    regions.push({ provinsi: admin.province, kabupaten_kota: admin.city, _key: key });
  }

  if (!regions.length) {
    content.innerHTML = `<div class="adv-error">Tidak dapat menentukan wilayah administratif untuk mencocokkan usulan Inpres.</div>`;
    return;
  }

  let data;
  try {
    const res = await fetch("/api/usulan-inpres/nearby", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ regions: regions.map(({ provinsi, kabupaten_kota }) => ({ provinsi, kabupaten_kota })) }),
    });
    if (!res.ok) throw new Error(await res.text());
    data = await res.json();
  } catch (err) {
    console.error(err);
    content.innerHTML = `<div class="adv-error">Gagal mengambil data usulan Inpres: ${escapeHtml(String(err))}</div>`;
    return;
  }

  if (!data.usulan.length) {
    content.innerHTML = `<div class="adv-error">Tidak ada usulan Inpres Jalan/Jembatan yang tercatat di wilayah yang dilalui rute ini.</div>`;
    state.lastUsulanNearby = null;
    return;
  }

  state.lastUsulanNearby = data.usulan.map((u) => ({
    nama: u.nama_kegiatan || u.nama_ruas,
    kabupaten_kota: u.kabupaten_kota,
    provinsi: u.provinsi,
    jenis_penanganan: u.jenis_penanganan,
    panjang_ruas_km: u.panjang_ruas_km,
    prioritas: u.prioritas,
    seleksi_sistem: u.seleksi_sistem,
    alokasi_usulan_pemda: u.alokasi_usulan_pemda,
  }));

  let html = `<p class="hint">${data.usulan.length} usulan ditemukan di ${data.regions_matched} wilayah yang dilalui rute (data usulan Bina Marga Inpres No. 11/2025, belum tentu final dianggarkan).</p>`;
  html += `<div class="adv-result-list" id="usulanInpresList">`;
  data.usulan.forEach((u, i) => {
    const statusClass = u.seleksi_sistem === "LULUS" ? "usulan-badge-ok" : "usulan-badge-warn";
    html += `<div class="adv-usulan-card" data-idx="${i}">
      <div class="adv-usulan-head">
        <span class="usulan-badge ${statusClass}">${escapeHtml(u.seleksi_sistem || "-")}</span>
        <span class="adv-usulan-title">${escapeHtml(u.nama_kegiatan || u.nama_ruas)}</span>
      </div>
      <div class="adv-region-meta">${escapeHtml(u.kabupaten_kota || "")}, ${escapeHtml(u.provinsi || "")} · ${escapeHtml(u.jenis_penanganan || "-")} · Prioritas #${u.prioritas ?? "-"}</div>
      <div class="adv-region-meta">Panjang: ${u.panjang_ruas_km ?? "-"} km · Anggaran usulan: ${formatRupiah(u.alokasi_usulan_pemda)}</div>
      ${u.has_geometry
        ? `<button class="btn btn-sm btn-ghost btn-usulan-show" data-idx="${i}"><i class="bi bi-map"></i> Tampilkan di peta</button>
           <a class="btn btn-sm btn-ghost" href="/api/usulan-inpres/${u.id}/export/shp"><i class="bi bi-file-earmark-zip"></i> Export SHP</a>`
        : `<span class="hint">Tidak ada data geometri (KML)</span>`}
    </div>`;
  });
  html += `</div>`;
  content.innerHTML = html;

  content.querySelectorAll(".btn-usulan-show").forEach((btn) => {
    btn.addEventListener("click", () => showUsulanGeometry(data.usulan[Number(btn.dataset.idx)], btn));
  });
}

// % mantap ruas (deck 20261007 slide 2): rumus & ambang SAMA PERSIS dgn
// _ijd_score_kemantapan_v2 (parameter B resmi) di app.py -- (baik + sedang)
// / panjang_ruas_km x 100, dibatasi 100%, < 60% = tidak mantap. Data kondisi
// adalah isian Pemda di SITIA, bukan survei IRI. null bila data belum lengkap.
function usulanKemantapan(u) {
  const baik = u.kondisi_baik_km, sedang = u.kondisi_sedang_km, panjang = Number(u.panjang_ruas_km);
  if (baik == null || sedang == null || !(panjang > 0)) return null;
  const pct = Math.min(100, ((Number(baik) + Number(sedang)) / panjang) * 100);
  return { pct, mantap: pct >= 60, pembangunan: /pembangunan/i.test(u.jenis_penanganan || "") };
}

function usulanKemantapanTeks(u) {
  const k = usulanKemantapan(u);
  if (!k) return null;
  const angka = `${k.pct.toLocaleString("id-ID", { maximumFractionDigits: 1 })}%`;
  if (k.pembangunan) return `${angka} (pembangunan baru: tidak dinilai kemantapan)`;
  const semuaNol = [u.kondisi_baik_km, u.kondisi_sedang_km, u.kondisi_ringan_km, u.kondisi_berat_km]
    .every((v) => !Number(v));
  return `${angka} — ${k.mantap ? "Mantap" : "Tidak mantap"} (ambang 60%)`
    + (semuaNol ? " · keempat kondisi diisi 0 oleh Pemda" : "");
}

// Label + atribut polyline usulan utk cetak peta (print-map.js membaca
// pl.get("printInfo"); Polyline Google tidak menyimpan metadata sendiri).
function usulanPrintInfo(u, kmlLengthKm) {
  return {
    id: u.id,
    label: u.nama_ruas || u.nama_kegiatan || `Usulan ${u.id}`,
    properties: {
      "ID": u.id,
      "Nama Kegiatan": u.nama_kegiatan || "",
      "Nama Ruas": u.nama_ruas || "",
      "Kabupaten/Kota": u.kabupaten_kota || "",
      "Provinsi": u.provinsi || "",
      "Jenis Penanganan": u.jenis_penanganan || "",
      "Panjang KML (km)": Number(kmlLengthKm.toFixed(2)),
      "Kemantapan": usulanKemantapanTeks(u) || "data kondisi belum lengkap",
    },
  };
}

async function showUsulanGeometry(usulan, btn) {
  btn.disabled = true;
  const originalText = btn.innerHTML;
  btn.innerHTML = "Memuat...";
  try {
    const res = await fetch(`/api/usulan-inpres/${usulan.id}/geometry`);
    if (!res.ok) throw new Error(await res.text());
    const geojson = await res.json();

    const lineStrings = geojson.type === "MultiLineString" ? geojson.coordinates : [geojson.coordinates];
    const color = USULAN_MARKER_COLORS[state.usulanPolylines.length % USULAN_MARKER_COLORS.length];
    if (!state.usulanBounds) state.usulanBounds = new google.maps.LatLngBounds();

    const paths = lineStrings.map((coords) => coords.map(([lng, lat]) => ({ lat, lng })));
    const kmlLengthKm = sumPathLengthKm(paths);

    paths.forEach((path) => {
      const pl = new google.maps.Polyline({
        path,
        strokeColor: color,
        strokeOpacity: 0.9,
        strokeWeight: 5,
        icons: [{ icon: { path: "M 0,-1 0,1", strokeOpacity: 1, scale: 3 }, offset: "0", repeat: "12px" }],
        map: state.map,
        zIndex: 20,
      });
      const info = new google.maps.InfoWindow({
        content: `<div class="usulan-info-tooltip"><strong>${escapeHtml(usulan.nama_kegiatan || usulan.nama_ruas)}</strong><br/>ID: ${usulan.id}<br/>${escapeHtml(usulan.jenis_penanganan || "")} · ${formatRupiah(usulan.alokasi_usulan_pemda)}<br/>Panjang KML: ${kmlLengthKm.toFixed(2)} km</div>`,
      });
      pl.set("printInfo", usulanPrintInfo(usulan, kmlLengthKm)); // dipakai cetak peta (print-map.js)
      pl.addListener("click", (e) => {
        info.setPosition(e.latLng);
        info.open(state.map);
      });
      state.usulanPolylines.push(pl);
      path.forEach((p) => state.usulanBounds.extend(p));
    });

    fitBoundsCapped(state.usulanBounds);
    btn.innerHTML = `<i class="bi bi-check2"></i> Ditampilkan`;
  } catch (err) {
    console.error(err);
    toast("Gagal memuat geometri usulan", true);
    btn.disabled = false;
    btn.innerHTML = originalText;
  }
}

/* ---------- Jelajahi Usulan Inpres (browse & detail) ---------- */

function clearBrowseUsulanPolylines() {
  state.browseUsulanPolylines.forEach((pl) => pl.setMap(null));
  state.browseUsulanPolylines = [];
  if (typeof updateKecamatanLintasan === "function") updateKecamatanLintasan();
}

async function loadUsulanProvinsiOptions() {
  const panel = document.getElementById("usulanProvinsiPanel");
  try {
    const res = await fetch("/api/usulan-inpres/provinsi");
    if (!res.ok) throw new Error(await res.text());
    const rows = await res.json();
    rows.forEach((r) => {
      const opt = document.createElement("div");
      opt.className = "usulan-combo-option";
      opt.dataset.value = r.provinsi;
      opt.textContent = `${r.provinsi} (${r.jumlah})`;
      panel.appendChild(opt);
    });
  } catch (err) {
    console.error(err);
  }
}

// Kabupaten/kota tergantung provinsi yang sedang dipilih -- dipanggil ulang
// tiap kali provinsi berganti (termasuk "Semua Provinsi", lalu menampilkan
// seluruh kabupaten nasional).
async function loadUsulanKabupatenOptions(provinsi) {
  const panel = document.getElementById("usulanKabupatenPanel");
  const label = document.getElementById("usulanKabupatenLabel");
  panel.querySelectorAll(".usulan-combo-option:not([data-value=''])").forEach((el) => el.remove());
  panel.querySelector('.usulan-combo-option[data-value=""]').classList.add("selected");
  label.textContent = "Semua Kabupaten/Kota";
  state.usulanBrowse.kabupaten_kota = "";
  try {
    const params = provinsi ? `?provinsi=${encodeURIComponent(provinsi)}` : "";
    const res = await fetch(`/api/usulan-inpres/kabupaten${params}`);
    if (!res.ok) throw new Error(await res.text());
    const rows = await res.json();
    rows.forEach((r) => {
      const opt = document.createElement("div");
      opt.className = "usulan-combo-option";
      opt.dataset.value = r.kabupaten_kota;
      opt.textContent = `${r.kabupaten_kota} (${r.jumlah})`;
      panel.appendChild(opt);
    });
  } catch (err) {
    console.error(err);
  }
}

function bindUsulanComboField(fieldId, toggleId, panelId, labelId, onSelect) {
  const field = document.getElementById(fieldId);
  const toggle = document.getElementById(toggleId);
  const panel = document.getElementById(panelId);
  const label = document.getElementById(labelId);

  toggle.addEventListener("click", (e) => {
    e.stopPropagation();
    const willOpen = panel.hidden;
    panel.hidden = !willOpen;
    field.classList.toggle("open", willOpen);
  });

  panel.addEventListener("click", (e) => {
    const opt = e.target.closest(".usulan-combo-option");
    if (!opt) return;
    panel.querySelectorAll(".usulan-combo-option.selected").forEach((el) => el.classList.remove("selected"));
    opt.classList.add("selected");
    label.textContent = opt.textContent;
    panel.hidden = true;
    field.classList.remove("open");
    onSelect(opt.dataset.value);
  });

  document.addEventListener("click", (e) => {
    if (!panel.hidden && !field.contains(e.target)) {
      panel.hidden = true;
      field.classList.remove("open");
    }
  });
}

function bindUsulanProvinsiCombo() {
  bindUsulanComboField("usulanProvinsiField", "usulanProvinsiToggle", "usulanProvinsiPanel", "usulanProvinsiLabel", (value) => {
    state.usulanBrowse.provinsi = value;
    if (state.usulanBrowse.moda === "IJD") {
      loadUsulanKabupatenOptions(value);
      loadUsulanBrowseList(true);
    } else {
      loadUsulanModaList(true);
    }
  });
  bindUsulanComboField("usulanKabupatenField", "usulanKabupatenToggle", "usulanKabupatenPanel", "usulanKabupatenLabel", (value) => {
    state.usulanBrowse.kabupaten_kota = value;
    loadUsulanBrowseList(true);
  });
}

/* --- Mode Udara/Darat/Laut: panel "7. Jelajahi Usulan Inpres" beralih
   menjelajahi tabel referensi lepas-IJD (docs/kajian_data_baru_docs_new.md)
   alih-alih usulan_inpres -- reuse LAPORAN_MODA_TABLE (sama persis dgn
   moda di modal "Lokasi Prioritas"). Kolom provinsi tabel-tabel ini teks
   bebas (bukan kode BPS), difilter via /api/data/{table}?provinsi_text=
   (ILIKE, lihat DATA_TABLE_TEXT_PROVINSI di app.py) -- combo provinsi yang
   sama dipakai ulang (nilai teks nama provinsi dari usulan_inpres cukup
   dekat utk ILIKE, bukan exact-match kode). Kabupaten & search box
   disembunyikan utk moda ini -- kabupaten/wilayah tiap tabel beda makna
   per baris (lihat schema_angkutan_perintis.sql), tidak bisa difilter
   konsisten spt kabupaten_kota IJD. --------------------------------- */

let usulanModaMarker = null;

// angkutan_perintis/bps_kinerja_pelabuhan tidak punya koordinat sendiri --
// GET /api/maps/cari-titik mencocokkan namanya (best-effort ILIKE) ke titik
// SHP RBI yang sudah ada di map_layers (layer BANDARA / KONEKTIVITAS SIMPUL
// TRANSPORTASI > pelabuhan), supaya moda Darat/Laut tetap bisa ditampilkan
// di peta walau tabel sumbernya sendiri non-spasial.
const USULAN_MODA_TITIK_JENIS = { Udara: "bandara", Laut: "pelabuhan" };

// Trayek Darat (mis. "Pelabuhan Selat Lampa - Ibu Kota Kabupaten Natuna")
// sering punya satu ujung berupa pelabuhan/bandara -- ambil fragmen itu saja
// utk dicocokkan; ujung generik ("Ibu Kota Kabupaten X") tidak punya titik
// yang bisa dicari.
function extractTitikCandidateFromTrayek(nama) {
  for (const bagian of String(nama).split(/\s*-\s*/)) {
    if (/pelabuhan/i.test(bagian)) return { jenis: "pelabuhan", nama: bagian.trim() };
    if (/bandara/i.test(bagian)) return { jenis: "bandara", nama: bagian.trim() };
  }
  return null;
}

async function cariTitikMapLayers(jenis, nama) {
  try {
    const res = await fetch(`/api/maps/cari-titik?jenis=${encodeURIComponent(jenis)}&nama=${encodeURIComponent(nama)}`);
    if (!res.ok) return null;
    const data = await res.json();
    return data.ditemukan ? data : null;
  } catch (err) {
    console.error(err);
    return null;
  }
}

// Highlight titik SHP overlay yang cocok (dipisah dari flyToUsulanModaPoint's
// marker generik) -- pola sama dgn showIdentifyInfo di map-tools.js
// (overrideStyle + IDENTIFY_HIGHLIGHT_STYLE), tapi state highlight-nya
// terpisah supaya tidak bentrok dgn tool identify peta yang mungkin lagi aktif.
let usulanModaShpHighlight = null;

function clearUsulanModaShpHighlight() {
  if (!usulanModaShpHighlight) return;
  state.mapLayers.active[usulanModaShpHighlight.key]?.revertStyle(usulanModaShpHighlight.feature);
  usulanModaShpHighlight = null;
}

// Aktifkan layer overlay BANDARA/Pelabuhan Nasional (kalau belum aktif),
// cari fitur dgn attrs.Name == namaTitik (persis, krn sudah lolos pencocokan
// ILIKE di backend), lalu highlight + (opsional) pan ke situ. shouldPan
// dimatikan kalau baris sudah punya lat/lon sendiri (Udara) supaya highlight
// SHP tidak menggeser peta dari titik resmi sumber datanya.
async function highlightUsulanModaShpFeature(provinsi, kabupaten, layer, namaTitik, shouldPan) {
  await showMapLayer(provinsi, kabupaten, layer);
  const key = mapLayerKey(provinsi, kabupaten, layer);
  const dataLayer = state.mapLayers.active[key];
  if (!dataLayer) return;
  clearUsulanModaShpHighlight();

  let found = null;
  dataLayer.forEach((feature) => {
    if (!found && feature.getProperty("Name") === namaTitik) found = feature;
  });
  if (!found) return;

  dataLayer.overrideStyle(found, identifyHighlightStyle());
  usulanModaShpHighlight = { key, feature: found };
  if (shouldPan) {
    let latLng = null;
    found.getGeometry().forEachLatLng((ll) => { latLng = ll; });
    if (latLng) {
      state.map.panTo(latLng);
      state.map.setZoom(13);
    }
  }
}

// Dipanggil setelah showUsulanModaDetail -- cari titik yang cocok di layer
// peta SHP (BANDARA/Pelabuhan Nasional) dan highlight fiturnya di sana,
// bukan cuma taruh marker generik. hasNativePoint = baris ini sudah punya
// lat/lon sendiri (Udara) -- kalau begitu, pencarian ini cuma dipakai utk
// highlight visual (peta TIDAK ikut digeser, biar tetap di koordinat resmi
// sumber datanya yang sudah ditampilkan flyToUsulanModaPoint sebelumnya).
async function resolveUsulanModaTitik(moda, nama, hasNativePoint) {
  const noteEl = document.getElementById("usulanModaTitikNote");
  let jenis = USULAN_MODA_TITIK_JENIS[moda];
  let query = nama;
  if (moda === "Darat") {
    const kandidat = extractTitikCandidateFromTrayek(nama);
    if (!kandidat) {
      if (noteEl) noteEl.textContent = "Tidak ada ujung trayek berupa pelabuhan/bandara yang bisa dicocokkan ke peta.";
      return;
    }
    jenis = kandidat.jenis;
    query = kandidat.nama;
  }
  if (!jenis) return;

  const hasil = await cariTitikMapLayers(jenis, query);
  if (!hasil) {
    if (noteEl) noteEl.textContent = "Tidak ditemukan titik yang cocok di layer peta (BANDARA/Pelabuhan Nasional).";
    return;
  }
  if (!hasNativePoint) flyToUsulanModaPoint(hasil.lat, hasil.lon, nama);
  if (noteEl) {
    noteEl.textContent = `Titik diperkirakan dari layer peta "${hasil.nama_titik}" (pencocokan nama, bukan koordinat resmi sumber data ini).`;
  }
  await highlightUsulanModaShpFeature(hasil.provinsi, hasil.kabupaten, hasil.layer, hasil.nama_titik, !hasNativePoint);
}

const USULAN_MODA_FIELDS = {
  Udara: {
    nama: "nama_bandara", lat: "lat", lon: "lon",
    sub: (r) => `${escapeHtml(r.kabupaten || "-")}, ${escapeHtml(r.provinsi || "-")} · Hirarki ${escapeHtml(r.hirarki || "-")} · ${escapeHtml(r.status || "-")}`,
  },
  Darat: {
    nama: "nama_trayek",
    sub: (r) => `${escapeHtml(r.provinsi || "-")} · ${escapeHtml(r.jenis || "-")} · ${r.jarak ?? "-"} ${escapeHtml(r.satuan_jarak || "")}`,
  },
  Laut: {
    nama: "pelabuhan",
    sub: (r) => `${escapeHtml(r.provinsi || "-")} · Tahun ${escapeHtml(String(r.tahun ?? "-"))}`,
  },
};

function flyToUsulanModaPoint(lat, lon, label) {
  if (usulanModaMarker) usulanModaMarker.setMap(null);
  const pos = { lat: Number(lat), lng: Number(lon) };
  usulanModaMarker = new google.maps.Marker({ position: pos, map: state.map, title: label });
  state.map.panTo(pos);
  state.map.setZoom(13);
}

function prettifyColumnLabel(col) {
  return col.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

// Tabel referensi Udara/Darat/Laut TIDAK punya endpoint detail sendiri (beda
// dari usulan_inpres) -- baris yang diklik dari loadUsulanModaList sudah
// bawa seluruh kolom hasil /api/data/{table}, jadi cukup dirender langsung
// tanpa fetch ulang. Darat/Laut memang tidak punya lat/lon di sumbernya
// (lihat schema_angkutan_perintis.sql / schema_bps_kinerja_pelabuhan.sql),
// jadi info panel tetap tampil, hanya tanpa aksi peta.
// Kolom internal (bukan atribut sumber) -- disembunyikan dari dump kolom
// mentah krn ditampilkan lewat bagian pengayaan Bandara Kemenhub di bawah,
// bukan sbg baris tabel biasa.
const USULAN_MODA_HIDDEN_COLS = new Set(["bandara_kemenhub_id", "match_skor"]);

function showUsulanModaDetail(moda, nama, row, columns) {
  const detailEl = document.getElementById("usulanBrowseDetail");
  const fields = USULAN_MODA_FIELDS[moda];
  const hasPoint = fields.lat && row[fields.lat] != null && row[fields.lon] != null;

  let html = `<div class="usulan-detail-card">
    <div class="adv-usulan-title">${escapeHtml(String(nama))}</div>
    <table class="usulan-detail-table">`;
  columns.forEach((c) => {
    if (USULAN_MODA_HIDDEN_COLS.has(c)) return;
    const value = row[c];
    if (value === null || value === undefined || value === "") return;
    html += `<tr><th>${escapeHtml(prettifyColumnLabel(c))}</th><td>${escapeHtml(String(value))}</td></tr>`;
  });
  html += `</table>`;
  if (!hasPoint) {
    html += `<p class="hint" id="usulanModaTitikNote">Data ini tidak memiliki koordinat pada sumbernya -- mencari titik yang cocok di layer peta (BANDARA/Pelabuhan Nasional)...</p>`;
  }
  html += `<div id="usulanModaKemenhubEnrichment"></div>`;
  html += `</div>`;
  detailEl.innerHTML = html;
  detailEl.scrollIntoView({ behavior: "smooth", block: "nearest" });

  if (moda === "Udara" && row.bandara_kemenhub_id) {
    loadBandaraKemenhubEnrichment(row.bandara_kemenhub_id);
  }
}

// Data pengayaan (rute/fasilitas/bandara terdekat/galeri) dari
// bandara_kemenhub (live scrape hubud.kemenhub.go.id), dimuat lewat
// GET /api/bandara-kemenhub/{id} saat baris bps_data_bandara yang diklik
// sudah punya bandara_kemenhub_id (name-match, lihat
// scripts/match_bps_data_bandara_kemenhub.py). Tabel sumbernya beda dari
// bps_data_bandara -- ini murni tambahan, bukan pengganti kolom di atas.
async function loadBandaraKemenhubEnrichment(bandaraKemenhubId) {
  const wrap = document.getElementById("usulanModaKemenhubEnrichment");
  if (!wrap) return;
  wrap.innerHTML = `<p class="hint"><i class="bi bi-hourglass-split"></i> Memuat data tambahan (rute/fasilitas/foto)...</p>`;
  try {
    const res = await fetch(`/api/bandara-kemenhub/${bandaraKemenhubId}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat data tambahan");
    renderBandaraKemenhubEnrichment(wrap, data);
  } catch (err) {
    wrap.innerHTML = `<p class="hint">Data tambahan tidak tersedia: ${escapeHtml(String(err.message || err))}</p>`;
  }
}

function renderBandaraKemenhubEnrichment(wrap, data) {
  const { bandara, rute, terdekat, fasilitas } = data;
  const domestik = rute.filter((r) => r.tipe === "domestik");
  const internasional = rute.filter((r) => r.tipe === "internasional");

  let html = `<div class="usulan-kemenhub-enrichment">
    <div class="adv-usulan-title" style="margin-top:1rem">Data Tambahan (hubud.kemenhub.go.id)</div>`;

  // Field Data Umum yang belum tentu sudah tampil di tabel atribut layer
  // pemicunya (lengkap kalau dari layer "Bandara Kemenhub" native, tapi
  // TIDAK ada di layer "Bandara" SHP lama yang cuma name-match) --
  // ditampilkan di sini juga supaya konsisten dari jalur manapun.
  const dataUmumExtra = [
    ["Kelurahan/Desa", bandara.kelurahan_desa],
    ["Alamat Bandara", bandara.alamat_bandara],
    ["Airnav Indonesia", bandara.airnav_info],
    ["Status BLU", bandara.status_blu],
    ["Dokumen Pendukung", bandara.dokumen_pendukung],
  ].filter(([, v]) => v && v !== "-");
  if (dataUmumExtra.length) {
    html += `<table class="usulan-detail-table">${dataUmumExtra.map(([k, v]) =>
      `<tr><th>${escapeHtml(k)}</th><td>${escapeHtml(String(v))}</td></tr>`
    ).join("")}</table>`;
  }

  if (bandara.lalu_lintas_tahun) {
    html += `<p class="hint">Lalu Lintas Udara ${bandara.lalu_lintas_tahun}: `
      + `${(bandara.lalu_lintas_pesawat ?? "-").toLocaleString?.("id-ID") ?? bandara.lalu_lintas_pesawat ?? "-"} pesawat, `
      + `${(bandara.lalu_lintas_penumpang ?? "-").toLocaleString?.("id-ID") ?? bandara.lalu_lintas_penumpang ?? "-"} penumpang, `
      + `${(bandara.lalu_lintas_kargo_kg ?? "-").toLocaleString?.("id-ID") ?? bandara.lalu_lintas_kargo_kg ?? "-"} kg kargo</p>`;
  }
  html += `<button type="button" class="btn btn-ghost btn-sm usulan-kemenhub-lalulintas-btn" `
    + `data-bandara-id="${bandara.bandara_id}" data-nama="${escapeHtml(bandara.nama_bandara || "")}">`
    + `<i class="bi bi-bar-chart-line"></i> Lalu Lintas Udara Bulanan</button>`;

  if (domestik.length || internasional.length) {
    html += `<details open><summary>Rute (${rute.length})</summary><ul class="usulan-kemenhub-list">`;
    [...domestik, ...internasional].forEach((r) => {
      html += `<li>${escapeHtml(r.tujuan || "-")} — ${escapeHtml(r.maskapai || "-")}`
        + ` <span class="hint">(${escapeHtml(r.pesawat || "-")}, ${escapeHtml(r.frekuensi || "-")}${r.tipe === "internasional" ? ", internasional" : ""})</span></li>`;
    });
    html += `</ul></details>`;
  }

  if (terdekat.length) {
    html += `<details><summary>Bandar Udara Terdekat (${terdekat.length})</summary><ul class="usulan-kemenhub-list">`;
    terdekat.slice(0, 10).forEach((t) => {
      html += `<li>${escapeHtml(t.nama_terdekat || "-")} — ${t.jarak_km ?? "-"} km</li>`;
    });
    html += `</ul></details>`;
  }

  if (fasilitas.length) {
    html += `<details><summary>Fasilitas (${fasilitas.length})</summary><ul class="usulan-kemenhub-list">`;
    fasilitas.forEach((f) => {
      const atribut = Object.entries(f.atribut || {}).map(([k, v]) => `${escapeHtml(k)}: ${escapeHtml(String(v))}`).join(" · ");
      html += `<li><strong>${escapeHtml(f.jenis_fasilitas || "-")}</strong>${f.nama_item && f.nama_item !== f.jenis_fasilitas ? " — " + escapeHtml(f.nama_item) : ""}`
        + (atribut ? ` <span class="hint">(${atribut})</span>` : "") + `</li>`;
    });
    html += `</ul></details>`;
  }

  if (bandara.transportasi_darat && bandara.transportasi_darat.length) {
    html += `<details><summary>Transportasi (${bandara.transportasi_darat.length})</summary><ul class="usulan-kemenhub-list">`;
    bandara.transportasi_darat.forEach((moda) => {
      html += `<li>${escapeHtml(moda)}</li>`;
    });
    html += `</ul></details>`;
  }

  if (bandara.galeri_urls && bandara.galeri_urls.length) {
    html += `<details><summary>Galeri (${bandara.galeri_urls.length})</summary><div class="usulan-kemenhub-galeri">`;
    bandara.galeri_urls.forEach((url) => {
      html += `<a href="${escapeHtml(url)}" target="_blank" rel="noopener"><img src="${escapeHtml(url)}" loading="lazy" alt=""></a>`;
    });
    html += `</div></details>`;
  }

  html += `<p class="hint">Sumber: <a href="${escapeHtml(bandara.detail_url || "")}" target="_blank" rel="noopener">hubud.kemenhub.go.id</a>, data referensi lepas dari IJD/usulan_inpres.</p>`;
  html += `</div>`;
  wrap.innerHTML = html;
}

async function loadUsulanModaList(reset) {
  const listEl = document.getElementById("usulanBrowseList");
  const moreWrap = document.getElementById("usulanBrowseMore");
  const b = state.usulanBrowse;
  const table = LAPORAN_MODA_TABLE[b.moda];
  const fields = USULAN_MODA_FIELDS[b.moda];

  if (reset) {
    b.offset = 0;
    listEl.innerHTML = `<div class="adv-loading">Memuat data...</div>`;
  }

  const params = new URLSearchParams({ limit: b.limit, offset: b.offset });
  if (b.provinsi) params.set("provinsi_text", b.provinsi);
  if (b.q) params.set("q", b.q);

  let data;
  try {
    const res = await fetch(`/api/data/${table}?${params}`);
    if (!res.ok) throw new Error(await res.text());
    data = await res.json();
  } catch (err) {
    console.error(err);
    listEl.innerHTML = `<div class="adv-error">Gagal memuat data: ${escapeHtml(String(err))}</div>`;
    return;
  }

  b.total = data.total;
  if (reset) listEl.innerHTML = "";

  const rowsObj = data.rows.map((r) => Object.fromEntries(data.columns.map((c, i) => [c, r[i]])));

  if (!rowsObj.length && reset) {
    listEl.innerHTML = `<div class="adv-error">Tidak ada data yang cocok dengan filter ini.</div>`;
  } else {
    rowsObj.forEach((r) => {
      const nama = r[fields.nama] || "-";
      const hasPoint = fields.lat && r[fields.lat] != null && r[fields.lon] != null;
      const card = document.createElement("div");
      card.className = "usulan-browse-card";
      card.innerHTML = `
        <div class="adv-usulan-head">
          <span class="adv-usulan-title">${escapeHtml(String(nama))}</span>
          ${hasPoint ? "" : '<span class="usulan-badge usulan-badge-warn" title="Tidak ada koordinat pada sumber data">tanpa titik</span>'}
        </div>
        <div class="adv-region-meta">${fields.sub(r)}</div>
      `;
      card.addEventListener("click", () => {
        listEl.querySelectorAll(".usulan-browse-card.selected").forEach((el) => el.classList.remove("selected"));
        card.classList.add("selected");
        showUsulanModaDetail(b.moda, nama, r, data.columns);
        if (hasPoint) flyToUsulanModaPoint(r[fields.lat], r[fields.lon], nama);
        resolveUsulanModaTitik(b.moda, nama, hasPoint);
      });
      listEl.appendChild(card);
    });
  }

  const loaded = b.offset + rowsObj.length;
  moreWrap.hidden = loaded >= b.total;
  b.offset = loaded;
}

const USULAN_IJD_ONLY_BUTTONS = [
  "btnUsulanImport", "btnUsulanExport", "btnUsulanExportIjdScore", "btnIjdDashboard", "btnUsulanExportNpr",
  "btnUsulanExportCer", "btnKoridorKomoditas", "btnBiayaKonstruksi", "btnProgramIjd", "btnLogicFrame",
];

const USULAN_MODA_SEARCH_PLACEHOLDER = {
  IJD: "Cari nama ruas, kegiatan, atau kode ruas...",
  Udara: "Cari nama bandara...",
  Darat: "Cari nama trayek...",
  Laut: "Cari nama pelabuhan...",
};

function usulanModaChange(moda) {
  state.usulanBrowse.moda = moda;
  state.usulanBrowse.offset = 0;
  state.usulanBrowse.q = "";
  document.getElementById("usulanSearchInput").value = "";
  clearBrowseUsulanPolylines();
  clearUsulanMulti();
  document.getElementById("usulanBrowseDetail").innerHTML = "";
  if (usulanModaMarker) {
    usulanModaMarker.setMap(null);
    usulanModaMarker = null;
  }
  clearUsulanModaShpHighlight();

  usulanToolbarSync();
  document.getElementById("usulanSearchInput").placeholder = USULAN_MODA_SEARCH_PLACEHOLDER[moda] || "Cari...";

  if (moda === "IJD") loadUsulanBrowseList(true);
  else loadUsulanModaList(true);
}

// Tampil/sembunyi tombol toolbar & filter sesuai moda aktif, lalu pembatasan
// role/mode (applyAuthRestrictions menyembunyikan Import & tombol penilaian).
function usulanToolbarSync() {
  const moda = state.usulanBrowse.moda;
  const isIjd = moda === "IJD";
  USULAN_IJD_ONLY_BUTTONS.forEach((id) => { document.getElementById(id).hidden = !isIjd; });
  document.getElementById("btnUsulanModaExport").hidden = isIjd;
  document.getElementById("btnUsulanModaDashboard").hidden = isIjd;
  document.getElementById("btnUrgensiPelabuhan").hidden = moda !== "Laut";
  document.getElementById("btnUsulanRoadSafety").hidden = moda !== "Darat";
  document.getElementById("btnUsulanUrbanDarat").hidden = moda !== "Darat";
  document.getElementById("btnUsulanRakLlaj").hidden = moda !== "Darat";
  document.getElementById("usulanKabupatenField").hidden = !isIjd;
  document.getElementById("usulanMultiBar").hidden = !isIjd;
  applyAuthRestrictions();
}

// Dipanggil setAppMode (state.js): SiJalan hanya moda IJD, Sikon semua moda.
function usulanAppModeChanged() {
  const sel = document.getElementById("usulanModa");
  const hanyaIjd = state.appMode === "sijalan";
  [...sel.options].forEach((o) => { o.hidden = hanyaIjd && o.value !== "IJD"; });
  sel.disabled = hanyaIjd;
  if (hanyaIjd && state.usulanBrowse.moda !== "IJD") {
    sel.value = "IJD";
    usulanModaChange("IJD");
  } else {
    usulanToolbarSync();
  }
}

async function loadUsulanBrowseList(reset) {
  const listEl = document.getElementById("usulanBrowseList");
  const moreWrap = document.getElementById("usulanBrowseMore");
  const b = state.usulanBrowse;

  if (reset) {
    b.offset = 0;
    listEl.innerHTML = `<div class="adv-loading">Memuat data usulan...</div>`;
  }

  const params = new URLSearchParams({ limit: b.limit, offset: b.offset });
  if (b.provinsi) params.set("provinsi", b.provinsi);
  if (b.kabupaten_kota) params.set("kabupaten_kota", b.kabupaten_kota);
  if (b.q) params.set("q", b.q);

  let data;
  try {
    const res = await fetch(`/api/usulan-inpres?${params}`);
    if (!res.ok) throw new Error(await res.text());
    data = await res.json();
  } catch (err) {
    console.error(err);
    listEl.innerHTML = `<div class="adv-error">Gagal memuat data usulan: ${escapeHtml(String(err))}</div>`;
    return;
  }

  b.total = data.total;
  if (reset) listEl.innerHTML = "";

  if (!data.usulan.length && reset) {
    listEl.innerHTML = `<div class="adv-error">Tidak ada usulan yang cocok dengan filter ini.</div>`;
  } else {
    data.usulan.forEach((u) => {
      const card = document.createElement("div");
      card.className = "usulan-browse-card";
      card.dataset.id = u.id;
      const statusClass = u.seleksi_sistem === "LULUS" ? "usulan-badge-ok" : "usulan-badge-warn";
      card.innerHTML = `
        <div class="adv-usulan-head">
          <input type="checkbox" class="usulan-multi-check" ${u.has_geometry ? "" : "disabled"}
            title="${u.has_geometry ? "Tampilkan bersamaan di peta (multi-select)" : "Tidak ada data KML, tidak bisa ditampilkan di peta"}">
          <span class="usulan-badge ${statusClass}">${escapeHtml(u.seleksi_sistem || "-")}</span>
          <span class="adv-usulan-title">${escapeHtml(u.nama_kegiatan || u.nama_ruas)}</span>
        </div>
        <div class="adv-region-meta">${escapeHtml(u.kabupaten_kota || "")}, ${escapeHtml(u.provinsi || "")} · ${escapeHtml(u.jenis_penanganan || "-")} · Prioritas #${u.prioritas ?? "-"}</div>
        <div class="adv-region-meta">${u.panjang_ruas_km ?? "-"} km · ${formatRupiah(u.alokasi_usulan_pemda)}${u.has_geometry ? "" : " · tanpa data KML"}</div>
      `;
      const check = card.querySelector(".usulan-multi-check");
      check.addEventListener("click", (e) => e.stopPropagation()); // centang != buka detail
      check.addEventListener("change", () => toggleUsulanMulti(u, check.checked));
      card.addEventListener("click", () => {
        listEl.querySelectorAll(".usulan-browse-card.selected").forEach((el) => el.classList.remove("selected"));
        card.classList.add("selected");
        // Kartu yang dibuka ikut tercentang (masuk multi-select, dapat nomor &
        // warna sendiri) -- flyToUsulanGeometry tidak menggambar garis detail
        // terpisah utk usulan yang sudah ada di pilihan, jadi tidak dobel.
        if (u.has_geometry && !usulanMulti.has(u.id)) toggleUsulanMulti(u, true);
        loadUsulanDetail(u.id);
      });
      card._usulan = u;
      listEl.appendChild(card);
      syncUsulanMultiCard(card);
    });
  }

  const loaded = b.offset + data.usulan.length;
  moreWrap.hidden = loaded >= b.total;
  b.offset = loaded;
}

/* ---------- Multi-select usulan IJD ----------
   Usulan yang dicentang di daftar "Jelajahi" tergambar BERSAMAAN di peta,
   masing-masing dgn warna sendiri, terpisah dari geometri usulan yang sedang
   dibuka di panel detail (browseUsulanPolylines, dibersihkan tiap ganti detail).
   Pilihan bertahan saat filter/pencarian diganti; dibersihkan saat ganti moda. */
// Palet dibagi menurut Seleksi Sistem (deck 20261007 slide 2): LULUS = keluarga
// warna dingin (biru/hijau/teal), TIDAK LULUS = keluarga hangat (merah/oranye/
// merah muda). Tiap usulan tetap punya warna sendiri (nomor <-> garis), tetapi
// statusnya terbaca langsung dari garis, badge nomor, dan legenda.
const USULAN_MULTI_WARNA_LULUS = [
  "#2563eb", "#16a34a", "#0891b2", "#4f46e5", "#0d9488", "#65a30d", "#0284c7", "#059669",
];
const USULAN_MULTI_WARNA_TIDAK_LULUS = [
  "#dc2626", "#ea580c", "#db2777", "#d97706", "#b91c1c", "#c2410c", "#be185d", "#e11d48",
];
const USULAN_MULTI_WARNA_LAIN = ["#6b7280", "#78716c"]; // status kosong/lainnya
function usulanMultiStatus(u) {
  const s = String(u.seleksi_sistem || "").trim().toUpperCase();
  return s === "LULUS" ? "lulus" : s === "TIDAK LULUS" ? "tidak_lulus" : "lain";
}
function usulanMultiWarnaBerikut(u) {
  const status = usulanMultiStatus(u);
  const palet = { lulus: USULAN_MULTI_WARNA_LULUS, tidak_lulus: USULAN_MULTI_WARNA_TIDAK_LULUS,
                  lain: USULAN_MULTI_WARNA_LAIN }[status];
  const i = usulanMultiUrut[status]++;
  return palet[i % palet.length];
}
const USULAN_MULTI_MAKS = 300;
const usulanMulti = new Map(); // id -> { u, warna, polylines: [], bounds, memuat }
let usulanMultiUrut = { lulus: 0, tidak_lulus: 0, lain: 0 };

function usulanMultiPolylines() {
  const out = [];
  usulanMulti.forEach((e) => out.push(...e.polylines));
  return out;
}

function syncUsulanMultiCard(card) {
  const entri = usulanMulti.get(card._usulan?.id);
  const check = card.querySelector(".usulan-multi-check");
  if (check) check.checked = !!entri;
  card.classList.toggle("dipilih", !!entri);
  card.style.setProperty("--warna-pilih", entri ? entri.warna : "");
}

function renderUsulanMultiBar() {
  const n = usulanMulti.size;
  const info = document.getElementById("usulanMultiInfo");
  const memuat = [...usulanMulti.values()].filter((e) => e.memuat).length;
  info.textContent = n
    ? `${n} usulan dipilih${memuat ? ` (memuat ${memuat}...)` : ""}`
    : "Centang beberapa usulan untuk ditampilkan bersamaan di peta";
  info.classList.toggle("aktif", n > 0);
  document.getElementById("btnUsulanMultiZoom").hidden = !n;
  document.getElementById("btnUsulanMultiClear").hidden = !n;
  document.querySelectorAll("#usulanBrowseList .usulan-browse-card").forEach(syncUsulanMultiCard);
  // ringkasan, badge nomor di peta, nomor di kartu & legenda (usulan-pilihan.js)
  if (typeof usulanPilihanRender === "function") usulanPilihanRender();
}

async function toggleUsulanMulti(u, pilih) {
  if (!pilih) {
    hapusUsulanMulti(u.id);
    return;
  }
  if (usulanMulti.has(u.id)) return;
  if (usulanMulti.size >= USULAN_MULTI_MAKS) {
    toast(`Maksimal ${USULAN_MULTI_MAKS} usulan dipilih sekaligus`, true);
    renderUsulanMultiBar();
    return;
  }
  const entri = {
    u, warna: usulanMultiWarnaBerikut(u),
    polylines: [], bounds: null, memuat: true,
  };
  usulanMulti.set(u.id, entri);
  renderUsulanMultiBar();
  try {
    const res = await fetch(`/api/usulan-inpres/${u.id}/geometry`);
    if (!res.ok) throw new Error(await res.text());
    const geojson = await res.json();
    if (usulanMulti.get(u.id) !== entri) return; // sudah di-uncentang selama memuat
    gambarUsulanMulti(entri, geojson);
  } catch (err) {
    console.error(err);
    usulanMulti.delete(u.id);
    toast(`Gagal memuat geometri: ${u.nama_ruas || u.nama_kegiatan || u.id}`, true);
  } finally {
    entri.memuat = false;
    renderUsulanMultiBar();
  }
}

function gambarUsulanMulti(entri, geojson) {
  const { u, warna } = entri;
  const lineStrings = geojson.type === "MultiLineString" ? geojson.coordinates : [geojson.coordinates];
  const paths = lineStrings.map((coords) => coords.map(([lng, lat]) => ({ lat, lng })));
  const kmlLengthKm = sumPathLengthKm(paths);
  entri.bounds = new google.maps.LatLngBounds();

  const isi = document.createElement("div");
  isi.className = "usulan-info-tooltip";
  isi.innerHTML = `<strong>${escapeHtml(u.nama_kegiatan || u.nama_ruas)}</strong><br/>`
    + `${escapeHtml(u.kabupaten_kota || "")}, ${escapeHtml(u.provinsi || "")}<br/>`
    + `${escapeHtml(u.jenis_penanganan || "")} · ${formatRupiah(u.alokasi_usulan_pemda)}<br/>`
    + `Panjang KML: ${kmlLengthKm.toFixed(2)} km<br/>`
    + `Kemantapan: ${escapeHtml(usulanKemantapanTeks(u) || "data kondisi belum lengkap")}<br/>`
    + `<a href="#" class="usulan-multi-detail">Lihat detail</a>`;
  isi.querySelector(".usulan-multi-detail").addEventListener("click", (e) => {
    e.preventDefault();
    loadUsulanDetail(u.id);
  });
  const info = new google.maps.InfoWindow({ content: isi });

  paths.forEach((path) => {
    const pl = new google.maps.Polyline({
      path, strokeColor: warna, strokeOpacity: 0.95, strokeWeight: 5, map: state.map, zIndex: 22,
    });
    pl.set("printInfo", usulanPrintInfo(u, kmlLengthKm)); // ikut tercetak (print-map.js)
    pl.addListener("click", (e) => {
      info.setPosition(e.latLng);
      info.open(state.map);
    });
    entri.polylines.push(pl);
    path.forEach((p) => entri.bounds.extend(p));
  });
  if (typeof updateKecamatanLintasan === "function") updateKecamatanLintasan();
  tampilkanKecamatanUsulan(u.id);
}

/* Nyalakan layer BATAS KECAMATAN kab/kota yang dilalui rute usulan, supaya
   sorotan kecamatan dilintasi (updateKecamatanLintasan, maps-overlay.js)
   langsung terlihat tanpa harus mencentang layernya dulu di Overlay Peta.
   Dibatasi KEC_OTOMATIS_MAKS layer aktif agar "pilih semua" tidak membanjiri peta. */
const KEC_OTOMATIS_MAKS = 20;
async function tampilkanKecamatanUsulan(id) {
  if (typeof showMapLayer !== "function") return;
  try {
    const res = await fetch(`/api/usulan-inpres/${id}/layer-kecamatan`);
    if (!res.ok) return;
    const { layers } = await res.json();
    for (const l of layers || []) {
      const aktif = Object.keys(state.mapLayers.active).filter((k) => k.startsWith("BATAS KECAMATAN::")).length;
      if (aktif >= KEC_OTOMATIS_MAKS) break;
      await showMapLayer(l.provinsi, l.kabupaten, l.layer);  // sudah aktif -> no-op; memanggil updateKecamatanLintasan
      const cb = typeof listCheckboxFor === "function" ? listCheckboxFor(mapLayerKey(l.provinsi, l.kabupaten, l.layer)) : null;
      if (cb) cb.checked = true;
    }
  } catch (err) {
    console.error(err);
  }
}

function hapusUsulanMulti(id) {
  const entri = usulanMulti.get(id);
  if (!entri) return;
  entri.polylines.forEach((pl) => pl.setMap(null));
  usulanMulti.delete(id);
  if (typeof updateKecamatanLintasan === "function") updateKecamatanLintasan();
  renderUsulanMultiBar();
}

function clearUsulanMulti() {
  [...usulanMulti.keys()].forEach((id) => {
    usulanMulti.get(id).polylines.forEach((pl) => pl.setMap(null));
    usulanMulti.delete(id);
  });
  usulanMultiUrut = { lulus: 0, tidak_lulus: 0, lain: 0 };
  if (typeof updateKecamatanLintasan === "function") updateKecamatanLintasan();
  renderUsulanMultiBar();
}

function zoomUsulanMulti() {
  const bounds = new google.maps.LatLngBounds();
  usulanMulti.forEach((e) => { if (e.bounds) bounds.union(e.bounds); });
  if (!bounds.isEmpty()) fitBoundsCapped(bounds);
}

// Centang semua kartu yang tampil di daftar (yang punya KML), lalu zoom setelah
// geometrinya termuat. Diambil 6 sekaligus supaya tidak membanjiri server.
async function pilihSemuaUsulanTampil() {
  const kartu = [...document.querySelectorAll("#usulanBrowseList .usulan-browse-card")]
    .map((c) => c._usulan)
    .filter((u) => u && u.has_geometry && !usulanMulti.has(u.id));
  if (!kartu.length) return;
  const antrean = kartu.slice(0, Math.max(0, USULAN_MULTI_MAKS - usulanMulti.size));
  if (antrean.length < kartu.length) toast(`Hanya ${antrean.length} yang dipilih (maksimal ${USULAN_MULTI_MAKS})`, true);
  const pekerja = Array.from({ length: 6 }, async () => {
    while (antrean.length) await toggleUsulanMulti(antrean.shift(), true);
  });
  await Promise.all(pekerja);
  zoomUsulanMulti();
}

function bindUsulanMultiBar() {
  document.getElementById("btnUsulanMultiAll").addEventListener("click", pilihSemuaUsulanTampil);
  document.getElementById("btnUsulanMultiZoom").addEventListener("click", zoomUsulanMulti);
  document.getElementById("btnUsulanMultiClear").addEventListener("click", clearUsulanMulti);
}

async function loadUsulanDetail(id) {
  const detailEl = document.getElementById("usulanBrowseDetail");
  detailEl.innerHTML = `<div class="adv-loading">Memuat atribut usulan...</div>`;
  clearBrowseUsulanPolylines();

  let u;
  try {
    const res = await fetch(`/api/usulan-inpres/${id}`);
    if (!res.ok) throw new Error(await res.text());
    u = await res.json();
  } catch (err) {
    console.error(err);
    detailEl.innerHTML = `<div class="adv-error">Gagal memuat detail usulan: ${escapeHtml(String(err))}</div>`;
    return;
  }
  // Dipakai chat.js untuk contoh prompt dinamis (chatContohDinamis)
  state.usulanDilihat = { id: u.id, nama: u.nama_ruas || u.nama_kegiatan, provinsi: u.provinsi, kabupaten: u.kabupaten_kota };

  const rows = [
    ["Kode Ruas", u.kode_ruas],
    ["Status Ruas", u.status_ruas],
    ["Jenis Penanganan", u.jenis_penanganan],
    ["Panjang Ruas", u.panjang_ruas_km != null ? `${u.panjang_ruas_km} km` : "-"],
    ["Lebar Jalan", u.lebar_jalan_m != null ? `${u.lebar_jalan_m} m` : "-"],
    ["Anggaran Usulan (Pemda)", formatRupiah(u.alokasi_usulan_pemda)],
    ["Prioritas", u.prioritas],
    ["Seleksi Sistem", u.seleksi_sistem],
    ["Verifikasi Balai", u.verifikasi_balai],
    ["Kapasitas Fiskal", u.kapasitas_fiskal],
    ["Tematik Kawasan", u.tematik_kawasan_pemda],
    ["Kondisi Baik", u.kondisi_baik_km != null ? `${u.kondisi_baik_km} km` : "-"],
    ["Kondisi Sedang", u.kondisi_sedang_km != null ? `${u.kondisi_sedang_km} km` : "-"],
    ["Kondisi Ringan", u.kondisi_ringan_km != null ? `${u.kondisi_ringan_km} km` : "-"],
    ["Kondisi Berat", u.kondisi_berat_km != null ? `${u.kondisi_berat_km} km` : "-"],
    ["Kemantapan", usulanKemantapanTeks(u) || "Data kondisi/panjang ruas belum lengkap"],
    ["Kondisi Jembatan", u.kondisi_jembatan],
    ["Catatan RC DED (Balai)", u.catatan_rc_ded_balai, true],
    ["Catatan RC FS (Balai)", u.catatan_rc_fs_balai, true],
    ["Catatan RC Lahan (Balai)", u.catatan_rc_lahan_balai, true],
    ["Catatan RC Dokling (Balai)", u.catatan_rc_dokling_balai, true],
    ["Catatan RAB (Balai)", u.catatan_rab_balai, true],
    ["Keterangan", u.keterangan, true],
  ];

  const NOTE_PREVIEW_LEN = 60;

  let html = `<div class="usulan-detail-card">
    <div class="adv-usulan-title">${escapeHtml(u.nama_kegiatan || u.nama_ruas)}</div>
    <div class="adv-region-meta">${escapeHtml(u.kabupaten_kota || "")}, ${escapeHtml(u.provinsi || "")}</div>
    <table class="usulan-detail-table">`;
  rows.forEach(([label, value, isLong]) => {
    if (value === null || value === undefined || value === "") return;
    const text = String(value);
    if (isLong && text.length > NOTE_PREVIEW_LEN) {
      const preview = escapeHtml(text.slice(0, NOTE_PREVIEW_LEN)) + "…";
      html += `<tr><th>${escapeHtml(label)}</th><td><span class="usulan-note-toggle" data-preview="${escapeHtml(text.slice(0, NOTE_PREVIEW_LEN))}…" data-full="${escapeHtml(text)}" title="${escapeHtml(text)}">${preview}</span></td></tr>`;
    } else {
      html += `<tr><th>${escapeHtml(label)}</th><td>${escapeHtml(text)}</td></tr>`;
    }
  });
  html += `</table>`;

  if (u.kml_original_url || u.kml_ijd_url) {
    html += `<div class="usulan-doc-links usulan-kml-links">`;
    if (u.kml_original_url) {
      html += `<a href="${escapeHtml(u.kml_original_url)}" target="_blank" rel="noopener"><i class="bi bi-file-earmark-code"></i> KML Original</a>`;
    }
    if (u.kml_ijd_url) {
      html += `<a href="${escapeHtml(u.kml_ijd_url)}" target="_blank" rel="noopener"><i class="bi bi-file-earmark-code"></i> KML + Data IJD</a>`;
    }
    html += `<a href="/api/usulan-inpres/${u.id}/export/shp"><i class="bi bi-file-earmark-zip"></i> Export SHP</a>`;
    html += `</div>`;
  }

  if (u.dokumen && u.dokumen.length) {
    html += `<div class="usulan-doc-links">`;
    u.dokumen.forEach((d) => {
      html += `<a href="${escapeHtml(d.url)}" target="_blank" rel="noopener">${escapeHtml(d.jenis_dokumen.replace(/_/g, " "))}</a>`;
    });
    html += `</div>`;
  }
  // Blok penilaian (skor IJD, prioritas nasional, NPR, acuan biaya, penilaian
  // Bappenas) hanya di SiJalan & role berakses -- lihat aksesPenilaian() di state.js.
  const penilaian = aksesPenilaian();
  html += `<div class="usulan-dalam-angka" id="usulanDalamAngka"></div>`;
  if (penilaian) {
    html += `<div class="usulan-ijd-score" id="usulanIjdScore"><div class="adv-loading">Menghitung skor prioritisasi IJD...</div></div>`;
    html += `<div class="usulan-ijd-score" id="usulanSkorNasional"></div>`;
    html += `<div class="usulan-ijd-score" id="usulanNpr"></div>`;
  }
  html += `<div class="usulan-ijd-score" id="usulanRiwayatRuas"></div>`;
  html += `<div class="usulan-ijd-score" id="usulanInfraSekitar"></div>`;
  if (penilaian) {
    html += `<div class="usulan-ijd-score" id="usulanBiayaAcuan"></div>`;
    html += `<div class="usulan-ijd-score" id="usulanPenilaianBappenas"></div>`;
  }
  html += `<div class="adv-loading" id="usulanGeomStatus">Memuat lokasi di peta...</div></div>`;
  detailEl.innerHTML = html;

  detailEl.querySelectorAll(".usulan-note-toggle").forEach((el) => {
    el.addEventListener("click", () => {
      const expanded = el.dataset.expanded === "1";
      el.textContent = expanded ? el.dataset.preview : el.dataset.full;
      el.dataset.expanded = expanded ? "0" : "1";
    });
  });

  loadDalamAngka(u.id);
  loadRiwayatRuas(u.id);
  loadInfraSekitar(u.id);
  if (penilaian) {
    loadIjdScore(u.id);
    loadSkorNasional(u.id);
    loadNpr(u.id);
    loadBiayaAcuan(u.id);
    loadPenilaianBappenas(u.id);
  }
  await flyToUsulanGeometry(u);
}

async function loadDalamAngka(id) {
  const el = document.getElementById("usulanDalamAngka");
  if (!el) return;
  let d;
  try {
    const res = await fetch(`/api/usulan-inpres/${id}/dalam-angka`);
    if (!res.ok) throw new Error(await res.text());
    d = await res.json();
  } catch (err) {
    console.error(err);
    return; // gagal senyap -- bukan bagian inti detail usulan
  }
  if (!d.tersedia || !d.publikasi || !d.publikasi.length) return;

  let html = `<div class="usulan-dalam-angka-title"><i class="bi bi-file-earmark-pdf"></i> Dalam Angka (BPS)</div>`;
  d.publikasi.forEach((p) => {
    html += `<div class="usulan-dalam-angka-item">
      <span class="tahun-badge">${escapeHtml(String(p.tahun))}</span>
      <span>${escapeHtml(p.judul)}</span>
      <button type="button" data-action="preview" data-url="${escapeHtml(p.url)}" data-judul="${escapeHtml(p.judul)}">
        <i class="bi bi-eye"></i> Pratinjau</button>
      <button type="button" data-action="newtab" data-url="${escapeHtml(p.url)}">
        <i class="bi bi-box-arrow-up-right"></i> Tab Baru</button>
    </div>`;
  });
  el.innerHTML = html;

  el.querySelectorAll('button[data-action="preview"]').forEach((btn) => {
    btn.addEventListener("click", () => openPdfPreviewModal(btn.dataset.url, btn.dataset.judul));
  });
  el.querySelectorAll('button[data-action="newtab"]').forEach((btn) => {
    btn.addEventListener("click", () => window.open(btn.dataset.url, "_blank", "noopener"));
  });
}

async function loadPenilaianBappenas(id, generate = false) {
  const el = document.getElementById("usulanPenilaianBappenas");
  if (!el) return;
  try {
    if (generate) {
      el.innerHTML = `<div class="adv-loading"><i class="bi bi-hourglass-split"></i> Menyusun draf penilaian dengan AI...</div>`;
    }
    const res = await fetch(`/api/usulan-inpres/${id}/penilaian-bappenas`,
      generate ? { method: "POST" } : undefined);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal");
    el.innerHTML = renderPenilaianBappenasHtml(id, data);
  } catch (err) {
    console.error(err);
    el.innerHTML = `<div class="ijd-score-head">
        <span class="ijd-score-title"><i class="bi bi-stars"></i> Draf Penilaian Bappenas (AI)</span>
      </div>
      <div class="adv-error">${escapeHtml(String(err.message || err))}</div>
      <button type="button" class="btn btn-ghost btn-sm" onclick="loadPenilaianBappenas(${id}, true)">Coba lagi</button>`;
  }
}

function renderPenilaianBappenasHtml(id, data) {
  let html = `<div class="ijd-score-head">
    <span class="ijd-score-title"><i class="bi bi-stars"></i> Draf Penilaian Bappenas (AI)</span>
  </div>`;
  if (!data.tersedia) {
    html += `<p class="hint">Belum ada draf penilaian untuk usulan ini.</p>
      <button type="button" class="btn btn-ghost btn-sm" onclick="loadPenilaianBappenas(${id}, true)">
        <i class="bi bi-stars"></i> Buat draf penilaian (AI)</button>`;
    return html;
  }
  const aspek = (label, poin, narasi, narasiAi) => `
    <div class="ijd-bar-row">
      <div class="ijd-bar-label">${escapeHtml(label)}
        <span class="usulan-badge usulan-badge-ok ijd-badge">poin ${poin} / 2</span></div>
    </div>
    <p class="usulan-penilaian-narasi">${narasi ? checklistHtml(narasi) : "-"}</p>` +
    (narasiAi ? `
    <p class="hint usulan-penilaian-ai-label"><i class="bi bi-stars"></i> Narasi AI</p>
    <p class="usulan-penilaian-narasi usulan-penilaian-narasi-ai">${escapeHtml(narasiAi)}</p>` : "");
  html += aspek("A. Prioritas & Nilai Strategis", data.aspek_a_poin, data.aspek_a_narasi);
  html += aspek("B. Daya Ungkit Ekonomi & Sektoral", data.aspek_b_poin, data.aspek_b_narasi, data.aspek_b_narasi_ai);
  html += `<div class="ijd-bar-row"><div class="ijd-bar-label">Kesimpulan
      <span class="usulan-badge usulan-badge-ok ijd-badge">total ${data.total_poin} / 4</span></div></div>
    <p class="usulan-penilaian-narasi">${escapeHtml(data.kesimpulan || "-")}</p>
    <p class="hint ijd-score-note">Draf dihasilkan AI (${escapeHtml(data.provider || "?")} · ${escapeHtml(data.model || "?")},
      ${escapeHtml(String(data.generated_at || ""))}) mengikuti format sheet "Output Penilaian" —
      BUKAN penilaian resmi Bappenas.</p>
    <button type="button" class="btn btn-ghost btn-sm" onclick="loadPenilaianBappenas(${id}, true)">
      <i class="bi bi-arrow-clockwise"></i> Generate ulang</button>`;
  return html;
}

async function loadSkorNasional(id) {
  const el = document.getElementById("usulanSkorNasional");
  if (!el) return;
  try {
    const res = await fetch(`/api/usulan-inpres/${id}/skor-prioritas-nasional`);
    if (!res.ok) throw new Error(await res.text());
    const data = await res.json();
    const totalLabel = data.skor_total != null
      ? `${data.skor_total.toFixed(1)} · peringkat ${data.peringkat_nasional} dari ${data.jumlah_ternilai} usulan ternilai`
      : "Belum dapat dihitung — usulan belum punya urutan prioritas kompetensi.";
    let html = `<div class="ijd-score-head">
      <span class="ijd-score-title"><i class="bi bi-trophy"></i> Skor Prioritas Nasional (perkiraan)</span>
      <span class="ijd-score-total">${escapeHtml(totalLabel)}</span>
    </div>`;
    data.komponen.forEach((k) => {
      const ada = k.nilai != null;
      const pct = ada ? Math.max(0, Math.min(100, Math.round(k.nilai))) : 0;
      html += `<div class="ijd-bar-row" title="${escapeHtml(k.keterangan)}">
        <div class="ijd-bar-label">${escapeHtml(k.kode)}. ${escapeHtml(k.label)} <span class="hint">(${k.bobot_pct}%)</span></div>
        <div class="ijd-bar-value">
          ${ada ? `<div class="adv-bar-track"><div class="adv-bar-fill" style="width:${pct}%"></div></div>` : ""}
          <span class="usulan-badge ${ada ? "usulan-badge-ok" : "usulan-badge-warn"} ijd-badge">${ada ? k.nilai.toFixed(0) : "Belum ada"}</span>
        </div>
      </div>`;
    });
    html += `<p class="hint ijd-score-note">${escapeHtml(data.catatan)}</p>`;
    el.innerHTML = html;
  } catch (err) {
    console.error(err);
    el.innerHTML = `<div class="adv-error">Gagal menghitung skor prioritas nasional.</div>`;
  }
}

async function loadIjdScore(id) {
  const el = document.getElementById("usulanIjdScore");
  if (!el) return;
  try {
    const res = await fetch(`/api/usulan-inpres/${id}/ijd-score`);
    if (!res.ok) throw new Error(await res.text());
    const data = await res.json();
    el.innerHTML = renderIjdScoreHtml(data);
  } catch (err) {
    console.error(err);
    el.innerHTML = `<div class="adv-error">Gagal menghitung skor prioritisasi IJD.</div>`;
  }
}

function renderIjdScoreHtml(data) {
  const totalLabel = data.skor_ternormalisasi_100 != null
    ? `${data.skor_ternormalisasi_100.toFixed(1)} / 100 · dari ${data.bobot_tersedia.toFixed(0)} dari 100 bobot parameter yang datanya tersedia`
    : "Tidak dapat dihitung — belum ada parameter yang datanya tersedia.";

  let html = `<div class="ijd-score-head">
    <span class="ijd-score-title"><i class="bi bi-bar-chart-line"></i> Skor Prioritisasi Teknokratik IJD (perkiraan, kaidah ${escapeHtml(String(data.tahun_berlaku))})</span>
    <span class="ijd-score-total">${escapeHtml(totalLabel)}</span>
  </div>`;

  data.komponen.forEach((k) => {
    const pct = k.tersedia ? Math.max(0, Math.min(100, Math.round(k.nilai))) : 0;
    const badgeClass = k.tersedia ? "usulan-badge-ok" : "usulan-badge-warn";
    const badgeText = k.tersedia ? k.nilai.toFixed(0) : "Belum tersedia";
    html += `<div class="ijd-bar-row" title="${escapeHtml(k.keterangan)}">
      <div class="ijd-bar-label">${escapeHtml(k.kode)}. ${escapeHtml(k.label)} <span class="hint">(bobot ${k.bobot_maks})</span></div>
      <div class="ijd-bar-value">
        ${k.tersedia ? `<div class="adv-bar-track"><div class="adv-bar-fill" style="width:${pct}%"></div></div>` : ""}
        <span class="usulan-badge ${badgeClass} ijd-badge">${escapeHtml(badgeText)}</span>
      </div>
    </div>`;
  });

  html += `<p class="hint ijd-score-note">${escapeHtml(data.catatan)}</p>`;
  return html;
}

// Riwayat pengusulan ruas yang sama di tahun sebelumnya (usulan_inpres_riwayat).
async function loadRiwayatRuas(id) {
  const el = document.getElementById("usulanRiwayatRuas");
  if (!el) return;
  try {
    const res = await fetch(`/api/usulan-inpres/${id}/riwayat-ruas`);
    if (!res.ok) throw new Error(await res.text());
    const data = await res.json();
    if (!data.riwayat.length) {
      el.innerHTML = `<div class="ijd-score-head"><span class="ijd-score-title"><i class="bi bi-clock-history"></i> Riwayat Pengusulan Ruas</span></div>
        <p class="hint">${data.ringkasan !== null || data.kode_ruas ? "Ruas ini belum pernah diusulkan pada tahun 2023–2025 (dicari lewat kode ruas dan nama ruas di kab/kota yang sama)." : escapeHtml(data.catatan)}</p>`;
      return;
    }
    const r = data.ringkasan;
    const badge = (v) => {
      if (!v) return '<span class="hint">—</span>';
      const ok = v === "TERIMA";
      const bad = v === "TOLAK" || v === "TERTOLAK SISTEM" || v === "TIDAK LULUS";
      return `<span class="usulan-badge ${ok ? "usulan-badge-ok" : bad ? "usulan-badge-warn" : ""} ijd-badge">${escapeHtml(v)}</span>`;
    };
    const rp = (v) => (v == null ? "—" : `${(v / 1e9).toLocaleString("id-ID", { maximumFractionDigits: 1 })} M`);
    const rows = data.riwayat.map((x) => `<tr>
      <td>${x.tahun}</td>
      <td>${escapeHtml(x.nama_kegiatan || "-")}<div class="hint">${escapeHtml(x.jenis_penanganan || "")}
        · kode ${escapeHtml(x.kode_ruas || "-")} · cocok via ${escapeHtml(x.dasar_cocok)}</div></td>
      <td class="num">${rp(x.alokasi_usulan_pemda)}</td>
      <td>${badge(x.seleksi_sistem)}</td><td>${badge(x.verifikasi_balai)}</td>
      <td>${badge(x.verifikasi_kompetensi)}</td><td>${badge(x.verifikasi_pfid)}</td>
      <td class="num">${x.nilai_dpp ? rp(x.nilai_dpp) : "—"}</td>
      <td class="num" title="(baik + sedang) ÷ panjang ruas, isian Pemda saat mengusulkan">${x.pct_mantap != null ? `${x.pct_mantap.toLocaleString("id-ID")}%` : "—"}</td></tr>`).join("");
    el.innerHTML = `<div class="ijd-score-head">
        <span class="ijd-score-title"><i class="bi bi-clock-history"></i> Riwayat Pengusulan Ruas ${escapeHtml(data.kode_ruas || "")}</span>
        <span class="ijd-score-total">Pernah diusulkan: ${r.tahun_diusulkan_sebelumnya.length ? r.tahun_diusulkan_sebelumnya.join(", ") : "tidak ada di 2023–2025"}${r.pernah_ber_dpp ? " · pernah masuk DPP" : ""}${r.tahun_lolos_kompetensi.length ? ` · lolos Alokasi Kompetensi ${r.tahun_lolos_kompetensi.join(", ")}` : ""}</span>
      </div>
      <div class="usulan-riwayat-scroll"><table class="usulan-riwayat-table"><thead><tr>
        <th>Tahun</th><th>Kegiatan</th><th>Alokasi Pemda</th><th>Sistem</th><th>Balai</th><th>Kompetensi</th><th>PFID</th><th>DPP</th><th>% Mantap</th>
      </tr></thead><tbody>${rows}</tbody></table></div>
      <p class="hint ijd-score-note">${escapeHtml(data.catatan)}</p>`;
  } catch (err) {
    console.error(err);
    el.innerHTML = `<div class="adv-error">Gagal memuat riwayat pengusulan ruas.</div>`;
  }
}

// Infrastruktur di sekitar rute (pasar, pelabuhan, irigasi, listrik, SPAM, rencana jalan) --
// GET /api/usulan-inpres/{id}/infrastruktur-sekitar, informasi saja (bukan skor).
async function loadInfraSekitar(id) {
  const el = document.getElementById("usulanInfraSekitar");
  if (!el) return;
  const judul = `<div class="ijd-score-head"><span class="ijd-score-title"><i class="bi bi-geo"></i> Infrastruktur di Sekitar Ruas</span>`;
  try {
    const res = await fetch(`/api/usulan-inpres/${id}/infrastruktur-sekitar`);
    if (!res.ok) throw new Error(await res.text());
    const data = await res.json();
    if (!data.tersedia) {
      el.innerHTML = `${judul}</div><p class="hint">${escapeHtml(data.catatan)}</p>`;
      return;
    }
    const rows = data.items.map((x, i) => `<tr>
      <td>${escapeHtml(x.label)}</td>
      <td>${escapeHtml(x.terdekat || "—")}</td>
      <td class="num">${x.jarak_km != null ? `${x.jarak_km.toLocaleString("id-ID")} km` : "—"}</td>
      <td class="num">${x.jumlah_dalam_radius ?? 0}</td>
      <td><button type="button" class="usulan-infra-peta" data-i="${i}" title="Tampilkan layer ini di peta"><i class="bi bi-map"></i></button></td></tr>`).join("");
    el.innerHTML = `${judul}<span class="ijd-score-total">radius ${data.radius_km} km dari rute</span></div>
      <div class="usulan-riwayat-scroll"><table class="usulan-riwayat-table"><thead><tr>
        <th>Jenis</th><th>Terdekat</th><th>Jarak</th><th>Jumlah ≤ ${data.radius_km} km</th><th></th>
      </tr></thead><tbody>${rows}</tbody></table></div>
      <p class="hint ijd-score-note">${escapeHtml(data.catatan)}</p>`;
    el.querySelectorAll(".usulan-infra-peta").forEach((btn) => {
      btn.addEventListener("click", () => {
        const x = data.items[Number(btn.dataset.i)];
        showMapLayer(x.bucket, "", x.layer);  // maps-overlay.js, sama dgn checkbox tree Overlay Peta
      });
    });
  } catch (err) {
    console.error(err);
    el.innerHTML = `<div class="adv-error">Gagal memuat infrastruktur di sekitar ruas.</div>`;
  }
}

async function loadNpr(id) {
  const el = document.getElementById("usulanNpr");
  if (!el) return;
  try {
    const res = await fetch(`/api/usulan-inpres/${id}/npr`);
    if (!res.ok) throw new Error(await res.text());
    const data = await res.json();
    el.innerHTML = renderNprHtml(data);
  } catch (err) {
    console.error(err);
    el.innerHTML = `<div class="adv-error">Gagal menghitung NPR.</div>`;
  }
}

function renderNprBarRows(sub) {
  let html = "";
  sub.komponen.forEach((k) => {
    const pct = k.tersedia ? Math.max(0, Math.min(100, Math.round(k.nilai))) : 0;
    const badgeClass = k.tersedia ? "usulan-badge-ok" : "usulan-badge-warn";
    const badgeText = k.tersedia ? k.nilai.toFixed(0) : "Belum tersedia";
    html += `<div class="ijd-bar-row" title="${escapeHtml(k.keterangan)}">
      <div class="ijd-bar-label">${escapeHtml(k.label)} <span class="hint">(bobot ${k.bobot_maks})</span></div>
      <div class="ijd-bar-value">
        ${k.tersedia ? `<div class="adv-bar-track"><div class="adv-bar-fill" style="width:${pct}%"></div></div>` : ""}
        <span class="usulan-badge ${badgeClass} ijd-badge">${escapeHtml(badgeText)}</span>
      </div>
    </div>`;
  });
  return html;
}

function renderNprHtml(data) {
  const totalLabel = data.npr != null
    ? `NPR ${data.npr.toFixed(1)} / 100 · ${escapeHtml(data.kategori)}`
    : "Tidak dapat dihitung — belum ada parameter yang datanya tersedia.";
  let html = `<div class="ijd-score-head">
    <span class="ijd-score-title"><i class="bi bi-graph-up-arrow"></i> NPR — Nilai Prioritas Ruas (metodologi alternatif, eksperimental)</span>
    <span class="ijd-score-total">${escapeHtml(totalLabel)}</span>
  </div>`;
  // Benchmark kab/kota (deck 20261007 slide 2): NPR ruas vs NPR weighted average kab/kota.
  const bm = data.benchmark_kabupaten;
  if (bm) {
    const fmt = (v) => (v == null ? "—" : v.toLocaleString("id-ID", { minimumFractionDigits: 1, maximumFractionDigits: 1 }));
    const kelas = bm.posisi === "di atas benchmark" ? "usulan-badge-ok" : bm.posisi === "di bawah benchmark" ? "usulan-badge-warn" : "";
    html += `<div class="npr-benchmark">
      <div><span class="npr-benchmark-angka">NPR ${fmt(data.npr)}</span>
        <span class="npr-benchmark-vs">vs</span>
        <span class="npr-benchmark-angka">NPRwa ${fmt(bm.npr_wa)}</span>
        ${bm.posisi ? `<span class="usulan-badge ${kelas} ijd-badge">${escapeHtml(bm.posisi)}</span>` : ""}</div>
      <div class="hint">Benchmark ${escapeHtml(bm.kabupaten_kota || "kab/kota")}: ${escapeHtml(bm.dasar)}
        (${bm.n_dipakai} dari ${bm.n_usulan_kabupaten} usulan${bm.n_tanpa_npr ? `; ${bm.n_tanpa_npr} tanpa NPR` : ""}${bm.n_tanpa_panjang ? `; ${bm.n_tanpa_panjang} tanpa panjang` : ""}; rata-rata biasa ${fmt(bm.npr_rata_rata)}).
        Histori kategori NPR per tahun belum tersedia: NPR hanya dihitung untuk usulan 2026.</div>
    </div>`;
  }
  const si = data.skor_intensitas, sc = data.skor_cakupan;
  html += `<p class="hint">Skor Intensitas (bobot ${Math.round(data.bobot_si_sc.SI * 100)}%)` +
    (si.skor_ternormalisasi_100 != null ? ` — ${si.skor_ternormalisasi_100.toFixed(1)}/100` : " — belum dapat dihitung") + `</p>`;
  html += renderNprBarRows(si);
  html += `<p class="hint">Skor Cakupan (bobot ${Math.round(data.bobot_si_sc.SC * 100)}%)` +
    (sc.skor_ternormalisasi_100 != null ? ` — ${sc.skor_ternormalisasi_100.toFixed(1)}/100` : " — belum dapat dihitung") + `</p>`;
  html += renderNprBarRows(sc);
  html += `<p class="hint ijd-score-note">${escapeHtml(data.catatan)}</p>`;
  return html;
}

async function flyToUsulanGeometry(u) {
  const statusEl = document.getElementById("usulanGeomStatus");

  if (!u.kml_original_url) {
    if (statusEl) {
      const approx = await geocodeText(`${u.kabupaten_kota || ""}, ${u.provinsi || ""}`);
      if (approx) {
        state.map.panTo({ lat: approx.lat, lng: approx.lng });
        state.map.setZoom(11);
        statusEl.textContent = "Usulan ini tidak memiliki data KML — peta diarahkan ke perkiraan wilayah kabupaten/kota.";
      } else {
        statusEl.textContent = "Usulan ini tidak memiliki data geometri (KML).";
      }
    }
    return;
  }

  try {
    const res = await fetch(`/api/usulan-inpres/${u.id}/geometry`);
    if (!res.ok) throw new Error(await res.text());
    const geojson = await res.json();

    const lineStrings = geojson.type === "MultiLineString" ? geojson.coordinates : [geojson.coordinates];
    const bounds = new google.maps.LatLngBounds();

    const paths = lineStrings.map((coords) => coords.map(([lng, lat]) => ({ lat, lng })));
    const kmlLengthKm = sumPathLengthKm(paths);
    const info = new google.maps.InfoWindow({
      content: `<div class="usulan-info-tooltip"><strong>${escapeHtml(u.nama_kegiatan || u.nama_ruas)}</strong><br/>ID: ${u.id}<br/>Panjang KML: ${kmlLengthKm.toFixed(2)} km</div>`,
    });

    // Usulan yang juga ada di multi-select sudah tergambar dgn warna & nomornya
    // sendiri -- jangan tumpuk garis detail di atasnya, cukup zoom ke sana.
    const sudahDipilih = typeof usulanMulti !== "undefined" && usulanMulti.has(u.id);
    paths.forEach((path) => {
      path.forEach((p) => bounds.extend(p));
      if (sudahDipilih) return;
      const pl = new google.maps.Polyline({
        path,
        strokeColor: "#f59e0b",
        strokeOpacity: 0.95,
        strokeWeight: 6,
        map: state.map,
        zIndex: 25,
      });
      pl.set("printInfo", usulanPrintInfo(u, kmlLengthKm)); // dipakai cetak peta (print-map.js)
      pl.addListener("click", (e) => {
        info.setPosition(e.latLng);
        info.open(state.map);
      });
      state.browseUsulanPolylines.push(pl);
    });

    fitBoundsCapped(bounds);
    if (typeof updateKecamatanLintasan === "function") updateKecamatanLintasan();
    tampilkanKecamatanUsulan(u.id);
    if (statusEl) statusEl.remove();
  } catch (err) {
    console.error(err);
    if (statusEl) statusEl.textContent = "Gagal memuat geometri KML usulan ini.";
  }
}

async function importUsulanXlsx(file) {
  const btn = document.getElementById("btnUsulanImport");
  btn.disabled = true;
  btn.innerHTML = '<i class="bi bi-hourglass-split"></i> Mengimpor...';
  try {
    const form = new FormData();
    form.append("file", file);
    const res = await fetch("/api/usulan-inpres/import", { method: "POST", body: form });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Import gagal");
    toast(`Import ${data.filename}: ${data.inserted} baru, ${data.updated} di-update (total ${data.total_usulan} usulan).`);
    loadUsulanProvinsiOptions();
    loadUsulanBrowseList(true);
  } catch (err) {
    toast(`Import gagal: ${err.message}`, true);
  } finally {
    btn.disabled = false;
    btn.innerHTML = '<i class="bi bi-upload"></i> Import XLSX';
  }
}

function bindUsulanImportExport() {
  const fileInput = document.getElementById("usulanImportFile");
  document.getElementById("btnUsulanImport").addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    if (fileInput.files.length) importUsulanXlsx(fileInput.files[0]);
    fileInput.value = ""; // agar file yang sama bisa dipilih ulang
  });
  document.getElementById("btnUsulanExport").addEventListener("click", () => {
    window.location.href = "/api/usulan-inpres/export/xlsx";
  });
  document.getElementById("btnUsulanExportIjdScore").addEventListener("click", () => {
    // Ikut filter provinsi yang lagi aktif di panel Jelajahi — kosong = nasional.
    // Tampilkan preview dulu (bukan langsung unduh) supaya isinya bisa dicek.
    ijdPreviewOpen(state.usulanBrowse.provinsi || "");
  });
  document.getElementById("btnUsulanExportNpr").addEventListener("click", () => {
    nprPreviewOpen(state.usulanBrowse.provinsi || "");
  });
}

/* --- Preview "Output Penilaian" (Skor IJD) sebelum export xlsx --------- */

// ijdPreview.provinsi: ARRAY nama provinsi (kosong = nasional) -- multi-select
// + search, 22 Jul 2026 (sebelumnya string tunggal diwarisi dari filter
// panel "Jelajahi Usulan Inpres"; sekarang berdiri sendiri di dalam modal
// ini, lihat bindIjdPreviewProvinsiCombo).
const ijdPreview = { provinsi: [], offset: 0, limit: 50, total: 0 };
let ijdProvinsiOptionsCache = null; // [{provinsi, jumlah}], dimuat sekali
let ijdProvinsiPending = new Set(); // seleksi kerja selagi panel combo terbuka

function ijdPreviewUpdateProvinsiLabel() {
  const label = document.getElementById("ijdPreviewProvinsiLabel");
  const n = ijdPreview.provinsi.length;
  if (n === 0) label.textContent = "Semua provinsi (Nasional)";
  else if (n <= 2) label.textContent = ijdPreview.provinsi.join(", ");
  else label.textContent = `${n} provinsi dipilih`;
}

function ijdPreviewUpdateNarasiButton() {
  const btnNarasi = document.getElementById("ijdPreviewNarasiAi");
  // Backend tetap mewajibkan provinsi per panggilan (kuota LLM terkendali per
  // batch) -- tanpa filter provinsi, tombol ini memproses nasional dengan
  // loop per provinsi di sisi frontend (lihat ijdPreviewProsesNarasiAi),
  // bukan satu panggilan raksasa; dgn multi-select, loop per provinsi yg
  // DIPILIH (bukan ambil daftar semua provinsi dari API).
  btnNarasi.disabled = false;
  btnNarasi.title = ijdPreview.provinsi.length
    ? `Generate narasi AI Aspek B untuk usulan ${ijdPreview.provinsi.join(", ")} yang belum punya narasi`
    : "Generate narasi AI Aspek B untuk SEMUA provinsi (diproses satu per satu, bisa lama)";
}

async function ijdPreviewOpen(provinsi) {
  ijdPreview.provinsi = provinsi ? [provinsi] : [];
  ijdPreview.offset = 0;
  ijdPreviewUpdateProvinsiLabel();
  ijdPreviewUpdateNarasiButton();
  document.getElementById("ijdPreviewOverlay").hidden = false;
  await ijdPreviewFetchPage();
}

async function ijdPreviewProsesNarasiAi() {
  const btn = document.getElementById("ijdPreviewNarasiAi");
  const force = document.getElementById("ijdPreviewNarasiForce").checked;
  const progress = document.getElementById("ijdPreviewNarasiProgress");
  const progressFill = document.getElementById("ijdPreviewNarasiProgressFill");
  const progressText = document.getElementById("ijdPreviewNarasiProgressText");

  // Mode nasional (tanpa filter provinsi): ambil daftar provinsi lalu proses
  // satu-satu -- backend-nya tetap dipanggil per provinsi persis seperti mode
  // biasa, cuma di-loop otomatis di sini supaya kuota LLM per panggilan tetap
  // terkendali (bukan satu batch nasional 3000+ usulan).
  let daftarProvinsi = ijdPreview.provinsi.slice();
  if (!daftarProvinsi.length) {
    if (!confirm("Proses narasi AI untuk SEMUA provinsi? Ini bisa memakan waktu lama dan memanggil LLM berkali-kali.")) return;
    try {
      const res = await fetch("/api/usulan-inpres/provinsi");
      const rows = await res.json();
      if (!res.ok) throw new Error(rows.detail || "Gagal memuat daftar provinsi");
      daftarProvinsi = rows.map((r) => r.provinsi);
    } catch (err) {
      toast(err.message, true);
      return;
    }
  }

  btn.disabled = true;
  btn.innerHTML = '<i class="bi bi-arrow-repeat spin"></i> Memproses…';
  progress.hidden = false;
  let totalSemua = 0;
  try {
    for (let pIdx = 0; pIdx < daftarProvinsi.length; pIdx++) {
      const provinsi = daftarProvinsi[pIdx];
      const prefix = daftarProvinsi.length > 1
        ? `[${pIdx + 1}/${daftarProvinsi.length} ${provinsi}] `
        : "";
      let total = 0;
      let totalTarget = null; // diisi dari respons pertama (diproses + sisa)
      let afterId = 0;
      progressFill.style.width = "0%";
      progressText.textContent = `${prefix}Menyiapkan…`;
      // Backend memproses SATU batch (±20 usulan, 1 panggilan LLM) per request;
      // loop di sini sampai sisa 0 supaya ada progres dan tidak kena timeout.
      // force=true (checkbox "Timpa narasi lama") memproses ULANG semua usulan
      // provinsi ini walau sudah punya narasi -- backend pakai kursor id
      // (next_after_id) supaya tiap panggilan maju, bukan mengulang batch
      // pertama selamanya.
      for (;;) {
        const params = new URLSearchParams({ provinsi });
        if (force) {
          params.set("force", "true");
          params.set("after_id", afterId);
        }
        const res = await fetch(`/api/usulan-inpres/penilaian-bappenas/bulk?${params}`, { method: "POST" });
        const data = await res.json();
        if (!res.ok) throw new Error(`${provinsi}: ${data.detail || "Gagal memproses narasi AI"}`);
        total += data.diproses;
        totalSemua += data.diproses;
        if (totalTarget === null) totalTarget = data.diproses + data.sisa;
        afterId = data.next_after_id ?? afterId;
        const pct = totalTarget ? Math.round((total / totalTarget) * 100) : 0;
        progressFill.style.width = `${pct}%`;
        progressText.textContent = `${prefix}${total.toLocaleString("id-ID")} dari ${totalTarget.toLocaleString("id-ID")} (${pct}%)`;
        btn.innerHTML = `<i class="bi bi-arrow-repeat spin"></i> ${prefix}sisa ${data.sisa}`;
        if (data.sisa <= 0) break;
      }
    }
    toast(totalSemua
      ? `Narasi AI Aspek B selesai: ${totalSemua.toLocaleString("id-ID")} usulan diproses${daftarProvinsi.length > 1 ? ` di ${daftarProvinsi.length} provinsi` : ""}.`
      : force
        ? "Tidak ada usulan untuk diproses."
        : "Semua usulan sudah punya narasi AI Aspek B — centang \"Timpa narasi lama\" untuk memproses ulang.");
    await ijdPreviewFetchPage();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.innerHTML = '<i class="bi bi-stars"></i> Proses Narasi AI';
    progress.hidden = true;
  }
}

async function ijdPreviewFetchPage() {
  const scroll = document.getElementById("ijdPreviewScroll");
  scroll.innerHTML = `
    <div class="datatable-loading">
      <i class="bi bi-hourglass-split"></i> Menghitung skor...
      <div class="datatable-loading-bar"><span></span></div>
    </div>
  `;
  try {
    const params = new URLSearchParams({ limit: ijdPreview.limit, offset: ijdPreview.offset });
    ijdPreview.provinsi.forEach((p) => params.append("provinsi", p));
    const res = await fetch(`/api/usulan-inpres/ijd-score/preview?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat preview");
    ijdPreview.total = data.total;
    ijdPreviewRender(data);
  } catch (err) {
    scroll.innerHTML = `<div class="datatable-loading">${escapeHtml(err.message)}</div>`;
  }
}

// Ubah marker checklist teks polos dari backend ([Poin N] / [v] / [ ]) jadi
// badge + ikon centang — dipakai sel Aspek A/B di preview dan panel detail.
// Escape dulu, baru substitusi, supaya markup hasil substitusi tidak ikut
// ter-escape dan sisa teksnya tetap aman.
function checklistHtml(text) {
  return escapeHtml(text)
    .replace(/\[Poin (\d+)\]/g, '<span class="usulan-badge usulan-badge-ok ijd-badge">Poin $1</span>')
    .replace(/\[v\]/g, '<i class="bi bi-check-square-fill bool-true"></i>')
    .replace(/\[ \]/g, '<i class="bi bi-square bool-false"></i>');
}

function ijdPreviewRender(data) {
  document.getElementById("ijdPreviewTitle").textContent = data.label;
  document.getElementById("ijdPreviewMeta").textContent =
    `${data.total.toLocaleString("id-ID")} usulan`;

  const head = data.columns.map((c) => `<th>${escapeHtml(c)}</th>`).join("");
  // Kolom "No." / "ID": angka identitas, bukan kuantitas -- tanpa pemisah ribuan.
  const noSeparatorCols = new Set(data.columns.map((c, i) => (c === "No." || c === "ID" ? i : -1)).filter((i) => i >= 0));
  const cell = (v, i) => {
    if (v === null || v === undefined || v === "") return '<td class="null">—</td>';
    if (typeof v === "number") return `<td class="num">${noSeparatorCols.has(i) ? v : v.toLocaleString("id-ID")}</td>`;
    const s = String(v);
    // Sel checklist Aspek A/B: marker jadi ikon + tiap butir di baris sendiri.
    if (/\[Poin \d+\]|\[v\]|\[ \]/.test(s)) return `<td class="checklist-cell"><div>${checklistHtml(s)}</div></td>`;
    // Teks prosa panjang (Narasi AI, Kesimpulan): tampil terpotong,
    // teks lengkap di tooltip (title) saat hover.
    if (s.length > 220) return `<td class="prose-cell" title="${escapeHtml(s)}">${escapeHtml(s.slice(0, 200))}…</td>`;
    return `<td>${escapeHtml(s)}</td>`;
  };
  const body = data.rows.map((r) => `<tr>${r.map(cell).join("")}</tr>`).join("");
  document.getElementById("ijdPreviewScroll").innerHTML =
    `<table class="datatable"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;

  const page = Math.floor(data.offset / data.limit) + 1;
  const pages = Math.max(1, Math.ceil(data.total / data.limit));
  document.getElementById("ijdPreviewPageInfo").textContent = `Halaman ${page} dari ${pages.toLocaleString("id-ID")}`;
  document.getElementById("ijdPreviewPrev").disabled = data.offset <= 0;
  document.getElementById("ijdPreviewNext").disabled = data.offset + data.limit >= data.total;
}

function bindIjdPreview() {
  const overlay = document.getElementById("ijdPreviewOverlay");
  document.getElementById("ijdPreviewClose").addEventListener("click", () => (overlay.hidden = true));
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) overlay.hidden = true;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !overlay.hidden) overlay.hidden = true;
  });

  document.getElementById("ijdPreviewPrev").addEventListener("click", () => {
    ijdPreview.offset = Math.max(0, ijdPreview.offset - ijdPreview.limit);
    ijdPreviewFetchPage();
  });
  document.getElementById("ijdPreviewNext").addEventListener("click", () => {
    if (ijdPreview.offset + ijdPreview.limit < ijdPreview.total) {
      ijdPreview.offset += ijdPreview.limit;
      ijdPreviewFetchPage();
    }
  });
  document.getElementById("ijdPreviewPageSize").addEventListener("change", (e) => {
    ijdPreview.limit = parseInt(e.target.value, 10);
    ijdPreview.offset = 0;
    ijdPreviewFetchPage();
  });
  document.getElementById("ijdPreviewExport").addEventListener("click", () => {
    const params = new URLSearchParams();
    ijdPreview.provinsi.forEach((p) => params.append("provinsi", p));
    window.location.href = `/api/usulan-inpres/ijd-score/export/xlsx?${params}`;
  });
  document.getElementById("ijdPreviewNarasiAi").addEventListener("click", ijdPreviewProsesNarasiAi);
  bindIjdPreviewProvinsiCombo();
}

// Combo multi-select + search provinsi, khusus modal Preview Export Skor IJD
// (22 Jul 2026, sebelumnya cuma mewarisi 1 provinsi dari filter panel
// "Jelajahi Usulan Inpres") -- daftar provinsi dimuat sekali (cache), dicek/
// dicentang bebas di panel (ijdProvinsiPending), baru diterapkan ke
// ijdPreview.provinsi & memicu fetch ulang saat tombol "Terapkan" diklik.
async function ijdPreviewLoadProvinsiOptions() {
  // Cache HANYA kalau isinya beneran array terisi -- array kosong dari
  // percobaan gagal sebelumnya sengaja TIDAK di-cache (beda dari pola cache
  // lain di file ini) supaya buka-panel berikutnya otomatis coba fetch
  // ulang, bukan macet permanen kalau kegagalan pertama cuma sesaat.
  if (ijdProvinsiOptionsCache && ijdProvinsiOptionsCache.length) return ijdProvinsiOptionsCache;
  try {
    const res = await fetch("/api/usulan-inpres/provinsi");
    const rows = await res.json();
    if (!res.ok) throw new Error(rows.detail || "Gagal memuat daftar provinsi");
    if (!Array.isArray(rows) || !rows.length) throw new Error("Respons daftar provinsi kosong/tidak terduga");
    ijdProvinsiOptionsCache = rows;
  } catch (err) {
    console.error("ijdPreviewLoadProvinsiOptions:", err);
    toast(`Gagal memuat daftar provinsi: ${err.message}`, true);
    ijdProvinsiOptionsCache = [];
  }
  return ijdProvinsiOptionsCache;
}

function ijdPreviewRenderProvinsiOptions(filterText) {
  const wrap = document.getElementById("ijdPreviewProvinsiOptions");
  const rows = ijdProvinsiOptionsCache || [];
  if (!rows.length) {
    wrap.innerHTML = '<div class="ijd-provinsi-empty">Gagal memuat daftar provinsi — coba tutup &amp; buka lagi panel ini.</div>';
    return;
  }
  const q = (filterText || "").trim().toUpperCase();
  const filtered = q ? rows.filter((r) => r.provinsi.toUpperCase().includes(q)) : rows;
  if (!filtered.length) {
    wrap.innerHTML = '<div class="ijd-provinsi-empty">Tidak ada provinsi cocok.</div>';
    return;
  }
  wrap.innerHTML = filtered.map((r) => {
    const checked = ijdProvinsiPending.has(r.provinsi);
    return `<label class="ijd-provinsi-option">
      <input type="checkbox" value="${escapeHtml(r.provinsi)}" ${checked ? "checked" : ""} />
      <span>${escapeHtml(r.provinsi)}</span>
      <span class="datatable-menu-count">${r.jumlah}</span>
    </label>`;
  }).join("");
}

function bindIjdPreviewProvinsiCombo() {
  const field = document.getElementById("ijdPreviewProvinsiField");
  const toggle = document.getElementById("ijdPreviewProvinsiToggle");
  const panel = document.getElementById("ijdPreviewProvinsiPanel");
  const search = document.getElementById("ijdPreviewProvinsiSearch");
  const optionsWrap = document.getElementById("ijdPreviewProvinsiOptions");

  toggle.addEventListener("click", async (e) => {
    e.stopPropagation();
    const willOpen = panel.hidden;
    if (willOpen) {
      await ijdPreviewLoadProvinsiOptions();
      ijdProvinsiPending = new Set(ijdPreview.provinsi);
      search.value = "";
      ijdPreviewRenderProvinsiOptions("");
    }
    panel.hidden = !willOpen;
    field.classList.toggle("open", willOpen);
    if (willOpen) search.focus();
  });

  search.addEventListener("input", () => ijdPreviewRenderProvinsiOptions(search.value));
  search.addEventListener("click", (e) => e.stopPropagation());

  optionsWrap.addEventListener("click", (e) => {
    const opt = e.target.closest(".ijd-provinsi-option");
    if (!opt) return;
    e.preventDefault();
    const cb = opt.querySelector("input");
    if (ijdProvinsiPending.has(cb.value)) ijdProvinsiPending.delete(cb.value);
    else ijdProvinsiPending.add(cb.value);
    cb.checked = ijdProvinsiPending.has(cb.value);
  });

  document.getElementById("ijdPreviewProvinsiClear").addEventListener("click", (e) => {
    e.stopPropagation();
    ijdProvinsiPending.clear();
    ijdPreviewRenderProvinsiOptions(search.value);
  });

  document.getElementById("ijdPreviewProvinsiApply").addEventListener("click", (e) => {
    e.stopPropagation();
    ijdPreview.provinsi = Array.from(ijdProvinsiPending).sort();
    ijdPreview.offset = 0;
    ijdPreviewUpdateProvinsiLabel();
    ijdPreviewUpdateNarasiButton();
    panel.hidden = true;
    field.classList.remove("open");
    ijdPreviewFetchPage();
  });

  document.addEventListener("click", (e) => {
    if (!panel.hidden && !field.contains(e.target)) {
      panel.hidden = true;
      field.classList.remove("open");
    }
  });
}

document.addEventListener("DOMContentLoaded", bindIjdPreview);

/* --- Preview "NPR" (Nilai Prioritas Ruas, eksperimental) sebelum export
   xlsx -- pola SAMA PERSIS dgn ijdPreview di atas, tanpa fitur Narasi AI
   (belum ada utk NPR, lihat kajian §6/§7 Fase 5). --------------------- */

const nprPreview = { provinsi: "", offset: 0, limit: 50, total: 0 };

async function nprPreviewOpen(provinsi) {
  nprPreview.provinsi = provinsi || "";
  nprPreview.offset = 0;
  document.getElementById("nprPreviewOverlay").hidden = false;
  await nprPreviewFetchPage();
}

async function nprPreviewFetchPage() {
  const scroll = document.getElementById("nprPreviewScroll");
  scroll.innerHTML = '<div class="datatable-loading"><i class="bi bi-hourglass-split"></i> Menghitung NPR...</div>';
  try {
    const params = new URLSearchParams({ limit: nprPreview.limit, offset: nprPreview.offset });
    if (nprPreview.provinsi) params.set("provinsi", nprPreview.provinsi);
    const res = await fetch(`/api/usulan-inpres/npr/preview?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat preview");
    nprPreview.total = data.total;
    nprPreviewRender(data);
  } catch (err) {
    scroll.innerHTML = `<div class="datatable-loading">${escapeHtml(err.message)}</div>`;
  }
}

function nprPreviewRender(data) {
  document.getElementById("nprPreviewTitle").textContent = data.label;
  document.getElementById("nprPreviewMeta").textContent =
    `${data.total.toLocaleString("id-ID")} usulan`;

  const head = data.columns.map((c) => `<th>${escapeHtml(c)}</th>`).join("");
  // Kolom "No." / "ID": angka identitas, bukan kuantitas -- tanpa pemisah ribuan.
  const noSeparatorCols = new Set(data.columns.map((c, i) => (c === "No." || c === "ID" ? i : -1)).filter((i) => i >= 0));
  const cell = (v, i) => {
    if (v === null || v === undefined || v === "") return '<td class="null">—</td>';
    if (typeof v === "number") return `<td class="num">${noSeparatorCols.has(i) ? v : v.toLocaleString("id-ID")}</td>`;
    return `<td>${escapeHtml(String(v))}</td>`;
  };
  const body = data.rows.map((r) => `<tr>${r.map(cell).join("")}</tr>`).join("");
  document.getElementById("nprPreviewScroll").innerHTML =
    `<table class="datatable"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;

  const page = Math.floor(data.offset / data.limit) + 1;
  const pages = Math.max(1, Math.ceil(data.total / data.limit));
  document.getElementById("nprPreviewPageInfo").textContent = `Halaman ${page} dari ${pages.toLocaleString("id-ID")}`;
  document.getElementById("nprPreviewPrev").disabled = data.offset <= 0;
  document.getElementById("nprPreviewNext").disabled = data.offset + data.limit >= data.total;
}

function bindNprPreview() {
  const overlay = document.getElementById("nprPreviewOverlay");
  document.getElementById("nprPreviewClose").addEventListener("click", () => (overlay.hidden = true));
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) overlay.hidden = true;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !overlay.hidden) overlay.hidden = true;
  });

  document.getElementById("nprPreviewPrev").addEventListener("click", () => {
    nprPreview.offset = Math.max(0, nprPreview.offset - nprPreview.limit);
    nprPreviewFetchPage();
  });
  document.getElementById("nprPreviewNext").addEventListener("click", () => {
    if (nprPreview.offset + nprPreview.limit < nprPreview.total) {
      nprPreview.offset += nprPreview.limit;
      nprPreviewFetchPage();
    }
  });
  document.getElementById("nprPreviewPageSize").addEventListener("change", (e) => {
    nprPreview.limit = parseInt(e.target.value, 10);
    nprPreview.offset = 0;
    nprPreviewFetchPage();
  });
  document.getElementById("nprPreviewExport").addEventListener("click", () => {
    const params = new URLSearchParams();
    if (nprPreview.provinsi) params.set("provinsi", nprPreview.provinsi);
    window.location.href = `/api/usulan-inpres/npr/export/xlsx?${params}`;
  });
}

document.addEventListener("DOMContentLoaded", bindNprPreview);

/* --- Preview "Profil Road Safety per Kab/Kota" (moda Darat, 24 Sep 2026) --
   pola sama dgn nprPreview; tanpa data kecelakaan/fatalitas (lihat
   docs/kajian_road_safety_ketersediaan_data.md). Filter provinsi ikut panel
   Jelajahi, pencarian kab/kota di dalam modal. ------------------------- */

const rsPreview = { provinsi: "", q: "", offset: 0, limit: 50, total: 0 };

async function rsPreviewOpen(provinsi) {
  rsPreview.provinsi = provinsi || "";
  rsPreview.q = "";
  rsPreview.offset = 0;
  document.getElementById("rsPreviewSearch").value = "";
  document.getElementById("rsPreviewOverlay").hidden = false;
  await rsPreviewFetchPage();
}

function rsPreviewParams() {
  const params = new URLSearchParams();
  if (rsPreview.provinsi) params.set("provinsi", rsPreview.provinsi);
  if (rsPreview.q) params.set("q", rsPreview.q);
  return params;
}

async function rsPreviewFetchPage() {
  const scroll = document.getElementById("rsPreviewScroll");
  scroll.innerHTML = '<div class="datatable-loading"><i class="bi bi-hourglass-split"></i> Menyusun profil...</div>';
  try {
    const params = rsPreviewParams();
    params.set("limit", rsPreview.limit);
    params.set("offset", rsPreview.offset);
    const res = await fetch(`/api/road-safety/kabupaten/preview?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat preview");
    rsPreview.total = data.total;
    rsPreviewRender(data);
  } catch (err) {
    scroll.innerHTML = `<div class="datatable-loading">${escapeHtml(err.message)}</div>`;
  }
}

function rsPreviewRender(data) {
  document.getElementById("rsPreviewTitle").textContent = data.label;
  document.getElementById("rsPreviewMeta").textContent = `${data.total.toLocaleString("id-ID")} kab/kota`;

  const head = data.columns.map((c) => `<th>${escapeHtml(c.trim())}</th>`).join("");
  // Kode/tahun: angka identitas, bukan kuantitas -- tanpa pemisah ribuan.
  const noSeparatorCols = new Set(data.columns.map((c, i) => (/^Kode|^Tahun/.test(c) ? i : -1)).filter((i) => i >= 0));
  const cell = (v, i) => {
    if (v === null || v === undefined || v === "") return '<td class="null">—</td>';
    if (typeof v === "number") return `<td class="num">${noSeparatorCols.has(i) ? v : v.toLocaleString("id-ID")}</td>`;
    return `<td>${escapeHtml(String(v))}</td>`;
  };
  const body = data.rows.map((r) => `<tr>${r.map(cell).join("")}</tr>`).join("");
  document.getElementById("rsPreviewScroll").innerHTML = data.rows.length
    ? `<table class="datatable"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`
    : '<div class="datatable-loading">Tidak ada kab/kota yang cocok.</div>';

  const page = Math.floor(data.offset / data.limit) + 1;
  const pages = Math.max(1, Math.ceil(data.total / data.limit));
  document.getElementById("rsPreviewPageInfo").textContent = `Halaman ${page} dari ${pages.toLocaleString("id-ID")}`;
  document.getElementById("rsPreviewPrev").disabled = data.offset <= 0;
  document.getElementById("rsPreviewNext").disabled = data.offset + data.limit >= data.total;
}

function bindRsPreview() {
  const overlay = document.getElementById("rsPreviewOverlay");
  document.getElementById("btnUsulanRoadSafety").addEventListener("click", () => {
    rsPreviewOpen(state.usulanBrowse.provinsi || "");
  });
  document.getElementById("rsPreviewClose").addEventListener("click", () => (overlay.hidden = true));
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) overlay.hidden = true;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !overlay.hidden) overlay.hidden = true;
  });

  document.getElementById("rsPreviewPrev").addEventListener("click", () => {
    rsPreview.offset = Math.max(0, rsPreview.offset - rsPreview.limit);
    rsPreviewFetchPage();
  });
  document.getElementById("rsPreviewNext").addEventListener("click", () => {
    if (rsPreview.offset + rsPreview.limit < rsPreview.total) {
      rsPreview.offset += rsPreview.limit;
      rsPreviewFetchPage();
    }
  });
  document.getElementById("rsPreviewPageSize").addEventListener("change", (e) => {
    rsPreview.limit = parseInt(e.target.value, 10);
    rsPreview.offset = 0;
    rsPreviewFetchPage();
  });
  let searchTimer;
  document.getElementById("rsPreviewSearch").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      rsPreview.q = e.target.value.trim();
      rsPreview.offset = 0;
      rsPreviewFetchPage();
    }, 350);
  });
  document.getElementById("rsPreviewExport").addEventListener("click", () => {
    window.location.href = `/api/road-safety/kabupaten/export/xlsx?${rsPreviewParams()}`;
  });
}

document.addEventListener("DOMContentLoaded", bindRsPreview);

/* --- Preview "Profil Urban & Darat" (moda Darat, 24 Sep 2026) -- kerangka
   "Tim Urban dan Darat" tahap 1; satu modal, sheet dipilih lewat <select>
   (Penyeberangan, Perintis, Integrasi Antarmoda, Terminal, Ketersediaan
   Data, Keterangan). Export selalu mengunduh SEMUA sheet. Lihat
   docs/kajian_tim_urban_darat_ketersediaan_data.md. -------------------- */

// Modal ini dipakai bersama (30 Sep 2026): Urban & Darat dan Prioritas RAK LLAJ
// (rak_llaj.py) -- keduanya berkontrak {sheet, sheets, label, columns, rows, total}
// di `${base}/preview` & `${base}/export/xlsx`.
const udPreview = { base: "/api/urban-darat", sheet: "", provinsi: "", q: "", offset: 0, limit: 50, total: 0 };

async function udPreviewOpen(provinsi, base = "/api/urban-darat") {
  if (udPreview.base !== base) {
    udPreview.base = base;
    udPreview.sheet = "";
    document.getElementById("udPreviewSheet").innerHTML = "";
  }
  udPreview.provinsi = provinsi || "";
  udPreview.q = "";
  udPreview.offset = 0;
  document.getElementById("udPreviewSearch").value = "";
  document.getElementById("udPreviewOverlay").hidden = false;
  await udPreviewFetchPage();
}

function udPreviewFilterParams() {
  const params = new URLSearchParams();
  if (udPreview.provinsi) params.set("provinsi", udPreview.provinsi);
  if (udPreview.q) params.set("q", udPreview.q);
  return params;
}

async function udPreviewFetchPage() {
  const scroll = document.getElementById("udPreviewScroll");
  scroll.innerHTML = '<div class="datatable-loading"><i class="bi bi-hourglass-split"></i> Menyusun profil...</div>';
  try {
    const params = udPreviewFilterParams();
    if (udPreview.sheet) params.set("sheet", udPreview.sheet);
    params.set("limit", udPreview.limit);
    params.set("offset", udPreview.offset);
    const res = await fetch(`${udPreview.base}/preview?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat preview");
    udPreview.total = data.total;
    udPreview.sheet = data.sheet;
    udPreviewRender(data);
  } catch (err) {
    scroll.innerHTML = `<div class="datatable-loading">${escapeHtml(err.message)}</div>`;
  }
}

function udPreviewRender(data) {
  document.getElementById("udPreviewTitle").textContent = data.label;
  document.getElementById("udPreviewMeta").textContent = `${data.total.toLocaleString("id-ID")} baris`;

  const sel = document.getElementById("udPreviewSheet");
  if (sel.options.length !== data.sheets.length) {
    sel.innerHTML = data.sheets.map((n) => `<option value="${escapeHtml(n)}">${escapeHtml(n)}</option>`).join("");
  }
  sel.value = data.sheet;

  const head = data.columns.map((c) => `<th>${escapeHtml(c.trim())}</th>`).join("");
  // Kode/tahun/koordinat/slide: angka identitas, bukan kuantitas -- tanpa pemisah ribuan.
  const noSeparatorCols = new Set(data.columns.map((c, i) => (/^Kode|^Tahun|^Slide|^Latitude|^Longitude/.test(c) ? i : -1)).filter((i) => i >= 0));
  const cell = (v, i) => {
    if (v === null || v === undefined || v === "") return '<td class="null">—</td>';
    if (typeof v === "number") return `<td class="num">${noSeparatorCols.has(i) ? v : v.toLocaleString("id-ID")}</td>`;
    return `<td>${escapeHtml(String(v))}</td>`;
  };
  const body = data.rows.map((r) => `<tr>${r.map(cell).join("")}</tr>`).join("");
  document.getElementById("udPreviewScroll").innerHTML = data.rows.length
    ? `<table class="datatable"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`
    : '<div class="datatable-loading">Tidak ada baris yang cocok.</div>';

  const page = Math.floor(data.offset / data.limit) + 1;
  const pages = Math.max(1, Math.ceil(data.total / data.limit));
  document.getElementById("udPreviewPageInfo").textContent = `Halaman ${page} dari ${pages.toLocaleString("id-ID")}`;
  document.getElementById("udPreviewPrev").disabled = data.offset <= 0;
  document.getElementById("udPreviewNext").disabled = data.offset + data.limit >= data.total;
}

function bindUdPreview() {
  const overlay = document.getElementById("udPreviewOverlay");
  document.getElementById("btnUsulanUrbanDarat").addEventListener("click", () => {
    udPreviewOpen(state.usulanBrowse.provinsi || "");
  });
  document.getElementById("udPreviewClose").addEventListener("click", () => (overlay.hidden = true));
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) overlay.hidden = true;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !overlay.hidden) overlay.hidden = true;
  });

  document.getElementById("udPreviewSheet").addEventListener("change", (e) => {
    udPreview.sheet = e.target.value;
    udPreview.offset = 0;
    udPreviewFetchPage();
  });
  document.getElementById("udPreviewPrev").addEventListener("click", () => {
    udPreview.offset = Math.max(0, udPreview.offset - udPreview.limit);
    udPreviewFetchPage();
  });
  document.getElementById("udPreviewNext").addEventListener("click", () => {
    if (udPreview.offset + udPreview.limit < udPreview.total) {
      udPreview.offset += udPreview.limit;
      udPreviewFetchPage();
    }
  });
  document.getElementById("udPreviewPageSize").addEventListener("change", (e) => {
    udPreview.limit = parseInt(e.target.value, 10);
    udPreview.offset = 0;
    udPreviewFetchPage();
  });
  let searchTimer;
  document.getElementById("udPreviewSearch").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      udPreview.q = e.target.value.trim();
      udPreview.offset = 0;
      udPreviewFetchPage();
    }, 350);
  });
  document.getElementById("udPreviewExport").addEventListener("click", () => {
    window.location.href = `${udPreview.base}/export/xlsx?${udPreviewFilterParams()}`;
  });
  document.getElementById("btnUsulanRakLlaj").addEventListener("click", () => {
    // skor provinsi nasional -- sengaja tanpa filter provinsi panel, supaya ranking utuh terlihat
    udPreviewOpen("", "/api/rak-llaj");
  });
}

document.addEventListener("DOMContentLoaded", bindUdPreview);

/* --- Dashboard Skor IJD Prioritisasi Teknokratik (A-E) -- reuse
   laporanKpiTile/laporanHBar/laporanDonut (didefinisikan di bawah, tapi
   `function` di-hoist jadi aman dipanggil dari sini) yang tadinya dibuat
   utk Dashboard Laporan Prioritas. Ditambahkan 21 Jul 2026. ------------ */

async function ijdDashboardOpen() {
  const overlay = document.getElementById("ijdDashboardOverlay");
  const view = document.getElementById("ijdDashboardView");
  overlay.hidden = false;
  view.innerHTML = `
    <div class="laporan-distribusi-empty">
      <i class="bi bi-hourglass-split"></i> Memuat dashboard...
      <div class="datatable-loading-bar"><span></span></div>
    </div>
  `;
  try {
    const params = new URLSearchParams();
    if (state.usulanBrowse.provinsi) params.set("provinsi", state.usulanBrowse.provinsi);
    const res = await fetch(`/api/usulan-inpres/ijd-score/dashboard?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat dashboard");
    ijdDashboardRender(data);
  } catch (err) {
    view.innerHTML = `<div class="laporan-distribusi-empty">${escapeHtml(err.message)}</div>`;
  }
}

function ijdDashboardRender(data) {
  document.getElementById("ijdDashboardMeta").textContent =
    `${(data.provinsi || "Nasional")} · ${data.n_usulan.toLocaleString("id-ID")} usulan · kaidah ${data.tahun}`;

  const kpis = `<div class="laporan-kpi-row">
    ${laporanKpiTile("Jumlah Usulan", data.n_usulan.toLocaleString("id-ID"))}
    ${laporanKpiTile("Rata-rata Skor Tertimbang", `${data.avg_total} / ${data.maks_total}`, "jumlah kontribusi A-E yang tersedia, belum direnormalisasi")}
    ${laporanKpiTile("Tanpa Data Sama Sekali", data.n_tanpa_data.toLocaleString("id-ID"), "belum ada satu pun komponen A-E tersedia")}
    ${laporanKpiTile("Rata-rata NPR", data.avg_npr != null ? `${data.avg_npr} / 100` : "-", `eksperimental · ${data.n_dengan_npr.toLocaleString("id-ID")}/${data.n_usulan.toLocaleString("id-ID")} usulan bisa dihitung`)}
  </div>`;

  const top10Html = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-trophy"></i> Peringkat 10 Usulan — Skor NPR Tertinggi</div>
    <div class="laporan-chart-sub">NPR (Nilai Prioritas Ruas, eksperimental/belum policy resmi) -- basis sama dgn ranking di export Skor IJD, BUKAN skor_tertimbang A-E -- lihat catatan di bawah</div>
    ${laporanHBar(data.top10.filter((it) => it.npr != null).map((it) => ({ ...it, nama: it.nama_ruas })), {
      valueKey: "npr",
      maxLabelFn: (it) => `${it.nama_ruas} (${it.kabupaten_kota}): NPR ${it.npr} — skor teknokratis A-E ${it.total} dari ${it.n_komponen_tersedia}/5 komponen`,
      barLabelFn: (it) => `${it.npr}`,
    })}
  </div>`;

  const komposisiHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-pie-chart"></i> Komposisi Kategori Prioritas</div>
    <div class="laporan-chart-sub">Tinggi &gt;50, Sedang &gt;25, Rendah &gt;0, dari skala ${data.maks_total}</div>
    ${laporanDonut(data.komposisi, data.n_usulan)}
  </div>`;

  const cakupanHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-bar-chart-steps"></i> Cakupan Komponen A-E</div>
    <div class="laporan-chart-sub">% usulan yang punya data utk komponen itu</div>
    ${laporanHBar(data.cakupan_komponen, {
      valueKey: "count",
      maxLabelFn: (it) => `${it.label}: ${it.count} usulan (${it.pct}%)`,
      barLabelFn: (it) => `${it.pct}%`,
    })}
  </div>`;

  const komposisiNprHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-bar-chart-steps"></i> Komposisi Kategori NPR</div>
    <div class="laporan-chart-sub">NPR eksperimental/belum policy resmi — "Belum Tersedia" beda dari "Sangat Rendah" (NPR &lt; 50 tapi terhitung)</div>
    ${laporanHBar(data.komposisi_npr, {
      valueKey: "count",
      maxLabelFn: (it) => `${it.label}: ${it.count} usulan (${it.pct}%)`,
      barLabelFn: (it) => `${it.pct}%`,
    })}
  </div>`;

  document.getElementById("ijdDashboardView").innerHTML =
    kpis + top10Html + komposisiHtml + komposisiNprHtml + cakupanHtml +
    `<p class="hint">${escapeHtml(data.catatan)}</p>`;
}

// Dashboard ringkasan nasional Darat/Laut/Udara + Keselamatan (data
// referensi docs/New/, lepas dari usulan_inpres/skor IJD -- beda dari
// Dashboard Skor IJD di atas). Reuse laporanKpiTile/laporanHBar (definisi
// di bawah, dipakai juga oleh Laporan Prioritas) supaya gaya visualnya
// konsisten, bukan komponen baru.
async function usulanModaDashboardOpen() {
  const overlay = document.getElementById("usulanModaDashboardOverlay");
  const view = document.getElementById("usulanModaDashboardView");
  overlay.hidden = false;
  view.innerHTML = `<div class="laporan-distribusi-empty">
    <i class="bi bi-hourglass-split"></i> Memuat dashboard...
    <div class="datatable-loading-bar"><span></span></div>
  </div>`;
  try {
    const res = await fetch("/api/usulan-inpres/moda/dashboard");
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat dashboard");
    usulanModaDashboardRender(data);
  } catch (err) {
    view.innerHTML = `<div class="laporan-distribusi-empty">${escapeHtml(String(err.message || err))}</div>`;
  }
}

function usulanModaDashboardRender(data) {
  document.getElementById("usulanModaDashboardMeta").textContent =
    `${data.udara.total} bandara · ${data.laut.total_pelabuhan} pelabuhan · ${data.darat.total} trayek`;

  const kpis = `<div class="laporan-kpi-row">
    ${laporanKpiTile("Bandara Nasional", data.udara.total.toLocaleString("id-ID"), `${data.udara.dengan_koordinat} punya koordinat`)}
    ${laporanKpiTile("Pelabuhan Tercatat", data.laut.total_pelabuhan.toLocaleString("id-ID"), `data terakhir tahun ${data.laut.tahun_terakhir}`)}
    ${laporanKpiTile("Trayek Angkutan Perintis Darat", data.darat.total.toLocaleString("id-ID"), "2026, 5 jenis layanan")}
    ${laporanKpiTile("Kecelakaan Lalin (2024)", (() => {
      const th24 = data.keselamatan.tren_nasional.find((t) => t.tahun === "2024");
      return th24 ? th24.kejadian.toLocaleString("id-ID") : "-";
    })(), "seluruh POLDA, sumber Korlantas POLRI")}
    ${laporanKpiTile("Penumpang Aktual vs Kapasitas Bandara", (() => {
      const pnp = data.udara.penumpang_aktual, kap = data.udara.kapasitas;
      if (!pnp || !kap) return "-";
      return `${Math.round(pnp / kap * 100)}%`;
    })(), `${((data.udara.penumpang_aktual || 0) / 1e6).toLocaleString("id-ID", { maximumFractionDigits: 1 })}jt penumpang ${data.udara.tahun_penumpang || ""} / ${((data.udara.kapasitas || 0) / 1e6).toLocaleString("id-ID", { maximumFractionDigits: 1 })}jt kapasitas · ${data.udara.n_pembanding || 0} bandara (penumpang: Ditjen Hubud)`)}
  </div>`;

  const udaraHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-airplane"></i> Udara — Bandara per Provinsi (10 terbanyak)</div>
    <div class="laporan-chart-sub">Hirarki: ${data.udara.per_hirarki.map((h) => `${h.label} ${h.count}`).join(" · ")}</div>
    ${laporanHBar(data.udara.per_provinsi, {
      valueKey: "count",
      maxLabelFn: (it) => `${it.label}: ${it.count} bandara`,
      barLabelFn: (it) => `${it.count}`,
    })}
  </div>`;

  const lautHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-water"></i> Laut — Pelabuhan dengan Arus Barang Tertinggi (${data.laut.tahun_terakhir})</div>
    <div class="laporan-chart-sub">Bongkar + muat, dalam &amp; luar negeri, satuan ton</div>
    ${laporanHBar(data.laut.top_arus_barang, {
      valueKey: "count",
      maxLabelFn: (it) => `${it.label} (${it.provinsi}): ${Math.round(it.count).toLocaleString("id-ID")} ton`,
      barLabelFn: (it) => Math.round(it.count).toLocaleString("id-ID"),
    })}
  </div>`;

  const pd = data.laut.pelabuhan_daerah;
  const pdRusak = pd.per_kondisi.filter((k) => /rusak/i.test(k.label)).reduce((s, k) => s + k.count, 0);
  const pelabuhanDaerahHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-signpost"></i> Laut — Kondisi Pelabuhan Daerah (Lokal, di luar cakupan BPS)</div>
    <div class="laporan-chart-sub">
      ${pd.total.toLocaleString("id-ID")} pelabuhan tercatat, ${pd.dengan_koordinat.toLocaleString("id-ID")} punya koordinat ·
      ${pdRusak.toLocaleString("id-ID")} dari ${pd.total.toLocaleString("id-ID")} kondisi rusak (${Math.round(pdRusak / pd.total * 100)}%)
    </div>
    ${laporanHBar(pd.per_kondisi, {
      valueKey: "count",
      maxLabelFn: (it) => `${it.label}: ${it.count} pelabuhan`,
      barLabelFn: (it) => `${it.count}`,
    })}
    <div class="laporan-chart-sub" style="margin-top:8px">Kewenangan: ${pd.per_kewenangan.map((k) => `${k.label} ${k.count}`).join(" · ")}</div>
  </div>`;

  const daratHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-truck"></i> Darat — Trayek Angkutan Perintis per Jenis Layanan</div>
    ${laporanHBar(data.darat.per_jenis, {
      valueKey: "count",
      maxLabelFn: (it) => `${it.label}: ${it.count} trayek`,
      barLabelFn: (it) => `${it.count}`,
    })}
  </div>`;

  const daratKemacetanHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-signpost-split"></i> Darat — 10 Ruas Jalan Nasional Terpadat (VCR, LHR 2024)</div>
    <div class="laporan-chart-sub">
      VCR (Volume/Capacity Ratio) rata-rata nasional: ${Number(data.darat.kemacetan.avg_vcr || 0).toFixed(2)} ·
      ${data.darat.kemacetan.ruas_padat.toLocaleString("id-ID")} dari ${data.darat.kemacetan.total_ruas.toLocaleString("id-ID")} ruas VCR ≥ 0.8 (padat)
    </div>
    ${laporanHBar(data.darat.kemacetan.top_vcr, {
      valueKey: "count",
      maxLabelFn: (it) => `${it.label}: VCR ${Number(it.count).toFixed(2)}, AADT ${Number(it.aadt_total || 0).toLocaleString("id-ID")} kend/hari`,
      barLabelFn: (it) => Number(it.count).toFixed(2),
    })}
  </div>`;

  const lautTrenHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-graph-up"></i> Laut — Tren Arus Barang per Tahun (seluruh pelabuhan tercatat)</div>
    <div class="laporan-chart-sub">Bongkar + muat, dalam &amp; luar negeri, satuan ton</div>
    ${laporanHBar(data.laut.tren_tahun.map((t) => ({ label: t.tahun, arus_barang_ton: t.arus_barang_ton, arus_penumpang: t.arus_penumpang })), {
      valueKey: "arus_barang_ton",
      maxLabelFn: (it) => `${it.label}: ${Math.round(it.arus_barang_ton).toLocaleString("id-ID")} ton, ${Math.round(it.arus_penumpang).toLocaleString("id-ID")} penumpang`,
      barLabelFn: (it) => Math.round(it.arus_barang_ton).toLocaleString("id-ID"),
    })}
  </div>`;

  const trenLakaHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-exclamation-triangle"></i> Keselamatan — Tren Kecelakaan Lalu Lintas Nasional</div>
    <div class="laporan-chart-sub">Sumber: Korlantas POLRI, seluruh POLDA. "JAN - 30 OKT 2025" belum genap 1 tahun penuh.</div>
    ${laporanHBar(data.keselamatan.tren_nasional.map((t) => ({ label: t.tahun, count: t.kejadian, korban_md: t.korban_md })), {
      valueKey: "count",
      maxLabelFn: (it) => `${it.label}: ${it.count.toLocaleString("id-ID")} kejadian, ${it.korban_md.toLocaleString("id-ID")} korban meninggal`,
      barLabelFn: (it) => it.count.toLocaleString("id-ID"),
    })}
  </div>`;

  const topLakaHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-exclamation-triangle"></i> Keselamatan — 10 Provinsi Kejadian Terbanyak (tahun terakhir)</div>
    ${laporanHBar(data.keselamatan.top_provinsi_kejadian, {
      valueKey: "count",
      maxLabelFn: (it) => `${it.label}: ${it.count.toLocaleString("id-ID")} kejadian`,
      barLabelFn: (it) => it.count.toLocaleString("id-ID"),
    })}
  </div>`;

  const daratKaPerkotaanHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-train-front"></i> Darat — 10 Layanan KA Perkotaan Realisasi Penumpang Tertinggi (2024)</div>
    <div class="laporan-chart-sub">KRL/LRT/MRT/KA Bandara/Commuter Line — realisasi aktual, bukan target Gapeka</div>
    ${laporanHBar(data.darat.ka_perkotaan_2024, {
      valueKey: "count",
      maxLabelFn: (it) => `${it.label}: ${Math.round(it.count).toLocaleString("id-ID")} penumpang`,
      barLabelFn: (it) => Math.round(it.count).toLocaleString("id-ID"),
    })}
  </div>`;

  document.getElementById("usulanModaDashboardView").innerHTML =
    kpis + udaraHtml + lautHtml + lautTrenHtml + pelabuhanDaerahHtml + daratHtml + daratKemacetanHtml + daratKaPerkotaanHtml + trenLakaHtml + topLakaHtml +
    `<p class="hint">Sumber: tabel referensi docs/New/ (bps_data_bandara, angkutan_perintis, bps_kinerja_pelabuhan, bps_lhr_ruas_nasional, pelabuhan_daerah, ka_perkotaan_layanan) dan anev_laka_lantas_polda — lepas dari skor IJD/usulan_inpres, murni ringkasan/sebaran data itu sendiri.</p>`;
}

function bindUsulanModaDashboard() {
  document.getElementById("btnUsulanModaDashboard").addEventListener("click", usulanModaDashboardOpen);
  const overlay = document.getElementById("usulanModaDashboardOverlay");
  document.getElementById("usulanModaDashboardClose").addEventListener("click", () => (overlay.hidden = true));
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) overlay.hidden = true;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !overlay.hidden) overlay.hidden = true;
  });
}

document.addEventListener("DOMContentLoaded", bindUsulanModaDashboard);

// Dialog "Lalu Lintas Udara Bulanan" per bandara -- data jauh lebih detail
// (bulanan, domestik/internasional terpisah, 8 metrik datang/berangkat)
// drpd snapshot 1 tahun di renderBandaraKemenhubEnrichment. Tombol pemicunya
// dirender berulang kali di tempat berbeda (panel "Jelajahi" & popup
// identify peta, lihat renderBandaraKemenhubEnrichment) -- pakai event
// delegation di document supaya tidak perlu bind ulang tiap render.
let bandaraLaluLintasAktif = null;

async function openBandaraLaluLintasDialog(bandaraId, namaBandara) {
  const overlay = document.getElementById("bandaraLaluLintasOverlay");
  const view = document.getElementById("bandaraLaluLintasView");
  document.getElementById("bandaraLaluLintasMeta").textContent = namaBandara || "";
  bandaraLaluLintasAktif = { id: bandaraId, nama: namaBandara };
  const btnScrape = document.getElementById("bandaraLaluLintasScrape");
  btnScrape.hidden = true;
  overlay.hidden = false;
  view.innerHTML = `<div class="laporan-distribusi-empty">
    <i class="bi bi-hourglass-split"></i> Memuat...
    <div class="datatable-loading-bar"><span></span></div>
  </div>`;
  try {
    const res = await fetch(`/api/bandara-kemenhub/${bandaraId}/lalu-lintas`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat");
    renderBandaraLaluLintasDialog(view, data);
    // Menulis ke DB -> admin saja (sama dgn _require_admin di backend).
    btnScrape.hidden = !data.iata || (state.auth.required && state.auth.role !== "admin");
  } catch (err) {
    view.innerHTML = `<div class="laporan-distribusi-empty">${escapeHtml(String(err.message || err))}</div>`;
  }
}

async function scrapeBandaraLaluLintas() {
  if (!bandaraLaluLintasAktif) return;
  const { id, nama } = bandaraLaluLintasAktif;
  const btn = document.getElementById("bandaraLaluLintasScrape");
  const isiAsli = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = `<i class="bi bi-hourglass-split"></i> Mengambil dari Hubud...`;
  try {
    const res = await fetch(`/api/bandara-kemenhub/${id}/lalu-lintas/scrape`, { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal mengambil data");
    const rentang = data.periode.length
      ? `${formatPeriodeBulan(data.periode[0])} – ${formatPeriodeBulan(data.periode[data.periode.length - 1])}`
      : "-";
    toast(`${data.tersimpan} baris diperbarui (${rentang})`
      + (data.gagal.length ? `, ${data.gagal.length} gagal` : ""), data.gagal.length > 0);
    await openBandaraLaluLintasDialog(id, nama);
  } catch (err) {
    toast(String(err.message || err), true);
  } finally {
    btn.disabled = false;
    btn.innerHTML = isiAsli;
  }
}

const BULAN_ID = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"];

function formatPeriodeBulan(periode) {
  const [tahun, bulan] = String(periode).split("-");
  return `${BULAN_ID[Number(bulan) - 1] || bulan} ${tahun}`;
}

function renderBandaraLaluLintasDialog(view, data) {
  if (!data.iata) {
    view.innerHTML = `<div class="laporan-distribusi-empty">Bandara ini tidak punya kode IATA -- data lalu lintas bulanan tidak tersedia (sumbernya dikunci per kode IATA).</div>`;
    return;
  }
  if (!data.rows.length) {
    view.innerHTML = `<div class="laporan-distribusi-empty">Belum ada data lalu lintas bulanan tercatat untuk IATA ${escapeHtml(data.iata)}.</div>`;
    return;
  }
  const fmt = (v) => (v ?? 0).toLocaleString("id-ID");
  const dv = (a, b) => `${fmt(a)} / ${fmt(b)}`;

  const totalPesawat = data.rows.reduce((s, r) => s + (r.pesawat_datang ?? 0) + (r.pesawat_berangkat ?? 0), 0);
  const totalPenumpang = data.rows.reduce((s, r) => s + (r.penumpang_datang ?? 0) + (r.penumpang_berangkat ?? 0), 0);
  const totalKargo = data.rows.reduce((s, r) => s + (r.kargo_kg_datang ?? 0) + (r.kargo_kg_berangkat ?? 0), 0);
  const periodeUnik = new Set(data.rows.map((r) => r.periode));

  const kpis = `<div class="laporan-kpi-row">
    ${laporanKpiTile("Total Pergerakan Pesawat", totalPesawat.toLocaleString("id-ID"), `${periodeUnik.size} bulan tercatat`)}
    ${laporanKpiTile("Total Penumpang", totalPenumpang.toLocaleString("id-ID"), "datang + berangkat")}
    ${laporanKpiTile("Total Kargo", `${totalKargo.toLocaleString("id-ID")} kg`, "datang + berangkat")}
  </div>`;

  const berjalan = (r) => String(r.periode).slice(0, 7) === data.bulan_berjalan;
  const rows = data.rows.map((r) => `<tr>
    <td>${escapeHtml(formatPeriodeBulan(r.periode))}${berjalan(r) ? ' <span class="hint">(berjalan)</span>' : ""}</td>
    <td>${escapeHtml(r.kategori)}</td>
    <td>${dv(r.pesawat_datang, r.pesawat_berangkat)}</td>
    <td>${dv(r.penumpang_datang, r.penumpang_berangkat)}</td>
    <td>${dv(r.kargo_kg_datang, r.kargo_kg_berangkat)}</td>
    <td>${dv(r.bagasi_kg_datang, r.bagasi_kg_berangkat)}</td>
    <td>${dv(r.pos_kg_datang, r.pos_kg_berangkat)}</td>
  </tr>`).join("");

  view.innerHTML = `
    ${kpis}
    <p class="hint">IATA ${escapeHtml(data.iata)} · ${data.rows.length} baris (bulan × kategori) · kolom bernilai ganda dibaca "Datang / Berangkat"</p>
    <div class="lalu-lintas-table-wrap"><table class="lalu-lintas-table">
      <thead><tr>
        <th>Periode</th><th>Kategori</th>
        <th>Pesawat</th><th>Penumpang</th>
        <th>Kargo (kg)</th><th>Bagasi (kg)</th><th>Pos (kg)</th>
      </tr></thead>
      <tbody>${rows}</tbody>
    </table></div>
    <p class="hint">Sumber: hubud.kemenhub.go.id, lepas dari skor IJD/usulan_inpres.`
      + (data.scraped_at ? ` Data terakhir diambil ${escapeHtml(new Date(data.scraped_at).toLocaleString("id-ID"))}.` : "")
      + ` Bulan berjalan belum lengkap.</p>`;
}

function bindBandaraLaluLintasDialog() {
  const overlay = document.getElementById("bandaraLaluLintasOverlay");
  document.getElementById("bandaraLaluLintasClose").addEventListener("click", () => (overlay.hidden = true));
  document.getElementById("bandaraLaluLintasScrape").addEventListener("click", scrapeBandaraLaluLintas);
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) overlay.hidden = true;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !overlay.hidden) overlay.hidden = true;
  });
  document.addEventListener("click", (e) => {
    const btn = e.target.closest(".usulan-kemenhub-lalulintas-btn");
    if (!btn) return;
    openBandaraLaluLintasDialog(btn.dataset.bandaraId, btn.dataset.nama);
  });
}

document.addEventListener("DOMContentLoaded", bindBandaraLaluLintasDialog);

function bindIjdDashboard() {
  document.getElementById("btnIjdDashboard").addEventListener("click", ijdDashboardOpen);
  const overlay = document.getElementById("ijdDashboardOverlay");
  document.getElementById("ijdDashboardClose").addEventListener("click", () => (overlay.hidden = true));
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) overlay.hidden = true;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !overlay.hidden) overlay.hidden = true;
  });
}

document.addEventListener("DOMContentLoaded", bindIjdDashboard);

/* --- Tren Biaya Konstruksi Jalan per Provinsi 2023-2026 (30 Sep 2026) ----
   Small multiples garis per provinsi dari /api/biaya-konstruksi/tren (data
   usulan_inpres_riwayat). Skala Y default SAMA utk semua panel (mulai 0) supaya
   antarprovinsi bisa dibandingkan -- slide Bappenas asalnya pakai skala per
   panel. Data dimuat ulang hanya bila sumber/jenis/statistik berubah; skala &
   urutan cukup render ulang. */
let biayaKonstruksiData = null;

// Opsi "Jenis penanganan" berbeda antara usulan SITIA dan Program IJD (data-sumber
// di index.html). Opsi yg tak berlaku disembunyikan; bila pilihan aktif jadi tak
// berlaku, kembali ke "jalan" (ada di kedua sumber).
function biayaSyncJenis() {
  const grup = document.getElementById("biayaSumber").value === "program" ? "program" : "usulan";
  const sel = document.getElementById("biayaJenis");
  for (const opt of sel.options) {
    const ok = (opt.dataset.sumber || "").split(" ").includes(grup);
    opt.hidden = !ok;
    opt.disabled = !ok;
  }
  if (sel.selectedOptions[0]?.disabled) sel.value = "jalan";
}

async function biayaKonstruksiLoad() {
  const view = document.getElementById("biayaKonstruksiView");
  view.innerHTML = `<div class="laporan-distribusi-empty"><i class="bi bi-hourglass-split"></i> Memuat...
    <div class="datatable-loading-bar"><span></span></div></div>`;
  const params = new URLSearchParams({
    sumber: document.getElementById("biayaSumber").value,
    jenis: document.getElementById("biayaJenis").value,
    statistik: document.getElementById("biayaStatistik").value,
  });
  try {
    const res = await fetch(`/api/biaya-konstruksi/tren?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat data biaya konstruksi");
    biayaKonstruksiData = data;
    biayaKonstruksiRender();
  } catch (err) {
    view.innerHTML = `<div class="laporan-distribusi-empty">${escapeHtml(err.message)}</div>`;
  }
}

function biayaFmt(v) {
  return v == null ? "–" : v.toLocaleString("id-ID", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function biayaPct(a, b) {
  return a != null && b != null && a > 0 ? Math.round((b / a - 1) * 100) : null;
}

function biayaPctBadge(p) {
  if (p == null) return "";
  const cls = p > 0 ? "naik" : p < 0 ? "turun" : "tetap";
  return `<span class="biaya-pct ${cls}">${p > 0 ? "+" : ""}${p}%</span>`;
}

// Satu panel garis: 4 titik tahun, label nilai di tiap titik (hanya 4 -> tidak
// padat), badge % antar tahun di bawah sumbu, garis putus-putus bila ada tahun
// kosong di antaranya. Tooltip native (<title>) memuat n usulan.
function biayaUnit() {
  return biayaKonstruksiData?.unit || "usulan";
}

function biayaSparkSvg(seri, yMax, opts = {}) {
  const W = opts.w || 300, H = opts.h || 150, padL = 12, padR = 12, padT = 22, padB = 22;
  const tahun = seri.titik.map((t) => t.tahun);
  const x = (i) => padL + (i * (W - padL - padR)) / (tahun.length - 1);
  const y = (v) => padT + (1 - v / yMax) * (H - padT - padB);
  const pts = seri.titik.map((t, i) => ({ ...t, i }));
  const ada = pts.filter((p) => p.nilai != null);
  let segs = "";
  for (let k = 1; k < ada.length; k++) {
    const a = ada[k - 1], b = ada[k];
    const putus = b.i - a.i > 1;
    segs += `<line x1="${x(a.i)}" y1="${y(a.nilai)}" x2="${x(b.i)}" y2="${y(b.nilai)}"
      class="biaya-line${putus ? " putus" : ""}"/>`;
  }
  const dots = ada.map((p) => {
    const lbl = `${biayaFmt(p.nilai)}${p.tipis ? "*" : ""}`;
    const ly = y(p.nilai) - 8 < 12 ? y(p.nilai) + 16 : y(p.nilai) - 8;
    const anchor = p.i === 0 ? "start" : p.i === tahun.length - 1 ? "end" : "middle";
    return `<g><title>${p.tahun}: ${biayaFmt(p.nilai)} Rp M/km · n = ${p.n} ${biayaUnit()}${p.tipis ? " (tipis, indikatif)" : ""}</title>
      <circle cx="${x(p.i)}" cy="${y(p.nilai)}" r="10" class="biaya-hit"/>
      <circle cx="${x(p.i)}" cy="${y(p.nilai)}" r="4" class="biaya-dot${p.tipis ? " tipis" : ""}"/>
      <text x="${x(p.i)}" y="${ly}" text-anchor="${anchor}" class="biaya-val">${lbl}</text></g>`;
  }).join("");
  const axis = tahun.map((t, i) => {
    const kosong = seri.titik[i].nilai == null;
    const anchor = i === 0 ? "start" : i === tahun.length - 1 ? "end" : "middle";
    return `<text x="${x(i)}" y="${H - 6}" text-anchor="${anchor}" class="biaya-axis">${t}${kosong ? " (n.a.)" : ""}</text>`;
  }).join("");
  return `<svg viewBox="0 0 ${W} ${H}" class="biaya-svg" role="img"
      aria-label="${escapeHtml(opts.label || "")}">
    <line x1="${padL}" x2="${W - padR}" y1="${H - padB}" y2="${H - padB}" class="biaya-base"/>
    ${segs}${dots}${axis}</svg>`;
}

// Badge % antar tahun berurutan yang dua-duanya ada (2023->2024, dst.)
function biayaStepBadges(seri) {
  const t = seri.titik;
  const out = [];
  for (let i = 1; i < t.length; i++) {
    const p = biayaPct(t[i - 1].nilai, t[i].nilai);
    out.push(`<span class="biaya-step" title="${t[i - 1].tahun}→${t[i].tahun}">${p == null ? "" : biayaPctBadge(p)}</span>`);
  }
  return `<div class="biaya-steps">${out.join("")}</div>`;
}

function biayaKonstruksiRender() {
  const data = biayaKonstruksiData;
  if (!data) return;
  const skala = document.getElementById("biayaSkala").value;
  const urut = document.getElementById("biayaUrut").value;
  const prov = [...data.provinsi];
  if (urut === "turun") prov.sort((a, b) => (a.perubahan_total_pct ?? Infinity) - (b.perubahan_total_pct ?? Infinity));
  else if (urut === "nama") prov.sort((a, b) => a.provinsi.localeCompare(b.provinsi));

  const semuaNilai = prov.flatMap((p) => p.titik.map((t) => t.nilai)).filter((v) => v != null);
  const maxBersama = Math.max(...semuaNilai, 1) * 1.1;
  const nas = data.nasional;
  const nAda = nas.titik.filter((t) => t.nilai != null);
  const naik = prov.filter((p) => (p.perubahan_total_pct ?? 0) > 0).length;
  const turun = prov.filter((p) => (p.perubahan_total_pct ?? 0) < 0).length;

  const unit = biayaUnit();
  document.getElementById("biayaKonstruksiMeta").textContent =
    `${prov.length} provinsi · ${data.satuan} · ${nas.titik.reduce((s, t) => s + t.n, 0).toLocaleString("id-ID")} ${unit} terhitung`;

  const kpis = `<div class="laporan-kpi-row">
    ${laporanKpiTile(`Nasional ${nAda[0]?.tahun ?? ""}`, `${biayaFmt(nAda[0]?.nilai)} Rp M/km`, `n = ${(nAda[0]?.n ?? 0).toLocaleString("id-ID")} ${unit}`)}
    ${laporanKpiTile(`Nasional ${nAda[nAda.length - 1]?.tahun ?? ""}`, `${biayaFmt(nAda[nAda.length - 1]?.nilai)} Rp M/km`, `n = ${(nAda[nAda.length - 1]?.n ?? 0).toLocaleString("id-ID")} ${unit}`)}
    ${laporanKpiTile("Perubahan Nasional", nas.perubahan_total_pct != null ? `${nas.perubahan_total_pct > 0 ? "+" : ""}${nas.perubahan_total_pct.toLocaleString("id-ID")}%` : "–", `${nas.dari_tahun ?? ""}→${nas.ke_tahun ?? ""}`)}
    ${laporanKpiTile("Provinsi Naik / Turun", `${naik} / ${turun}`, "titik pertama → terakhir yang tersedia")}
  </div>`;

  const nasHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-graph-up"></i> Nasional</div>
    <div class="laporan-chart-sub">Semua provinsi digabung, ${escapeHtml(data.satuan)}</div>
    <div class="biaya-card biaya-card-wide">
      ${biayaSparkSvg(nas, Math.max(...nAda.map((t) => t.nilai), 1) * 1.15, { w: 640, h: 170, label: "Nasional" })}
      ${biayaStepBadges(nas)}
    </div>
  </div>`;

  const cards = prov.map((p) => {
    const vals = p.titik.map((t) => t.nilai).filter((v) => v != null);
    const yMax = skala === "bersama" ? maxBersama : Math.max(...vals, 1) * 1.15;
    const tot = p.perubahan_total_pct;
    return `<div class="biaya-card">
      <div class="biaya-card-head">
        <span class="biaya-card-title">${escapeHtml(p.provinsi)}</span>
        ${tot != null ? `<span class="biaya-card-total" title="${p.dari_tahun}→${p.ke_tahun}">${biayaPctBadge(Math.round(tot))} <small>${p.dari_tahun}→${p.ke_tahun}</small></span>` : ""}
      </div>
      ${biayaSparkSvg(p, yMax, { label: p.provinsi })}
      ${biayaStepBadges(p)}
    </div>`;
  }).join("");

  const gridHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-grid-3x3-gap"></i> Per Provinsi</div>
    <div class="laporan-chart-sub">Label = nilai (${escapeHtml(data.satuan)}); badge di bawah = perubahan antar tahun;
      <span class="biaya-pct naik">oranye</span> naik, <span class="biaya-pct turun">hijau</span> turun;
      * = n&lt;${data.ambang_n_tipis} ${unit} (indikatif); garis putus-putus = ada tahun tanpa data di antaranya.
      ${skala === "bersama" ? "Skala Y sama untuk semua panel (mulai 0)." : "Skala Y per panel — tinggi garis tidak bisa dibandingkan antarprovinsi."}</div>
    <div class="biaya-grid">${cards}</div>
  </div>`;

  const th = data.provinsi[0]?.titik.map((t) => `<th>${t.tahun}</th><th>n</th>`).join("") ?? "";
  const rows = prov.map((p) => `<tr><td>${escapeHtml(p.provinsi)}</td>${p.titik.map((t) =>
    `<td class="num">${biayaFmt(t.nilai)}${t.tipis ? "*" : ""}</td><td class="num dim">${t.n || ""}</td>`).join("")}
    <td class="num">${p.perubahan_total_pct != null ? `${p.perubahan_total_pct.toLocaleString("id-ID")}%` : "–"}</td></tr>`).join("");
  const tabelHtml = `<details class="biaya-tabel"><summary><i class="bi bi-table"></i> Tabel nilai</summary>
    <div class="biaya-tabel-wrap"><table><thead><tr><th>Provinsi</th>${th}<th>Perubahan</th></tr></thead>
    <tbody>${rows}</tbody></table></div></details>`;

  document.getElementById("biayaKonstruksiView").innerHTML =
    kpis + nasHtml + gridHtml + tabelHtml + `<p class="hint">${escapeHtml(data.catatan)}</p>`;
}

/* Tab "Acuan & Penilaian Usulan 2026" -- acuan Rp/km per provinsi (basis
   Kompetensi 2025-2026) + usulan 2026 yang Mahal/Murah, dari "Kerangka Berpikir
   Jalan" (docs/30092026/). Klik baris usulan -> buka detailnya (loadUsulanDetail). */
let biayaAcuanDimuat = false;

async function biayaAcuanLoad() {
  const view = document.getElementById("biayaAcuanView");
  view.innerHTML = `<div class="laporan-distribusi-empty"><i class="bi bi-hourglass-split"></i> Memuat...
    <div class="datatable-loading-bar"><span></span></div></div>`;
  const params = new URLSearchParams({
    kategori: document.getElementById("biayaAcuanKategori").value,
    eskalasi_pct: document.getElementById("biayaAcuanEskalasi").value || "0",
  });
  try {
    const res = await fetch(`/api/biaya-konstruksi/acuan?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat acuan biaya");
    biayaAcuanDimuat = true;
    biayaAcuanRender(data);
  } catch (err) {
    view.innerHTML = `<div class="laporan-distribusi-empty">${escapeHtml(err.message)}</div>`;
  }
}

function biayaKategoriBadge(k) {
  if (!k) return "";
  const cls = k === "Mahal" ? "naik" : k === "Murah" ? "turun" : "tetap";
  return `<span class="biaya-pct ${cls}">${escapeHtml(k)}</span>`;
}

function biayaAcuanRender(data) {
  const j = data.jumlah_per_kategori;
  const total = j.Mahal + j.Wajar + j.Murah;
  const pct = (n) => (total ? Math.round((n / total) * 100) : 0);
  const kpis = `<div class="laporan-kpi-row">
    ${laporanKpiTile("Acuan Nasional", `${biayaFmt(data.nasional)} Rp M/km`, `basis Kompetensi 2025–2026 · n = ${data.n_nasional.toLocaleString("id-ID")}${data.eskalasi_pct ? ` · +${data.eskalasi_pct}% eskalasi` : ""}`)}
    ${laporanKpiTile("Kenaikan Tahunan", data.cagr_peningkatan_pct != null ? `${data.cagr_peningkatan_pct.toLocaleString("id-ID")}%/th` : "–", "Peningkatan Jalan 2023→2026 (laju majemuk)")}
    ${laporanKpiTile("Usulan 2026 Mahal", `${j.Mahal.toLocaleString("id-ID")} (${pct(j.Mahal)}%)`, ">115% acuan provinsi → reviu RAB")}
    ${laporanKpiTile("Usulan 2026 Murah", `${j.Murah.toLocaleString("id-ID")} (${pct(j.Murah)}%)`, "<85% acuan provinsi → cek cakupan")}
  </div>`;

  const provHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-bar-chart"></i> Acuan Biaya per Provinsi</div>
    <div class="laporan-chart-sub">Rp miliar/km; label kanan = kelas terhadap rata-rata nasional (Mahal ≥115%, Murah ≤85%);
      provinsi dengan n&lt;5 memakai acuan nasional</div>
    ${laporanHBar(data.acuan_provinsi.map((a) => ({ ...a, nama: a.provinsi })), {
      valueKey: "acuan",
      maxLabelFn: (a) => `${a.provinsi}: ${biayaFmt(a.acuan)} Rp M/km · n = ${a.n} · dasar ${a.dasar}`,
      barLabelFn: (a) => `${biayaFmt(a.acuan)} · ${a.kelas_vs_nasional}${a.dasar !== "provinsi" ? " (nas.)" : ""}`,
    })}
  </div>`;

  const rows = data.usulan.slice(0, 500).map((u) => `<tr class="biaya-usulan-row" data-id="${u.id}" title="Buka detail usulan">
    <td>${escapeHtml(u.nama_ruas || "-")}<div class="hint">${escapeHtml(u.kabupaten_kota || "")} · ${escapeHtml(u.jenis_penanganan || "")}</div></td>
    <td>${escapeHtml(u.provinsi || "")}</td>
    <td class="num">${biayaFmt(u.panjang_km)}</td><td class="num">${biayaFmt(u.alokasi_m)}</td>
    <td class="num">${biayaFmt(u.biaya_per_km)}</td><td class="num">${biayaFmt(u.acuan)}</td>
    <td class="num">${u.rasio_pct}%</td><td>${biayaKategoriBadge(u.kategori)}</td>
    <td>${escapeHtml(u.tindak_lanjut || "")}</td></tr>`).join("");
  const listHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-list-check"></i> Usulan 2026 (${data.usulan.length.toLocaleString("id-ID")})</div>
    <div class="laporan-chart-sub">Diurutkan dari yang paling jauh dari acuan; menampilkan maks. 500 baris. Klik baris untuk membuka detail usulan.</div>
    <div class="biaya-tabel-wrap"><table class="biaya-usulan-table"><thead><tr>
      <th>Ruas</th><th>Provinsi</th><th>Panjang (km)</th><th>Alokasi (Rp M)</th><th>Rp M/km</th><th>Acuan</th><th>Rasio</th><th>Kategori</th><th>Tindak lanjut</th>
    </tr></thead><tbody>${rows}</tbody></table></div>
  </div>`;

  const view = document.getElementById("biayaAcuanView");
  view.innerHTML = kpis + provHtml + listHtml + `<p class="hint">${escapeHtml(data.catatan)}</p>`;
  view.querySelectorAll(".biaya-usulan-row").forEach((tr) => tr.addEventListener("click", () => {
    document.getElementById("biayaKonstruksiOverlay").hidden = true;
    loadUsulanDetail(Number(tr.dataset.id));
  }));
}

function biayaSetTab(tab) {
  document.querySelectorAll("[data-biaya-tab]").forEach((b) => b.classList.toggle("active", b.dataset.biayaTab === tab));
  document.getElementById("biayaTrenFilter").hidden = tab !== "tren";
  document.getElementById("biayaKonstruksiView").hidden = tab !== "tren";
  document.getElementById("biayaAcuanFilter").hidden = tab !== "acuan";
  document.getElementById("biayaAcuanView").hidden = tab !== "acuan";
  document.getElementById("biayaLolosView").hidden = tab !== "lolos";
  if (tab === "acuan" && !biayaAcuanDimuat) biayaAcuanLoad();
  if (tab === "lolos" && !biayaLolosDimuat) biayaLolosLoad();
}

/* Tab "Riwayat Lolos Kompetensi" -- frekuensi ruas lolos Alokasi Kompetensi
   2023-2026 (kerangka hal. 7 & 11), /api/usulan-riwayat/lolos-kompetensi. */
let biayaLolosDimuat = false;

async function biayaLolosLoad() {
  const view = document.getElementById("biayaLolosView");
  view.innerHTML = `<div class="laporan-distribusi-empty"><i class="bi bi-hourglass-split"></i> Memuat...
    <div class="datatable-loading-bar"><span></span></div></div>`;
  try {
    const res = await fetch("/api/usulan-riwayat/lolos-kompetensi");
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || "Gagal memuat data");
    biayaLolosDimuat = true;
    const fmt = (n) => n.toLocaleString("id-ID");
    const pct = (n) => `${Math.round((n / d.n_entitas) * 100)}%`;
    const dist = Object.entries(d.distribusi_tahun_lolos).map(([th, n]) => ({
      nama: th === "0" ? "Tak pernah" : `${th} tahun`, n,
    }));
    const kpis = `<div class="laporan-kpi-row">
      ${laporanKpiTile("Entitas Ruas Diusulkan", fmt(d.n_entitas), "2023–2026, ruas sama lintas tahun digabung")}
      ${laporanKpiTile("Tak Pernah Lolos", `${fmt(d.distribusi_tahun_lolos[0])} (${pct(d.distribusi_tahun_lolos[0])})`, "tanpa Alokasi Kompetensi di tahun mana pun")}
      ${laporanKpiTile("Diusulkan Berulang, Tetap Tak Lolos", `${fmt(d.n_berulang_tak_pernah_lolos)} / ${fmt(d.n_berulang)}`, "ruas diusulkan ≥2 tahun")}
      ${laporanKpiTile("Lolos 4 Tahun Berturut", fmt(d.ruas_selalu_lolos.length), "2023, 2024, 2025, dan 2026")}
    </div>`;
    const distHtml = `<div class="laporan-chart-block">
      <div class="laporan-chart-title"><i class="bi bi-bar-chart-steps"></i> Jumlah Tahun Ruas Lolos Alokasi Kompetensi</div>
      <div class="laporan-chart-sub">Jumlah entitas ruas menurut berapa tahun usulannya mendapat Alokasi Usulan (Kompetensi) &gt; 0</div>
      ${laporanHBar(dist, { valueKey: "n", maxLabelFn: (x) => `${x.nama}: ${fmt(x.n)} ruas`, barLabelFn: (x) => `${fmt(x.n)} (${pct(x.n)})` })}
    </div>`;
    const kabRows = d.kab_tak_pernah_lolos.map((k) => `<tr><td>${escapeHtml(k.kabupaten_kota || "")}</td>
      <td>${escapeHtml(k.provinsi || "")}</td><td class="num">${k.n_usulan}</td><td>${k.tahun_mengusul.join(", ")}</td></tr>`).join("");
    const kabHtml = `<div class="laporan-chart-block">
      <div class="laporan-chart-title"><i class="bi bi-x-octagon"></i> Kab/Kota yang Tidak Pernah Lolos (${d.kab_tak_pernah_lolos.length} dari ${fmt(d.n_kab_mengusul)})</div>
      <div class="laporan-chart-sub">Semua usulannya 2023–2026 tanpa Alokasi Kompetensi${d.n_usulan_tanpa_kab ? ` · ${d.n_usulan_tanpa_kab} usulan tanpa provinsi/kab di SITIA tidak dihitung` : ""}</div>
      <div class="biaya-tabel-wrap"><table class="biaya-usulan-table"><thead><tr><th>Kab/Kota</th><th>Provinsi</th><th>Usulan</th><th>Tahun mengusulkan</th></tr></thead>
      <tbody>${kabRows}</tbody></table></div></div>`;
    const ruasRows = d.ruas_selalu_lolos.map((r) => `<tr><td>${escapeHtml(r.nama_ruas || "")}<div class="hint">${escapeHtml(r.kode_ruas_per_tahun.join(" · "))}</div></td>
      <td>${escapeHtml(r.kabupaten_kota || "")}</td><td>${escapeHtml(r.provinsi || "")}</td><td>${escapeHtml(r.status_ruas || "")}</td>
      <td class="num">${biayaFmt(r.total_kompetensi_m)}</td></tr>`).join("");
    const ruasHtml = `<div class="laporan-chart-block">
      <div class="laporan-chart-title"><i class="bi bi-patch-check"></i> Ruas yang Lolos Alokasi Kompetensi Setiap Tahun</div>
      <div class="laporan-chart-sub">Diurutkan menurut total Alokasi Usulan (Kompetensi) 2023–2026 (Rp M). Kode ruas per tahun ditampilkan karena formatnya berganti tiap tahun.</div>
      <div class="biaya-tabel-wrap"><table class="biaya-usulan-table"><thead><tr><th>Ruas</th><th>Kab/Kota</th><th>Provinsi</th><th>Status</th><th>Total (Rp M)</th></tr></thead>
      <tbody>${ruasRows}</tbody></table></div></div>`;
    view.innerHTML = kpis + distHtml + kabHtml + ruasHtml + `<p class="hint">${escapeHtml(d.catatan)}</p>`;
  } catch (err) {
    view.innerHTML = `<div class="laporan-distribusi-empty">${escapeHtml(err.message)}</div>`;
  }
}

// Blok "Acuan Biaya" di panel detail usulan
async function loadBiayaAcuan(id) {
  const el = document.getElementById("usulanBiayaAcuan");
  if (!el) return;
  try {
    const res = await fetch(`/api/usulan-inpres/${id}/biaya-acuan`);
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || res.statusText);
    const head = `<div class="ijd-score-head"><span class="ijd-score-title"><i class="bi bi-rulers"></i> Biaya per km vs Acuan Provinsi</span>
      ${d.tersedia ? `<span class="ijd-score-total">${biayaKategoriBadge(d.kategori)} ${d.rasio_pct}% acuan</span>` : ""}</div>`;
    if (!d.tersedia) {
      el.innerHTML = head + `<p class="hint">${escapeHtml(d.alasan)}</p>`;
      return;
    }
    el.innerHTML = head + `<p class="biaya-acuan-line">Usulan <b>${biayaFmt(d.biaya_per_km)}</b> Rp M/km · acuan
      ${escapeHtml(d.provinsi || "")} <b>${biayaFmt(d.acuan)}</b> Rp M/km (${escapeHtml(d.dasar_acuan)})
      ${d.tindak_lanjut ? ` → <b>${escapeHtml(d.tindak_lanjut)}</b>` : ""}</p>
      <p class="hint ijd-score-note">${escapeHtml(d.catatan)}</p>`;
  } catch (err) {
    console.error(err);
    el.innerHTML = `<div class="adv-error">Gagal memuat acuan biaya.</div>`;
  }
}

function bindBiayaKonstruksi() {
  const overlay = document.getElementById("biayaKonstruksiOverlay");
  const tutup = () => (overlay.hidden = true);
  document.getElementById("btnBiayaKonstruksi").addEventListener("click", () => {
    overlay.hidden = false;
    if (!biayaKonstruksiData) biayaKonstruksiLoad();
  });
  document.querySelectorAll("[data-biaya-tab]").forEach((b) =>
    b.addEventListener("click", () => biayaSetTab(b.dataset.biayaTab)));
  document.getElementById("biayaAcuanKategori").addEventListener("change", biayaAcuanLoad);
  document.getElementById("biayaAcuanEskalasi").addEventListener("change", biayaAcuanLoad);
  document.getElementById("biayaKonstruksiClose").addEventListener("click", tutup);
  overlay.addEventListener("click", (e) => { if (e.target === overlay) tutup(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !overlay.hidden) tutup(); });
  document.getElementById("biayaSumber").addEventListener("change", () => {
    biayaSyncJenis();
    biayaKonstruksiLoad();
  });
  for (const id of ["biayaJenis", "biayaStatistik"]) {
    document.getElementById(id).addEventListener("change", biayaKonstruksiLoad);
  }
  biayaSyncJenis();
  for (const id of ["biayaSkala", "biayaUrut"]) {
    document.getElementById(id).addEventListener("change", biayaKonstruksiRender);
  }
}

document.addEventListener("DOMContentLoaded", bindBiayaKonstruksi);

/* --- Laporan Daerah Prioritas per Kabupaten/Kota (checklist Aspek A/B,
   docs/docs/laporan-validator.md) -- pola sama persis dgn ijdPreview di
   atas (view dulu sebelum export), bedanya wajib pilih provinsi dulu
   (laporan ini per-provinsi, tidak ada mode nasional). ------------------ */

const laporanPrioritas = {
  provinsi: "", offset: 0, limit: 50, total: 0, tab: "checklist",
  distribusi: null, dashboard: null, moda: "IJD",
};

// Mode Udara/Darat/Laut: tabel referensi lepas-IJD (docs/kajian_data_baru_docs_new.md)
// yang sudah diimpor ke DB, ditampilkan generik lewat /api/data/{table} --
// TIDAK terkait usulan_inpres/skoring IJD, murni referensi lokasi/data
// sektor. Mode "IJD" (default) tetap pakai alur checklist Aspek A/B yang
// sudah ada, tidak diubah.
const LAPORAN_MODA_TABLE = {
  Udara: "bps_data_bandara",
  Darat: "angkutan_perintis",
  Laut: "bps_kinerja_pelabuhan",
};

function laporanPrioritasOpen() {
  laporanPrioritas.provinsi = "";
  laporanPrioritas.offset = 0;
  laporanPrioritas.distribusi = null;
  laporanPrioritas.dashboard = null;
  laporanPrioritas.moda = "IJD";
  document.getElementById("laporanPrioritasModa").value = "IJD";
  document.getElementById("laporanPrioritasTabs").hidden = false;
  document.getElementById("laporanPrioritasProvinsiLabel").textContent = "Pilih provinsi...";
  document.getElementById("laporanPrioritasExport").disabled = true;
  document.getElementById("laporanPrioritasScroll").innerHTML =
    '<div class="datatable-loading">Pilih provinsi untuk melihat laporan.</div>';
  document.getElementById("laporanPrioritasTitle").textContent = "Laporan Daerah Prioritas";
  document.getElementById("laporanPrioritasMeta").textContent = "";
  document.getElementById("laporanDistribusiCharts").innerHTML =
    '<div class="laporan-distribusi-empty" id="laporanDistribusiEmpty">Pilih provinsi untuk melihat distribusi skor.</div>';
  document.getElementById("laporanPrioritasDashboardView").innerHTML =
    '<div class="laporan-distribusi-empty">Pilih provinsi untuk melihat dashboard.</div>';
  laporanPrioritasSwitchTab("checklist");
  document.getElementById("laporanPrioritasOverlay").hidden = false;
}

// Ganti moda: IJD kembali ke alur checklist/distribusi/dashboard biasa;
// Udara/Darat/Laut sembunyikan tab itu (tidak relevan, bukan skor IJD) dan
// langsung tampilkan tabel referensi nasional (tanpa perlu pilih provinsi
// dulu -- beda dari IJD yang wajib per-provinsi).
function laporanPrioritasModaChange(moda) {
  laporanPrioritas.moda = moda;
  laporanPrioritas.offset = 0;
  document.getElementById("laporanPrioritasTabs").hidden = moda !== "IJD";
  if (moda === "IJD") {
    laporanPrioritasSwitchTab(laporanPrioritas.tab); // pulihkan visibilitas checklist/distribusi/dashboard sesuai tab terakhir
    document.getElementById("laporanPrioritasTitle").textContent = "Laporan Daerah Prioritas";
    document.getElementById("laporanPrioritasExport").disabled = !laporanPrioritas.provinsi;
    if (laporanPrioritas.provinsi) laporanPrioritasFetchPage();
    else document.getElementById("laporanPrioritasScroll").innerHTML =
      '<div class="datatable-loading">Pilih provinsi untuk melihat laporan.</div>';
    return;
  }
  // Generik (Udara/Darat/Laut) selalu tampil di container checklist --
  // paksa terlihat & sembunyikan distribusi/dashboard, lepas dari tab
  // IJD terakhir yang aktif sebelum ganti moda.
  document.getElementById("laporanPrioritasChecklistView").hidden = false;
  document.getElementById("laporanPrioritasDistribusiView").hidden = true;
  document.getElementById("laporanPrioritasDashboardView").hidden = true;
  document.getElementById("laporanPrioritasTitle").textContent = `Lokasi Prioritas — ${moda}`;
  document.getElementById("laporanPrioritasExport").disabled = false;
  laporanPrioritasFetchPage();
}

function laporanPrioritasSwitchTab(tab) {
  laporanPrioritas.tab = tab;
  document.getElementById("laporanTabChecklist").classList.toggle("active", tab === "checklist");
  document.getElementById("laporanTabDistribusi").classList.toggle("active", tab === "distribusi");
  document.getElementById("laporanTabDashboard").classList.toggle("active", tab === "dashboard");
  document.getElementById("laporanPrioritasChecklistView").hidden = tab !== "checklist";
  document.getElementById("laporanPrioritasDistribusiView").hidden = tab !== "distribusi";
  document.getElementById("laporanPrioritasDashboardView").hidden = tab !== "dashboard";
  if (tab === "distribusi" && laporanPrioritas.provinsi && !laporanPrioritas.distribusi) {
    laporanPrioritasFetchDistribusi();
  }
  if (tab === "dashboard" && laporanPrioritas.provinsi && !laporanPrioritas.dashboard) {
    laporanPrioritasFetchDashboard();
  }
}

async function laporanPrioritasFetchDistribusi() {
  const view = document.getElementById("laporanDistribusiCharts");
  view.innerHTML = '<div class="laporan-distribusi-empty"><i class="bi bi-hourglass-split"></i> Memuat distribusi...</div>';
  try {
    // Lebar rentang selalu ikut input "Lebar Rentang" (default 2, bisa
    // diubah + tombol "Proses" utk reload) -- BUKAN dinamis otomatis dari
    // backend, sesuai permintaan user 21 Jul 2026 (kontrol manual lebih
    // diutamakan drpd auto-calc ceil(maks/6) yg tetap tersedia di backend
    // kalau param step diomit).
    const step = document.getElementById("laporanDistribusiStep").value || 2;
    const params = new URLSearchParams({ provinsi: laporanPrioritas.provinsi, step });
    const res = await fetch(`/api/laporan-daerah-prioritas/distribusi?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat distribusi skor");
    laporanPrioritas.distribusi = data;
    laporanPrioritasRenderDistribusi(data);
  } catch (err) {
    view.innerHTML = `<div class="laporan-distribusi-empty">${escapeHtml(err.message)}</div>`;
  }
}

// Histogram batang tunggal (1 hue) per rentang 2 poin -- jumlah checklist
// yang tercentang per kabupaten/kota (bukan skor IJD 0-100). Setiap "item"
// di sini = 1 induk kriteria dari docs/docs/laporan-validator.md (sub-item
// digabung, lihat _LAPORAN_GROUP_A/_B di app.py), maks 15 (Aspek A) / 12
// (Aspek B) poin -- skala dinamis dari data.maks_a/maks_b, bukan hardcode.
// Nama kabupaten/kota ditampilkan di daftar terpisah di bawah histogram
// (bukan disisipkan ke tiap kolom batang -- kolom tinggi tetap 160px
// beranchor-bawah, kalau nama diselipkan di situ untuk rentang berisi
// belasan kabupaten layoutnya akan meluap/rusak). Tiap rentang jadi satu
// baris "label (N): nama1, nama2, ...", rentang kosong dilewati.
function laporanChartBlock(title, sub, buckets, maks) {
  const nonZero = buckets.filter((b) => b.count > 0);
  const maxCount = Math.max(1, ...nonZero.map((b) => b.count));
  const bars = nonZero.map((b) => {
    const h = Math.round((b.count / maxCount) * 100);
    return `<div class="laporan-bar-col" title="${b.count} kabupaten/kota — skor ${b.label} dari ${maks}">
      <span class="laporan-bar-count">${b.count}</span>
      <div class="laporan-bar" style="height:${h}%"></div>
      <span class="laporan-bar-label">${escapeHtml(b.label)}</span>
    </div>`;
  }).join("");
  // Nama kabupaten KLIK-ABLE (drill-down ke kriteria yang match, lihat
  // laporanKabDrillDown) -- kode_kab dititip di data-attr, bukan cuma nama
  // (nama bisa ambigu/duplikat antar provinsi).
  const detailRows = buckets.filter((b) => b.count > 0).map((b) =>
    `<div class="laporan-bucket-row">
      <span class="laporan-bucket-label">Skor ${escapeHtml(b.label)} (${b.count} kab/kota)</span>
      <span class="laporan-bucket-names">${b.kabupaten.map((m) =>
        `<button type="button" class="laporan-kab-link" data-kode-kab="${m.kode_kab}">${escapeHtml(m.nama)}</button>`
      ).join(", ")}</span>
    </div>`).join("");
  return `<div class="laporan-chart-block">
    <div class="laporan-chart-title">${escapeHtml(title)}</div>
    <div class="laporan-chart-sub">${escapeHtml(sub)}</div>
    <div class="laporan-histogram">${bars}</div>
    <div class="laporan-bucket-detail">${detailRows}</div>
  </div>`;
}

function laporanPrioritasRenderDistribusi(data) {
  const view = document.getElementById("laporanDistribusiCharts");
  view.innerHTML =
    laporanChartBlock(
      "Aspek A — Prioritas dan Nilai Strategis",
      `Jumlah kabupaten/kota per rentang total kriteria tercentang (maks ${data.maks_a}), dari ${data.n_kabupaten} kabupaten/kota`,
      data.aspek_a, data.maks_a,
    ) +
    laporanChartBlock(
      "Aspek B — Daya Ungkit Ekonomi dan Kinerja Sektoral",
      `Jumlah kabupaten/kota per rentang total kriteria tercentang (maks ${data.maks_b}), dari ${data.n_kabupaten} kabupaten/kota`,
      data.aspek_b, data.maks_b,
    ) +
    `<div class="laporan-chart-block" id="laporanKabDrillDown" hidden></div>`;
}

// Drill-down: klik nama kabupaten di tab Distribusi Skor -> tampilkan
// kriteria checklist Aspek A/B mana saja yang match utk kabupaten itu
// (data sama dgn tab Checklist, tapi discoped ke 1 baris). Event delegation
// krn tombolnya di-render ulang tiap fetch (laporanPrioritasRenderDistribusi).
async function laporanKabDrillDown(kodeKab, nama) {
  const el = document.getElementById("laporanKabDrillDown");
  if (!el) return;
  el.hidden = false;
  el.innerHTML = `<div class="laporan-chart-title"><i class="bi bi-hourglass-split"></i> Memuat detail ${escapeHtml(nama)}...</div>`;
  el.scrollIntoView({ behavior: "smooth", block: "nearest" });
  try {
    const res = await fetch(`/api/laporan-daerah-prioritas/detail/${kodeKab}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat detail");
    // Aspek A tetap checklist ada/tidak ("cocok" boolean). Aspek B kini
    // skor 4-kelas (25/50/75/100) sejak 21 Jul 2026, bukan lagi ada/tidak
    // -- tampilkan Nilai-nya (badge berwarna sesuai besaran), item tanpa
    // data (nilai null) ditandai "Belum tersedia" abu-abu, BUKAN
    // disembunyikan (konsisten pola "belum tersedia bukan 0").
    const listA = (items) => items.filter((i) => i.cocok).map((i) =>
      `<div class="laporan-drilldown-item"><i class="bi bi-check-square-fill bool-true"></i> ${escapeHtml(i.label)}</div>`
    ).join("") || `<div class="hint">Tidak ada kriteria yang tercentang.</div>`;
    const listB = (items) => items.map((i) => {
      const badgeClass = i.nilai == null ? "usulan-badge-warn" : "usulan-badge-ok";
      const badgeText = i.nilai == null ? "Belum tersedia" : i.nilai;
      return `<div class="laporan-drilldown-item laporan-drilldown-item-skor">
        <span>${escapeHtml(i.label)}</span>
        <span class="usulan-badge ${badgeClass} ijd-badge">${badgeText}</span>
      </div>`;
    }).join("");
    el.innerHTML = `
      <div class="laporan-chart-title"><i class="bi bi-geo-alt-fill"></i> ${escapeHtml(data.nama)} — Kriteria yang Match</div>
      <div class="laporan-chart-2col">
        <div>
          <div class="laporan-chart-sub">Aspek A — Prioritas dan Nilai Strategis</div>
          ${listA(data.aspek_a)}
        </div>
        <div>
          <div class="laporan-chart-sub">Aspek B — Daya Ungkit Ekonomi dan Kinerja Sektoral (skor 4-kelas)</div>
          ${listB(data.aspek_b)}
        </div>
      </div>`;
  } catch (err) {
    el.innerHTML = `<div class="adv-error">${escapeHtml(String(err.message || err))}</div>`;
  }
}

/* --- Dashboard (tab ketiga): ringkasan siap-pakai utk pengambil kebijakan
   -- KPI, peringkat kabupaten/kota, komposisi kategori prioritas (donut),
   cakupan tiap kriteria (bar list), + perbandingan antar provinsi kalau
   scope-nya "Seluruh Indonesia". Semua dari 1 endpoint (sudah diagregasi
   di backend, JS di sini murni render). ------------------------------- */

async function laporanPrioritasFetchDashboard() {
  const view = document.getElementById("laporanPrioritasDashboardView");
  view.innerHTML = '<div class="laporan-distribusi-empty"><i class="bi bi-hourglass-split"></i> Memuat dashboard...</div>';
  try {
    const res = await fetch(`/api/laporan-daerah-prioritas/dashboard?provinsi=${laporanPrioritas.provinsi}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat dashboard");
    laporanPrioritas.dashboard = data;
    laporanPrioritasRenderDashboard(data);
  } catch (err) {
    view.innerHTML = `<div class="laporan-distribusi-empty">${escapeHtml(err.message)}</div>`;
  }
}

function laporanKpiTile(label, value, sub) {
  return `<div class="laporan-kpi-tile">
    <div class="laporan-kpi-value">${escapeHtml(String(value))}</div>
    <div class="laporan-kpi-label">${escapeHtml(label)}</div>
    ${sub ? `<div class="laporan-kpi-sub">${escapeHtml(sub)}</div>` : ""}
  </div>`;
}

// Bar list horizontal generik -- dipakai peringkat kabupaten/kota, cakupan
// kriteria, dan perbandingan provinsi (3 kebutuhan beda, 1 bentuk visual
// konsisten: magnitude tunggal per kategori, 1 hue, label langsung).
function laporanHBar(items, opts) {
  const { valueKey, maxLabelFn, barLabelFn } = opts;
  const maxVal = Math.max(1, ...items.map((it) => it[valueKey]));
  return `<div class="laporan-hbar-list">${items.map((it) => {
    const pct = Math.max(2, Math.round((it[valueKey] / maxVal) * 100));
    return `<div class="laporan-hbar-row" title="${escapeHtml(maxLabelFn(it))}">
      <span class="laporan-hbar-label">${escapeHtml(it.nama || it.label)}</span>
      <div class="laporan-hbar-track"><div class="laporan-hbar-fill" style="width:${pct}%"></div></div>
      <span class="laporan-hbar-value">${escapeHtml(barLabelFn(it))}</span>
    </div>`;
  }).join("")}</div>`;
}

const LAPORAN_KOMPOSISI_COLOR = {
  "Tinggi": "#4f7cff", "Sedang": "#7d9dff", "Rendah": "#b0c2ff", "Tidak ada data": "#4b5570",
};

function laporanDonut(komposisi, total) {
  let acc = 0;
  const stops = komposisi.filter((k) => k.count > 0).map((k) => {
    const start = (acc / total) * 100;
    acc += k.count;
    const end = (acc / total) * 100;
    return `${LAPORAN_KOMPOSISI_COLOR[k.label]} ${start}% ${end}%`;
  }).join(", ");
  const legend = komposisi.map((k) => `<div class="laporan-legend-row">
    <span class="laporan-legend-swatch" style="background:${LAPORAN_KOMPOSISI_COLOR[k.label]}"></span>
    <span class="laporan-legend-label">${escapeHtml(k.label)}</span>
    <span class="laporan-legend-value">${k.count} (${total ? Math.round(k.count / total * 100) : 0}%)</span>
  </div>`).join("");
  return `<div class="laporan-donut-wrap">
    <div class="laporan-donut" style="background:conic-gradient(${stops || "#4b5570 0% 100%"})">
      <div class="laporan-donut-hole"><span>${total}</span><small>kab/kota</small></div>
    </div>
    <div class="laporan-legend">${legend}</div>
  </div>`;
}

function laporanPrioritasRenderDashboard(data) {
  const view = document.getElementById("laporanPrioritasDashboardView");
  const kpis = `<div class="laporan-kpi-row">
    ${laporanKpiTile("Kabupaten/Kota", data.n_kabupaten.toLocaleString("id-ID"))}
    ${laporanKpiTile("Rata-rata Skor Gabungan", `${data.avg_total} / ${data.maks_total}`, `Aspek A ${data.avg_a}/${data.maks_a} · Aspek B ${data.avg_b}/${data.maks_b}`)}
    ${laporanKpiTile("Tanpa Data Sama Sekali", data.n_tanpa_data.toLocaleString("id-ID"), "skor 0 di kedua aspek")}
  </div>`;

  const top10Html = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-trophy"></i> Peringkat 10 Kabupaten/Kota — Skor Gabungan Tertinggi</div>
    <div class="laporan-chart-sub">Basis pertimbangan awal daerah prioritas pembangunan jalan (skor Aspek A + Aspek B, maks ${data.maks_total})</div>
    ${laporanHBar(data.top10, {
      valueKey: "total",
      maxLabelFn: (it) => `${it.nama}: total ${it.total} (A=${it.total_a}, B=${it.total_b})`,
      barLabelFn: (it) => `${it.total}`,
    })}
  </div>`;

  const komposisiHtml = `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-pie-chart"></i> Komposisi Kategori Prioritas</div>
    <div class="laporan-chart-sub">Pembagian kabupaten/kota berdasar skor gabungan (Tinggi &gt;${Math.round(data.maks_total * 0.5)}, Sedang &gt;${Math.round(data.maks_total * 0.25)}, Rendah &gt;0, dari total ${data.maks_total})</div>
    ${laporanDonut(data.komposisi, data.n_kabupaten)}
  </div>`;

  const cakupanHtml = `<div class="laporan-chart-block laporan-chart-2col">
    <div>
      <div class="laporan-chart-title"><i class="bi bi-bar-chart-steps"></i> Cakupan Kriteria — Aspek A</div>
      <div class="laporan-chart-sub">% kabupaten/kota yang tercentang tiap kriteria</div>
      ${laporanHBar(data.cakupan_a, {
        valueKey: "count",
        maxLabelFn: (it) => `${it.label}: ${it.count} kab/kota (${it.pct}%)`,
        barLabelFn: (it) => `${it.pct}%`,
      })}
    </div>
    <div>
      <div class="laporan-chart-title"><i class="bi bi-bar-chart-steps"></i> Cakupan Kriteria — Aspek B</div>
      <div class="laporan-chart-sub">% kabupaten/kota yang tercentang tiap kriteria</div>
      ${laporanHBar(data.cakupan_b, {
        valueKey: "count",
        maxLabelFn: (it) => `${it.label}: ${it.count} kab/kota (${it.pct}%)`,
        barLabelFn: (it) => `${it.pct}%`,
      })}
    </div>
  </div>`;

  const provinsiHtml = data.provinsi ? `<div class="laporan-chart-block">
    <div class="laporan-chart-title"><i class="bi bi-map"></i> Perbandingan Rata-rata Skor Antar Provinsi</div>
    <div class="laporan-chart-sub">Rata-rata skor gabungan per kabupaten/kota, diurutkan tertinggi — 10 provinsi teratas</div>
    ${laporanHBar(data.provinsi.slice(0, 10), {
      valueKey: "avg_total",
      maxLabelFn: (it) => `${it.nama}: rata-rata ${it.avg_total} dari ${it.n_kabupaten} kab/kota`,
      barLabelFn: (it) => `${it.avg_total}`,
    })}
  </div>` : "";

  view.innerHTML = kpis + top10Html + komposisiHtml + cakupanHtml + provinsiHtml;
}

async function laporanPrioritasFetchPage() {
  if (laporanPrioritas.moda !== "IJD") return laporanPrioritasFetchGeneric();
  if (!laporanPrioritas.provinsi) return;
  const scroll = document.getElementById("laporanPrioritasScroll");
  scroll.innerHTML = '<div class="datatable-loading"><i class="bi bi-hourglass-split"></i> Memuat laporan...</div>';
  try {
    const params = new URLSearchParams({
      provinsi: laporanPrioritas.provinsi,
      limit: laporanPrioritas.limit,
      offset: laporanPrioritas.offset,
    });
    const res = await fetch(`/api/laporan-daerah-prioritas/preview?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat laporan");
    laporanPrioritas.total = data.total;
    laporanPrioritasRender(data);
  } catch (err) {
    scroll.innerHTML = `<div class="datatable-loading">${escapeHtml(err.message)}</div>`;
  }
}

// Mode Udara/Darat/Laut: tabel generik dari /api/data/{table}, provinsi
// (kalau dipilih, bukan "Seluruh Indonesia"/kode 0) difilter ILIKE teks
// lewat provinsi_text -- tabel-tabel ini kolom provinsinya teks bebas
// SITIA-style, bukan kode BPS (lihat DATA_TABLE_TEXT_PROVINSI di app.py),
// jadi tidak bisa reuse param `provinsi` (int) yang dipakai mode IJD.
async function laporanPrioritasFetchGeneric() {
  const table = LAPORAN_MODA_TABLE[laporanPrioritas.moda];
  const scroll = document.getElementById("laporanPrioritasScroll");
  scroll.innerHTML = '<div class="datatable-loading"><i class="bi bi-hourglass-split"></i> Memuat data...</div>';
  try {
    const params = new URLSearchParams({ limit: laporanPrioritas.limit, offset: laporanPrioritas.offset });
    const provLabel = document.getElementById("laporanPrioritasProvinsiLabel").textContent;
    if (laporanPrioritas.provinsi && provLabel !== "Seluruh Indonesia") {
      params.set("provinsi_text", provLabel);
    }
    const res = await fetch(`/api/data/${table}?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal memuat data");
    laporanPrioritas.total = data.total;
    laporanPrioritasRenderGeneric(data);
  } catch (err) {
    scroll.innerHTML = `<div class="datatable-loading">${escapeHtml(err.message)}</div>`;
  }
}

function laporanPrioritasRenderGeneric(data) {
  document.getElementById("laporanPrioritasTitle").textContent = data.label;
  document.getElementById("laporanPrioritasMeta").textContent =
    `${data.total.toLocaleString("id-ID")} baris`;
  const head = data.columns.map((c) => `<th>${escapeHtml(c)}</th>`).join("");
  const body = data.rows.map((r) =>
    `<tr>${r.map((v) => `<td>${escapeHtml(v == null ? "" : String(v))}</td>`).join("")}</tr>`
  ).join("");
  document.getElementById("laporanPrioritasScroll").innerHTML =
    `<table class="datatable"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;

  const page = Math.floor(data.offset / data.limit) + 1;
  const pages = Math.max(1, Math.ceil(data.total / data.limit));
  document.getElementById("laporanPrioritasPageInfo").textContent = `Halaman ${page} dari ${pages.toLocaleString("id-ID")}`;
  document.getElementById("laporanPrioritasPrev").disabled = data.offset <= 0;
  document.getElementById("laporanPrioritasNext").disabled = data.offset + data.limit >= data.total;
}

function laporanPrioritasRender(data) {
  document.getElementById("laporanPrioritasTitle").textContent = data.label;
  document.getElementById("laporanPrioritasMeta").textContent =
    `${data.total.toLocaleString("id-ID")} kabupaten/kota`;

  // Baris grup di atas nama kolom -- identitas (Kode/Nama Kab) menyatu
  // visual dgn Aspek A (sama spt merge A1:Q1 di export xlsx), Aspek B
  // kolom sisanya, warna merah spt export supaya konsisten.
  const groupRow =
    `<th class="laporan-group-a" colspan="${2 + data.n_aspek_a}">Aspek Prioritas dan Nilai Strategis</th>` +
    `<th class="laporan-group-b" colspan="${data.n_aspek_b}">Aspek Daya Ungkit Ekonomi dan Kinerja Sektoral</th>`;
  const head = data.columns.map((c, i) =>
    `<th class="${i < 2 ? "laporan-id-col" : "laporan-check-col"}">${escapeHtml(c)}</th>`).join("");
  // Aspek A tetap checklist ada/tidak ("✓"/kosong). Aspek B (kolom mulai
  // 2+n_aspek_a) kini skor 4-kelas (25/50/75/100), bukan lagi ✓ -- tampilkan
  // angkanya sbg badge, "—" cuma utk yang genuinely belum tersedia (string
  // kosong dari backend). Sejak 21 Jul 2026.
  const aspekBStart = 2 + data.n_aspek_a;
  const cell = (v, i) => {
    if (i < 2) return `<td class="laporan-id-col">${escapeHtml(String(v ?? ""))}</td>`;
    if (i < aspekBStart) {
      return v === "✓"
        ? '<td class="laporan-check-col checkmark-cell"><i class="bi bi-check-square-fill bool-true"></i></td>'
        : '<td class="laporan-check-col null">—</td>';
    }
    return v === "" || v == null
      ? '<td class="laporan-check-col null">—</td>'
      : `<td class="laporan-check-col"><span class="usulan-badge usulan-badge-ok ijd-badge">${escapeHtml(String(v))}</span></td>`;
  };
  const body = data.rows.map((r) => `<tr>${r.map(cell).join("")}</tr>`).join("");
  document.getElementById("laporanPrioritasScroll").innerHTML =
    `<table class="datatable laporan-prioritas-table">
       <thead><tr>${groupRow}</tr><tr>${head}</tr></thead>
       <tbody>${body}</tbody>
     </table>`;

  const page = Math.floor(data.offset / data.limit) + 1;
  const pages = Math.max(1, Math.ceil(data.total / data.limit));
  document.getElementById("laporanPrioritasPageInfo").textContent = `Halaman ${page} dari ${pages.toLocaleString("id-ID")}`;
  document.getElementById("laporanPrioritasPrev").disabled = data.offset <= 0;
  document.getElementById("laporanPrioritasNext").disabled = data.offset + data.limit >= data.total;
}

function bindLaporanPrioritas() {
  document.getElementById("btnLaporanPrioritas").addEventListener("click", laporanPrioritasOpen);

  const overlay = document.getElementById("laporanPrioritasOverlay");
  document.getElementById("laporanPrioritasClose").addEventListener("click", () => (overlay.hidden = true));
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) overlay.hidden = true;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !overlay.hidden) overlay.hidden = true;
  });

  document.getElementById("laporanTabChecklist").addEventListener("click", () => laporanPrioritasSwitchTab("checklist"));
  document.getElementById("laporanTabDistribusi").addEventListener("click", () => laporanPrioritasSwitchTab("distribusi"));
  document.getElementById("laporanTabDashboard").addEventListener("click", () => laporanPrioritasSwitchTab("dashboard"));

  // Drill-down tab Distribusi Skor: tombol nama kabupaten di-render ulang
  // tiap fetch, jadi delegasikan listener-nya ke view (bukan bind per-tombol).
  document.getElementById("laporanPrioritasDistribusiView").addEventListener("click", (e) => {
    const btn = e.target.closest(".laporan-kab-link");
    if (btn) laporanKabDrillDown(btn.dataset.kodeKab, btn.textContent);
  });
  document.getElementById("laporanDistribusiProses").addEventListener("click", () => {
    if (laporanPrioritas.provinsi) laporanPrioritasFetchDistribusi();
  });
  document.getElementById("laporanDistribusiStep").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && laporanPrioritas.provinsi) laporanPrioritasFetchDistribusi();
  });

  bindMapLayerCombo(
    "laporanPrioritasProvinsiField", "laporanPrioritasProvinsiToggle",
    "laporanPrioritasProvinsiPanel", "laporanPrioritasProvinsiLabel",
    async () => {
      // kode_provinsi=0 -> "Seluruh Indonesia" (tanpa filter provinsi,
      // backend agregat ke ~514 kab/kota nasional sekaligus).
      const rows = [{ kode_provinsi: 0, provinsi: "Seluruh Indonesia" }, ...(await dataViewerGeoProvinces())];
      fillComboPanel("laporanPrioritasProvinsiPanel", "laporanPrioritasProvinsiLabel",
        rows, "kode_provinsi", (r) => r.provinsi, laporanPrioritas.provinsi);
    },
    async (value) => {
      laporanPrioritas.provinsi = value;
      laporanPrioritas.offset = 0;
      laporanPrioritas.distribusi = null;
      laporanPrioritas.dashboard = null;
      document.getElementById("laporanPrioritasExport").disabled = false;
      laporanPrioritasFetchPage();
      if (laporanPrioritas.tab === "distribusi") laporanPrioritasFetchDistribusi();
      if (laporanPrioritas.tab === "dashboard") laporanPrioritasFetchDashboard();
    },
  );

  document.getElementById("laporanPrioritasPrev").addEventListener("click", () => {
    laporanPrioritas.offset = Math.max(0, laporanPrioritas.offset - laporanPrioritas.limit);
    laporanPrioritasFetchPage();
  });
  document.getElementById("laporanPrioritasNext").addEventListener("click", () => {
    if (laporanPrioritas.offset + laporanPrioritas.limit < laporanPrioritas.total) {
      laporanPrioritas.offset += laporanPrioritas.limit;
      laporanPrioritasFetchPage();
    }
  });
  document.getElementById("laporanPrioritasPageSize").addEventListener("change", (e) => {
    laporanPrioritas.limit = parseInt(e.target.value, 10);
    laporanPrioritas.offset = 0;
    laporanPrioritasFetchPage();
  });
  document.getElementById("laporanPrioritasExport").addEventListener("click", () => {
    if (laporanPrioritas.moda !== "IJD") {
      const table = LAPORAN_MODA_TABLE[laporanPrioritas.moda];
      const provLabel = document.getElementById("laporanPrioritasProvinsiLabel").textContent;
      const params = new URLSearchParams();
      if (laporanPrioritas.provinsi && provLabel !== "Seluruh Indonesia") params.set("provinsi_text", provLabel);
      window.location.href = `/api/data/${table}/export/xlsx?${params}`;
      return;
    }
    if (!laporanPrioritas.provinsi) return;
    window.location.href = `/api/laporan-daerah-prioritas/export/xlsx?provinsi=${laporanPrioritas.provinsi}`;
  });

  document.getElementById("laporanPrioritasModa").addEventListener("change", (e) => {
    laporanPrioritasModaChange(e.target.value);
  });
}

document.addEventListener("DOMContentLoaded", bindLaporanPrioritas);

function bindUsulanBrowse() {
  loadUsulanProvinsiOptions();
  loadUsulanKabupatenOptions("");
  loadUsulanBrowseList(true);
  bindUsulanProvinsiCombo();
  bindUsulanMultiBar();
  bindUsulanImportExport();

  let searchTimer = null;
  document.getElementById("usulanSearchInput").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.usulanBrowse.q = e.target.value.trim();
      if (state.usulanBrowse.moda === "IJD") loadUsulanBrowseList(true);
      else loadUsulanModaList(true);
    }, 400);
  });

  document.getElementById("btnUsulanLoadMore").addEventListener("click", () => {
    if (state.usulanBrowse.moda === "IJD") loadUsulanBrowseList(false);
    else loadUsulanModaList(false);
  });

  document.getElementById("usulanModa").addEventListener("change", (e) => usulanModaChange(e.target.value));
  document.getElementById("btnUsulanModaExport").addEventListener("click", () => {
    const table = LAPORAN_MODA_TABLE[state.usulanBrowse.moda];
    const params = new URLSearchParams();
    if (state.usulanBrowse.provinsi) params.set("provinsi_text", state.usulanBrowse.provinsi);
    window.location.href = `/api/data/${table}/export/xlsx?${params}`;
  });
}
