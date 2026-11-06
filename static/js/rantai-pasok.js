/* --- Koridor Komoditas: rute rantai pasok (eksperimental, pilot Sumut) --------
   Pilih komoditas -> klik titik asal (atau ruas koridor) di peta -> backend
   (/api/rantai-pasok/rute, logika di rantai_pasok.py) mencari simpul tiap tahap
   (penggilingan, gudang, PKS, TPI, cold storage, pasar, pelabuhan) yang terdekat
   menurut jaringan jalan. Rute diwarnai per kategori data:
     sitia      = ruas koridor SITIA (punya kondisi & biaya -> CER per ruas)
     jalan_lain = ada di data jalan tapi di luar koridor SITIA
     tanpa_data = celah jaringan / akses titik, garis lurus
   Klik peta ditangkap lewat state.mapTool = "rantai-pasok" (map-bootstrap.js dan
   handler klik layer overlay di maps-overlay.js memanggil rpKlikPeta).
   Kajian & checklist: docs/VfM koridor/. ------------------------------------- */

const RP_WARNA = { sitia: "#c026d3", jalan_lain: "#2563eb", tanpa_data: "#64748b" };
const RP_LABEL = { sitia: "Koridor SITIA", jalan_lain: "Jalan lain (luar SITIA)", tanpa_data: "Tanpa data jalan" };
const RP_WARNA_TAHAP = ["#16a34a", "#f59e0b", "#7c3aed", "#0891b2", "#dc2626"];
const RP_PROVINSI = "Sumatera Utara";

const rp = { templat: null, overlays: [], hasil: null, memuat: false, params: null };

function rpBersihkan() {
  rp.overlays.forEach((o) => o.setMap(null));
  rp.overlays = [];
  rp.hasil = null;
  rp.params = null;
  document.getElementById("rpExport").disabled = true;
  document.getElementById("rpHasil").innerHTML = "";
}

async function rpBuka() {
  document.getElementById("rpPanel").hidden = false;
  if (!rp.templat) {
    try {
      const res = await fetch("/api/rantai-pasok/templat");
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Gagal memuat templat");
      rp.templat = data;
    } catch (err) {
      document.getElementById("rpHasil").innerHTML = `<div class="rp-galat">${escapeHtml(err.message)}</div>`;
      return;
    }
    const sel = document.getElementById("rpKomoditas");
    const siap = rp.templat.templat_siap || {};
    sel.innerHTML = `<option value="">Otomatis dari ruas koridor yang diklik</option>`
      + Object.entries(rp.templat.templat).map(([k, t]) => {
        const ok = siap[k]?.siap !== false;
        return `<option value="${k}"${ok ? "" : " disabled"}>${escapeHtml(t.label)}${ok ? "" : " (simpul belum ada)"}</option>`;
      }).join("");
    sel.value = "";
    rpRenderTemplat();
  }
  // alur utama: klik ruas koridor -> layer koridor ditampilkan & mode pilih langsung aktif
  const cb = document.getElementById("rpTampilKoridor");
  if (!cb.checked) {
    cb.checked = true;
    rpToggleLayerBucket(cb, "KORIDOR AWP-1", RP_PROVINSI, ["Koridor AWP-1"]);
  }
  if (state.mapTool !== "rantai-pasok") rpTogglePilih();
}

function rpTutup() {
  document.getElementById("rpPanel").hidden = true;
  if (state.mapTool === "rantai-pasok") setMapTool(null);
}

function rpRenderTemplat() {
  const el = document.getElementById("rpTemplat");
  const k = document.getElementById("rpKomoditas").value;
  if (!k) {
    el.innerHTML = `<i class="bi bi-info-circle"></i> Klik ruas koridor (garis pink) di peta; komoditas diambil dari `
      + `jenis produksi ruas tsb. Ruas tanpa jenis produksi: pilih komoditas di atas, lalu klik ruas atau titik mana saja.`;
    return;
  }
  const t = rp.templat.templat[k];
  const jml = (rp.templat.simpul_per_provinsi || {})[RP_PROVINSI] || {};
  const langkah = [`<span class="rp-langkah">${escapeHtml(t.asal)}</span>`].concat(t.tahap.map((th) => {
    const n = th.jenis.reduce((a, j) => a + (jml[j] || 0), 0);
    return `<span class="rp-langkah${n ? "" : " rp-kosong"}" title="${n} titik di data simpul ${RP_PROVINSI}">`
      + `${escapeHtml(th.label)} <small>(${n})</small></span>`;
  }));
  el.innerHTML = langkah.join(`<i class="bi bi-arrow-right"></i>`)
    + (rp.templat.simpul_tersedia ? "" : `<div class="rp-galat">Tabel simpul belum diimpor.</div>`);
}

function rpTogglePilih() {
  if (state.mapTool === "rantai-pasok") {
    setMapTool(null);
  } else {
    setMapTool("rantai-pasok");
    setStatus("Klik ruas koridor (atau titik asal komoditas) di peta");
  }
  rpSyncTombol();
}

function rpSyncTombol() {
  const aktif = state.mapTool === "rantai-pasok";
  const b = document.getElementById("rpPilihAsal");
  b.classList.toggle("active", aktif);
  b.innerHTML = aktif ? `<i class="bi bi-x-circle"></i> Batal memilih` : `<i class="bi bi-crosshair"></i> Klik ruas koridor / titik di peta`;
}

async function rpKlikPeta(lat, lng, feature) {
  if (rp.memuat) return;
  let komoditas = document.getElementById("rpKomoditas").value;
  let jenisProd = "";
  if (feature) {
    jenisProd = feature.getProperty("JENIS_PROD") || feature.getProperty("Komoditas") || "";
  }
  if (!komoditas && !jenisProd) {
    toast(feature ? "Ruas ini tidak punya jenis produksi: pilih komoditas dulu" : "Klik ruas koridor, atau pilih komoditas dulu", true);
    return;
  }
  const params = new URLSearchParams({ lon: lng, lat, provinsi: RP_PROVINSI });
  if (komoditas) params.set("komoditas", komoditas);
  if (jenisProd) params.set("jenis_prod", jenisProd);
  const vol = parseFloat(document.getElementById("rpVolume").value);
  if (vol > 0) params.set("volume_ton", vol);
  rp.memuat = true;
  const hasilEl = document.getElementById("rpHasil");
  hasilEl.innerHTML = `<div class="datatable-loading"><i class="bi bi-hourglass-split"></i> Membentuk rute rantai pasok...`
    + `<div class="datatable-loading-bar"><span></span></div>`
    + `<div class="rp-sub">Biasanya &lt; 1 detik; permintaan pertama setelah server dinyalakan bisa 5–30 detik.</div></div>`;
  try {
    const res = await fetch(`/api/rantai-pasok/rute?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Gagal membentuk rute");
    rpBersihkan();
    rp.hasil = data;
    rp.params = params;
    document.getElementById("rpExport").disabled = false;
    rpGambar(data);
    rpRender(data);
  } catch (err) {
    hasilEl.innerHTML = `<div class="rp-galat">${escapeHtml(err.message)}</div>`;
  } finally {
    rp.memuat = false;
  }
}

function rpTitikIkon(warna, teks) {
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="26" height="26"><circle cx="13" cy="13" r="10.5" fill="${warna}" `
    + `stroke="#fff" stroke-width="2.5"/><text x="13" y="17.5" font-size="12" font-weight="700" fill="#fff" `
    + `text-anchor="middle" font-family="Arial">${teks}</text></svg>`;
  return { url: "data:image/svg+xml;charset=UTF-8," + encodeURIComponent(svg),
           scaledSize: new google.maps.Size(26, 26), anchor: new google.maps.Point(13, 13) };
}

function rpGambar(data) {
  const bounds = new google.maps.LatLngBounds();
  const garisPutus = [{ icon: { path: "M 0,-1 0,1", strokeOpacity: 1, scale: 3 }, offset: "0", repeat: "12px" }];
  data.leg.forEach((leg) => {
    leg.potongan.forEach((p) => {
      const path = p.coords.map(([x, y]) => ({ lat: y, lng: x }));
      path.forEach((ll) => bounds.extend(ll));
      const tanpa = p.kategori === "tanpa_data";
      const pl = new google.maps.Polyline({
        map: state.map, path, zIndex: 40, clickable: true,
        strokeColor: RP_WARNA[p.kategori], strokeWeight: tanpa ? 3 : 5,
        strokeOpacity: tanpa ? 0 : 0.85, icons: tanpa ? garisPutus : null,
      });
      pl.addListener("click", (e) => {
        if (!state.hoverInfoWindow) return;
        state.hoverInfoWindow.setContent(
          `<b>Tahap ${leg.tahap}</b>: ${escapeHtml(leg.dari)} → ${escapeHtml(leg.ke)}<br>`
          + `${RP_LABEL[p.kategori]} · leg ${leg.km.toLocaleString("id-ID")} km, ±${leg.jam_model} jam (model)`);
        state.hoverInfoWindow.setPosition(e.latLng);
        state.hoverInfoWindow.open(state.map);
      });
      rp.overlays.push(pl);
    });
  });
  const [ax, ay] = data.asal.titik;
  bounds.extend({ lat: ay, lng: ax });
  rp.overlays.push(new google.maps.Marker({
    map: state.map, position: { lat: ay, lng: ax }, zIndex: 60, title: `Asal: ${data.asal.label}`,
    icon: rpTitikIkon("#111827", "A"),
  }));
  const sudah = new Set();
  data.leg.forEach((leg) => {
    const kunci = `${leg.tahap}|${leg.ke_titik.join(",")}`;
    if (sudah.has(kunci)) return;
    sudah.add(kunci);
    const [x, y] = leg.ke_titik;
    rp.overlays.push(new google.maps.Marker({
      map: state.map, position: { lat: y, lng: x }, zIndex: 61,
      title: `Tahap ${leg.tahap}: ${leg.ke} (${leg.ke_sumber})`,
      icon: rpTitikIkon(RP_WARNA_TAHAP[(leg.tahap - 1) % RP_WARNA_TAHAP.length], String(leg.tahap)),
    }));
  });
  if (!bounds.isEmpty()) state.map.fitBounds(bounds, 60);
}

function rpFmt(n, d = 1) {
  return n == null ? "—" : Number(n).toLocaleString("id-ID", { maximumFractionDigits: d });
}

function rpRender(data) {
  const rk = data.ringkasan;
  const bar = ["sitia", "jalan_lain", "tanpa_data"].map((k) => {
    const pct = rk.persen_kategori[k] || 0;
    return pct ? `<span style="width:${pct}%;background:${RP_WARNA[k]}" title="${RP_LABEL[k]} ${pct}%"></span>` : "";
  }).join("");
  const legenda = ["sitia", "jalan_lain", "tanpa_data"].map((k) =>
    `<div class="rp-leg-item"><span class="rp-swatch${k === "tanpa_data" ? " rp-putus" : ""}" style="--w:${RP_WARNA[k]}"></span>`
    + `${RP_LABEL[k]}<b>${rpFmt(rk.km_kategori[k])} km · ${rpFmt(rk.persen_kategori[k])}%</b></div>`).join("");
  const tahap = data.tahap.map((t) => {
    const ikon = t.status === "ok" ? "bi-check-circle-fill rp-ok" : "bi-exclamation-triangle-fill rp-warn";
    const isi = t.status === "ok" ? t.tujuan.map(escapeHtml).join("; ") : escapeHtml(t.catatan || "");
    return `<li><i class="bi ${ikon}"></i> <b>${t.no}. ${escapeHtml(t.label)}</b> `
      + `<small>(${t.simpul_di_provinsi} titik di data)</small><div class="rp-tahap-isi">${isi}</div></li>`;
  }).join("");
  const manfaatSel = (r) => {
    const n = r.nilai || {};
    if (n.status === "ok") {
      return n.manfaat_per_rupiah == null ? "—"
        : `<b>${rpFmt(n.manfaat_per_rupiah, 0)}</b> <span class="rp-sub">#${n.peringkat_dalam_rute}</span>`;
    }
    if (n.status === "baik_tidak_perlu_penanganan") return `<span class="rp-sub">baik</span>`;
    if (n.status === "luar_sitia") return `<span class="rp-sub" title="Dilalui rantai pasok tetapi belum diusulkan">usulan baru?</span>`;
    return `<span class="rp-sub" title="Kondisi B/S/RR/RB tidak tersedia">—</span>`;
  };
  const urutRuas = [...data.ruas].sort((a, b) =>
    (a.nilai?.peringkat_dalam_rute ?? 1e9) - (b.nilai?.peringkat_dalam_rute ?? 1e9)
    || (a.kategori === "sitia" ? 0 : 1) - (b.kategori === "sitia" ? 0 : 1) || b.km_dilalui - a.km_dilalui);
  const ruas = urutRuas.slice(0, 40).map((r) => {
    const n = r.nilai || {};
    const nilaiRp = n.nilai_komoditas_melintas_rp;
    return `<tr><td><span class="rp-dot" style="background:${RP_WARNA[r.kategori]}"></span></td>`
      + `<td>${escapeHtml(r.nama || "(tanpa nama)")}${r.no_koridor ? `<div class="rp-sub">Koridor ${escapeHtml(r.no_koridor)}`
        + `${r.nama_koridor ? " · " + escapeHtml(r.nama_koridor) : ""}</div>` : ""}`
      + `<div class="rp-sub">${escapeHtml(r.kelas)}${n.persen_mantap != null ? ` · mantap ${rpFmt(n.persen_mantap)}%` : ""}</div></td>`
      + `<td class="num">${rpFmt(r.km_dilalui, 2)}</td><td class="num">${manfaatSel(r)}</td>`
      + `<td class="num">${nilaiRp == null ? "—" : `Rp${rpFmt(nilaiRp / 1e9, 1)} M`}</td></tr>`;
  }).join("");
  const p = data.pembanding || [];
  const korDilalui = p.map((d) => `<tr><td>${escapeHtml(d.no_koridor || d.id_koridor)}`
    + `<div class="rp-sub">${escapeHtml(d.nama_koridor || "")}${d.jenis_produksi ? " · " + escapeHtml(d.jenis_produksi) : ""}</div></td>`
    + `<td class="num">${rpFmt(d.km_dilalui)} / ${rpFmt(d.panjang_koridor_km)}<div class="rp-sub">${rpFmt(d.persen_dipakai)}%</div></td>`
    + `<td class="num">${d.cer_koridor_awp1 == null ? "—" : rpFmt(d.cer_koridor_awp1, 2)}`
    + `<div class="rp-sub">${escapeHtml(d.peringkat_cer_awp1 || "")}</div></td></tr>`).join("");
  const ka = data.kecamatan_asal || {};
  const asalInfo = (data.jenis_prod_asal ? ` · dari ruas koridor (${escapeHtml(data.jenis_prod_asal)})` : "")
    + (ka.kecamatan ? `<div class="rp-sub">Asal: Kec. ${escapeHtml(ka.kecamatan)}, ${escapeHtml(ka.kabupaten || "")}</div>` : "");
  const volInfo = data.volume_asal_ton
    ? `Volume ${rpFmt(data.volume_asal_ton, 0)} ton/th × Rp${rpFmt(data.harga_rp_per_kg, 0)}/kg (${escapeHtml(data.volume_sumber || "")}).`
    : `Volume asal kosong, nilai komoditas tidak dihitung.${ka.catatan ? " " + escapeHtml(ka.catatan) : ""}`;
  document.getElementById("rpHasil").innerHTML = `
    <div class="rp-judul">${escapeHtml(data.komoditas_label)}${asalInfo}</div>
    <div class="rp-ringkas">Total ${rpFmt(rk.km_total)} km jalan di ${data.leg.length} leg ·
      ${rk.jumlah_ruas_sitia} ruas SITIA · ${rk.koridor_sitia_dilalui.length} koridor SITIA ·
      ${rk.ruas_kandidat_usulan_baru} ruas luar SITIA (${rpFmt(rk.km_kandidat_usulan_baru)} km)</div>
    <div class="rp-bar">${bar}</div>
    <div class="rp-legenda">${legenda}</div>
    <ol class="rp-tahap">${tahap}</ol>
    <details class="rp-detail" open><summary>Ruas yang dilalui (${data.ruas.length})</summary>
      <div class="rp-sub">Manfaat/Rp = penurunan BOK ÷ biaya standar per km (hanya ruas SITIA), urutan dalam rute.
        Nilai = komoditas yang melintasi ruas. ${volInfo}</div>
      <div class="rp-tabel-wrap"><table class="rp-tabel"><thead><tr><th></th><th>Ruas</th>
        <th class="num">km</th><th class="num" title="Penurunan BOK (Rp/kend-km) per Rp1 M/km biaya standar">Manfaat/Rp</th>
        <th class="num" title="Nilai komoditas melintas per tahun">Nilai</th></tr></thead>
        <tbody>${ruas}</tbody></table></div>
      ${data.ruas.length > 40 ? `<div class="rp-sub">40 ruas pertama ditampilkan; lengkapnya di export xlsx.</div>` : ""}
    </details>
    <details class="rp-detail"><summary>Koridor SITIA dilalui (${p.length})</summary>
      ${p.length ? `<div class="rp-tabel-wrap"><table class="rp-tabel"><thead><tr><th>Koridor</th>
        <th class="num">km dipakai / panjang</th><th class="num">CER AWP-1</th></tr></thead><tbody>${korDilalui}</tbody></table></div>`
        : `<div class="rp-sub">Rute tidak melewati koridor SITIA.</div>`}
      <div class="rp-sub">Koridor yang tidak dilalui rantai pasok mana pun: lihat Rekap Sumut di bawah.</div>
    </details>
    <details class="rp-detail"><summary>Catatan metode</summary>
      <ul class="rp-catatan">${data.catatan.concat(data.metode_nilai).map((c) => `<li>${escapeHtml(c)}</li>`).join("")}</ul></details>`;
}

const RP_KOMODITAS_LABEL = () => Object.fromEntries(Object.entries(rp.templat?.templat || {}).map(([k, t]) => [k, t.label]));

async function rpMuatRekap() {
  const el = document.getElementById("rpRekap");
  const kom = document.getElementById("rpKomoditas").value;
  el.innerHTML = `<div class="rp-sub"><i class="bi bi-hourglass-split"></i> Memuat rekap...</div>`;
  try {
    const res = await fetch(`/api/rantai-pasok/rekap?${new URLSearchParams({ komoditas: kom, provinsi: RP_PROVINSI })}`);
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || "Gagal memuat rekap");
    const lbl = RP_KOMODITAS_LABEL();
    const ringkas = d.per_komoditas.map((k) => `<tr><td>${escapeHtml(lbl[k.komoditas] || k.komoditas)}</td>`
      + `<td class="num">${k.dilalui} / ${k.total}</td><td class="num">${k.asal}${k.bobot ? "" : " <span class=\"rp-sub\">tanpa bobot</span>"}</td></tr>`).join("");
    const tidak = d.tidak_dilalui_rantai_pasok_mana_pun.map((k) => `<tr><td>${escapeHtml(k.no_koridor || k.id_koridor)}`
      + `<div class="rp-sub">${escapeHtml(k.nama_koridor || "")}${k.jenis_produksi_koridor ? " · " + escapeHtml(k.jenis_produksi_koridor) : ""}</div></td>`
      + `<td>${escapeHtml((k.kabupaten || "").replace(/^Kabupaten /, "Kab. "))}</td>`
      + `<td class="num">${rpFmt(k.panjang_koridor_km)}</td></tr>`).join("");
    const tdkKom = d.baris.filter((b) => b.status === "tidak dilalui");
    const tdkKomRows = tdkKom.slice(0, 60).map((b) => `<tr><td>${escapeHtml(b.no_koridor || b.id_koridor)}`
      + `<div class="rp-sub">${escapeHtml(b.nama_koridor || "")}${b.jenis_produksi_koridor ? " · " + escapeHtml(b.jenis_produksi_koridor) : ""}</div></td>`
      + `<td class="num">${rpFmt(b.panjang_koridor_km)}</td></tr>`).join("");
    el.innerHTML = `
      <div class="rp-sub">Rute dari titik wakil tiap kecamatan (berbobot produksi bila datanya ada). Komoditas tanpa
        simpul antara (mis. jagung) langsung ke pasar, jadi angka "dilalui" cenderung tinggi.</div>
      <div class="rp-tabel-wrap"><table class="rp-tabel"><thead><tr><th>Komoditas</th><th class="num">Koridor dilalui</th>
        <th class="num">Kec. asal</th></tr></thead><tbody>${ringkas}</tbody></table></div>
      <div class="rp-judul">Tidak dilalui rantai pasok mana pun (${d.tidak_dilalui_rantai_pasok_mana_pun.length})</div>
      <div class="rp-tabel-wrap"><table class="rp-tabel"><thead><tr><th>Koridor</th><th>Kab/Kota</th><th class="num">km</th></tr></thead>
        <tbody>${tidak || `<tr><td colspan="3" class="rp-sub">Tidak ada</td></tr>`}</tbody></table></div>
      ${kom ? `<div class="rp-judul">Tidak dilalui rantai ${escapeHtml(lbl[kom] || kom)} (${tdkKom.length})</div>
        <div class="rp-tabel-wrap"><table class="rp-tabel"><thead><tr><th>Koridor</th><th class="num">km</th></tr></thead>
        <tbody>${tdkKomRows}</tbody></table></div>` : ""}`;
  } catch (err) {
    el.innerHTML = `<div class="rp-galat">${escapeHtml(err.message)}</div>`;
  }
}

async function rpToggleLayerBucket(cb, provinsi, kabupaten, layers) {
  try {
    if (!layers) {
      const res = await fetch(`/api/maps/layers?${new URLSearchParams({ provinsi, kabupaten })}`);
      layers = (await res.json()).map((l) => l.layer);
      if (!layers.length) {
        toast(`Layer ${provinsi} belum tersedia di database`, true);
        cb.checked = false;
        return;
      }
    }
    for (const layer of layers) {
      const key = mapLayerKey(provinsi, kabupaten, layer);
      if (cb.checked) {
        if (!state.mapLayers.active[key]) await showMapLayer(provinsi, kabupaten, layer);
      } else if (state.mapLayers.active[key]) {
        hideMapLayer(key);
      }
    }
  } catch (err) {
    toast(err.message, true);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("btnKoridorKomoditas").addEventListener("click", rpBuka);
  document.getElementById("rpTutup").addEventListener("click", rpTutup);
  document.getElementById("rpKomoditas").addEventListener("change", rpRenderTemplat);
  document.getElementById("rpPilihAsal").addEventListener("click", rpTogglePilih);
  document.getElementById("rpHapus").addEventListener("click", rpBersihkan);
  document.getElementById("rpRekapWrap").addEventListener("toggle", (e) => { if (e.target.open) rpMuatRekap(); });
  document.getElementById("rpKomoditas").addEventListener("change", () => {
    if (document.getElementById("rpRekapWrap").open) rpMuatRekap();
  });
  document.getElementById("rpExport").addEventListener("click", () => {
    if (rp.params) window.location.href = `/api/rantai-pasok/rute/export/xlsx?${rp.params}`;
  });
  document.getElementById("rpTampilSimpul").addEventListener("change", (e) =>
    rpToggleLayerBucket(e.target, "SIMPUL RANTAI PASOK", RP_PROVINSI));
  document.getElementById("rpTampilKoridor").addEventListener("change", (e) =>
    rpToggleLayerBucket(e.target, "KORIDOR AWP-1", RP_PROVINSI, ["Koridor AWP-1"]));
  // tombol aktif ikut padam kalau tool peta lain dipilih
  document.querySelectorAll(".maptool-btn[data-tool]").forEach((b) => b.addEventListener("click", rpSyncTombol));
});
