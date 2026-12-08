"""Pencarian tempat lewat Google Places API (New) -- Text Search -- utk asisten chat.

Ketentuan Google yang membentuk rancangan ini
(developers.google.com/maps/documentation/places/web-service/policies):
- hasil TIDAK boleh diekspor/diunduh/disimpan (nama, alamat) di luar layanan ->
  hasil tidak dijadikan dataset chat (tak ada tombol Excel/CSV/SHP), tidak masuk
  memori percakapan, hanya ditampilkan di kartu chat & peta utama (peta Google);
- koordinat tidak boleh dipakai utk analisis turunan (mis. titik-dalam-poligon);
- atribusi "Google Maps" wajib di luar peta Google (kartu chat menampilkannya).

Kunci: GOOGLE_PLACES_API_KEY (kunci server, dibatasi IP); bila kosong dicoba
GOOGLE_MAPS_API_KEY -- kunci browser yg dibatasi referrer akan ditolak Google
(REQUEST_DENIED) dan pesannya diteruskan apa adanya."""
import math
import os
from typing import Any, Dict, List, Optional

import requests

URL_TEXT_SEARCH = "https://places.googleapis.com/v1/places:searchText"
# Hanya field yg dipakai (biaya Pro SKU dihitung dari field mask).
FIELD_MASK = ("places.id,places.displayName,places.formattedAddress,places.location,places.primaryType,"
              "places.googleMapsUri,places.businessStatus")
MAKS_HASIL = 20
MAKS_RADIUS_M = 50000.0
ATRIBUSI = "Google Maps"


class GalatPlaces(RuntimeError):
    """terkirim=True bila permintaan sudah sampai ke Google (ditagih walau gagal); False bila berhenti
    sebelum mengirim (kunci kosong, koneksi gagal)."""

    def __init__(self, pesan: str, terkirim: bool = False):
        super().__init__(pesan)
        self.terkirim = terkirim


def kunci_api() -> str:
    return (os.getenv("GOOGLE_PLACES_API_KEY") or os.getenv("GOOGLE_MAPS_API_KEY") or "").strip()


def _jarak_km(lat1, lon1, lat2, lon2) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def susun_permintaan(kueri: str, lat: Optional[float] = None, lon: Optional[float] = None,
                     radius_km: Optional[float] = None, jenis: Optional[str] = None,
                     maks: Optional[int] = None, urut_jarak: bool = False) -> Dict[str, Any]:
    body: Dict[str, Any] = {"textQuery": kueri.strip(), "languageCode": "id", "regionCode": "ID",
                            "pageSize": max(1, min(int(maks or 10), MAKS_HASIL))}
    if jenis:
        body["includedType"] = jenis
    if lat is not None and lon is not None:
        radius_m = min(MAKS_RADIUS_M, max(100.0, float(radius_km or 10) * 1000))
        body["locationBias"] = {"circle": {"center": {"latitude": float(lat), "longitude": float(lon)},
                                           "radius": radius_m}}
        if urut_jarak:
            body["rankPreference"] = "DISTANCE"
    return body


def urai_hasil(data: Dict[str, Any], lat: Optional[float] = None, lon: Optional[float] = None,
               radius_km: Optional[float] = None) -> List[Dict[str, Any]]:
    """Respons -> daftar tempat ringkas. Dengan pusat: jarak garis lurus dihitung, dan
    yang di luar radius dibuang (locationBias hanya condong, bukan membatasi)."""
    hasil = []
    for p in data.get("places") or []:
        loc = p.get("location") or {}
        if loc.get("latitude") is None or loc.get("longitude") is None:
            continue
        t = {"nama": (p.get("displayName") or {}).get("text") or "(tanpa nama)",
             "alamat": p.get("formattedAddress"), "lat": loc["latitude"], "lon": loc["longitude"],
             "jenis": p.get("primaryType"), "status": p.get("businessStatus"),
             "place_id": p.get("id"), "url_google_maps": p.get("googleMapsUri")}
        if lat is not None and lon is not None:
            t["jarak_km"] = round(_jarak_km(float(lat), float(lon), t["lat"], t["lon"]), 2)
            if radius_km and t["jarak_km"] > float(radius_km) * 1.05:
                continue
        hasil.append(t)
    if lat is not None and lon is not None:
        hasil.sort(key=lambda t: t["jarak_km"])
    return hasil


def cari(kueri: str, lat=None, lon=None, radius_km=None, jenis=None, maks=None, urut_jarak=False,
         timeout: float = 15) -> List[Dict[str, Any]]:
    kunci = kunci_api()
    if not kunci:
        raise GalatPlaces("Pencarian tempat Google belum dikonfigurasi (GOOGLE_PLACES_API_KEY kosong).")
    try:
        resp = requests.post(URL_TEXT_SEARCH, timeout=timeout,
                             headers={"Content-Type": "application/json", "X-Goog-Api-Key": kunci,
                                      "X-Goog-FieldMask": FIELD_MASK},
                             json=susun_permintaan(kueri, lat, lon, radius_km, jenis, maks, urut_jarak))
    except requests.RequestException as e:
        raise GalatPlaces(f"Google Places tidak dapat dihubungi: {e}")
    if resp.status_code != 200:
        try:
            pesan = resp.json().get("error", {}).get("message") or resp.text[:300]
        except ValueError:
            pesan = resp.text[:300]
        raise GalatPlaces(f"Google Places menolak permintaan ({resp.status_code}): {pesan}", terkirim=True)
    return urai_hasil(resp.json(), lat, lon, radius_km)
