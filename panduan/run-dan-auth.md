# Run, .env, login & peran (detail)

> Dipindah utuh dari CLAUDE.md pada 3 Des 2026 (baris 23–108 versi lama) agar CLAUDE.md tetap ringkas. Isi tidak diubah selain link relatif yang disesuaikan ke `../`.

## Run

Windows: the bare `python` command resolves to the Microsoft Store alias
stub unless the venv is activated first — activate before running anything:

```
.venv\Scripts\Activate.ps1         # PowerShell; may need Set-ExecutionPolicy -Scope Process RemoteSigned first
python app.py                      # uvicorn with reload, port from .env (default 8000)
```

Requires `.env` (copy from `.env.example`):

- `GOOGLE_MAPS_API_KEY` — mandatory. `/api/config` returns 500 without it,
  which breaks the whole frontend (the Maps JS SDK is loaded dynamically via
  that endpoint, see static/index.html).
- `APP_USERNAME`/`APP_PASSWORD` — optional login gate in front of the entire
  app (static files + every `/api/*` route). **21 Aug 2026: credentials
  moved to a `users` table** (`scripts/schema_users.sql`, role
  `admin`|`user`, password hashed via `auth.py`'s stdlib `pbkdf2_hmac`, no
  new dependency) — these two env vars are now only a one-time seed for the
  first admin account, read by `_seed_initial_admin_user()` on startup when
  `users` is still empty. Manage accounts afterward with
  `scripts/manage_users.py` (add/passwd/role/list/remove), not `.env`. Auth
  is disabled (same as leaving both blank used to do) whenever the `users`
  table is empty/unreachable — same "no login prompt without explicit
  config" default as before. Role `user` is view-only: `_require_admin()`
  gates `POST /api/usulan-inpres/import` (403 for non-admin); the frontend
  hides the "Import XLSX" button for that role too (`state.auth` populated
  from `GET /api/auth/me`, `applyAuthRestrictions()` in state.js).
  **4 Oct 2026: third role `umum`** (deck "20261002 Preparation,
  Implementation and Validation of IJD" p. 5). It can see data, including IJD
  usulan, Riwayat Program and Tren Biaya, but not penilaian results:
  - `auth_middleware` returns 403 for `_PATH_PENILAIAN` (IJD score, NPR,
    prioritas nasional, pagu/alokasi, laporan-daerah-prioritas,
    penilaian-bappenas, biaya acuan, `data/penilaian_bappenas_ai`). Add new
    penilaian routes to that regex.
  - Chat refuses `hitung_skor_ijd_usulan` and SQL on `penilaian_bappenas_ai`
    via the `_PERAN` ContextVar in chat_providers.py.
  - Existing `user` accounts are deliberately unchanged; assign `umum` with
    `manage_users.py role <u> umum`. No CHECK constraint, so no migration.

  **Same day, landing page SiJalan vs Sikon** (`#modeOverlay`, state.js
  `bukaPilihanMode`/`pilihMode`/`setAppMode`), following the deck p. 5 mockup:
  - It shows BEFORE login. Each card's "Login" button opens the login form for
    that app; the mode is kept in `sessionStorage` across the post-login
    reload.
  - Background is `static/img/login-bg.jpg`, a compressed copy of root
    `bg.png`. The login form uses a light card on the same background.
  - SiJalan is IJD penilaian, with the moda select locked to IJD. Sikon covers
    all sectors and hides penilaian UI client-side (`aksesPenilaian()`).
  - Role `umum` can only pick Sikon.
  - `usulanToolbarSync()` sets toolbar visibility per moda, then
    `applyAuthRestrictions()` only hides.
  **Same
  day: HTTP Basic Auth's native browser popup replaced with a custom login
  form** (`#loginOverlay` in index.html) — `auth_middleware` in app.py
  (renamed from `basic_auth_middleware`) now gates only `/api/*` (static
  files, including index.html itself, are always reachable so the SPA
  shell can load and show the form pre-auth), verifies a signed session
  cookie (`auth.create_session_token`/`verify_session_token`, HMAC-SHA256,
  12h TTL, `SESSION_SECRET` env var — falls back to a random per-process
  value if unset, meaning sessions don't survive a restart unless it's
  set) set by `POST /api/auth/login`, and deliberately omits
  `WWW-Authenticate` on 401 so the browser's native popup doesn't layer on
  top of the custom form. A Basic Auth header is still accepted as a
  fallback (`_resolve_identity()`) for script/curl callers. `POST
  /api/auth/logout` clears the cookie; `GET /api/auth/me` is exempt from
  the gate (always answers, `{username, role, auth_required}`) so the
  frontend can check login state before authenticating.
- `PG_HOST/PORT/USER/PASS/DB` — PostgreSQL connection (default db
  `route_gis`). Usulan-Inpres browsing, IJD scoring, the Data viewer, chat
  DB tools, and the `Maps/` overlay layers (`map_layers`/`map_layer_meta`)
  all need it; route planning/export works without it. Migrated from MySQL
  24 Jul 2026 (see `docs/migrasi_mysql_ke_postgresql.md`) — `MYSQL_*` vars
  are legacy/unused, kept in `.env` only as a fallback pointer to the old
  MySQL instance during the post-migration grace period.
- Chat provider keys, all optional: `GROQ_API_KEY`, `GROK_API_KEY`,
  `OPEN_AI_API_KEY`, `CLOUDE_API_KEY` (Anthropic — yes, spelled with OU;
  don't "fix" the name without migrating existing `.env` files),
  `DEEPSEEK_API_KEY` (+ optional `DEEPSEEK_MODEL`), `GEMINI_API_KEY`.
  `/api/chat` tries them in the `_chat_providers` order until one succeeds
  (see `_call_chat`); with zero keys the chat panel is dead but the rest of
  the app works.

Deps: `requirements.txt`, venv at `.venv/` (already gitignored).

