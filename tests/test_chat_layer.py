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
    {"provinsi": "KERETA API", "kabupaten": "", "layer": "Rel Jawa", "label": None, "feature_count": 40},
    {"provinsi": "DKI JAKARTA", "kabupaten": "Jakarta Utara", "layer": "JALAN", "label": None, "feature_count": 900},
    {"provinsi": "JALUR KERETA API", "kabupaten": "", "layer": "JALUR KERETA API",
     "label": "Jalur Kereta Api (nasional, 2022)", "feature_count": 1460},
]
# ejaan wilayah_provinsi utk pecahan per provinsi bucket nasional flat
_WILAYAH = ["Banten", "Daerah Khusus Ibukota Jakarta", "Jawa Barat", "Sumatera Utara"]


class _Cur:
    def __init__(self):
        self.hasil = []

    def execute(self, sql, params=()):
        if "ILIKE ANY" in sql:
            pola = [p.strip("%").lower() for p in params[0]]
            self.hasil = [r for r in _META if any(
                k in " ".join(str(r[c] or "") for c in ("provinsi", "kabupaten", "layer", "label")).lower() for k in pola)]
        elif "SELECT DISTINCT provinsi, layer" in sql:
            prov, lay = (p.lower() for p in params)
            self.hasil = list({(r["provinsi"], r["layer"]): {"provinsi": r["provinsi"], "layer": r["layer"]}
                               for r in _META if r["provinsi"].lower() == prov and r["layer"].lower() == lay}.values())
        elif "SELECT kabupaten FROM map_layer_meta" in sql:
            self.hasil = [{"kabupaten": r["kabupaten"]} for r in _META if (r["provinsi"], r["layer"]) == tuple(params)]
        elif "unnest(wilayah_provinsi)" in sql:
            self.hasil = [{"p": w} for w in _WILAYAH]
        else:
            raise AssertionError(f"query tak terduga: {sql}")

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
    import app

    def sumber(cur, provinsi, kabupaten, layer):  # tiruan app._map_layer_sumber (kunci nyata + virtual)
        nyata = [r for r in _META if (r["provinsi"], r["kabupaten"], r["layer"]) == (provinsi, kabupaten, layer)]
        if nyata:
            return dict(nyata[0]), "", ()
        flat = [r for r in _META if (r["provinsi"], r["kabupaten"], r["layer"]) == (provinsi, "", layer)]
        if flat and kabupaten in _WILAYAH:
            return {**flat[0], "label": f"{flat[0]['label']} — {kabupaten}", "feature_count": 120}, "", ()
        raise app.HTTPException(404, "Layer tidak ditemukan")
    monkeypatch.setattr(app, "_map_layer_sumber", sumber)


def test_kata_kunci_buang_kata_umum():
    assert cp._kata_kunci_layer("tampilkan pada peta jalurnya perdagangan wilayah Jakarta") == ["perdagangan", "jakarta"]
    assert cp._kata_kunci_layer("jalur kereta api Banten") == ["jalur", "kereta", "api", "banten"]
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


def test_cari_jalur_kereta_api():
    teratas = cp._tool_daftar_layer_peta_overlay(kata_kunci="jalur kereta api Banten")["layer_cocok"][0]
    assert (teratas["provinsi"], teratas["layer"]) == ("JALUR KERETA API", "JALUR KERETA API")


@pytest.mark.parametrize("kab_model,ejaan", [
    ("DKI Jakarta", "Daerah Khusus Ibukota Jakarta"), ("jakarta", "Daerah Khusus Ibukota Jakarta"),
    ("BANTEN", "Banten"), ("Jabar", "Jawa Barat"), ("Papua", ""), ("", ""),
])
def test_layer_nasional_kunci_virtual_per_provinsi(kab_model, ejaan):
    actions = []
    h = cp._tool_tampilkan_layer_peta("jalur kereta api", kab_model, "jalur kereta api", actions=actions)
    assert h["status"] == "layer dinyalakan di peta"
    assert actions[0]["argumen"] == {"provinsi": "JALUR KERETA API", "kabupaten": ejaan, "layer": "JALUR KERETA API"}


def test_cocokkan_provinsi_ragu_tidak_menebak():
    assert cp._cocokkan_provinsi("Sumatera", ["Sumatera Utara", "Sumatera Barat"]) is None
    assert cp._cocokkan_provinsi("Sumut", ["Sumatera Utara", "Sumatera Barat"]) == "Sumatera Utara"


def test_wilayah_tak_ada_di_layer_tematik():
    actions = []
    h = cp._tool_tampilkan_layer_peta("ARUS PERDAGANGAN ANTAR PROVINSI", "Atlantis", "ARUS PERDAGANGAN RUPIAH",
                                      actions=actions)
    assert "tidak ada" in h["error"] and "DKI Jakarta" in h["wilayah_tersedia"] and actions == []
