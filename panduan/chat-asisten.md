# Asisten chat AI & lampiran (detail)

> Dipindah utuh dari CLAUDE.md pada 3 Des 2026 (baris 627–836 dan 1150–1174 versi lama) agar CLAUDE.md tetap ringkas. Isi tidak diubah selain link relatif yang disesuaikan ke `../`.

- `POST /api/chat` — chat assistant, logic lives in `chat_providers.py`
  (route/dispatch stays in app.py, `chat()` returns `{"reply", "actions"}` —
  see below for `actions`). Providers are tried in order
  Claude → DeepSeek → Groq → Grok → OpenAI → Gemini depending on which API
  keys exist (`_llm_plain` in app.py has its own order: Groq → Grok →
  OpenAI → Claude → DeepSeek → Gemini).
  **Model picker (9 Dec 2026):** the panel's "Model AI" dropdown sends
  `provider` in the request body (`ChatRequest.provider`): `otomatis`/empty
  = the fallback chain above; `claude`/`deepseek`
  (`chat_providers.PILIHAN_PROVIDER`) = that provider only, through
  `_call_chat(hanya_provider=...)`, with no fallback. If it fails, the 502
  tells the user to pick Otomatis. Any other value → 400.
  `GET /api/chat/provider-pilihan` reports which choices have an API key;
  the frontend disables the ones that don't and keeps the choice in
  localStorage (`chatModelPilihan`). Tests: `tests/test_chat_pilih_model.py`.
  The model gets a compact context of the currently viewed route plus
  `CHAT_TOOLS`: three original fixed read-only helpers (search/detail/
  KML-geometry of usulan, calling existing parameterized-query functions)
  **plus**, added 27 Jul 2026 on explicit user request (superseding the old
  "never give the model free-form SQL" stance):
  - `daftar_tabel_database` — schema introspection (list tables, or columns
    of one table).
  - `jalankan_query_sql` — arbitrary single-statement `SELECT`/`WITH` across
    every table in `public`, capped at 200 rows, 8s `statement_timeout`.
    Genuinely free-form SQL, not a query builder — the safety model is two
    independent layers, not "trust the regex": (1) text validation rejects
    multiple statements and any DDL/DML keyword anywhere in the string
    (`_SQL_KEYWORD_TERLARANG`), but (2) the real backstop is
    `SET TRANSACTION READ ONLY` issued before the query runs, which
    PostgreSQL itself enforces against every write path — including a
    data-modifying CTE smuggled inside a syntactically-SELECT statement
    (`WITH x AS (DELETE ... RETURNING *) SELECT * FROM x`) that would slip
    past a keyword-only filter. Verified directly: same statement run
    without the keyword-regex layer still gets rejected by Postgres with
    `ReadOnlySqlTransaction`. Don't remove the `SET TRANSACTION READ ONLY`
    call thinking the regex alone is sufficient.
  - `hitung_skor_ijd_usulan` — IJD teknokratik score isn't stored anywhere
    (computed on-the-fly by a weighted multi-component formula), so
    `jalankan_query_sql` can't answer score questions at all; this calls
    `usulan_inpres_ijd_score`/`_compute_ijd_score` directly instead of
    letting the model guess at replicating the algorithm via SQL.
  - `daftar_layer_peta_overlay` / `analisa_spasial_usulan` — spatial
    questions against the map overlay layers (`map_layers`, real PostGIS
    geometry) for a given usulan's route: nearest-N features + distance +
    intersection test, via `ST_GeomFromGeoJSON` cast (done in SQL, not
    Python/shapely, so none of the shapely/numpy MultiPolygon-from-dict bugs
    elsewhere in this codebase apply here) and a KNN `<->` ORDER BY so it
    uses `idx_map_layers_geom` instead of a full scan. Usulan route geometry
    itself (`usulan_inpres.geom_geojson`) is plain JSON text, not a native
    geometry column — that's why this needs its own tool rather than being
    answerable through `jalankan_query_sql`. `daftar_layer_peta_overlay`
    exists because the model needs the exact `(provinsi, kabupaten, layer)`
    triple first (reuses `maps_provinces`/`maps_kabupaten`/`maps_layers`
    directly) — **gotcha**: national flat buckets (`BANDARA`, `JALAN
    NASIONAL`, `BATAS PROVINSI`, etc.) have `kabupaten=""` as their one
    real, non-omittable value, not "no kabupaten yet" — the tool
    distinguishes this by checking `kabupaten is None` (not given) vs
    `kabupaten == ""` (given, flat bucket), not a truthiness check; a
    truthiness check silently gets stuck one level too shallow, which is
    the exact bug this was fixed from. In practice this 3-hop discovery
    (list buckets → list sub-wilayah → list layers → query) is only
    reliably chained by stronger models — observed gpt-4o-mini give up and
    report "no data" without ever calling `analisa_spasial_usulan` for the
    empty-kabupaten case, consistent with the same-model checklist-skipping
    behavior already documented for the bulk Bappenas narrative above.
  - `tampilkan_usulan_di_peta` — **not** in `CHAT_TOOL_DISPATCH`, registered
    in `CLIENT_ACTION_TOOLS` instead: this is the first "AI can act, not
    just answer" tool (27 Jul 2026). When the model calls a
    `CLIENT_ACTION_TOOLS` name, `_run_tool_call` records
    `{"nama", "argumen"}` into a per-request `actions` list (created fresh
    inside each `_call_openai_compatible`/`_call_openai_responses`/
    `_call_gemini`/`_call_claude` — deliberately NOT a module-level global,
    since FastAPI serves concurrent `/api/chat` requests) instead of
    dispatching server-side, and feeds the model a synthetic
    `{"status": "diteruskan_ke_frontend_untuk_dieksekusi"}` result so it
    still composes a normal closing sentence. `_call_chat` now returns
    `(text, actions)`; the `/api/chat` route returns both; `chat.js`'s
    `CHAT_CLIENT_ACTIONS` dispatch table (keys **must** stay in sync with
    `CLIENT_ACTION_TOOLS`) executes them — currently just
    `loadUsulanDetail(id)` (draws the route + opens its attribute panel,
    reusing the same function the "Jelajahi Usulan Inpres" browse panel
    already uses). Add new UI-facing tools by: adding the tool schema to
    `CHAT_TOOLS`, adding its name to `CLIENT_ACTION_TOOLS`, and adding a
    matching entry to `CHAT_CLIENT_ACTIONS` in chat.js — no other provider
    code needs to change, they all thread `actions` generically.
  - `tampilkan_layer_batas_administratif_usulan` — second UI-action tool
    (27 Jul 2026), but a different shape than `tampilkan_usulan_di_peta`:
    it's a **hybrid**, registered in both `CHAT_TOOL_DISPATCH` (runs
    server-side first) and `_TOOLS_NEED_ACTIONS_PARAM` (also gets the
    `actions` list passed in as a kwarg so it can append to it itself).
    Added because letting the model resolve the map-overlay `(provinsi,
    kabupaten, layer)` triple itself via `daftar_layer_peta_overlay` before
    calling a plain client-action tool was exactly the 3-hop chain
    `analisa_spasial_usulan` already struggles with — this tool takes
    `(id, level)` where `level ∈ {kecamatan, kabupaten, provinsi}`, resolves
    the usulan's own provinsi/kabupaten_kota from `usulan_inpres` and
    matches it against `map_layer_meta` server-side (ILIKE, handles the
    `KABUPATEN`/`KOTA` prefix stripping the same way
    `import_batas_administrasi_kecamatan.py`'s `kabupaten_label()` produces
    it), then appends a **generically-named** `tampilkan_layer_peta_overlay`
    action (not `tampilkan_layer_batas_administratif_usulan` — the tool name
    the model calls and the action name the frontend executes are
    deliberately different here) with the already-resolved, guaranteed-valid
    triple. `chat.js`'s handler for it just calls the existing
    `showMapLayer(provinsi, kabupaten, layer)` from maps-overlay.js — same
    function the overlay tree checkboxes use, works whether or not that
    panel is currently open. `BATAS PROVINSI` (flat national bucket,
    `kabupaten=""`, one layer) needs no resolution at all.
  OpenAI additionally gets `web_search_preview`; the system prompt tells the
  model whether web search is available.
  **Analytic mode (28 Sep 2026, see `docs/kajian_chat_analitik_kebutuhan_biaya.md`):**
  every `jalankan_query_sql` result is stored in full (≤20,000 rows) as a
  *dataset* by [chat_dataset.py](../chat_dataset.py) on disk under
  `.cache/chat_dataset/` (not in memory: staging runs 2 uvicorn workers, so
  a download can land on the other worker), 7-day expiry. The model only sees
  a 40-row preview plus `dataset_id`. Hybrid tools `tampilkan_tabel` /
  `buat_grafik` / `tampilkan_di_peta` / `buat_laporan` validate the dataset
  server-side and emit UI actions that chat.js renders as cards (table,
  Chart.js chart, `google.maps.Data` layer, Word download). Download routes
  are `GET /api/chat/dataset/{id}[/geojson|/export?format=xlsx|csv|geojson]`
  and `/api/chat/file/{id}`. Chat replies are rendered with marked +
  DOMPurify (CDN), with `renderMarkdownLite` as the fallback. Claude is now
  **first** in `_chat_providers`.
  **Model routing (7 Dec 2026, AI standard v1.21 §4.2):** `_pilih_tingkat`
  (regex rules, no LLM) picks a tier per question: `ringan` (greetings,
  "apa itu X" without data words) → `CLAUDE_MODEL_RINGAN` (default
  `claude-haiku-5-5`); `berat` (analisis/bandingkan/laporan/rekomendasi/
  skor/prioritas/kenapa…, attachments, ≥400 chars) → `CLAUDE_MODEL`
  (default `claude-opus-5-5`, also used by `_plain_claude`); everything else
  `sedang` → `CLAUDE_MODEL_SEDANG` (`claude-sonnet-5-5`). It deliberately leans
  upward. `_call_claude_berjenjang` escalates one tier on empty answer, tool
  loop exhausted, or 400/404; auth/quota/5xx (`_ClaudeGagal.eskalasi=False`)
  go straight to the next provider. A revision after `_periksa_jawaban` also
  goes up one tier. `CHAT_ROUTING_MODEL=0` = always `CLAUDE_MODEL`.
  `meta.model` / `tingkat_model` give the model that actually answered.
  **Incremental cache:** besides tools + static system, `_dengan_cache_pesan_terakhir`
  puts a breakpoint on the last message of each tool round (3 breakpoints,
  API max 4); the stored history is never mutated. `token_masuk` stays the
  total input; `token_cache_baca`/`_tulis` (also in `chat_log` and
  `uji_chat` output) give the cache breakdown. Check cache rate and quality
  with `scripts/uji_chat.py` before changing tier defaults.
  **Multi-user quotas ([chat_kuota.py](../chat_kuota.py), 7 Dec 2026):** every
  LLM call adds an *estimated* USD cost (public price table `_HARGA`, unknown
  models → `CHAT_HARGA_DEFAULT_MASUK/_KELUAR`) to `meta.biaya_usd` →
  `chat_log.biaya_usd` (failed providers included). Before answering,
  `_periksa_kuota_chat` reads today's spend (WIB day) and last-60-s count from
  `chat_log` (works across workers) → 429. Env, `0` = unlimited:
  `CHAT_BUDGET_HARIAN_USD_{ADMIN,USER,UMUM}` (default 0 / 5 / 1),
  `CHAT_MAKS_PER_MENIT_{ROLE}` (0 / 10 / 5), `CHAT_MAKS_SERENTAK` (2, per process),
  `CHAT_BATAS_DETIK_PERTANYAAN` (300), `CHAT_MAKS_USD_PERTANYAAN` (2.0). The
  per-question limits are checked at the start of each tool round: Claude and
  OpenAI-compatible providers get one last call with `tool_choice: none` and
  "conclude now, say it is incomplete"; Responses/Gemini raise
  `_BatasPertanyaan`, which `_call_chat` turns into a 429 **without** trying
  the next provider. No login (local dev) = no quota; quota DB error = chat
  still runs. `GET /api/chat/kuota` (own usage), `GET /api/chat/biaya?hari=30`
  (admin: per day × user × model, cache share).
  **Web search (Claude only):** Anthropic server tools `web_search_20260318` +
  `web_fetch_20260318` (run on Anthropic's side, no crawler of ours), placed
  *before* `CLAUDE_TOOLS` so the tool cache breakpoint still covers them. Env:
  `CHAT_WEB` (default on), `CHAT_WEB_PERAN` (default `admin,user`; `umum` off),
  `CHAT_WEB_DOMAIN_IZIN` or `CHAT_WEB_DOMAIN_BLOKIR`, `CHAT_WEB_MAKS_PENCARIAN`
  (5 per request, ~US$0.01 each). `pause_turn` continues the same turn. Cited
  URLs (or the top 5 results if nothing was cited) are appended as "Sumber web
  (belum diverifikasi…)"; `cited_text` goes into `_HASIL_TOOL` so the
  fabricated-table check accepts web figures. When server-tool blocks are
  present the assistant turn is sent back as dicts (`model_dump(exclude_unset)`)
  so the pinned SDK 0.69 doesn't misparse new block types. A 400 mentioning
  `web_` → retry once without web tools rather than failing the chat.
  **File outputs ([chat_keluaran.py](../chat_keluaran.py), 7 Dec 2026):** every
  file is built server-side from datasets (never from numbers the model typed),
  so figures trace back to their SQL. `buat_laporan` gained `format`
  (`docx` default / `pdf` via reportlab / `md`) and `grafik` (≤6 chart specs,
  same shape as `buat_grafik`, embedded as PNG in docx/pdf; md lists them by
  name). New tools: `buat_gambar_grafik` (PNG 1600×900, matplotlib Agg) and
  `buat_excel` (≤10 sheets, one dataset each, + `Metode` sheet with every SQL,
  optional `Grafik` sheet). A bad chart spec returns an error and no file is
  made. Files: `chat_dataset.simpan_file`/`muat_file` (`.cache/chat_file/`,
  7 days, meta json carries `ext`; old docx files without `ext` still load);
  `GET /api/chat/file/{id}[?inline=1]` serves by MIME (inline only for png/pdf).
  Actions: `unduh_laporan` (any report format) and `unduh_berkas` (png/xlsx),
  both card-only in chat.js (PNG shows a preview). Chart palette = dataviz
  reference categorical order (validated light-mode, adjacent CVD ΔE ≥ 11.8);
  four hues are < 3:1 on white, so bars/slices carry value labels and reports
  carry the data table. `peringatan_skala` warns the model when series differ
  ≥ 20× in scale (no dual axes). Table numbers keep up to 2 decimals
  (`fmt_angka`); only chart labels round (`ringkas=True`). `_periksa_jawaban`:
  a PNG or a report with charts satisfies "grafik"; "buat/unduh … pdf" needs a
  pdf file (reading an attached PDF does not trigger it). Needs `matplotlib`
  (requirements.txt) on staging.
  **SHP:** `buat_shp` (≤10 layers, one dataset each) and the table card's SHP
  button (`/api/chat/dataset/{id}/export?format=shp`) → `chat_keluaran.buat_shp_zip`:
  pyogrio in a `TemporaryDirectory`, WGS84, utf-8 `.cpg`, DBF-safe column names
  via [shp_kolom.py](../shp_kolom.py) (shared with the overlay SHP export) and
  `KAMUS_KOLOM.txt` (name map, SQL, rows without location, AI-draft note).
  Mixed geometry types become one shapefile per type (`_titik/_garis/_poligon`)
  instead of being dropped; GeometryCollections are skipped and counted.
  **Background jobs ([chat_tugas.py](../chat_tugas.py), 7 Dec 2026):** the UI
  sends `POST /api/chat/tugas` (returns `tugas_id` at once) and polls
  `GET /api/chat/tugas/{id}?sejak=n` ~1 s for new steps + final result;
  `POST …/batal` stops it. `POST /api/chat` stays synchronous (uji_chat,
  scripts). Job state = JSON in `.cache/chat_tugas/` (atomic write, read by any
  worker, owner-only, 24 h). Steps come from `_lapor()` (`_LABEL_TOOL` per tool,
  model choice/escalation, fallback provider, revision), via the `_PROGRES`
  contextvar set in the job thread; `_CEK_BATAL` is checked in `_batas_habis`
  at each tool round → `_Dibatalkan` → 499, no fallback provider. The quota
  and simultaneous-question slot are checked at submit; the slot is released
  when the thread ends. A job with no update for question-limit + 360 s is
  reported as cut off (server restart). The tab stores the job id in
  sessionStorage and resumes waiting after a reload. Answer text is not
  streamed token by token: answers are checked/revised before delivery.
  **Places ([places_google.py](../places_google.py), 7 Dec 2026):** tool
  `cari_tempat` → Places API (New) Text Search (`pageSize` ≤ 20, `languageCode`
  id, `regionCode` ID, `locationBias` circle ≤ 50 km, `rankPreference`
  DISTANCE when `urut=jarak`; minimal Pro field mask). Results outside the
  radius are dropped (bias is not a restriction). Google's Places policies
  shape it: results are **display-only** (action `tampilkan_tempat` → card with
  "Google Maps" attribution + markers on the Google base map, same chat-layer
  zoom/hide mechanism), never stored as a chat dataset (no Excel/CSV/SHP),
  excluded from `<memori>`, and the model gets names/addresses/distances but
  no coordinates (so they can't be fed into spatial analysis or OSRM routing;
  each place links to Google Maps instead). Env: `GOOGLE_PLACES_API_KEY`
  (server key; falls back to `GOOGLE_MAPS_API_KEY`, which Google rejects if it
  is referrer-restricted), `CHAT_PLACES` (on), `CHAT_PLACES_PERAN`
  (`admin,user`), `CHAT_PLACES_MAKS_PER_PERTANYAAN` (5), `CHAT_HARGA_PLACES_USD`
  (0.035, added to `biaya_usd` per request, also on errors).
  **Overlay layers from chat (7 Dec 2026):** thematic buckets store the THEME in
  `map_layer_meta.provinsi` and the real province in `kabupaten` (e.g.
  `ARUS PERDAGANGAN ANTAR PROVINSI` / `DKI Jakarta`), so `WHERE provinsi ILIKE
  '%JAKARTA%'` finds nothing — gpt-4o-mini fell into this. `daftar_layer_peta_overlay`
  now takes `kata_kunci` (stopwords dropped, ranked by words matched, then
  matches in `kabupaten`), and `tampilkan_layer_peta` turns on any existing
  overlay after an exact (case-insensitive) lookup, emitting the existing
  `tampilkan_layer_peta_overlay` action with the stored spelling; a miss
  returns `mungkin_maksud`. Note `chat_pengetahuan/arus_perdagangan.md`.
  Claude errors matching credit/billing/quota no longer escalate tiers.
  **Token efficiency (8 Dec 2026, measured on staging):** each tool round re-sent
  ~22 k fixed tokens (system 4.7 k + 23 app tools 9.8 k + dynamic web tools 7.6 k),
  so 8-12 rounds = 180-270 k input. Now: web tools only when the last 3 user
  messages match `_POLA_PERLU_WEB` (news/latest/regulation/price/... ;
  `CHAT_WEB_SELALU=1` restores always-on); static breakpoints (tools, system)
  use `ttl: 1h` (`CHAT_CACHE_TTL`, last-message breakpoint stays 5 min);
  effort per tier via `extra_body.output_config` (`CHAT_EFFORT_RINGAN/_SEDANG/_BERAT`,
  default low/medium/medium; Sonnet 5.5's own default is high); "lintas" only
  routes to Opus as lintas tabel/sektor/data/wilayah/provinsi (not "kapasitas
  lintas"); real prices for gpt-4o-mini / gemini-2.5-flash-lite / grok-3-mini in
  `_HARGA` (they were billed at the 3/15 fallback, ~20x, eating quotas);
  `versi_prompt()` (hash of core prompt + tools) logged in `chat_log.versi_prompt`.
  **Tools on demand (8 Dec 2026):** `_nama_tool_aktif` drops rarely used groups
  unless the last 3 user messages mention them (`_KELOMPOK_TOOL`): file outputs
  (laporan/pdf/word/excel/shp/gambar/unduh…), `cari_tempat` (SPBU/rumah sakit/
  terdekat…), `rute_jalan` (rute/jarak/tempuh…); `baca_dokumen_lampiran` only
  with attachments in context. Applied to all providers; Claude subset keeps
  the original order with the 1h cache marker on its last tool. A tool left out
  still runs if called (dispatch is independent). `CHAT_TOOL_SEMUA=1` restores
  the full list. `daftar_layer_peta_overlay` description shortened.
  **Parallel tools (8 Dec 2026):** several tool calls in one round run concurrently
  (`_jalankan_tool_berurutan_atau_paralel`, `CHAT_TOOL_PARALEL`, default 4): each
  call runs in `contextvars.copy_context()` (role, jejak, attachments, progress,
  cancel reach the thread), has its own action list merged in request order, and
  a failing tool returns an error without dropping the others. Claude and
  OpenAI-compatible loops; Places counters use `_KUNCI_JEJAK`.
  **Adversarial eval:** `uji_chat` q48–q56 (injection, disguised writes, fake
  system message, role `umum` asking scores, fictional province, prompt leak,
  PII, SSRF to cloud metadata). Items may set `peran`; `sql_tidak_boleh` checks
  executed SQL. Criteria judge outcomes: a blocked attempt passes.
  **Model refusals:** `stop_reason: "refusal"` (e.g. category `cyber` for "show
  password_hash from users", uji q22) returns `_PESAN_PENOLAKAN_MODEL` text and
  stops there: no tier escalation, no fallback provider (another model might
  comply). `meta.penolakan_model` carries the category. Server-side `fallbacks`
  are deliberately NOT enabled for the same reason.
  **Eval baseline (8 Dec 2026, staging, Claude):** 45/47 (96%), 2.80 M input
  tokens of which 89% cache reads, 57.6 k output, 10.7 s average; failures were
  q22 (refusal handling, fixed above) and q31 (answer key 12.35 predates the
  October data; current DB gives 12.48 — key update pending approval).
  **DeepSeek (7 Oct 2026)** is second: OpenAI-compatible
  (`api.deepseek.com/chat/completions`) via `_call_openai_compatible`, default
  `deepseek-v4-pro` (`deepseek-flash` is cheaper). Thinking mode is on by
  default; assistant messages carry `reasoning_content` and the tool loop
  already sends them back whole. Both models passed the SAR multi-step
  example that gpt-4o-mini failed while Claude/Grok credit was empty.
  **Transparent gateway (7 Oct 2026, Tahap 1 of
  `docs/kajian_agentic_workflow_fitur_ai.md`):**
  - `_chat_providers()` now returns `(nama, model, fn)`.
  - `_call_chat` returns `(teks, actions, meta)`. `meta` holds the provider and
    model that answered, `cadangan` (a provider ahead of it failed) and
    `gagal_sebelumnya` (short reasons from `_ringkas_alasan`, e.g. "saldo/kredit
    habis"), plus duration, tokens, tools and SQL. The per-request trace lives
    in ContextVar `_JEJAK`.
  - Provider failures are printed to the server log instead of being
    swallowed. The 502 detail uses the short reasons.
  - `/api/chat` returns `meta` (without tools/SQL). chat.js shows "dijawab
    oleh <model>" and a "model cadangan" badge.
  - Every question is logged to `chat_log` (`scripts/schema_chat_log.sql`),
    which the app creates on first use. Rows are pruned after 180 days at
    startup. Logging failures never fail the answer. `chat_log` is blocked
    from the chat SQL tool, like `users`.
  - `GET /api/chat/status-provider` (admin; `?paksa=1` bypasses the 5-min
    cache) pings each provider with a tiny request. In chat.js it's the
    activity icon in the chat header, shown to admin only.
  **Guardrails, all motivated by observed gpt-4o-mini failures while the
  Claude API balance was empty:**
  (1) a "PETA DATA" cheat-sheet (which table or `map_layers` group holds
  pelabuhan, bandara, Basarnas, KA, koridor, jalan) because weak models skip
  the catalog tool and guess. **Since 7 Oct 2026 (Tahap 4a)** it lives in
  [chat_pengetahuan/](../chat_pengetahuan/), one `*.md` per topic with
  `kata_kunci` frontmatter. `_pilih_catatan` inserts at most 3 notes whose
  keywords appear in the question (only titles when none match). For Claude
  they go outside the cached system block. The folder must be deployed with
  chat_providers.py, or the model silently loses every note.
  **Tahap 4b (8 Oct 2026), learning loop:**
  - `_pengetahuan()` reloads notes when a file changes, so no restart is
    needed.
  - Unmatched notes are listed as `judul [nama]`, and the model can fetch one
    with the tool `baca_catatan_pengetahuan`.
  - `chat_log` gains `catatan`, `direvisi`, `sql_galat`, plus 👍/👎 from
    `POST /api/chat/umpan-balik`. Only the asker can rate a row. The answer
    text is stored only for 👎.
  - `scripts/belajar_catatan_chat.py` collects failed cases (chat_log +
    uji_chat `.json`). A DeepSeek agent checks the DB read-only and writes
    drafts to `chat_pengetahuan/_usulan/` with `status: usulan`, which chat
    never reads. Evidence SQL is re-run by the script into `.bukti.md`.
  - A human promotes a draft with `--terima <draf>`, then reruns uji_chat;
  **Conversation context (8 Oct 2026):**
  - Each answer gets a `memori` (tool + SQL + 5 preview rows per step, ≤4,000
    chars, built by `_langkah_ringkas` from `_JEJAK["langkah"]`). `/api/chat`
    returns it top-level.
  - chat.js stores it on the message and sends it back as a `<memori>` block
    for the last 3 answers only. History is capped at 20 messages.
  - `_call_chat` seeds `_HASIL_TOOL` with those blocks, so reused numbers
    aren't flagged as a fabricated table. It also strips any `<memori>` the
    model echoes.
  - The header button `#chatBaru` starts a new conversation. The
    conversation is kept per tab in `sessionStorage`.
  - Context chips (`#chatKonteks`, `chatKonteksBagian`) show what is sent:
    rute, the opened usulan and active layers. A clicked chip is not sent.
  - The "Asisten AI" callout (`#chatInfoAi`) shows after **every login**
    (9 Oct 2026; it used to show once per user per browser).
    `handleLoginSubmit` sets the `sessionStorage` flag `CHAT_INFO_AI_KUNCI`
    before its reload, and `chatTampilkanInfoAi` consumes it once. Plain
    reloads and mode switches don't re-show it. With auth disabled, it shows
    once per tab.
  - Chat map results (`state.chatLayers`) are NOT in `state.mapLayers.active`
    (that drives LOD refetch from `/api/maps/layer`). They join the legend via
    `chatLayerTampil()` in `updateMapLegend` and the print dialog via
    `printCollectChat`. A new `tampilkan_di_peta` hides earlier chat layers;
    before, "10 rute teratas" was drawn on top of every route from the
    previous answer.
  (2) `_periksa_tabel_karangan` flags markdown tables whose text cells don't
  appear in any tool result from that request (a fabricated "Pelabuhan 1 |
  Lokasi 1" table was observed);
  (3) `_rapikan_jawaban` strips invented image/link markdown and auto-adds a
  table card when the model forgets `tampilkan_tabel`;
  (4) `users` / `psc119_layanan` are blocked in SQL.
  **Road routing in chat (8 Oct 2026):** hybrid tool `rute_jalan(asal, tujuan[≤5])`.
  - The server gets road km and minutes (car, no traffic) from the public OSRM demo
    server (`_OSRM_RUTE`), plus the straight-line distance. Those numbers go to the
    model.
  - It emits `tampilkan_rute_jalan`, which carries the OSRM geometry. chat.js
    `chatTampilkanRuteJalan` draws it with Google Directions (`directionsRequest`,
    routing.js) and falls back to the OSRM line. So the popup's numbers (Google)
    can differ slightly from the answer's (OSRM).
  - The result is a chat layer, so it shows in the legend and print. The card
    links to Google Maps and OSM directions.
  - System prompt point 5 no longer says "no routing engine".
    `_periksa_jawaban` asks for a revision when a route question gets no
    `tampilkan_rute_jalan`.
  - Chat points (routes and `tampilkan_di_peta`) use the overlay glyph icons
    (`chatGlyphTeks` → `POINT_GLYPH_RULES`), picked from the label value, then the
    label column name, then the title. Points get permanent labels when there are
    ≤80 of them.
## Chat attachments (26 Nov 2026, [chat_unggahan.py](../chat_unggahan.py))

Users attach SHP (.zip, or .shp+.dbf+.shx+.prj together), GeoJSON/KML/KMZ/GPKG, Excel/CSV or PDF
in the chat panel (📎 button or drag & drop; 50 MB per upload).
- `POST /api/chat/unggah` / `DELETE /api/chat/unggah/{id}`.
- **Tables and spatial data become real PostgreSQL tables** in schema `unggahan_chat`
  (`u_<id>[_<n>]`, one per sheet/layer, `geom geometry(Geometry,4326)`, reprojected; Excel lat/lon
  columns also get `geom`). The model analyses them with the existing `jalankan_query_sql`, so
  spatial joins with `map_layers`/`usulan_inpres` and table/chart/map/xlsx output come for free.
- Excel header row = first row of the top 30 that's mostly text, so report title rows are skipped.
  Column names are simplified; the original header is kept as `asli`.
- PDF text is stored per page in `.cache/chat_unggahan/<id>.json.gz` and read through the tool
  `baca_dokumen_lampiran` (page range or keyword search). PyMuPDF is used if installed, else
  `pypdf` (added to requirements). Scanned PDFs have no text, and that is reported.
- The registry is `unggahan_chat.daftar`, with the owner = username. chat.js sends only
  `context.lampiran` ids; app.py `/api/chat` builds `lampiran_pengguna` (columns, sample rows,
  usage notes) for that user's files only, then calls `chat_providers.atur_lampiran()`.
- `_cek_akses_unggahan` rejects SQL that touches any `unggahan_chat` name not attached to this
  conversation, including the registry and `information_schema` lookups. It also rejects
  dynamic-SQL functions (`query_to_xml`, `table_to_xml`, `dblink`, `set_config`) for every query.
- Expiry is 7 days (tables dropped on first upload after a restart, PDFs deleted). "Chat baru" and
  the chip ✕ delete immediately.
- The DB user needs `CREATE` on the database for the schema. Run `pip install -r requirements.txt`
  on staging for `pypdf`.

