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
