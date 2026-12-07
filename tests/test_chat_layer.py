"""Pencarian & penyalaan layer overlay dari chat (daftar_layer_peta_overlay kata_kunci,
tampilkan_layer_peta) + Claude kredit habis tidak naik tingkat. DB dipalsukan."""
from contextlib import contextmanager

import pytest

import chat_providers as cp

_META = [
    {"provinsi": "ARUS PERDAGANGAN ANTAR PROVINSI", "kabupaten": "DKI Jakarta", "layer": "ARUS PERDAGANGAN RUPIAH",
     "label": "Arus Perdagangan — ketebalan = Rupiah", "feature_count": 66},
    {"provinsi": "ARUS PERDAGANGAN ANTAR PROVINSI", "kabupaten": "DKI Jakarta", "layer": "ARUS PERDAGANGAN TON",
     "label": "Arus Perdagangan — ketebalan = Ton", "feature_count": 66},
    {"provinsi": "ARUS PERDAGANGAN ANTAR PROVINSI", "kabupaten": "Seluruh Indonesia", "layer": "ARUS PERDAGANGAN RUPIAH",
     "label": "Arus Perdagangan — ketebalan = Rupiah", "feature_count": 1122},
    {"provinsi": "KERETA API", "kabupaten": "Banten", "layer": "Jalur Kereta Api", "label": None, "feature_count": 40},
    {"provinsi": "DKI JAKARTA", "kabupaten": "Jakarta Utara", "layer": "JALAN", "label": None, "feature_count": 900},
]


class _Cur:
    def __init__(self):
        self.hasil = []

    def execute(self, sql, params=()):
        if "ILIKE ANY" in sql:
            pola = [p.strip("%").lower() for p in params[0]]
            self.hasil = [r for r in _META if any(
                k in " ".join(str(r[c] or "") for c in ("provinsi", "kabupaten", "layer", "label")).lower() for k in pola)]
        else:  # pencarian persis (lower = lower)
            prov, kab, lay = (p.lower() for p in params)
            self.hasil = [r for r in _META if r["provinsi"].lower() == prov and r["kabupaten"].lower() == kab
                          and r["layer"].lower() == lay]

    def fetchall(self):
        return self.hasil

    def fetchone(self):
        return self.hasil[0] if self.hasil else None


@pytest.fixture(autouse=True)
def db_palsu(monkeypatch):
    @contextmanager
    def palsu():
        yield _Cur()
    monkeypatch.setattr(cp, "db_cursor", palsu)


def test_kata_kunci_buang_kata_umum():
    assert cp._kata_kunci_layer("tampilkan pada peta jalurnya perdagangan wilayah Jakarta") == ["perdagangan", "jakarta"]
    assert cp._kata_kunci_layer("tampilkan layer di peta") == []


def test_cari_perdagangan_jakarta_dapat_tema_bukan_provinsi():
    h = cp._tool_daftar_layer_peta_overlay(kata_kunci="perdagangan Jakarta")
    teratas = h["layer_cocok"][0]
    # jebakan: provinsi='DKI JAKARTA' (layer JALAN) hanya cocok 1 kata; tema perdagangan + kabupaten Jakarta cocok 2
    assert teratas["provinsi"] == "ARUS PERDAGANGAN ANTAR PROVINSI" and teratas["kabupaten"] == "DKI Jakarta"
    nama = [(r["kabupaten"], r["layer"]) for r in h["layer_cocok"][:2]]
    assert ("DKI Jakarta", "ARUS PERDAGANGAN RUPIAH") in nama and ("DKI Jakarta", "ARUS PERDAGANGAN TON") in nama


def test_kata_kunci_terlalu_umum():
    assert "terlalu umum" in cp._tool_daftar_layer_peta_overlay(kata_kunci="tampilkan peta")["error"]


def test_tampilkan_layer_persis_memancarkan_aksi():
    actions = []
    h = cp._tool_tampilkan_layer_peta("arus perdagangan antar provinsi", "dki jakarta", "arus perdagangan rupiah",
                                      actions=actions)
    assert h["status"] == "layer dinyalakan di peta" and h["jumlah_fitur"] == 66
    # nilai dikirim ke frontend PERSIS spt di map_layer_meta (huruf besar/kecil asli), bukan tebakan model
    assert actions == [{"nama": "tampilkan_layer_peta_overlay", "argumen": {
        "provinsi": "ARUS PERDAGANGAN ANTAR PROVINSI", "kabupaten": "DKI Jakarta", "layer": "ARUS PERDAGANGAN RUPIAH"}}]
    assert "tampilkan_layer_peta_overlay" in cp._AKSI_PETA  # memenuhi pemeriksaan "tampilkan di peta"


def test_tampilkan_layer_salah_beri_saran():
    actions = []
    h = cp._tool_tampilkan_layer_peta("DKI JAKARTA", "", "Arus Perdagangan", actions=actions)
    assert "tidak ditemukan" in h["error"] and actions == []
    assert any(r["layer"].startswith("ARUS PERDAGANGAN") for r in h["mungkin_maksud"])


def test_claude_kredit_habis_tidak_naik_tingkat(monkeypatch):
    try:
        import httpx2 as httpx
    except ImportError:
        import httpx
    resp = httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    galat = cp.anthropic.BadRequestError("Your credit balance is too low to access the Anthropic API.",
                                         response=resp, body=None)
    dipanggil = []

    class _Klien:
        def __init__(self, **_):
            self.messages = self

        def create(self, **kw):
            dipanggil.append(kw["model"])
            raise galat

    monkeypatch.setattr(cp.anthropic, "Anthropic", _Klien)
    monkeypatch.setattr(cp, "_chat_system_text", lambda *a, **k: "S")
    cp._JEJAK.set(cp._jejak_baru())
    cp._HASIL_TOOL.set([])
    cp._PERAN.set(None)
    cp._MULAI.set(None)
    cp._TINGKAT.set("ringan")
    from types import SimpleNamespace
    with pytest.raises(cp._ClaudeGagal) as e:
        cp._call_claude_berjenjang("k", [SimpleNamespace(role="user", text="halo")], None)
    assert not e.value.eskalasi and dipanggil == [cp.CLAUDE_MODEL_RINGAN]  # tidak mencoba Sonnet/Opus sia-sia
