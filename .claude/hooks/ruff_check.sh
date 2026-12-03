#!/usr/bin/env bash
# PostToolUse hook (Standar Pengembangan G3): setelah agen mengedit file .py,
# jalankan ruff (syntax + pyflakes, aturan yang sama dgn CI). Temuan
# dikembalikan ke agen (exit 2) supaya langsung diperbaiki. Diam bila ruff
# atau python tidak ada -- hook ini tidak boleh menghalangi kerja.
set -u
input=$(cat)
file=$(printf '%s' "$input" | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("tool_input",{}).get("file_path",""))
except Exception: pass' 2>/dev/null) || exit 0
case "$file" in *.py) ;; *) exit 0 ;; esac
[ -f "$file" ] || exit 0
root="${CLAUDE_PROJECT_DIR:-$(pwd)}"
ruff="$root/.venv/bin/ruff"
[ -x "$ruff" ] || ruff=$(command -v ruff) || exit 0
out=$("$ruff" check --select E9,F --output-format concise --quiet "$file" 2>&1) && exit 0
printf 'ruff menemukan masalah di %s (aturan CI, perbaiki sebelum lanjut):\n%s\n' "$file" "$out" >&2
exit 2
