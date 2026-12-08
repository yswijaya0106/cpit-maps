/* The Next - SiJalan — travel mode selection & Google Directions route computation */

function bindModeGrid() {
  document.querySelectorAll(".mode-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.classList.contains("active")) return;
      document.querySelectorAll(".mode-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.mode = btn.dataset.mode;

      // If a route was already searched, recompute it immediately for the
      // new mode instead of leaving the old mode's route on screen.
      if (state.origin && state.destination) {
        findRoutes();
      }
    });
  });
}

function googleTravelMode(mode) {
  // Google Directions has no motorcycle profile; fall back to DRIVING.
  if (mode === "MOTORCYCLE") return google.maps.TravelMode.DRIVING;
  return google.maps.TravelMode[mode];
}

function directionsRequest(origin, destination, waypoints, travelMode, provideAlternatives, avoidTolls) {
  const svc = new google.maps.DirectionsService();
  return new Promise((resolve, reject) => {
    svc.route(
      {
        origin: { lat: origin.lat, lng: origin.lng },
        destination: { lat: destination.lat, lng: destination.lng },
        waypoints: waypoints.map((w) => ({ location: { lat: w.lat, lng: w.lng }, stopover: true })),
        travelMode,
        provideRouteAlternatives: provideAlternatives,
        avoidTolls: !!avoidTolls,
        optimizeWaypoints: false,
      },
      (result, status) => {
        if (status === "OK") resolve(result);
        else reject(status);
      }
    );
  });
}

/* Status Google Directions -> kalimat untuk pengguna (dulu yang tampil kode mentah "ZERO_RESULTS"). */
const DIRECTIONS_STATUS_TEKS = {
  ZERO_RESULTS: "tidak ada rute darat di data Google (titik mungkin jauh dari jalan umum, mis. di tengah kebun/hutan, atau dipisah laut)",
  NOT_FOUND: "lokasi tidak dikenali Google",
  MAX_WAYPOINTS_EXCEEDED: "titik singgah terlalu banyak",
  MAX_ROUTE_LENGTH_EXCEEDED: "rute terlalu panjang",
  OVER_QUERY_LIMIT: "batas permintaan Google tercapai, coba lagi sebentar lagi",
  REQUEST_DENIED: "permintaan ditolak Google (cek kunci API)",
  UNKNOWN_ERROR: "galat sementara di server Google, coba lagi",
};

function labelTitik(points, i) {
  if (i === 0) return "A";
  if (i === points.length - 1) return "B";
  return `Titik ${i}`;
}

/* Cadangan OpenStreetMap (OSRM, server demo publik -- sama dgn rute_jalan di chat) untuk segmen yang
   tidak ditemukan Google: data OSM sering memuat jalan perkebunan/desa yang tidak ada di Google.
   Hanya profil mobil (server demo publik tidak menyediakan jalan kaki/sepeda). Hasilnya dibentuk
   seperti respons Google supaya buildRouteMeta, analisis, dan ekspor tetap jalan. */
const OSRM_RUTE_URL = "https://router.project-osrm.org/route/v1/driving";
const OSRM_BATAS_WAKTU_MS = 8000; // sama dgn rute_jalan di chat_providers.py (timeout=8)
// OSRM menempelkan titik ke jalan OSM terdekat TANPA batas jarak: lebih jauh dari ini, rutenya tidak lagi
// mewakili titik yang diklik (garis tak menyentuh penanda, jarak terpotong) -> ditolak dgn pesan jelas.
const OSRM_MAKS_TEMPEL_M = 3000;
// Server demo publik TIDAK mendukung exclude=toll/ferry (dicek: "Exclude flag combination is not
// supported"), jadi tol & feri DIDETEKSI dari intersections[].classes lalu ditandai, bukan dihindari.
const _osrmCache = new Map();

function fetchDenganBatasWaktu(url, ms) {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), ms);
  return fetch(url, { signal: ctrl.signal }).finally(() => clearTimeout(t));
}

async function osrmMentah(a, b) {
  const url = `${OSRM_RUTE_URL}/${a.lng},${a.lat};${b.lng},${b.lat}?overview=full&geometries=geojson&steps=true`;
  if (_osrmCache.has(url)) return _osrmCache.get(url);
  let res;
  try {
    res = await fetchDenganBatasWaktu(url, OSRM_BATAS_WAKTU_MS);
  } catch (e) {
    throw new Error(e && e.name === "AbortError" ? "server OpenStreetMap tidak menjawab dalam 8 detik" : "server OpenStreetMap tidak dapat dihubungi");
  }
  if (!res.ok) throw new Error(`server OpenStreetMap menjawab HTTP ${res.status}`);
  const data = await res.json();
  if (data.code !== "Ok" || !data.routes || !data.routes[0]) throw new Error(`OpenStreetMap: ${data.code || "tanpa rute"}`);
  if (_osrmCache.size > 50) _osrmCache.clear();
  _osrmCache.set(url, data);
  return data;
}

async function osrmRuteSepertiGoogle(a, b, labelA, labelB) {
  const data = await osrmMentah(a, b);
  const jauh = (data.waypoints || []).map((w, k) => ({ w, label: k === 0 ? labelA : labelB }))
    .filter(({ w }) => (w.distance || 0) > OSRM_MAKS_TEMPEL_M);
  if (jauh.length) {
    throw new Error(jauh.map(({ w, label }) =>
      `${label} berjarak ${(w.distance / 1000).toFixed(1).replace(".", ",")} km dari jalan OpenStreetMap terdekat`).join("; "));
  }
  const r = data.routes[0];
  const ll = ([lng, lat]) => new google.maps.LatLng(lat, lng);
  let lewatTol = false;
  let lewatFeri = false;
  const steps = (r.legs[0].steps || []).filter((s) => s.geometry && s.geometry.coordinates.length).map((s) => {
    const c = s.geometry.coordinates;
    const kelas = (s.intersections || []).flatMap((x) => x.classes || []);
    if (kelas.includes("toll")) lewatTol = true;
    if (s.mode === "ferry" || kelas.includes("ferry")) lewatFeri = true;
    return {
      // Nama jalan OSM = teks bebas (siapa pun bisa mengedit OSM) -> teks_polos: JANGAN lewat stripHtml/innerHTML.
      instructions: s.name || s.ref || "Jalan tanpa nama (OSM)",
      teks_polos: true,
      distance: { value: s.distance },
      duration: { value: s.duration },
      start_location: ll(c[0]),
      end_location: ll(c[c.length - 1]),
    };
  });
  return {
    legs: [{ distance: { value: r.distance }, duration: { value: r.duration }, steps }],
    overview_path: r.geometry.coordinates.map(ll),
    summary: "OpenStreetMap",
    sumberOsm: true,
    lewatTol,
    lewatFeri,
  };
}

function bisaCadanganOsrm(travelMode) {
  return travelMode === google.maps.TravelMode.DRIVING;
}

/* Satu segmen: Google dulu; bila ZERO_RESULTS dan mode mobil/motor, coba OSRM. Galat lain atau OSRM
   gagal -> Error dgn nama segmen, supaya pengguna tahu titik mana yang harus digeser.
   catatanOsm: {segmen:[], tolTakTerhindar:[], feri:[]} utk pemberitahuan setelah selesai. */
async function ruteSegmen(points, i, travelMode, provideAlternatives, avoidTolls, catatanOsm) {
  const a = points[i];
  const b = points[i + 1];
  const nama = `${labelTitik(points, i)} → ${labelTitik(points, i + 1)}`;
  const catat = (daftar) => { if (!daftar.includes(nama)) daftar.push(nama); };
  try {
    return await directionsRequest(a, b, [], travelMode, provideAlternatives, avoidTolls);
  } catch (status) {
    const alasan = DIRECTIONS_STATUS_TEKS[status] || status;
    if (status === "ZERO_RESULTS" && bisaCadanganOsrm(travelMode)) {
      let osm;
      try {
        osm = await osrmRuteSepertiGoogle(a, b, labelTitik(points, i), labelTitik(points, i + 1));
      } catch (e) {
        console.warn("cadangan OSRM gagal", nama, e);
        throw new Error(`segmen ${nama}: ${alasan}; cadangan OpenStreetMap juga tidak bisa dipakai (${e.message}). Geser titik ke dekat jalan.`);
      }
      catat(catatanOsm.segmen);
      if (osm.lewatFeri) catat(catatanOsm.feri);
      if (avoidTolls && osm.lewatTol) {
        catat(catatanOsm.tolTakTerhindar);
        osm = { ...osm, tolTakTerhindar: true };
      }
      return { routes: [osm] };
    }
    throw new Error(`segmen ${nama}: ${alasan}`);
  }
}

function catatanOsmBaru() {
  return { segmen: [], tolTakTerhindar: [], feri: [] };
}

/* Label sumber OSM utk nama rute: semua segmen OSM vs sebagian; tol yg tak bisa dihindari & feri ikut disebut. */
function labelOsm(routes) {
  const osm = routes.filter((r) => r.sumberOsm);
  if (!osm.length) return "";
  const bagian = [osm.length === routes.length ? "OSM (perkiraan)" : "sebagian OSM (perkiraan)"];
  if (osm.some((r) => r.lewatFeri)) bagian.push("lewat feri");
  if (osm.some((r) => r.tolTakTerhindar)) bagian.push("tol OSM tak dapat dihindari");
  return bagian.join(", ");
}

function stripHtml(html) {
  // DOMParser menghasilkan dokumen INERT: <img onerror>, <script> dsb. tidak dimuat/dijalankan -- beda dgn
  // innerHTML pada elemen biasa (walau tak ditempel ke halaman, gambarnya tetap dimuat & onerror jalan).
  const tmp = new DOMParser().parseFromString(String(html || ""), "text/html").body;
  // Google nests secondary notes ("Closed Sundays...", "Pass by...") in child
  // <div>s alongside the main instruction text — drop them so road_name only
  // keeps the actual maneuver/street text.
  tmp.querySelectorAll("div").forEach((el) => el.remove());
  return (tmp.textContent || "").trim();
}

function buildRouteMeta(legs, coordinates, summary, modeLabel, altIndex, tollVariant) {
  let totalDistM = 0;
  let totalDurS = 0;
  const segments = [];
  let segId = 0;

  legs.forEach((leg) => {
    totalDistM += leg.distance ? leg.distance.value : 0;
    totalDurS += leg.duration ? leg.duration.value : 0;
    leg.steps.forEach((step) => {
      const start = step.start_location;
      const end = step.end_location;
      const bearing = google.maps.geometry.spherical.computeHeading(start, end);
      segments.push({
        segment_id: segId++,
        // teks_polos (langkah OSM): nama jalan dari data publik, bukan HTML -> tidak diurai sama sekali
        road_name: (step.teks_polos ? String(step.instructions || "") : stripHtml(step.instructions)).slice(0, 120),
        road_type: "",
        distance_km: step.distance ? step.distance.value / 1000 : 0,
        duration_min: step.duration ? step.duration.value / 60 : 0,
        bearing: (bearing + 360) % 360,
        start_lat: start.lat(),
        start_lng: start.lng(),
        end_lat: end.lat(),
        end_lng: end.lng(),
      });
    });
  });

  const fullText = segments.map((s) => s.road_name).join(" ").toLowerCase();
  const isToll = /\btol\b|\btoll\b/.test(fullText) || (summary || "").toLowerCase().includes("tol");

  const label = tollVariant === "no-toll" ? "Tanpa Tol" : tollVariant === "toll" ? "Dengan Tol" : `Alternatif ${altIndex + 1}`;

  return {
    route_id: `R${Date.now()}-${altIndex}-${tollVariant || "std"}`,
    route_name: `${summary || label} (${label})`,
    via: summary || "",
    variant_label: label,
    alternative: altIndex + 1,
    transport_mode: modeLabel,
    distance_km: totalDistM / 1000,
    duration_min: totalDurS / 60,
    waypoint_count: legs.length - 1,
    segment_count: segments.length,
    is_toll: isToll,
    tollVariant: tollVariant || "std",
    coordinates,
    segments,
  };
}

/* Google Directions does not return alternative routes when
   intermediate waypoints are present (documented API limitation).
   Workaround: request each leg (origin->stop1, stop1->stop2, ...,
   stopN->destination) independently with alternatives, then combine
   the per-leg options into a handful of full-trip combinations. */

function legDurationSec(route) {
  return route.legs[0] && route.legs[0].duration ? route.legs[0].duration.value : 0;
}

async function computeWaypointRouteCombos(points, travelMode, avoidTolls, wantAlternatives, catatanOsm = catatanOsmBaru()) {
  const legOptions = [];
  for (let i = 0; i < points.length - 1; i++) {
    const res = await ruteSegmen(points, i, travelMode, wantAlternatives, avoidTolls, catatanOsm);
    const sorted = [...res.routes].sort((a, b) => legDurationSec(a) - legDurationSec(b));
    legOptions.push(sorted);
  }

  const baseIndices = legOptions.map(() => 0);
  const comboIndexSets = [baseIndices];

  if (wantAlternatives) {
    const candidates = [];
    legOptions.forEach((opts, legIdx) => {
      if (opts.length > 1) {
        candidates.push({ legIdx, delta: legDurationSec(opts[1]) - legDurationSec(opts[0]) });
      }
    });
    candidates.sort((a, b) => a.delta - b.delta);
    candidates.slice(0, 3).forEach(({ legIdx }) => {
      const idxSet = baseIndices.slice();
      idxSet[legIdx] = 1;
      comboIndexSets.push(idxSet);
    });
  }

  return comboIndexSets.map((idxSet) => {
    const chosen = idxSet.map((choice, legIdx) => legOptions[legIdx][choice]);
    const legs = chosen.map((r) => r.legs[0]);
    const coordinates = chosen.flatMap((r) => r.overview_path.map((p) => [p.lat(), p.lng()]));
    const summary = [...new Set(chosen.map((r) => r.summary).filter(Boolean))].join(" + ");
    return { legs, coordinates, summary, bagian: chosen };
  });
}

async function findRoutes() {
  // Penanda permintaan: ganti mode memanggil findRoutes lagi; tanpa ini permintaan lama yg selesai belakangan
  // (mis. menunggu OSRM) menimpa hasil mode baru.
  const idPermintaan = (state.routeRequestId = (state.routeRequestId || 0) + 1);
  const usang = () => idPermintaan !== state.routeRequestId;
  setStatus("Memeriksa titik lokasi...");
  const origin = await ensurePointFromInput(state.origin, document.getElementById("inputOrigin"), setOrigin);
  const destination = await ensurePointFromInput(state.destination, document.getElementById("inputDestination"), setDestination);

  if (!origin || !destination) {
    toast("Tentukan titik Origin dan Destination terlebih dahulu", true);
    setStatus("Siap");
    return;
  }

  const waypointInputs = document.querySelectorAll("#waypointList input");
  for (let i = 0; i < state.waypoints.length; i++) {
    const input = waypointInputs[i];
    if (input && input.value.trim() !== state.waypoints[i].label) {
      const resolved = await geocodeText(input.value);
      if (resolved) state.waypoints[i] = resolved;
    }
  }

  setStatus("Menghitung rute...");
  clearPolylines();
  state.routes = [];

  const travelMode = googleTravelMode(state.mode);
  const provideAlternatives = document.getElementById("toggleAlternatives").checked;
  const compareTolls = document.getElementById("toggleCompareTolls").checked;

  // Rute yg memakai cadangan OSM diberi penanda di nama & meta (sumber_osm) -- angka perkiraan.
  // bagian = rute per segmen penyusunnya (Google/OSM).
  const tandaiOsm = (meta, bagian) => {
    const label = labelOsm(bagian);
    if (label) {
      meta.sumber_osm = true;
      meta.route_name += ` · ${label}`;
      if (bagian.some((r) => r.lewatTol)) meta.is_toll = true; // dari kelas jalan OSM, bukan tebakan nama
    }
    return meta;
  };
  const catatanOsm = catatanOsmBaru();

  try {
    const results = [];

    if (state.waypoints.length === 0) {
      const ujung = [state.origin, state.destination];
      const primary = await ruteSegmen(ujung, 0, travelMode, provideAlternatives, false, catatanOsm);
      primary.routes.forEach((r, i) => {
        const coords = r.overview_path.map((p) => [p.lat(), p.lng()]);
        results.push(tandaiOsm(buildRouteMeta(r.legs, coords, r.summary, state.mode, i, compareTolls ? "toll" : null), [r]));
      });

      if (compareTolls) {
        const noToll = await ruteSegmen(ujung, 0, travelMode, false, true, catatanOsm);
        noToll.routes.forEach((r, i) => {
          const coords = r.overview_path.map((p) => [p.lat(), p.lng()]);
          results.push(tandaiOsm(buildRouteMeta(r.legs, coords, r.summary, state.mode, results.length + i, "no-toll"), [r]));
        });
      }
    } else {
      const points = [state.origin, ...state.waypoints, state.destination];

      const primaryCombos = await computeWaypointRouteCombos(points, travelMode, false, provideAlternatives, catatanOsm);
      primaryCombos.forEach((combo, i) => {
        results.push(tandaiOsm(buildRouteMeta(combo.legs, combo.coordinates, combo.summary, state.mode, i, compareTolls ? "toll" : null), combo.bagian));
      });

      if (compareTolls) {
        const noTollCombos = await computeWaypointRouteCombos(points, travelMode, true, provideAlternatives, catatanOsm);
        noTollCombos.forEach((combo, i) => {
          results.push(tandaiOsm(buildRouteMeta(combo.legs, combo.coordinates, combo.summary, state.mode, results.length + i, "no-toll"), combo.bagian));
        });
      }
    }

    if (usang()) return; // permintaan yg lebih baru sudah berjalan
    state.routes = results;
    state.selectedIndex = 0;
    drawPolylines();
    renderRouteList();
    renderAnalysis();
    document.getElementById("routeResultsPanel").hidden = false;
    document.getElementById("analysisPanel").hidden = false;
    document.getElementById("advancedPanel").hidden = false;
    document.getElementById("exportPanel").hidden = false;
    clearAdvancedResults();
    clearUsulanPolylines();
    setStatus(`${results.length} rute ditemukan` + (catatanOsm.segmen.length ? " (sebagian dari OpenStreetMap)" : ""));
    if (catatanOsm.segmen.length) {
      let pesan = `Google tidak menemukan jalan untuk segmen ${catatanOsm.segmen.join(", ")}; segmen itu memakai rute ` +
        "OpenStreetMap (perkiraan, bisa melewati jalan kebun/non-publik). Periksa di peta sebelum dipakai.";
      if (catatanOsm.feri.length) pesan += ` Segmen ${catatanOsm.feri.join(", ")} melewati penyeberangan feri.`;
      if (catatanOsm.tolTakTerhindar.length) {
        pesan += ` Varian "Tanpa Tol" segmen ${catatanOsm.tolTakTerhindar.join(", ")} tetap lewat tol (OSM tidak bisa menghindarinya).`;
      }
      toast(pesan);
    }
  } catch (err) {
    if (usang()) return;
    console.error(err);
    const pesan = err && err.message ? err.message : (DIRECTIONS_STATUS_TEKS[err] || err);
    toast(`Gagal menghitung rute: ${pesan}`, true);
    setStatus("Gagal menghitung rute");
  }
}
