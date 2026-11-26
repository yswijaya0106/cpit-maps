/* The Next - SiJalan — tool peta gaya ArcGIS: identify, select, ukur jarak/luas, legend layer overlay */

const MEASURE_LINE_COLOR = "#ffb648";

function bindMapToolsToolbar() {
  document.querySelectorAll(".maptool-btn[data-tool]").forEach((btn) => {
    btn.addEventListener("click", () => setMapTool(state.mapTool === btn.dataset.tool ? null : btn.dataset.tool));
  });

  document.getElementById("btnMapLegend").addEventListener("click", () => {
    const panel = document.getElementById("mapLegend");
    panel.hidden = !panel.hidden;
  });
  document.getElementById("mapLegendClose").addEventListener("click", () => {
    document.getElementById("mapLegend").hidden = true;
  });
  document.getElementById("mapLegendClearAll").addEventListener("click", () => {
    if (typeof chatLayerTampil === "function") chatLayerTampil().forEach(([id]) => chatSembunyikanLayer(id));
    clearActiveMapLayers();
  });
  document.getElementById("mapLegendList").addEventListener("click", (e) => {
    const btn = e.target.closest(".map-legend-item-remove");
    if (!btn) return;
    if (btn.dataset.chatId) chatSembunyikanLayer(btn.dataset.chatId);
    else hideMapLayer(btn.dataset.key);
  });

  document.getElementById("btnMeasureFinish").addEventListener("click", finishMeasure);
  document.getElementById("btnMeasureClear").addEventListener("click", clearMeasure);
  document.getElementById("mapSelectionClear").addEventListener("click", clearSelection);

  updateMapLegend();
}

function setMapTool(tool) {
  if (state.mapTool && state.mapTool.startsWith("measure")) clearMeasure();
  if (state.mapTool === "select" && tool !== "select") clearSelection();
  if (state.mapTool === "identify" && tool !== "identify") {
    clearIdentifyHighlight();
    hideIdentifyPanel();
  }
  state.mapTool = tool;

  document.querySelectorAll(".maptool-btn[data-tool]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tool === tool);
  });
  state.map.setOptions({ draggableCursor: tool ? "crosshair" : null });

  document.getElementById("mapMeasureResult").hidden = tool !== "measure-distance" && tool !== "measure-area";
  if (tool !== "measure-distance" && tool !== "measure-area") setMeasureText("");

  const hints = {
    "add-point": "Klik peta (termasuk di atas layer overlay) untuk mengisi Origin/Tujuan/Waypoint",
    select: "Klik fitur untuk memilih, Shift+klik untuk memilih lebih dari satu",
    "measure-distance": "Klik titik-titik di peta untuk mengukur jarak, lalu klik \"Selesai\"",
    "measure-area": "Klik titik-titik di peta untuk mengukur luas area, lalu klik \"Selesai\"",
  };
  setStatus(tool ? (hints[tool] || "") : "");
}

/* ---------- Identify (klik fitur layer overlay -> tampilkan atribut) ---------- */

function onFeatureClick(layerName, feature, latLng) {
  if (state.mapTool === "identify") {
    if (state.identifyHighlight?.layer === layerName && state.identifyHighlight?.feature === feature) {
      clearIdentifyHighlight();
      hideIdentifyPanel();
      return;
    }
    showIdentifyInfo(layerName, feature, latLng);
  } else if (state.mapTool === "select") {
    toggleFeatureSelection(layerName, feature);
  }
}

const IDENTIFY_HIGHLIGHT_STYLE = { strokeColor: "#22d3a5", strokeWeight: 4, strokeOpacity: 1, fillOpacity: 0.5, zIndex: 100 };

// Ikon pin (bentuk "location_on" Material) untuk fitur TITIK yang sedang dipilih:
// lingkaran kecil bawaan layer (scale 4) nyaris tidak terbedakan dari titik
// lain, sedangkan strokeColor/strokeWeight di atas tidak berpengaruh pada
// titik. Dibangun lewat fungsi (bukan konstanta) karena google.maps.Point baru
// ada setelah Maps SDK termuat. Poligon/garis mengabaikan properti `icon`.
const PIN_PATH = "M12 2C8.13 2 5 5.13 5 9c0 5.25 7 13 7 13s7-7.75 7-13c0-3.87-3.13-7-7-7zm0 9.5c-1.38 0-2.5-1.12-2.5-2.5s1.12-2.5 2.5-2.5 2.5 1.12 2.5 2.5-1.12 2.5-2.5 2.5z";

function identifyHighlightStyle(color = "#ef1c1c") {
  return {
    ...IDENTIFY_HIGHLIGHT_STYLE,
    zIndex: 1000,
    icon: {
      path: PIN_PATH, fillColor: color, fillOpacity: 1,
      strokeColor: "#ffffff", strokeWeight: 1.5,
      scale: 1.9, anchor: new google.maps.Point(12, 22),
    },
  };
}

// Beberapa sumber (mis. KML KAI) menyimpan deskripsi sebagai satu string
// dengan literal "<br>" sebagai pemisah baris -- escape dulu isinya lalu
// ganti pemisah itu jadi <br> sungguhan, supaya tidak tampil sebagai teks
// mentah "&lt;br&gt;" di popup identify.
function formatIdentifyValue(raw) {
  return raw
    .split(/<br\s*\/?>/i)
    .map((part) => escapeHtml(part.trim()))
    .filter((part) => part !== "")
    .join("<br>");
}

/* Kelompokkan atribut popup -> [[judul|null, [[kunci, nilai]...], prefixDibuang]].
   attrs JSONB tersimpan terurut panjang kunci (bukan urutan asli), jadi atribut analisis
   subklaster (build_analisis_klaster_subklaster.py / _infrastruktur.py) tampil acak tanpa ini.
   Layer lain: hanya "Terdekat - ..." yang dipisah, sisanya urutan apa adanya. */
const IDENTIFY_BAGIAN_SUBKLASTER = [
  ["Bandara terdekat", /Bandara/], ["Pelabuhan terdekat", /Pelabuhan/],
  ["Koridor IJD terdekat", /Koridor/], ["Jalan terdekat", /Jalan/],
];
const IDENTIFY_URUT_UMUM = ["Klaster", "Subklaster", "Keterangan AOI", "Luas (ha)"];

function identifyBagian(attrs, subklaster) {
  const terdekat = attrs.filter(([k]) => k.startsWith("Terdekat - "));
  let sisa = attrs.filter(([k]) => !k.startsWith("Terdekat - "));
  const bagian = [];
  if (subklaster) {
    // nama dulu, lalu kelas/hierarki, jarak, rute, kondisi; catatan terakhir
    const peringkat = (k) => (/^(Bandara|Pelabuhan|Koridor IJD|Ruas Jalan) Terdekat$/.test(k) ? 0
      : /^(Kelas|Hierarki|Klasifikasi|Jaringan)/.test(k) ? 1 : /^Jarak/.test(k) ? 2 : /^Rute/.test(k) ? 3
      : /^Kondisi/.test(k) ? 4 : /^Catatan/.test(k) ? 9 : 5);
    const kelompok = IDENTIFY_BAGIAN_SUBKLASTER.map(([judul, re]) => {
      const isi = sisa.filter(([k]) => re.test(k));
      sisa = sisa.filter(([k]) => !re.test(k));
      return [judul, isi.sort((a, b) => peringkat(a[0]) - peringkat(b[0])), ""];
    });
    const urut = (k) => { const i = IDENTIFY_URUT_UMUM.indexOf(k); return i < 0 ? (k === "Catatan Jarak" ? 99 : 50) : i; };
    bagian.push([null, sisa.sort((a, b) => urut(a[0]) - urut(b[0])), ""], ...kelompok);
  } else {
    bagian.push([null, sisa, ""]);
  }
  bagian.push(["Infrastruktur terdekat (garis lurus)", terdekat, "Terdekat - "]);
  return bagian.filter(([, list]) => list.length);
}

function showIdentifyInfo(layerName, feature, latLng) {
  clearIdentifyHighlight();
  state.mapLayers.active[layerName]?.overrideStyle(feature, identifyHighlightStyle());
  state.identifyHighlight = { layer: layerName, feature };

  const attrs = [];
  feature.forEachProperty((value, key) => {
    if (value === null || value === undefined || value === "") return;
    if (String(key).startsWith("_")) return; // atribut teknis (legenda/filter), bukan utk ditampilkan
    attrs.push([String(key), String(value)]);
  });
  const baris = (list, strip = "") => list.map(([k, v]) =>
    `<tr><th>${escapeHtml(strip && k.startsWith(strip) ? k.slice(strip.length) : k)}</th><td>${formatIdentifyValue(v)}</td></tr>`).join("");
  const body = attrs.length
    ? identifyBagian(attrs, feature.getProperty("Subklaster") != null)
        .map(([judul, list, strip]) => (judul ? `<div class="identify-subhead">${escapeHtml(judul)}</div>` : "")
          + `<table class="identify-table">${baris(list, strip)}</table>`).join("")
    : `<div class="hint">Fitur ini tidak memiliki atribut</div>`;

  // Konten dibangun sebagai DOM node (bukan string) supaya select join tabel
  // di bawah bisa langsung diberi event listener.
  const container = document.createElement("div");
  container.className = "identify-info";
  container.innerHTML = body;
  const kodeKec = feature.getProperty("KODE_KECAMATAN");
  if (kodeKec) attachKecamatanJoin(container, kodeKec);
  // Kantor SAR punya nama_kantor langsung; Pos SAR simpan nama kantor
  // induknya di "Nama Kantor SAR" (lihat scripts/import_basarnas_to_postgis.py)
  // -- keduanya di-join ke tabel referensi BASARNAS yang sama.
  const namaKantorSar = feature.getProperty("nama_kantor") || feature.getProperty("Nama Kantor SAR");
  if (namaKantorSar) {
    attachKantorSarWilayah(container, namaKantorSar, !feature.getProperty("nama_kantor"));
    attachKantorSarJoin(container, namaKantorSar);
  }
  const kodeUptBpsdm = feature.getProperty("Kode UPT BPSDMP");
  if (kodeUptBpsdm) attachBpsdmJoin(container, kodeUptBpsdm);
  const idRipn = feature.getProperty("ID Pelabuhan RIPN");
  if (idRipn && feature.getProperty("Kode Pelabuhan")) {
    attachTabelJoin(container,
      (tabel) => `/api/pelabuhan-ripn/data?id_ripn=${encodeURIComponent(idRipn)}${tabel}`,
      "Tidak ada baris di tabel ini untuk pelabuhan ini.");
  }
  if (layerName.startsWith("BATAS PROVINSI::")) {
    const namaProvinsi = feature.getProperty("PROVINSI");
    if (namaProvinsi) attachLakaLantasJoin(container, namaProvinsi);
  }
  // Layer "Bandara Kemenhub" (native, titik = baris bandara_kemenhub
  // sendiri) punya "Bandara ID" persis -- exact match, GET
  // /api/bandara-kemenhub/{id}. Layer "Bandara"/"Bandara(1)" (SHP RBI lama,
  // titik terpisah tanpa ID ini) fallback ke padanan nama best-effort,
  // GET /api/maps/bandara-kemenhub-by-nama.
  if (mapLayerRawName(layerName).startsWith("Bandara")) {
    const bandaraId = feature.getProperty("Bandara ID");
    const namaBandara = feature.getProperty("Name");
    if (bandaraId != null) {
      attachBandaraKemenhubJoin(container, `/api/bandara-kemenhub/${encodeURIComponent(bandaraId)}`);
    } else if (namaBandara) {
      attachBandaraKemenhubJoin(container, `/api/maps/bandara-kemenhub-by-nama?nama=${encodeURIComponent(namaBandara)}`);
    }
  }
  // Layer "SUBKLASTER"/"SUBKLASTER DETAIL - *" (bucket KLASTER SUBKLASTER,
  // scripts/build_analisis_klaster_subklaster.py): poligon punya atribut
  // Bandara/Pelabuhan/Jalan terdekat sekaligus koordinat tersembunyi utk
  // digambar di peta (titik + garis rute lurus).
  if (feature.getProperty("Klaster") && feature.getProperty("_bandara_lat") != null) {
    attachSubklasterAnalisis(container, feature);
  }

  openIdentifyPanel(mapLayerDisplayLabel(layerName), container);
}

/* Panel identify mengambang (pengganti google.maps.InfoWindow, 24 Sep 2026):
   InfoWindow menempel di titik klik dan tidak bisa digeser, jadi menutupi
   fitur/poligon yang sedang diidentifikasi (mis. wilayah tanggung jawab SAR).
   Panel ini digeser lewat headernya, bisa diciutkan, dan posisinya diingat
   selama halaman terbuka. Isi (`container`) & gayanya sama seperti popup lama. */
function getIdentifyPanel() {
  let panel = document.getElementById("identifyPanel");
  if (panel) return panel;
  panel = document.createElement("div");
  panel.id = "identifyPanel";
  panel.className = "identify-panel";
  panel.hidden = true;
  panel.innerHTML = `
    <div class="identify-panel-head" title="Geser untuk memindahkan panel">
      <i class="bi bi-grip-vertical"></i>
      <span class="identify-panel-title"></span>
      <button type="button" class="identify-panel-btn" data-act="collapse" title="Ciutkan / bentangkan"><i class="bi bi-dash-lg"></i></button>
      <button type="button" class="identify-panel-btn" data-act="close" title="Tutup"><i class="bi bi-x-lg"></i></button>
    </div>
    <div class="identify-panel-body"></div>`;
  const area = document.querySelector(".map-area");
  area.appendChild(panel);

  const head = panel.querySelector(".identify-panel-head");
  let drag = null;
  head.addEventListener("pointerdown", (e) => {
    if (e.target.closest("button")) return;
    const r = panel.getBoundingClientRect();
    drag = { dx: e.clientX - r.left, dy: e.clientY - r.top };
    head.setPointerCapture(e.pointerId);
    head.classList.add("dragging");
  });
  head.addEventListener("pointermove", (e) => {
    if (!drag) return;
    const a = area.getBoundingClientRect();
    const w = panel.offsetWidth;
    // header harus tetap terjangkau: sisakan minimal 80px di dalam area peta
    const left = Math.min(Math.max(e.clientX - drag.dx - a.left, 80 - w), a.width - 80);
    const top = Math.min(Math.max(e.clientY - drag.dy - a.top, 0), a.height - 40);
    panel.style.left = `${left}px`;
    panel.style.top = `${top}px`;
  });
  const endDrag = () => { drag = null; head.classList.remove("dragging"); };
  head.addEventListener("pointerup", endDrag);
  head.addEventListener("pointercancel", endDrag);

  panel.querySelector('[data-act="collapse"]').addEventListener("click", () => {
    panel.classList.toggle("collapsed");
  });
  panel.querySelector('[data-act="close"]').addEventListener("click", () => {
    hideIdentifyPanel();
    clearIdentifyHighlight();
  });
  return panel;
}

function openIdentifyPanel(title, contentEl) {
  const panel = getIdentifyPanel();
  panel.querySelector(".identify-panel-title").textContent = title;
  const body = panel.querySelector(".identify-panel-body");
  body.replaceChildren(contentEl);
  panel.classList.remove("collapsed");
  panel.hidden = false;
}

function hideIdentifyPanel() {
  const panel = document.getElementById("identifyPanel");
  if (panel) panel.hidden = true;
}

/* Join atribut poligon kecamatan ke tabel database — pengguna memilih tabel
   yang mau dilihat lewat dropdown di popup identify. */
function attachKecamatanJoin(container, kodeKec) {
  const wrap = document.createElement("div");
  wrap.className = "identify-join";
  wrap.innerHTML = `
    <div class="identify-join-head">
      <i class="bi bi-table"></i> Data database:
      <select class="identify-join-select"></select>
    </div>
    <div class="identify-join-body hint">Memuat...</div>`;
  container.appendChild(wrap);
  const sel = wrap.querySelector("select");
  const bodyEl = wrap.querySelector(".identify-join-body");

  const load = async () => {
    bodyEl.className = "identify-join-body hint";
    bodyEl.textContent = "Memuat...";
    try {
      const tabel = sel.value ? `?tabel=${encodeURIComponent(sel.value)}` : "";
      const res = await fetch(`/api/kecamatan/${kodeKec}/data${tabel}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Gagal memuat");
      if (!sel.options.length) {
        data.tabel_tersedia.forEach((t) => {
          const opt = document.createElement("option");
          opt.value = t.tabel;
          opt.textContent = t.label;
          opt.selected = t.tabel === data.tabel;
          sel.appendChild(opt);
        });
      }
      bodyEl.className = "identify-join-body";
      if (!data.rows.length) {
        bodyEl.innerHTML = `<div class="hint">Tidak ada baris di tabel ini untuk kecamatan tsb.</div>`;
        return;
      }
      const boolCols = data.columns.map(isBoolDbCol);
      const joinCell = (v, j) =>
        boolCols[j] && (v === 0 || v === 1 || v === true || v === false) ? boolCellHtml(v) : escapeHtml(String(v ?? "—"));
      if (data.rows.length === 1) {
        // satu baris -> tampilkan tegak (kolom: nilai) biar muat di popup
        bodyEl.innerHTML = `<table class="identify-table">${data.columns.map((c, i) =>
          `<tr><th>${escapeHtml(c)}</th><td>${joinCell(data.rows[0][i], i)}</td></tr>`
        ).join("")}</table>`;
      } else {
        bodyEl.innerHTML = `<div class="identify-join-scroll"><table class="identify-table identify-join-table">
          <thead><tr>${data.columns.map((c) => `<th>${escapeHtml(c)}</th>`).join("")}</tr></thead>
          <tbody>${data.rows.map((r) =>
            `<tr>${r.map((v, j) => `<td>${joinCell(v, j)}</td>`).join("")}</tr>`
          ).join("")}</tbody></table></div>
          <div class="hint">${data.rows.length} baris</div>`;
      }
    } catch (err) {
      bodyEl.className = "identify-join-body hint";
      bodyEl.textContent = String(err.message || err);
    }
  };
  sel.addEventListener("change", load);
  load();
}

/* Join titik Kantor SAR/Pos SAR (BASARNAS) ke tabel referensi ALUT/Rescuer-
   Potensi/Ops SAR -- pola sama dengan attachKecamatanJoin, tapi kuncinya
   nama kota (best-effort text match, lihat _kantor_sar_kota di app.py),
   bukan kode angka. TIDAK terkait usulan_inpres/IJD. */
function attachKantorSarJoin(container, namaKantor) {
  attachTabelJoin(container,
    (tabel) => `/api/kantor-sar/data?nama_kantor=${encodeURIComponent(namaKantor)}${tabel}`,
    "Tidak ada baris di tabel ini untuk kantor SAR ini.");
}

/* Join titik UPT BPSDM Perhubungan ke tabel bpsdm_* (kunci kode_upt exact,
   lihat BPSDM_JOIN_TABLES di app.py). */
function attachBpsdmJoin(container, kodeUpt) {
  attachTabelJoin(container,
    (tabel) => `/api/bpsdm/data?kode_upt=${encodeURIComponent(kodeUpt)}${tabel}`,
    "Tidak ada baris di tabel ini untuk UPT ini.");
}

/* Dropdown "Data database" generik di popup identify: urlFor(tabelParam)
   -> URL endpoint yang membalas {tabel, tabel_tersedia, columns, rows}. */
function attachTabelJoin(container, urlFor, pesanKosong) {
  const wrap = document.createElement("div");
  wrap.className = "identify-join";
  wrap.innerHTML = `
    <div class="identify-join-head">
      <i class="bi bi-table"></i> Data database:
      <select class="identify-join-select"></select>
    </div>
    <div class="identify-join-body hint">Memuat...</div>`;
  container.appendChild(wrap);
  const sel = wrap.querySelector("select");
  const bodyEl = wrap.querySelector(".identify-join-body");

  const load = async () => {
    bodyEl.className = "identify-join-body hint";
    bodyEl.textContent = "Memuat...";
    try {
      const tabel = sel.value ? `&tabel=${encodeURIComponent(sel.value)}` : "";
      const res = await fetch(urlFor(tabel));
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Gagal memuat");
      if (!sel.options.length) {
        data.tabel_tersedia.forEach((t) => {
          const opt = document.createElement("option");
          opt.value = t.tabel;
          opt.textContent = t.label;
          opt.selected = t.tabel === data.tabel;
          sel.appendChild(opt);
        });
      }
      bodyEl.className = "identify-join-body";
      if (!data.rows.length) {
        bodyEl.innerHTML = `<div class="hint">${escapeHtml(pesanKosong)}</div>`;
        return;
      }
      const boolCols = data.columns.map(isBoolDbCol);
      const joinCell = (v, j) =>
        boolCols[j] && (v === 0 || v === 1 || v === true || v === false) ? boolCellHtml(v) : escapeHtml(String(v ?? "—"));
      bodyEl.innerHTML = `<div class="identify-join-scroll"><table class="identify-table identify-join-table">
        <thead><tr>${data.columns.map((c) => `<th>${escapeHtml(c)}</th>`).join("")}</tr></thead>
        <tbody>${data.rows.map((r) =>
          `<tr>${r.map((v, j) => `<td>${joinCell(v, j)}</td>`).join("")}</tr>`
        ).join("")}</tbody></table></div>
        <div class="hint">${data.rows.length} baris</div>`;
    } catch (err) {
      bodyEl.className = "identify-join-body hint";
      bodyEl.textContent = String(err.message || err);
    }
  };
  sel.addEventListener("change", load);
  load();
}

/* Wilayah tanggung jawab SAR: klik titik Kantor SAR/Pos SAR (mode Identify)
   -> poligon wilayah kerja kantornya digambar di layer Data khusus, terpisah
   dari overlay "Wilayah Tanggung Jawab SAR" di panel layer (yang memuat 43
   poligon sekaligus, ~22 MB). Dibersihkan lewat clearIdentifyHighlight.
   Kantor Pos SAR memakai wilayah kantor induknya. */
let kantorSarWilayahData = null;
let kantorSarWilayahToken = 0;

/* ---------- Analisis Klaster/Subklaster: titik bandara/pelabuhan terdekat + garis rute lurus ---------- */

let subklasterAnalisisOverlay = null;
let subklasterAnalisisToken = 0;
// Poligon "SUBKLASTER DETAIL - *" tidak membawa array berat (rute OSRM, semua
// bandara/pelabuhan pulau) -- terlalu besar disalin ke 10 ribu poligon, lihat
// KUNCI_BERAT_DETAIL di scripts/build_analisis_klaster_subklaster.py. Diambil
// sekali dari poligon induknya di layer SUBKLASTER (32 poligon).
let subklasterIndukPromise = null;

function subklasterIndukProps(klaster, subklaster) {
  if (!subklasterIndukPromise) {
    subklasterIndukPromise = fetchMapLayerGeojson(KLASTER_BUCKET, "", "SUBKLASTER", 2)
      .then((fc) => new Map((fc.features || []).map((f) => [`${f.properties.Klaster}|${f.properties.Subklaster}`, f.properties])))
      .catch((e) => { subklasterIndukPromise = null; throw e; });
  }
  return subklasterIndukPromise.then((m) => m.get(`${klaster}|${subklaster}`) || null);
}

function clearSubklasterAnalisis() {
  subklasterAnalisisToken++;
  if (subklasterAnalisisOverlay) {
    subklasterAnalisisOverlay.forEach((o) => o.setMap(null));
    subklasterAnalisisOverlay = null;
  }
}

function attachSubklasterAnalisis(container, feature) {
  clearSubklasterAnalisis();
  const token = subklasterAnalisisToken;
  const lengkap = feature.getProperty("_semua_bandara") != null;
  const gambar = (berat) => {
    if (token !== subklasterAnalisisToken) return; // popup sudah ditutup / poligon lain diklik
    const prop = (k) => (berat && k in berat ? berat[k] : feature.getProperty(k));
    subklasterAnalisisOverlay = gambarSubklasterAnalisis(prop);
  };
  if (lengkap) {
    gambar(null);
  } else {
    subklasterIndukProps(feature.getProperty("Klaster"), feature.getProperty("Subklaster"))
      .then((induk) => gambar(induk))
      .catch(() => gambar(null)); // tetap gambar titik terdekat + garis lurus
  }

  const wrap = document.createElement("div");
  wrap.className = "identify-join";
  wrap.innerHTML = `
    <div class="identify-join-head"><i class="bi bi-signpost-split"></i> Analisis konektivitas</div>
    <div class="identify-join-body hint">
      Titik besar berlabel = bandara (biru), pelabuhan (hijau tua), dan koridor IJD (oranye)
      TERDEKAT — garis utuh di antaranya adalah rute jalan sungguhan (OSRM/OpenStreetMap, arah
      berkendara); garis putus-putus dipakai hanya kalau OSRM tidak menemukan rute jalan (garis
      lurus, perkiraan). Titik-titik kecil biru muda/hijau muda = SEMUA bandara/pelabuhan lain di
      pulau Papua (arahkan kursor utk nama & jaraknya). Titik sedang + garis putus-putus tipis =
      infrastruktur logistik/pendukung terdekat (pelabuhan RIPN/RTRW, terminal khusus, pelabuhan
      perikanan, pasar, pusat permukiman, listrik, telekomunikasi, irigasi) — jarak garis lurus,
      rincian di atribut "Terdekat - …".
    </div>`;
  container.appendChild(wrap);
}

function gambarSubklasterAnalisis(prop) {
  // titik kecil (referensi, semua bandara/pelabuhan di pulau -- hanya jarak garis lurus)
  const titikKecil = (lat, lon, warna, judul, glyph) => new google.maps.Marker({
    position: { lat, lng: lon }, map: state.map, title: judul,
    icon: pointIcon(glyph, warna, 0.9, 18),
    zIndex: 150,
  });
  // titik besar berlabel (yang TERDEKAT -- bandara/pelabuhan/koridor terpilih)
  const titikBesar = (lat, lon, label, warna, glyph) => new google.maps.Marker({
    position: { lat, lng: lon }, map: state.map, title: label,
    icon: pointIcon(glyph, warna, 1, 28),
    label: { text: label, color: "#0f1420", fontSize: "11px", fontWeight: "700", className: "subklaster-marker-label" },
    zIndex: 200,
  });
  // garis putus-putus = perkiraan (garis lurus, dipakai kalau rute jalan OSRM tak ditemukan)
  const garisLurus = (lat1, lon1, lat2, lon2, warna) => new google.maps.Polyline({
    path: [{ lat: lat1, lng: lon1 }, { lat: lat2, lng: lon2 }], map: state.map,
    strokeColor: warna, strokeOpacity: 0.85, strokeWeight: 2.5,
    icons: [{ icon: { path: "M 0,-1 0,1", strokeOpacity: 1, scale: 3 }, offset: "0", repeat: "14px" }],
    zIndex: 190,
  });
  // garis utuh = rute jalan sungguhan (OSRM/OpenStreetMap), lebih dipercaya drpd garis lurus
  const garisRute = (coordsLonLat, warna) => new google.maps.Polyline({
    path: coordsLonLat.map(([lon, lat]) => ({ lat, lng: lon })), map: state.map,
    strokeColor: warna, strokeOpacity: 0.9, strokeWeight: 3.5, zIndex: 195,
  });
  const overlay = [];
  const gambarTarget = (labelKey, latKey, lonKey, refLatKey, refLonKey, ruteKey, warna, glyph) => {
    const lat = prop(latKey), lon = prop(lonKey);
    if (lat == null) return;
    overlay.push(titikBesar(lat, lon, prop(labelKey) || "?", warna, glyph));
    const rute = prop(ruteKey);
    if (rute) {
      overlay.push(garisRute(rute, warna));
    } else {
      const refLat = prop(refLatKey), refLon = prop(refLonKey);
      if (refLat != null) overlay.push(garisLurus(refLat, refLon, lat, lon, warna));
    }
  };
  gambarTarget("Bandara Terdekat", "_bandara_lat", "_bandara_lon", "_bandara_ref_lat", "_bandara_ref_lon", "_bandara_rute", "#2563eb", "pesawat");
  gambarTarget("Pelabuhan Terdekat", "_pelabuhan_lat", "_pelabuhan_lon", "_pelabuhan_ref_lat", "_pelabuhan_ref_lon", "_pelabuhan_rute", "#0d9488", "jangkar");
  gambarTarget("Koridor IJD Terdekat", "_koridor_lat", "_koridor_lon", "_koridor_ref_lat", "_koridor_ref_lon", "_koridor_rute", "#d97706", "jalan");

  // SEMUA bandara & pelabuhan di pulau Papua (titik kecil, jarak garis lurus di title/tooltip saja)
  // infrastruktur logistik/pendukung terdekat (scripts/build_analisis_klaster_infrastruktur.py)
  (prop("_infra_terdekat") || []).forEach((x) => {
    if (x.lat == null) return;
    overlay.push(new google.maps.Marker({
      position: { lat: x.lat, lng: x.lon }, map: state.map, zIndex: 180,
      title: `${x.jenis}: ${x.nama || "?"} (${x.jarak_km} km garis lurus)`,
      icon: pointIcon(x.glyph || "titik", x.warna || "#475569", 1, 22),
    }));
    if (x.ref_lat != null && x.jarak_km > 0) {
      overlay.push(new google.maps.Polyline({
        path: [{ lat: x.ref_lat, lng: x.ref_lon }, { lat: x.lat, lng: x.lon }], map: state.map,
        strokeColor: x.warna || "#475569", strokeOpacity: 0, zIndex: 170,
        icons: [{ icon: { path: "M 0,-1 0,1", strokeOpacity: 0.8, scale: 2 }, offset: "0", repeat: "10px" }],
      }));
    }
  });
  (prop("_semua_bandara") || []).forEach((b) => {
    overlay.push(titikKecil(b.lat, b.lon, "#93c5fd", `${b.nama} (${b.jarak_km} km garis lurus)`, "pesawat"));
  });
  (prop("_semua_pelabuhan") || []).forEach((p) => {
    overlay.push(titikKecil(p.lat, p.lon, "#5eead4", `${p.nama} (${p.jarak_km} km garis lurus)`, "jangkar"));
  });
  return overlay;
}


function clearKantorSarWilayah() {
  kantorSarWilayahToken++; // batalkan fetch yang masih jalan
  if (kantorSarWilayahData) {
    kantorSarWilayahData.forEach((f) => kantorSarWilayahData.remove(f));
  }
}

function zoomKantorSarWilayah() {
  if (!kantorSarWilayahData) return;
  const bounds = new google.maps.LatLngBounds();
  kantorSarWilayahData.forEach((f) => f.getGeometry().forEachLatLng((ll) => bounds.extend(ll)));
  if (!bounds.isEmpty()) state.map.fitBounds(bounds);
}

function attachKantorSarWilayah(container, namaKantor, isPos = false) {
  const wrap = document.createElement("div");
  wrap.className = "identify-join";
  wrap.innerHTML = `
    <div class="identify-join-head"><i class="bi bi-bounding-box-circles"></i> ${isPos ? "Wilayah Kantor SAR induk" : "Wilayah tanggung jawab"}</div>
    <div class="identify-join-body hint">Memuat...</div>`;
  container.appendChild(wrap);
  const bodyEl = wrap.querySelector(".identify-join-body");
  const token = ++kantorSarWilayahToken;

  (async () => {
    try {
      const res = await fetch(`/api/kantor-sar/wilayah?nama_kantor=${encodeURIComponent(namaKantor)}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Gagal memuat");
      if (token !== kantorSarWilayahToken) return; // popup sudah ditutup/pindah ke fitur lain
      if (!data.tersedia) {
        bodyEl.textContent = isPos
          ? `Pos SAR tidak memiliki poligon sendiri, dan poligon Kantor SAR induknya (${data.kantor}) juga tidak ada di data sumber.`
          : data.catatan;
        return;
      }
      if (!kantorSarWilayahData) kantorSarWilayahData = new google.maps.Data({ map: state.map });
      kantorSarWilayahData.forEach((f) => kantorSarWilayahData.remove(f));
      kantorSarWilayahData.addGeoJson(data.geojson);
      // Pos SAR: data sumber BASARNAS TIDAK punya poligon per Pos SAR (hanya 43
      // poligon milik Kantor SAR), jadi yang digambar adalah wilayah kantor
      // induknya -- warna oranye + catatan eksplisit agar tidak dikira wilayah Pos itu sendiri.
      const warna = isPos ? "#f59e0b" : "#3b82f6";
      kantorSarWilayahData.setStyle({
        fillColor: warna, fillOpacity: 0.12, strokeColor: warna, strokeWeight: 2,
        clickable: false, zIndex: 1,
      });
      bodyEl.className = "identify-join-body";
      const catatanPos = isPos
        ? `<div class="hint">Pos SAR tidak memiliki poligon wilayah sendiri di data sumber. Yang ditampilkan adalah wilayah tanggung jawab <b>Kantor SAR ${escapeHtml(data.kantor)}</b> (induknya), bukan wilayah kerja Pos ini.</div>`
        : "";
      bodyEl.innerHTML = `${catatanPos}Ditampilkan di peta (${data.call_sign ? escapeHtml(data.call_sign) + " · " : ""}Kelas ${escapeHtml(data.tipe_kelas || "-")} ·
        ${data.luas_km2.toLocaleString("id-ID")} km²)
        <button type="button" class="btn btn-ghost btn-sm identify-wilayah-zoom"><i class="bi bi-zoom-in"></i> Zoom ke wilayah</button>`;
      bodyEl.querySelector(".identify-wilayah-zoom").addEventListener("click", zoomKantorSarWilayah);
    } catch (err) {
      bodyEl.textContent = String(err.message || err);
    }
  })();
}

/* Join layer "BATAS PROVINSI" ke anev_laka_lantas_polda (statistik
   kecelakaan lalu lintas Korlantas POLRI per POLDA, 2020-2025) -- beda dari
   attachKecamatanJoin/attachKantorSarJoin di atas krn cuma 1 sumber (tidak
   perlu dropdown pilih tabel); padanan provinsi->polda-nya sendiri sudah
   diselesaikan di backend (PROVINSI_POLDA_MAP, app.py) krn nama POLDA tidak
   selalu sama dengan nama provinsinya (mis. DKI Jakarta -> "METRO JAYA"). */
function attachLakaLantasJoin(container, namaProvinsi) {
  const wrap = document.createElement("div");
  wrap.className = "identify-join";
  wrap.innerHTML = `
    <div class="identify-join-head"><i class="bi bi-exclamation-triangle"></i> Kecelakaan Lalu Lintas (Korlantas POLRI)</div>
    <div class="identify-join-body hint">Memuat...</div>`;
  container.appendChild(wrap);
  const bodyEl = wrap.querySelector(".identify-join-body");

  (async () => {
    try {
      const res = await fetch(`/api/provinsi/${encodeURIComponent(namaProvinsi)}/laka-lantas`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Gagal memuat");
      if (!data.tersedia || !data.rows.length) {
        bodyEl.innerHTML = `<div class="hint">Data POLDA belum tersedia untuk provinsi ini.</div>`;
        return;
      }
      bodyEl.className = "identify-join-body";
      bodyEl.innerHTML = `<div class="identify-join-scroll"><table class="identify-table identify-join-table">
        <thead><tr><th>Tahun</th><th>Kejadian</th><th>Korban MD</th><th>Korban LB</th><th>Korban LR</th><th>Kerugian (Rp)</th></tr></thead>
        <tbody>${data.rows.map((r) => `<tr>
          <td>${escapeHtml(String(r.tahun ?? "—"))}</td>
          <td>${r.kejadian ?? "—"}</td>
          <td>${r.korban_md ?? "—"}</td>
          <td>${r.korban_lb ?? "—"}</td>
          <td>${r.korban_lr ?? "—"}</td>
          <td>${r.kerugian_materi != null ? formatRupiah(r.kerugian_materi) : "—"}</td>
        </tr>`).join("")}</tbody></table></div>
        <div class="hint">POLDA ${escapeHtml(data.polda)} · ${data.rows.length} tahun</div>`;
    } catch (err) {
      bodyEl.className = "identify-join-body hint";
      bodyEl.textContent = String(err.message || err);
    }
  })();
}

/* Join layer overlay "Bandara"/"Bandara(1)" (SHP RBI, map_layers) ke
   bandara_kemenhub (596 bandara, live scrape hubud.kemenhub.go.id, lihat
   scripts/scrape_bandara_kemenhub.py) -- name-match best-effort via
   GET /api/maps/bandara-kemenhub-by-nama, pola sama dgn
   attachLakaLantasJoin (1 sumber, tanpa dropdown pilih tabel). Isi lebih
   kaya dari sekadar tabel kolom=nilai (rute/fasilitas/terdekat/galeri),
   jadi dirender custom, bukan reuse identify-table generik. */
function attachBandaraKemenhubJoin(container, fetchUrl) {
  const wrap = document.createElement("div");
  wrap.className = "identify-join";
  wrap.innerHTML = `
    <div class="identify-join-head"><i class="bi bi-airplane"></i> Data Bandara (hubud.kemenhub.go.id)</div>
    <div class="identify-join-body hint">Memuat...</div>`;
  container.appendChild(wrap);
  const bodyEl = wrap.querySelector(".identify-join-body");

  (async () => {
    try {
      const res = await fetch(fetchUrl);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Gagal memuat");
      bodyEl.className = "identify-join-body";
      // Reuse renderer yang sama dgn panel "Jelajahi Usulan Inpres" (moda
      // Udara, static/js/usulan-inpres.js) -- semua tab (rute/terdekat/
      // fasilitas/galeri) sekaligus, bukan versi ringkas terpisah.
      renderBandaraKemenhubEnrichment(bodyEl, data);
    } catch (err) {
      bodyEl.className = "identify-join-body hint";
      bodyEl.textContent = String(err.message || err);
    }
  })();
}

function clearIdentifyHighlight() {
  clearKantorSarWilayah();
  clearSubklasterAnalisis();
  if (!state.identifyHighlight) return;
  const { layer, feature } = state.identifyHighlight;
  state.mapLayers.active[layer]?.revertStyle(feature);
  state.identifyHighlight = null;
}

/* ---------- Select (klik fitur -> highlight + daftar terpilih) ---------- */

function toggleFeatureSelection(layerName, feature) {
  const data = state.mapLayers.active[layerName];
  if (!data) return;
  const idx = state.selectedFeatures.findIndex((s) => s.layer === layerName && s.feature === feature);
  if (idx >= 0) {
    data.revertStyle(feature);
    state.selectedFeatures.splice(idx, 1);
  } else {
    data.overrideStyle(feature, {
      ...identifyHighlightStyle("#ffb648"), strokeColor: "#ffffff", strokeWeight: 3, fillOpacity: 0.55,
    });
    state.selectedFeatures.push({ layer: layerName, feature });
  }
  renderSelectionPanel();
}

function clearSelection() {
  state.selectedFeatures.forEach(({ layer, feature }) => {
    state.mapLayers.active[layer]?.revertStyle(feature);
  });
  state.selectedFeatures = [];
  renderSelectionPanel();
}

function clearSelectionForLayer(layerName) {
  state.selectedFeatures = state.selectedFeatures.filter((s) => s.layer !== layerName);
  renderSelectionPanel();
  if (state.identifyHighlight?.layer === layerName) {
    state.identifyHighlight = null;
    hideIdentifyPanel();
  }
}

function renderSelectionPanel() {
  const panel = document.getElementById("mapSelectionPanel");
  const listEl = document.getElementById("mapSelectionList");
  const countEl = document.getElementById("mapSelectionCount");

  if (!state.selectedFeatures.length) {
    panel.hidden = true;
    listEl.innerHTML = "";
    return;
  }

  panel.hidden = false;
  countEl.textContent = `${state.selectedFeatures.length} fitur terpilih`;
  listEl.innerHTML = "";
  state.selectedFeatures.forEach(({ layer, feature }, i) => {
    const nameKey = ["nama", "NAMOBJ", "REMARK", "name"].find((k) => feature.getProperty(k));
    const label = nameKey ? feature.getProperty(nameKey) : `Fitur #${i + 1}`;
    const row = document.createElement("div");
    row.className = "map-selection-item";
    row.innerHTML = `
      <span class="maplayer-swatch" style="background:${warnaLayer(layer)}"></span>
      <span class="map-selection-item-label">${escapeHtml(String(label))}</span>
      <span class="map-selection-item-layer">${escapeHtml(mapLayerDisplayLabel(layer))}</span>
    `;
    listEl.appendChild(row);
  });
}

/* ---------- Measure (ukur jarak/luas langsung di peta, murni client-side) ---------- */

function handleMeasureClick(pt) {
  state.measure.path.push(pt);
  redrawMeasureOverlay();
}

function redrawMeasureOverlay() {
  const path = state.measure.path.map((p) => ({ lat: p.lat, lng: p.lng }));
  if (state.measure.overlay) state.measure.overlay.setMap(null);

  if (state.mapTool === "measure-area") {
    if (path.length < 3) {
      state.measure.overlay = null;
      setMeasureText(path.length ? "Klik minimal 3 titik untuk mengukur luas" : "Klik titik pertama di peta");
      return;
    }
    state.measure.overlay = new google.maps.Polygon({
      paths: path, map: state.map, clickable: false, zIndex: 50,
      strokeColor: MEASURE_LINE_COLOR, strokeWeight: 2, fillColor: MEASURE_LINE_COLOR, fillOpacity: 0.15,
    });
    setMeasureText(`Luas: ${formatMeasureArea(google.maps.geometry.spherical.computeArea(path))}`);
  } else {
    if (path.length < 2) {
      state.measure.overlay = null;
      setMeasureText("Klik titik pertama di peta");
      return;
    }
    state.measure.overlay = new google.maps.Polyline({
      path, map: state.map, clickable: false, zIndex: 50,
      strokeColor: MEASURE_LINE_COLOR, strokeWeight: 3,
    });
    setMeasureText(`Jarak: ${formatMeasureDistance(google.maps.geometry.spherical.computeLength(path))}`);
  }
}

function formatMeasureDistance(meters) {
  return meters >= 1000 ? `${(meters / 1000).toFixed(2)} km` : `${meters.toFixed(0)} m`;
}

function formatMeasureArea(sqMeters) {
  return sqMeters >= 10000 ? `${(sqMeters / 10000).toFixed(2)} ha` : `${sqMeters.toFixed(0)} m²`;
}

function setMeasureText(text) {
  const el = document.getElementById("mapMeasureText");
  if (el) el.textContent = text;
}

function finishMeasure() {
  state.measure.path = [];
  setMeasureText("Klik peta untuk mulai ukuran baru");
}

function clearMeasure() {
  if (state.measure.overlay) state.measure.overlay.setMap(null);
  state.measure = { path: [], overlay: null };
  setMeasureText("");
}

/* ---------- Legend (daftar swatch untuk layer overlay yang aktif) ---------- */

function updateMapLegend() {
  const listEl = document.getElementById("mapLegendList");
  if (!listEl) return;
  const keys = Object.keys(state.mapLayers.active);
  const chatLayers = typeof chatLayerTampil === "function" ? chatLayerTampil() : [];
  if (!keys.length && !chatLayers.length) {
    listEl.innerHTML = `<div class="maplayer-loading">Belum ada layer overlay aktif</div>`;
    return;
  }
  // Kalau layer bernama sama aktif di >1 kabupaten sekaligus, beri nama
  // kabupatennya juga di legend supaya baris-baris itu bisa dibedakan
  // (dan di-uncheck satu-satu) — bukan cuma "N layer aktif" tanpa rincian
  // sumbernya, gaya panel TOC ArcGIS.
  const rawCounts = {};
  keys.forEach((k) => {
    const raw = mapLayerRawName(k);
    rawCounts[raw] = (rawCounts[raw] || 0) + 1;
  });
  listEl.innerHTML = "";
  keys.forEach((key) => {
    const meta = state.mapLayers.meta[key];
    const raw = mapLayerRawName(key);
    const label = mapLayerDisplayLabel(key)
      + (meta && rawCounts[raw] > 1 ? ` — ${meta.kabupaten || meta.provinsi}` : "");
    const row = document.createElement("div");
    row.className = "map-legend-item";
    // simbol sesuai geometri: titik = ikon jenis (pesawat/jangkar/...) sama dgn di peta,
    // garis = garis patah, poligon = kotak berisi
    const warnaUser = warnaPilihanLayer(key);
    // warna pilihan user menimpa kategori -> sub-legenda kategori tidak berlaku
    const kelasJalan = warnaUser ? [] : jalanKelasDiLayer(key);
    const warnaLegenda = warnaUser ? warnaUser : kelasJalan.length === 1 ? JALAN_KELAS[kelasJalan[0]].warna
      : kelasJalan.length > 1 ? JALAN_KELAS.kabkota.warna
      : raw === "PETA KORIDOR" ? KORIDOR_GAYA.warna : raw === AWP1_LAYER ? AWP1_WARNA : mapLayerColor(raw);
    const simbol = layerLegendSymbolHtml(key, warnaUser ? warnaUser : raw === STASIUN_LAYER_NAME ? STASIUN_STATUS_DEFAULT_COLOR
      : raw === "KAPLIN STASIUN" ? "#1f2937" : warnaLegenda);
    row.innerHTML = `
      ${simbol || `<span class="maplayer-swatch" style="background:${warnaLegenda}"></span>`}
      <span class="map-legend-item-label">${escapeHtml(label)}</span>
      <button type="button" class="map-legend-item-remove" data-key="${escapeHtml(key)}" title="Matikan layer ini"><i class="bi bi-x-lg"></i></button>
    `;
    listEl.appendChild(row);
    // Layer "Stasiun Kereta Api" punya banyak warna sekaligus (per STATUS
    // OPERASI, lihat STASIUN_STATUS_COLORS di maps-overlay.js) -- satu swatch
    // polos di atas tidak cukup mewakilinya, jadi tambahkan sub-daftar
    // kategori di bawahnya, meniru legenda sumber Google My Maps-nya.
    const isKlaster = meta && meta.provinsi === KLASTER_BUCKET;
    // swatch kotak utk poligon/titik, garis tipis utk layer garis (mis. Rencana Umum Jalan)
    const swatchPoligon = isKlaster || (!!LEGENDA_PER_LAYER[raw] && layerJenisSkala(key) !== "garis");
    const kaplinLegend = warnaUser ? null : raw === "KAPLIN PETAK JALAN" ? KAPLIN_UTILISASI_LEGEND
      : raw === "KAPLIN KORIDOR UTAMA" ? KAPLIN_KORIDOR_LEGEND
      : isKlaster ? KLASTER_LEGEND
      : raw === PERLINTASAN_BTP_LAYER ? PERLINTASAN_BTP_LEGEND
      : raw === TOL_RENCANA_LAYER ? TOL_STATUS_LEGEND
      : RTRW_PAPSEL_LEGEND[raw] || LEGENDA_PER_LAYER[raw] || null;
    if (kaplinLegend) {
      const titik = raw === PERLINTASAN_BTP_LAYER || raw === BANDARA_KEMENHUB_LAYER;
      const glyphTitik = raw === BANDARA_KEMENHUB_LAYER ? "pesawat" : "perlintasan";
      const sub = document.createElement("div");
      sub.className = "map-legend-subitems";
      sub.innerHTML = kaplinLegend.map(([c, t]) => `
        <div class="map-legend-subitem">
          ${titik ? `<img src="${pointIconUrl(glyphTitik, c)}" width="14" height="14" alt="">`
            : swatchPoligon ? `<span style="display:inline-block;width:28px;height:12px;background:${c};border-radius:2px"></span>`
            : legendaGarisSwatch(key, c, t)}
          <span class="map-legend-subitem-label">${escapeHtml(t)}</span>
        </div>`).join("");
      listEl.appendChild(sub);
    }
    // Layer jalan kab/kota berisi beberapa kelas (status per ruas) -> sub-daftar kelas yang ada.
    if (kelasJalan.length > 1 && !kaplinLegend) {
      const sub = document.createElement("div");
      sub.className = "map-legend-subitems";
      sub.innerHTML = kelasJalan.map((k) => `
        <div class="map-legend-subitem">
          <span style="display:inline-block;width:28px;height:${Math.max(3, Math.round(JALAN_KELAS[k].lebar))}px;background:${JALAN_KELAS[k].warna};border-radius:2px"></span>
          <span class="map-legend-subitem-label">${escapeHtml(JALAN_KELAS[k].teks)}</span>
        </div>`).join("");
      listEl.appendChild(sub);
    }
    if (raw.startsWith(ARUS_LAYER_PREFIX)) {
      listEl.appendChild(renderArusLegend(key, raw));
      if (key === keys.find((k) => mapLayerRawName(k).startsWith(ARUS_LAYER_PREFIX))) {
        listEl.appendChild(renderArusControls(key));
      }
    }
    if (raw === STASIUN_LAYER_NAME) {
      const sub = document.createElement("div");
      sub.className = "map-legend-subitems";
      sub.innerHTML = Object.entries(STASIUN_STATUS_COLORS).map(([status, c]) => `
        <div class="map-legend-subitem">
          <img src="${pointIconUrl("kereta", c)}" width="14" height="14" alt="">
          <span class="map-legend-subitem-label">${escapeHtml(status)}</span>
        </div>
      `).join("");
      listEl.appendChild(sub);
    }
  });
  chatLayers.forEach(([id, l]) => listEl.appendChild(chatLayerLegendHtml(id, l)));
}

// Simbol legenda sederhana per jenis geometri (layer hasil chat tidak punya ikon jenis)
function legendSimbolJenis(jenis, warna) {
  if (jenis === "titik") return `<span style="display:inline-block;width:12px;height:12px;border-radius:50%;background:${warna};border:1.5px solid #fff;box-shadow:0 0 0 1px rgba(0,0,0,.25)"></span>`;
  if (jenis === "poligon") return `<span class="maplayer-swatch" style="background:${warna}40;border:2px solid ${warna}"></span>`;
  return `<span style="display:inline-block;width:22px;height:4px;border-radius:2px;background:${warna}"></span>`;
}

// Layer hasil chat (tampilkan_di_peta, chat.js) di Legend — Layer Aktif; ✕ = sembunyikan
function chatLayerLegendHtml(id, l) {
  const wrap = document.createElement("div");
  const kat = Object.entries(l.warnaKat || {});
  wrap.innerHTML = `
    <div class="map-legend-item">
      ${legendSimbolJenis(l.jenis, kat.length === 1 ? kat[0][1] : l.warna)}
      <span class="map-legend-item-label" title="Hasil analisis Asisten AI">${escapeHtml(l.judul)} <span class="hint">(asisten AI, ${l.jumlah})</span></span>
      <button type="button" class="map-legend-item-remove" data-chat-id="${escapeHtml(id)}" title="Sembunyikan hasil ini"><i class="bi bi-x-lg"></i></button>
    </div>
    ${kat.length > 1 ? `<div class="map-legend-subitems">${kat.slice(0, 15).map(([t, c]) => `
      <div class="map-legend-subitem">${legendSimbolJenis(l.jenis, c)}<span class="map-legend-subitem-label">${escapeHtml(t)}</span></div>`).join("")}
      ${kat.length > 15 ? `<div class="map-legend-subitem"><span class="map-legend-subitem-label">+${kat.length - 15} kategori lain</span></div>` : ""}</div>` : ""}`;
  return wrap;
}


/* ---------- Legend & filter layer Arus Perdagangan Antar Provinsi ---------- */

// Skala ketebalan: 5 contoh garis dari nilai terkecil (di atas batas bawah
// skala) sampai terbesar, dengan interpolasi log seperti di
// scripts/import_arus_irio_provinsi.py (0.8-12 px).
function renderArusLegend(key, raw) {
  const data = state.mapLayers.active[key];
  const perTon = raw.endsWith("TON");
  // skala global (sama utk "Seluruh Indonesia" dan tiap provinsi) dibawa di tiap fitur
  let lo = 0, hi = 0;
  data.forEach((f) => {
    if (hi) return;
    lo = Number(f.getProperty("_skala_lo")) || 0;
    hi = Number(f.getProperty("_skala_hi")) || 0;
  });
  if (!lo) lo = hi;
  const fmtNilai = (v) => {
    if (perTon) return `${Math.round(v).toLocaleString("id-ID")} ton`;
    return v >= 1e6 ? `Rp ${(v / 1e6).toLocaleString("id-ID", { maximumFractionDigits: 1 })} triliun`
      : `Rp ${Math.round(v).toLocaleString("id-ID")} juta`;
  };
  const wrap = document.createElement("div");
  wrap.className = "map-legend-subitems";
  const color = "#7a8599"; // abu netral: contoh ketebalan saja, warna = pulau asal (di bawah)
  wrap.innerHTML = `<div class="map-legend-subhead">Ketebalan garis</div>` + [0, 0.25, 0.5, 0.75, 1].map((t) => {
    const w = 0.8 + (12 - 0.8) * t;
    const v = hi > lo ? lo * Math.pow(hi / lo, t) : hi;
    return `<div class="map-legend-subitem">
      <span style="display:inline-block;width:34px;height:${Math.max(1, w)}px;background:${color};opacity:.7;border-radius:2px"></span>
      <span class="map-legend-subitem-label">${t === 0 ? "≤ " : ""}${escapeHtml(fmtNilai(v))}</span>
    </div>`;
  }).join("")
    + `<div class="map-legend-subhead">Transparansi garis = kelas nilai</div>`
    + [1, 2, 3, 4, 5].map((k) => {
      const a = hi > lo ? lo * Math.pow(hi / lo, (k - 1) / 5) : lo, b = hi > lo ? lo * Math.pow(hi / lo, k / 5) : hi;
      return `<div class="map-legend-subitem">
        <span style="display:inline-block;width:34px;height:5px;background:${arusLayerColor(key)};opacity:${0.2 * k};border-radius:2px"></span>
        <span class="map-legend-subitem-label">Kelas ${k} (${k * 20}%): ${k === 1 ? "≤ " : ""}${escapeHtml(fmtNilai(b))}</span>
      </div>`;
    }).join("")
    + `<div class="map-legend-subitem-label" style="margin-top:6px;font-size:11px;color:var(--text-dim)">Satu warna per layer; warna lain muncul saat provinsi lain dipilih.</div>`;
  return wrap;
}

function renderArusControls(key) {
  const data = state.mapLayers.active[key];
  const pulau = new Set(), prov = new Set();
  data.forEach((f) => {
    [f.getProperty("Pulau Asal"), f.getProperty("Pulau Tujuan")].forEach((p) => p && pulau.add(p));
    [f.getProperty("Provinsi Asal"), f.getProperty("Provinsi Tujuan")].forEach((p) => p && prov.add(p));
  });
  const opts = (set, semua, sel) => `<option value="">${semua}</option>`
    + [...set].sort((a, b) => a.localeCompare(b, "id"))
      .map((v) => `<option value="${escapeHtml(v)}"${v === sel ? " selected" : ""}>${escapeHtml(v)}</option>`).join("");
  const wrap = document.createElement("div");
  wrap.className = "map-legend-subitems arus-filter";
  wrap.innerHTML = `
    <div class="map-legend-subhead">Filter arus</div>
    <select class="laporan-moda-select" data-f="pulau" title="Filter gugus pulau">${opts(pulau, "Nasional (semua pulau)", arusFilter.pulau)}</select>
    <select class="laporan-moda-select" data-f="provinsi" title="Filter provinsi">${opts(prov, "Semua provinsi", arusFilter.provinsi)}</select>
    <select class="laporan-moda-select" data-f="arah" title="Pulau/provinsi sebagai...">
      <option value="keduanya">Asal atau tujuan</option>
      <option value="keluar">Asal saja (keluar)</option>
      <option value="masuk">Tujuan saja (masuk)</option>
    </select>
    <label class="map-legend-subitem-label" style="display:block;margin-top:4px">
      <input type="checkbox" data-f="antarPulau" ${arusFilter.antarPulau ? "checked" : ""}/> Hanya antar pulau
    </label>`;
  wrap.querySelector('[data-f="arah"]').value = arusFilter.arah;
  wrap.addEventListener("change", (e) => {
    const f = e.target.dataset.f;
    if (!f) return;
    arusFilter[f] = e.target.type === "checkbox" ? e.target.checked : e.target.value;
    applyArusFilter();
  });
  return wrap;
}
