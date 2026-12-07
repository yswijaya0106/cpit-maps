"""Pencarian tempat Google Places (places_google.py) + tool cari_tempat. HTTP dipalsukan."""
import pytest

import chat_kuota
import chat_providers as cp
import places_google as pg

_RESPON = {"places": [
    {"id": "p1", "displayName": {"text": "SPBU Belawan"}, "formattedAddress": "Jl. Belawan, Medan",
     "location": {"latitude": 3.78, "longitude": 98.69}, "primaryType": "gas_station",
     "googleMapsUri": "https://maps.google.com/?cid=1", "businessStatus": "OPERATIONAL"},
    {"id": "p2", "displayName": {"text": "SPBU Jauh"}, "formattedAddress": "Binjai",
     "location": {"latitude": 3.60, "longitude": 98.48}, "primaryType": "gas_station"},
    {"id": "p3", "displayName": {"text": "SPBU Dekat"}, "location": {"latitude": 3.775, "longitude": 98.685}},
    {"id": "p4", "displayName": {"text": "Tanpa lokasi"}},
]}


class _Resp:
    def __init__(self, status, data):
        self.status_code, self._data, self.text = status, data, str(data)

    def json(self):
        return self._data


@pytest.fixture
def http(monkeypatch):
    panggilan = []

    def pasang(status=200, data=_RESPON):
        def post(url, timeout, headers, json):
            panggilan.append({"url": url, "headers": headers, "json": json})
            return _Resp(status, data)
        monkeypatch.setattr(pg.requests, "post", post)
        return panggilan
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "kunci-uji")
    return pasang


def test_susun_permintaan():
    b = pg.susun_permintaan(" SPBU ", 3.7, 98.6, 80, "gas_station", 50, urut_jarak=True)
    assert b["textQuery"] == "SPBU" and b["languageCode"] == "id" and b["regionCode"] == "ID"
    assert b["pageSize"] == 20 and b["includedType"] == "gas_station" and b["rankPreference"] == "DISTANCE"
    assert b["locationBias"]["circle"]["radius"] == 50000.0  # batas API
    tanpa_pusat = pg.susun_permintaan("pasar Medan")
    assert "locationBias" not in tanpa_pusat and "rankPreference" not in tanpa_pusat and tanpa_pusat["pageSize"] == 10


def test_urai_hasil_radius_dan_urut():
    hasil = pg.urai_hasil(_RESPON, 3.78, 98.69, 5)
    assert [t["nama"] for t in hasil] == ["SPBU Belawan", "SPBU Dekat"]  # yg jauh & tanpa lokasi dibuang
    assert hasil[0]["jarak_km"] == 0 and hasil[1]["jarak_km"] > 0
    assert len(pg.urai_hasil(_RESPON)) == 3  # tanpa pusat: tidak difilter jarak


def test_cari_header_field_mask(http):
    panggilan = http()
    pg.cari("SPBU", 3.78, 98.69, 5)
    h = panggilan[0]["headers"]
    assert h["X-Goog-Api-Key"] == "kunci-uji" and "places.location" in h["X-Goog-FieldMask"]
    assert "places.reviews" not in h["X-Goog-FieldMask"] and " " not in h["X-Goog-FieldMask"]


def test_cari_galat_diteruskan(http):
    http(403, {"error": {"message": "Requests from referer <empty> are blocked."}})
    with pytest.raises(pg.GalatPlaces) as e:
        pg.cari("SPBU")
    assert "403" in str(e.value) and "referer" in str(e.value)


def test_kunci_cadangan(monkeypatch):
    monkeypatch.delenv("GOOGLE_PLACES_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "kunci-maps")
    assert pg.kunci_api() == "kunci-maps"


# ---------- tool cari_tempat ----------

@pytest.fixture
def jejak():
    j = cp._jejak_baru()
    cp._JEJAK.set(j)
    cp._PERAN.set("user")
    yield j
    cp._PERAN.set(None)


def test_tool_hasil_tampil_tanpa_unduhan(http, jejak):
    http()
    actions = []
    h = cp._tool_cari_tempat("SPBU", 3.78, 98.69, 5, urut="jarak", actions=actions)
    assert h["atribusi"] == "Google Maps" and h["jumlah"] == 2
    assert all("lat" not in t and "lon" not in t for t in h["tempat"])  # koordinat tidak diberikan ke model
    a = actions[0]
    assert a["nama"] == "tampilkan_tempat" and a["argumen"]["atribusi"] == "Google Maps" and a["argumen"]["id"]
    assert {"lat", "lon", "url_google_maps"} <= set(a["argumen"]["tempat"][0])
    assert not any(x["nama"] in ("dataset_tersedia", "unduh_berkas") for x in actions)  # bukan dataset
    assert jejak["pencarian_places"] == 1 and jejak["biaya_usd"] == pytest.approx(chat_kuota.harga_places())
    assert cp._langkah_ringkas("cari_tempat", {"kueri": "SPBU"}, h) is None  # tidak masuk memori


def test_tool_peran_umum_dan_tanpa_kunci(http, jejak, monkeypatch):
    http()
    cp._PERAN.set("umum")
    assert "tidak tersedia" in cp._tool_cari_tempat("SPBU", actions=[])["error"]
    cp._PERAN.set("user")
    monkeypatch.delenv("GOOGLE_PLACES_API_KEY")
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    assert "belum dikonfigurasi" in cp._tool_cari_tempat("SPBU", actions=[])["error"]
    assert jejak["pencarian_places"] == 0  # tidak ditagih bila tak ada permintaan


def test_tool_batas_per_pertanyaan_dan_validasi(http, jejak, monkeypatch):
    http()
    monkeypatch.setenv("CHAT_PLACES_MAKS_PER_PERTANYAAN", "1")
    cp._tool_cari_tempat("SPBU", actions=[])
    assert "Batas 1" in cp._tool_cari_tempat("SPBU", actions=[])["error"]
    jejak["pencarian_places"] = 0
    assert "lat DAN lon" in cp._tool_cari_tempat("SPBU", lat=3.7, actions=[])["error"]
    assert "angka" in cp._tool_cari_tempat("SPBU", lat="x", lon="y", actions=[])["error"]
    assert "kueri kosong" in cp._tool_cari_tempat("  ", actions=[])["error"]


def test_tool_galat_google_tetap_ditagih(http, jejak):
    http(500, {"error": {"message": "internal"}})
    h = cp._tool_cari_tempat("SPBU", actions=[])
    assert "500" in h["error"] and jejak["pencarian_places"] == 1
