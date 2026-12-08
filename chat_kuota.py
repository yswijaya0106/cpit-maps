"""Kuota & biaya asisten chat utk banyak pengguna (standar pengembangan AI v1.21
A8/A10): perkiraan biaya per panggilan LLM, batas biaya harian & jumlah
pertanyaan per menit per pengguna (dari chat_log, jadi berlaku lintas worker),
batas pertanyaan serentak per pengguna (per proses), dan batas waktu/biaya per
satu pertanyaan (dicek di loop tool chat_providers).

Semua angka bisa diubah lewat .env; 0 = tanpa batas. Harga = PERKIRAAN dari
daftar harga publik (USD per 1 juta token) -- utk mengendalikan pemakaian,
bukan tagihan resmi."""
import os
import threading
from contextlib import contextmanager
from typing import Optional

from fastapi import HTTPException


def _f(nama: str, bawaan: float) -> float:
    try:
        return float(os.getenv(nama, "") or bawaan)
    except ValueError:
        return bawaan


# (input, output, baca cache) USD / 1 juta token. Tulis cache = 1,25x input.
# Model tak terdaftar -> CHAT_HARGA_DEFAULT_MASUK/_KELUAR (sengaja agak tinggi).
_HARGA = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    # Provider cadangan (harga publik per Des 2026; ubah di sini bila berubah). Tanpa entri ini model
    # tsb dihitung dgn harga cadangan 3/15 -- ~20x terlalu mahal utk gpt-4o-mini -> kuota habis semu.
    "gpt-4o-mini": (0.15, 0.60, 0.075),
    "gemini-2.5-flash-lite": (0.10, 0.40, 0.025),
    "grok-3-mini": (0.30, 0.50, 0.075),
}
_HARGA_PENCARIAN_WEB = 0.01  # USD per pencarian web_search (10 USD / 1.000)


def harga_places() -> float:
    """USD per Text Search Google Places (field Pro, ~32 USD / 1.000; ubah via env)."""
    return _f("CHAT_HARGA_PLACES_USD", 0.035)


def harga_model(model: Optional[str]) -> tuple:
    if model in _HARGA:
        return _HARGA[model]
    masuk = _f("CHAT_HARGA_DEFAULT_MASUK", 3.0)
    return masuk, _f("CHAT_HARGA_DEFAULT_KELUAR", 15.0), masuk * 0.1


def biaya_usd(model: Optional[str], masuk, keluar, cache_baca=0, cache_tulis=0, pencarian_web=0) -> float:
    """masuk = total token input TERMASUK cache_baca & cache_tulis (spt _catat_token)."""
    h_masuk, h_keluar, h_baca = harga_model(model)
    masuk, keluar = int(masuk or 0), int(keluar or 0)
    cache_baca, cache_tulis = int(cache_baca or 0), int(cache_tulis or 0)
    biasa = max(0, masuk - cache_baca - cache_tulis)
    return ((biasa * h_masuk + cache_tulis * h_masuk * 1.25 + cache_baca * h_baca + keluar * h_keluar) / 1e6
            + int(pencarian_web or 0) * _HARGA_PENCARIAN_WEB)


# ---------- batas per peran ----------
# Bawaan: admin tanpa batas biaya; 'umum' (pengunjung publik) paling ketat.
_BAWAAN_HARIAN = {"admin": 0.0, "user": 5.0, "umum": 1.0}
_BAWAAN_PER_MENIT = {"admin": 0, "user": 10, "umum": 5}


def batas_harian_usd(peran: Optional[str]) -> float:
    p = peran or "user"
    return _f(f"CHAT_BUDGET_HARIAN_USD_{p.upper()}", _BAWAAN_HARIAN.get(p, _BAWAAN_HARIAN["user"]))


def batas_per_menit(peran: Optional[str]) -> int:
    p = peran or "user"
    return int(_f(f"CHAT_MAKS_PER_MENIT_{p.upper()}", _BAWAAN_PER_MENIT.get(p, _BAWAAN_PER_MENIT["user"])))


def batas_serentak() -> int:
    return int(_f("CHAT_MAKS_SERENTAK", 2))


def batas_detik_pertanyaan() -> float:
    return _f("CHAT_BATAS_DETIK_PERTANYAAN", 300)


def batas_usd_pertanyaan() -> float:
    return _f("CHAT_MAKS_USD_PERTANYAAN", 2.0)


# ---------- pemeriksaan sebelum menjawab ----------

def pemakaian(cur, pengguna: str) -> dict:
    """Biaya hari ini (zona WIB) & jumlah pertanyaan 60 detik terakhir dari chat_log."""
    cur.execute(
        "SELECT COALESCE(SUM(biaya_usd) FILTER (WHERE waktu >= date_trunc('day', now() AT TIME ZONE 'Asia/Jakarta') "
        "AT TIME ZONE 'Asia/Jakarta'), 0) AS biaya_hari_ini, "
        "COUNT(*) FILTER (WHERE waktu >= now() - interval '60 seconds') AS per_menit "
        "FROM chat_log WHERE pengguna = %s AND waktu >= now() - interval '2 days'",
        (pengguna,),
    )
    r = cur.fetchone()
    return {"biaya_hari_ini": float(r["biaya_hari_ini"] or 0), "per_menit": int(r["per_menit"] or 0)}


def periksa(pakai: dict, peran: Optional[str]) -> None:
    """HTTPException 429 bila kuota harian / per menit terlampaui."""
    harian = batas_harian_usd(peran)
    if harian > 0 and pakai["biaya_hari_ini"] >= harian:
        raise HTTPException(429, f"Kuota asisten hari ini sudah habis (perkiraan US${pakai['biaya_hari_ini']:.2f} "
                                 f"dari US${harian:.2f}). Kuota pulih besok pukul 00.00 WIB; hubungi admin "
                                 "bila perlu tambahan.")
    per_menit = batas_per_menit(peran)
    if per_menit > 0 and pakai["per_menit"] >= per_menit:
        raise HTTPException(429, f"Terlalu banyak pertanyaan dalam satu menit (maks {per_menit}). "
                                 "Tunggu sebentar lalu coba lagi.")


_SERENTAK: dict = {}
_KUNCI = threading.Lock()


def ambil_slot(pengguna: str) -> None:
    """Ambil satu slot pertanyaan serentak (429 bila penuh). WAJIB dipasangkan lepas_slot."""
    maks = batas_serentak()
    with _KUNCI:
        n = _SERENTAK.get(pengguna, 0)
        if maks > 0 and n >= maks:
            raise HTTPException(429, f"Masih ada {n} pertanyaan Anda yang sedang diproses. "
                                     "Tunggu jawabannya selesai dulu.")
        _SERENTAK[pengguna] = n + 1


def lepas_slot(pengguna: str) -> None:
    with _KUNCI:
        sisa = _SERENTAK.get(pengguna, 1) - 1
        if sisa > 0:
            _SERENTAK[pengguna] = sisa
        else:
            _SERENTAK.pop(pengguna, None)


@contextmanager
def slot_serentak(pengguna: str):
    """Batasi pertanyaan yg sedang diproses bersamaan per pengguna (per proses
    worker -- cukup utk mencegah satu tab memborong worker)."""
    ambil_slot(pengguna)
    try:
        yield
    finally:
        lepas_slot(pengguna)
