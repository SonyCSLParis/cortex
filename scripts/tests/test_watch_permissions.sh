#!/usr/bin/env bash
# Watch permission levels + watch bwrap sandbox. Fixture checkout, no model calls.
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
fixture="$(mktemp -d "${SRC}/.watch-perm-test.XXXXXX")"
trap 'rm -rf -- "${fixture}"' EXIT
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

extract_func() {
    awk -v name="$2" '
        $0 ~ "^" name "\\(\\) \\{" { capture=1 }
        capture { print }
        capture && $0 == "}" { exit }
    ' "$1"
}

source "${SRC}/scripts/bash_compat.sh"
source "${SRC}/roles/sandbox.sh"
eval "$(extract_func "${SRC}/scripts/watch.sh" watch_resolve_permissions)"
eval "$(extract_func "${SRC}/scripts/watch.sh" build_prompt)"

# ── 1. Permission resolution fails closed ─────────────────────────────────────
WATCH_GUARDED_TEMPLATE="${SRC}/roles/watch.guarded.instruct"
resolve() {
    WATCH_PERMISSIONS="$1" WATCH_SANDBOX="$2" WATCH_PERMISSIONS_NOTE=""
    watch_resolve_permissions 2>/dev/null
    printf '%s/%s' "${WATCH_PERMISSIONS}" "${WATCH_SANDBOX}"
}
[[ "$(resolve free bwrap)" == "free/bwrap" ]] || fail "free/bwrap should stay free"
[[ "$(resolve free none)" == "guarded/none" ]] || fail "free without sandbox must downgrade to guarded"
[[ "$(resolve bogus bwrap)" == "guarded/bwrap" ]] || fail "unknown permissions must resolve to guarded"
[[ "$(resolve guarded weird)" == "guarded/bwrap" ]] || fail "unknown sandbox must resolve to bwrap"

# ── 2. Prompt cascade: guarded layer only at the guarded level ────────────────
COMMON_TEMPLATE="${SRC}/roles/all.instruct"
WATCH_TEMPLATE="${SRC}/roles/watch.instruct"
USER_TEMPLATE=""
build_watchlist() { printf 'fixture watchlist\n'; }
watch_file_has_mission_block() { return 1; }
iso8601_now_local() { printf 'now'; }
watch_lock_hostname() { printf 'fixture-host'; }
marker='# Watch — guarded permission level'
WATCH_PERMISSIONS=free WATCH_SANDBOX=bwrap
p="$(build_prompt 2>/dev/null)" || true
grep -Fq 'WATCH_PERMISSIONS: free' <<<"${p}" || fail "free prompt lacks permission header"
grep -Fq "${marker}" <<<"${p}" && fail "free prompt must not include the guarded layer"
WATCH_PERMISSIONS=guarded
p="$(build_prompt 2>/dev/null)" || true
grep -Fq 'WATCH_PERMISSIONS: guarded' <<<"${p}" || fail "guarded prompt lacks permission header"
grep -Fq "${marker}" <<<"${p}" || fail "guarded prompt must include roles/watch.guarded.instruct"
base_line="$(grep -nF 'Sandbox and acting freely' <<<"${p}" | head -1 | cut -d: -f1)"
guard_line="$(grep -nF "${marker}" <<<"${p}" | head -1 | cut -d: -f1)"
(( guard_line > base_line )) || fail "guarded layer must come after the base role"

# ── 3. Sandbox boundary (real bwrap) ──────────────────────────────────────────
if ! command -v bwrap >/dev/null 2>&1; then
    printf 'SKIP sandbox boundary: bwrap not installed\n'
    printf 'PASS test_watch_permissions (resolution + prompt)\n'
    exit 0
fi
mkdir -p "${fixture}"/{roles,scripts,config,users,.git,agents/watch,agents/conductor/inbox,agents/conductor/secrets,projects/demo,inboxes}
printf 'x\n' > "${fixture}/agents/conductor/secrets/telegram.env"
args=()
security_watch_bwrap_args "${fixture}" codex args || fail "security_watch_bwrap_args failed"
bwrap "${args[@]}" bash -c '
set -u
root="$1"
w() { touch "$root/$1/.probe" 2>/dev/null && rm -f "$root/$1/.probe"; }
w agents/watch            || { echo "agents/watch not writable"; exit 1; }
w projects/demo           || { echo "projects not writable"; exit 1; }
w inboxes                 || { echo "inboxes not writable"; exit 1; }
w agents/conductor/inbox  || { echo "conductor inbox not writable"; exit 1; }
for ro in roles scripts config users .git agents/conductor agents/conductor/secrets; do
    w "$ro" && { echo "$ro must be read-only"; exit 1; }
done
cat "$root/agents/conductor/secrets/telegram.env" >/dev/null || { echo "secrets must stay readable"; exit 1; }
touch "$root/.probe" 2>/dev/null && { echo "checkout root must be read-only"; exit 1; }
exit 0
' _ "${fixture}" || fail "sandbox boundary check failed"

printf 'PASS test_watch_permissions\n'
