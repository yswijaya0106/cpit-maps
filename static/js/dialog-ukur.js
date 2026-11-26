// Dialog bisa diperbesar/diperkecil (rapat 26 Nov 2026, butir 14 "gambar
// terlalu kecil"): semua modal (.datatable-modal, .print-modal, .pdf-modal)
// mendapat sudut ubah-ukuran (CSS resize) + tombol "perbesar layar penuh"
// di header. Klik ganda header juga menukar layar penuh. Ukuran hasil seret
// diingat per dialog (localStorage, kunci = id overlay). Modal yang dibuat
// dinamis (pratinjau PDF) ikut tertangani lewat MutationObserver.

const DIALOG_UKUR_SELEKTOR = ".datatable-modal, .print-modal, .pdf-modal";
const DIALOG_UKUR_KUNCI = "dialogUkuran";

function dialogUkurMuat() {
  try { return JSON.parse(localStorage.getItem(DIALOG_UKUR_KUNCI) || "{}") || {}; }
  catch (e) { return {}; }
}

function dialogUkurSimpan(id, ukuran) {
  if (!id) return;
  try {
    const semua = dialogUkurMuat();
    if (ukuran) semua[id] = ukuran; else delete semua[id];
    localStorage.setItem(DIALOG_UKUR_KUNCI, JSON.stringify(semua));
  } catch (e) { /* storage diblokir: ukuran tidak diingat */ }
}

function dialogUkurSetMax(modal, maks) {
  modal.classList.toggle("is-max", maks);
  const btn = modal.querySelector(":scope .dialog-max-btn");
  if (btn) {
    btn.innerHTML = maks ? '<i class="bi bi-fullscreen-exit"></i>' : '<i class="bi bi-arrows-fullscreen"></i>';
    btn.title = maks ? "Kembalikan ukuran dialog (klik ganda judul)" : "Perbesar layar penuh (klik ganda judul). Seret sudut kanan bawah untuk ubah ukuran.";
  }
}

function dialogUkurPasang(modal) {
  if (modal.dataset.dialogUkur) return;
  modal.dataset.dialogUkur = "1";
  modal.classList.add("dialog-ukur");
  const overlay = modal.parentElement;
  const id = overlay && overlay.id ? overlay.id : "";

  const tersimpan = id ? dialogUkurMuat()[id] : null;
  if (tersimpan && tersimpan.w && tersimpan.h) {
    modal.style.width = tersimpan.w + "px";
    modal.style.height = tersimpan.h + "px";
  }

  const header = modal.querySelector(":scope > .datatable-head, :scope > .pdf-modal-header");
  if (header) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "icon-btn dialog-max-btn";
    btn.setAttribute("aria-label", "Perbesar atau kembalikan ukuran dialog");
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      dialogUkurSetMax(modal, !modal.classList.contains("is-max"));
    });
    const ikonTutup = header.querySelector(".bi-x-lg");
    const tutup = ikonTutup ? ikonTutup.closest("button") : null;
    if (tutup && tutup.parentElement) tutup.parentElement.insertBefore(btn, tutup);
    else header.appendChild(btn);
    dialogUkurSetMax(modal, false);

    header.addEventListener("dblclick", (e) => {
      if (e.target.closest("button, input, select, textarea, a, label")) return;
      dialogUkurSetMax(modal, !modal.classList.contains("is-max"));
    });
  }

  // Simpan ukuran hanya bila pengguna menyeret sudut (CSS resize menulis
  // style.width/height inline); bukan saat layar penuh.
  if (id && window.ResizeObserver) {
    let tunda = null;
    new ResizeObserver(() => {
      if (modal.classList.contains("is-max") || !modal.style.width || !modal.offsetWidth) return;
      clearTimeout(tunda);
      tunda = setTimeout(() => {
        dialogUkurSimpan(id, { w: Math.round(modal.offsetWidth), h: Math.round(modal.offsetHeight) });
      }, 300);
    }).observe(modal);
  }
}

// Kembalikan ke ukuran bawaan: hapus ukuran tersimpan dialog ini.
function dialogUkurReset(modal) {
  modal.style.width = "";
  modal.style.height = "";
  dialogUkurSetMax(modal, false);
  const overlay = modal.parentElement;
  if (overlay && overlay.id) dialogUkurSimpan(overlay.id, null);
}

function dialogUkurPindai(akar) {
  if (!akar || !akar.querySelectorAll) return;
  if (akar.matches && akar.matches(DIALOG_UKUR_SELEKTOR)) dialogUkurPasang(akar);
  akar.querySelectorAll(DIALOG_UKUR_SELEKTOR).forEach(dialogUkurPasang);
}

(function initDialogUkur() {
  const mulai = () => {
    dialogUkurPindai(document.body);
    new MutationObserver((daftar) => {
      daftar.forEach((m) => m.addedNodes.forEach((n) => { if (n.nodeType === 1) dialogUkurPindai(n); }));
    }).observe(document.body, { childList: true, subtree: true });
    // Klik kanan tombol perbesar = kembali ke ukuran bawaan.
    document.addEventListener("contextmenu", (e) => {
      const btn = e.target.closest && e.target.closest(".dialog-max-btn");
      if (!btn) return;
      e.preventDefault();
      const modal = btn.closest(".dialog-ukur");
      if (modal) { dialogUkurReset(modal); if (typeof toast === "function") toast("Ukuran dialog dikembalikan ke bawaan"); }
    });
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mulai);
  else mulai();
})();

/* ---------- Panel mengambang di atas peta: bisa digeser & diubah ukuran ----------
   Pola sama dgn panel Overlay Peta (maps-overlay.js): seret header untuk
   memindah, seret sudut kanan bawah untuk ubah ukuran, klik ganda header =
   kembali ke posisi & ukuran bawaan. Posisi/ukuran diingat per panel
   (localStorage). Nonaktif di layar <= 900px (panel mengikuti tata letak
   mobile). Tambah panel baru cukup lewat PANEL_GESER_UKUR. */
const PANEL_GESER_UKUR = [
  { id: "rpPanel", kunci: "rpPanelGeometri" }, // Koridor Komoditas (rantai-pasok.js)
];
const panelGeserMobile = () => window.matchMedia("(max-width: 900px)").matches;

function panelGeserBaca(kunci) {
  try { return JSON.parse(localStorage.getItem(kunci) || "{}") || {}; } catch (e) { return {}; }
}
function panelGeserSimpan(kunci, patch) {
  try { localStorage.setItem(kunci, JSON.stringify({ ...panelGeserBaca(kunci), ...patch })); }
  catch (e) { /* storage diblokir: tidak diingat */ }
}

// x, y = posisi relatif terhadap induk (area peta), dijepit agar tetap terlihat.
function panelGeserPosisikan(panel, x, y) {
  const induk = panel.offsetParent;
  if (!induk) return;
  const lebarInduk = induk.clientWidth, tinggiInduk = induk.clientHeight;
  const nx = Math.min(Math.max(x, 4), Math.max(4, lebarInduk - Math.min(panel.offsetWidth, 120)));
  const ny = Math.min(Math.max(y, 4), Math.max(4, tinggiInduk - 48));
  panel.style.left = `${nx}px`;
  panel.style.top = `${ny}px`;
  panel.style.right = "auto";
}

function panelGeserTerapkan(panel, kunci) {
  if (panelGeserMobile()) return;
  const g = panelGeserBaca(kunci);
  if (g.w) panel.style.width = `${g.w}px`;
  if (g.h) { panel.style.height = `${g.h}px`; panel.classList.add("panel-diubah"); }
  if (g.x != null && g.y != null) panelGeserPosisikan(panel, g.x, g.y);
}

function panelGeserReset(panel, kunci) {
  ["left", "top", "right", "width", "height"].forEach((k) => panel.style.removeProperty(k));
  panel.classList.remove("panel-diubah");
  try { localStorage.removeItem(kunci); } catch (e) { /* abaikan */ }
}

function panelGeserPasang(panel, kunci) {
  if (!panel || panel.dataset.panelGeser) return;
  panel.dataset.panelGeser = "1";
  panel.classList.add("panel-geser-ukur");
  const header = panel.querySelector(":scope > .map-panel-header, :scope > .maplayer-panel-header");
  if (header) {
    header.title = "Seret untuk memindah panel. Klik ganda: kembali ke posisi & ukuran bawaan.";
    let geser = null;
    header.addEventListener("pointerdown", (e) => {
      if (panelGeserMobile() || e.button !== 0 || e.target.closest("button, input, select, a")) return;
      geser = { dx: e.clientX - panel.offsetLeft, dy: e.clientY - panel.offsetTop, id: e.pointerId };
      header.setPointerCapture(e.pointerId);
      panel.classList.add("sedang-digeser");
      e.preventDefault();
    });
    header.addEventListener("pointermove", (e) => {
      if (!geser || e.pointerId !== geser.id) return;
      panelGeserPosisikan(panel, e.clientX - geser.dx, e.clientY - geser.dy);
    });
    const selesai = (e) => {
      if (!geser || e.pointerId !== geser.id) return;
      geser = null;
      panel.classList.remove("sedang-digeser");
      panelGeserSimpan(kunci, { x: panel.offsetLeft, y: panel.offsetTop });
    };
    header.addEventListener("pointerup", selesai);
    header.addEventListener("pointercancel", selesai);
    header.addEventListener("dblclick", (e) => {
      if (panelGeserMobile() || e.target.closest("button, input, select, a")) return;
      panelGeserReset(panel, kunci);
    });
  }
  // Ukuran dari sudut resize native: simpan hanya bila pengguna mengubahnya
  // (browser menulis style.width/height inline).
  if (window.ResizeObserver) {
    let tunda = null;
    new ResizeObserver(() => {
      if (panel.hidden || panelGeserMobile() || (!panel.style.width && !panel.style.height)) return;
      if (panel.style.height) panel.classList.add("panel-diubah");
      clearTimeout(tunda);
      tunda = setTimeout(() => panelGeserSimpan(kunci, { w: panel.offsetWidth, h: panel.offsetHeight }), 250);
    }).observe(panel);
  }
  // Terapkan geometri tersimpan saat panel pertama kali/kembali ditampilkan
  // (offsetParent baru ada ketika panel terlihat).
  const terapkan = () => { if (!panel.hidden) panelGeserTerapkan(panel, kunci); };
  new MutationObserver(terapkan).observe(panel, { attributes: true, attributeFilter: ["hidden"] });
  terapkan();
}

(function initPanelGeserUkur() {
  const mulai = () => PANEL_GESER_UKUR.forEach(({ id, kunci }) => panelGeserPasang(document.getElementById(id), kunci));
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mulai);
  else mulai();
})();
