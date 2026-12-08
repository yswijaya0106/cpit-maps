"""Nama kolom aman utk SHP (format DBF: maks 10 karakter, unik). Dipakai export SHP
layer overlay di app.py dan export SHP hasil chat (chat_keluaran.py) -- modul
terpisah supaya chat_keluaran tidak perlu mengimpor app.py."""
import re


def shp_nama_kolom_aman(nama_asli: list) -> dict:
    """nama_asli -> nama field SHP (maks 10 karakter, huruf besar, unik)."""
    terpakai, peta = set(), {}
    for n in nama_asli:
        dasar = (re.sub(r"[^A-Za-z0-9_]", "_", str(n))[:10] or "F").upper()
        kandidat, i = dasar, 1
        while kandidat in terpakai:
            i += 1
            akhiran = str(i)
            kandidat = dasar[: 10 - len(akhiran)] + akhiran
        terpakai.add(kandidat)
        peta[n] = kandidat
    return peta
