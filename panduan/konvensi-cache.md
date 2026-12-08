# Konvensi, cache bersama & gotcha (detail)

> Dipindah utuh dari CLAUDE.md pada 3 Des 2026 (baris 2209–2254 versi lama) agar CLAUDE.md tetap ringkas. Isi tidak diubah selain link relatif yang disesuaikan ke `../`.

## Conventions / gotchas

- **Heavy caches are shared across workers (3 Oct 2026,
  [shared_cache.py](../shared_cache.py)).** Staging runs 2 uvicorn workers. Before
  this, each worker computed its own in-process caches, and on every restart
  both ran 5 warm-ups in parallel. That meant ~9 heavy jobs on 2 cores, load
  ~9 for ~6 min, and the app felt frozen (one Road Safety request took 436 s).
  `SharedCache(nama, ttl)` now backs `_ijd_bulk_cache`, `_program_geom_cache`
  and the `get_sheets()` caches in road_safety, urban_darat and rak_llaj:
  - **Shared via disk.** Results are pickled to `.cache/shared/<nama>/`, so
    other workers load the file instead of recomputing. A per-key lock file
    stops two workers computing the same key at once.
  - **Stale-while-revalidate.** Past the TTL, the old value is still served
    while one background thread recomputes it, so users never wait for a
    recompute. Served data can be up to TTL + compute time old.
  - **`clear()` is cross-process.** It writes a generation marker that every
    worker honours, so the existing invalidation calls (import endpoints, AI
    narrative) still work across workers. After a clear, the next request
    waits for a fresh compute instead of getting the stale value.
  - **Startup warm-up runs in one worker only.** `_warm_ijd_bulk_cache_nasional`
    runs all warm-ups (IJD bulk, Road Safety, Urban & Darat, map layers,
    Program IJD geometry) sequentially, in one thread, in one worker, guarded
    by `kunci_startup()`.
  - **Rules for new caches.** Values must be picklable. Background refreshes
    must not use a request's DB cursor; open your own `db_cursor()` (see
    `_program_geom_hitung`).
  - **Forcing a recompute** from the shell: delete `.cache/shared/<nama>/`.
  - **File names start with `VERSI_KODE`**, a hash of every root `*.py`. A
    deploy that changes code computes fresh results instead of serving
    pickles whose structure may have changed. A restart with the same code
    reuses the disk cache, so warm-up finishes in about 0 s. Files from other
    code versions are deleted an hour after a newer write.
  - Still per-worker: the IJD dashboard's NPR cache (~3–4 s once per worker).
- Coordinate order and the no-test-suite verification approach are common
  trip-ups — see `docs/ARCHITECTURE.md` (§"Coordinate order",
  §"Verification without a test suite") rather than re-deriving them.
- SHP export uses a `TemporaryDirectory`, writes with `pyogrio` engine, then
  zips the sidecar files (`.shp/.dbf/.shx/.prj/.cpg`) in memory.
- `maps.md` is a design/spec doc (Indonesian), not source of truth for
  implemented behavior — cross-check against app.py before trusting it.
  **It currently contains a hardcoded Google Maps API key at the bottom —
  treat as sensitive, don't propagate it into new files.**
- `docs/` holds the domain source material (IJD scoring criteria PDFs, CPIT
  framework, SITIA export xlsx, gap analyses) — the SQL schema comments cite
  specific documents/tables there; keep those citations accurate when
  changing schemas.
