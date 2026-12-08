"""Pertanyaan chat sebagai tugas latar (background job): POST mengembalikan id
seketika, jawaban disusun di thread, browser menanyakan status tiap ~1 detik
dan menampilkan langkah yang sedang berjalan ("Menjalankan query database",
"Mencari di internet", ...).

Kenapa bukan satu permintaan panjang: analisis besar bisa 1-5 menit; proxy
(nginx bawaan 60 dtk) memutus permintaan selama itu, dan pengguna tidak tahu
apa yang sedang terjadi. Status disimpan sebagai JSON di disk (.cache/
chat_tugas/) supaya worker uvicorn mana pun bisa membacanya (staging = 2
worker); hanya thread pemilik tugas yang menulis, jadi tidak ada rebutan tulis.
Penulisan atomik (tulis berkas sementara lalu os.replace)."""
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional

ROOT = Path(__file__).resolve().parent
DIR_TUGAS = ROOT / ".cache" / "chat_tugas"
_ID_RE = re.compile(r"^[a-f0-9]{16}$")
# 1 jam (dulu 24 jam): hasil bisa memuat hasil Google Places (nama/alamat) yang tidak boleh disimpan lama
# (places_google.py). Tugas yg masih berjalan aman: detak memperbarui berkasnya tiap DETAK_DETIK.
MAKS_UMUR_DETIK = 3600
MAKS_LANGKAH = 60
DETAK_DETIK = 30


def _p(tugas_id: str, akhiran: str = ".json") -> Path:
    return DIR_TUGAS / f"{tugas_id}{akhiran}"


def _tulis(tugas: Dict[str, Any]) -> None:
    DIR_TUGAS.mkdir(parents=True, exist_ok=True)
    sementara = _p(tugas["id"], f".{os.getpid()}.{threading.get_ident()}.tmp")
    sementara.write_text(json.dumps(tugas, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(sementara, _p(tugas["id"]))


def _bersihkan_lama() -> None:
    batas = time.time() - MAKS_UMUR_DETIK
    for p in DIR_TUGAS.glob("*"):
        try:
            if p.stat().st_mtime < batas:
                p.unlink()
        except OSError:
            pass


def batas_macet_detik() -> float:
    """Tugas 'berjalan' tanpa detak selama ini dianggap putus (server dimulai ulang / worker mati).
    Detak (jalankan) jalan tiap DETAK_DETIK selama thread hidup -- terlepas dari langkah berulang,
    panggilan LLM yg lama, atau batas per pertanyaan = 0 (tanpa batas)."""
    return DETAK_DETIK * 6


class Tugas:
    """Pegangan tulis milik thread pelaksana."""

    def __init__(self, tugas: Dict[str, Any]):
        self.data = tugas
        self._kunci = threading.Lock()

    @property
    def id(self) -> str:
        return self.data["id"]

    def langkah(self, teks: str) -> None:
        with self._kunci:
            daftar = self.data["langkah"]
            if daftar and daftar[-1]["teks"] == teks:
                return  # langkah yg sama berturut-turut (mis. 3 query) tidak diulang; tetap hidup lewat detak
            # nomor urut tetap naik walau daftar dipangkas -> browser (sejak=n) tidak macet setelah MAKS_LANGKAH
            n = self.data.get("jumlah_langkah", 0) + 1
            self.data["jumlah_langkah"] = n
            daftar.append({"n": n, "t": round(time.time() - self.data["mulai"], 1), "teks": teks})
            del daftar[:-MAKS_LANGKAH]
            self.data["diperbarui"] = time.time()
            _tulis(self.data)

    def detak(self) -> None:
        with self._kunci:
            if self.data["status"] == "berjalan":
                self.data["diperbarui"] = time.time()
                _tulis(self.data)

    def selesai(self, hasil: Dict[str, Any]) -> None:
        with self._kunci:
            self.data.update(status="selesai", hasil=hasil, diperbarui=time.time())
            _tulis(self.data)

    def gagal(self, kode: int, detail: str, status: str = "galat") -> None:
        with self._kunci:
            self.data.update(status=status, galat={"kode": kode, "detail": detail}, diperbarui=time.time())
            _tulis(self.data)

    def dibatalkan(self) -> bool:
        return _p(self.id, ".batal").exists()


def buat(pengguna: Optional[str], pertanyaan: str) -> Tugas:
    DIR_TUGAS.mkdir(parents=True, exist_ok=True)
    _bersihkan_lama()
    sekarang = time.time()
    t = Tugas({"id": uuid.uuid4().hex[:16], "pengguna": pengguna, "pertanyaan": (pertanyaan or "")[:300],
               "status": "berjalan", "mulai": sekarang, "diperbarui": sekarang, "langkah": [],
               "hasil": None, "galat": None})
    _tulis(t.data)
    return t


def baca(tugas_id: str, pengguna: Optional[str], sejak: int = 0) -> Optional[Dict[str, Any]]:
    """Status utk pemiliknya saja (None = tidak ada / milik orang lain). `sejak` = jumlah
    langkah yg sudah diterima browser -> hanya langkah baru yang dikirim."""
    if not _ID_RE.match(tugas_id or ""):
        return None
    try:
        tugas = json.loads(_p(tugas_id).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if tugas.get("pengguna") != pengguna:
        return None
    if tugas["status"] == "berjalan" and time.time() - tugas["diperbarui"] > batas_macet_detik():
        tugas["status"] = "galat"
        tugas["galat"] = {"kode": 503, "detail": "Proses jawaban terputus (server dimulai ulang). Coba kirim lagi."}
    sejak = max(0, int(sejak or 0))
    return {"id": tugas["id"], "status": tugas["status"], "detik": round(time.time() - tugas["mulai"], 1),
            "langkah": [x for x in tugas["langkah"] if x.get("n", 0) > sejak],
            "jumlah_langkah": tugas.get("jumlah_langkah", len(tugas["langkah"])),
            "hasil": tugas.get("hasil"), "galat": tugas.get("galat")}


def batalkan(tugas_id: str, pengguna: Optional[str]) -> bool:
    """Tandai batal (berkas penanda, terbaca worker mana pun); thread berhenti di
    pemeriksaan berikutnya (awal putaran tool) -- panggilan LLM yg sedang jalan selesai dulu."""
    status = baca(tugas_id, pengguna)
    if not status or status["status"] != "berjalan":
        return False
    _p(tugas_id, ".batal").write_text("1", encoding="utf-8")
    return True


def jalankan(tugas: Tugas, kerja: Callable[[Tugas], Dict[str, Any]],
             saat_selesai: Optional[Callable[[], None]] = None) -> threading.Thread:
    """kerja(tugas) -> hasil (dict) di thread daemon; HTTPException -> galat dgn kodenya. Thread detak
    terpisah memperbarui berkas tiap DETAK_DETIK selama kerja berjalan (lihat batas_macet_detik)."""
    henti = threading.Event()

    def _detak():
        while not henti.wait(DETAK_DETIK):
            try:
                tugas.detak()
            except OSError as e:  # disk penuh dsb.: jangan matikan pelaksana
                print(f"  [chat] detak tugas {tugas.id} gagal: {e}")

    threading.Thread(target=_detak, name=f"chat-detak-{tugas.id}", daemon=True).start()

    def _jalan():
        try:
            tugas.selesai(kerja(tugas))
        except Exception as e:  # noqa: BLE001 -- apa pun yg gagal harus sampai ke browser
            kode = getattr(e, "status_code", 500)
            detail = getattr(e, "detail", None) or "Terjadi kesalahan saat menyusun jawaban."
            if kode == 500 and not getattr(e, "detail", None):
                print(f"  [chat] tugas {tugas.id} gagal: {e}")
            tugas.gagal(kode, str(detail), "dibatalkan" if kode == 499 else "galat")
        finally:
            henti.set()
            if saat_selesai:
                saat_selesai()

    th = threading.Thread(target=_jalan, name=f"chat-tugas-{tugas.id}", daemon=True)
    th.start()
    return th
