#!/usr/bin/env bash

source "$(dirname "${BASH_SOURCE[0]}")/loop.common.sh"

# Optional per-deployment config (agents/teacher/config.env); opt-in keys:
#   TEACHER_MISSION         active mission name; its folder
#                              agents/teacher/missions/<name>/ holds mission.md
#                              and the mission's loop state and notebook. The
#                              launcher points agents/teacher/mission at it.
#                              Empty or unset = idle loop. Restart both workers
#                              after changing it (the student fence follows it).
#   TEACHER_PROVIDER / TEACHER_MODEL_TIER / TEACHER_EFFORT
#   TEACHER_CLAUDE_MODEL / TEACHER_CODEX_MODEL  (override the tier model)
#   TEACHER_WORK_MINUTES    periodic-check and COMMAND watchdog
#   TEACHER_GPU_VISIBILITY=yes  NVIDIA devices + /sys + host PID view, so
#                              nvidia-smi / ps can map running experiments
#                              (read-only observation; no extra write paths)
#   TEACHER_SELF_WAKE_ALLOWED=yes  honour NEXT_WAKE_SECONDS / NEXT_WAKE_AT
#                              in the teacher's responses, clamped to
#   TEACHER_SELF_WAKE_MIN_SECONDS / TEACHER_SELF_WAKE_MAX_SECONDS
worker_teacher_load_config() {
    worker_loop_load_teacher_config
}

worker_teacher_gpu_visible() {
    case "${TEACHER_GPU_VISIBILITY:-no}" in 1|yes|true) return 0 ;; esac
    return 1
}

worker_teacher_apply_defaults() {
    worker_teacher_load_config || return 1
    if [[ "${AGENT_PROVIDER_EXPLICIT}" -eq 0 && -n "${TEACHER_PROVIDER:-}" ]]; then
        AGENT_PROVIDER="${TEACHER_PROVIDER}"
        AGENT_PROVIDER_EXPLICIT=1
    fi
    # The meta tier was already applied; drop its model picks (not explicit
    # launch overrides) so the configured tier/models take effect.
    if [[ -n "${TEACHER_MODEL_TIER:-}${TEACHER_CLAUDE_MODEL:-}${TEACHER_CODEX_MODEL:-}" && -n "${META_tier:-}" ]]; then
        local meta_up claude_var codex_var
        meta_up="$(printf '%s' "${META_tier}" | tr '[:lower:]' '[:upper:]')"
        claude_var="CORTEX_DEFAULT_TIER_${meta_up}_CLAUDE_MODEL"
        codex_var="CORTEX_DEFAULT_TIER_${meta_up}_CODEX_MODEL"
        [[ "${CLAUDE_MODEL}" == "${!claude_var:-}" ]] && CLAUDE_MODEL=""
        [[ "${CODEX_MODEL}" == "${!codex_var:-}" ]] && CODEX_MODEL=""
    fi
    [[ -n "${CLAUDE_MODEL}" || -z "${TEACHER_CLAUDE_MODEL:-}" ]] || CLAUDE_MODEL="${TEACHER_CLAUDE_MODEL}"
    [[ -n "${CODEX_MODEL}" || -z "${TEACHER_CODEX_MODEL:-}" ]] || CODEX_MODEL="${TEACHER_CODEX_MODEL}"
    worker_set_codex_defaults "${TEACHER_MODEL_TIER:-medium}" "${DEFAULT_WORKER_REVIEW_INTERVAL_SHORT}" "${DEFAULT_WORKER_REVIEW_TIMEOUT_LONG_SECONDS}"
    if [[ -n "${TEACHER_EFFORT:-}" ]]; then
        [[ "${CODEX_REASONING_EFFORT_EXPLICIT}" -eq 0 ]] && CODEX_REASONING_EFFORT="${TEACHER_EFFORT}"
        [[ "${CLAUDE_EFFORT_EXPLICIT}" -eq 0 ]] && CLAUDE_EFFORT="${TEACHER_EFFORT}"
    fi
    if [[ "${TEACHER_WORK_MINUTES:-}" =~ ^[0-9]+$ ]]; then
        WORKER_REVIEW_TIMEOUT="$(( TEACHER_WORK_MINUTES * 60 ))"
        COMMAND_TIMEOUT="$(( TEACHER_WORK_MINUTES * 60 ))"
    fi
    case "${TEACHER_SELF_WAKE_ALLOWED:-no}" in
        1|yes|true)
            WORKER_NEXT_WAKE_ENABLED=1
            WORKER_NEXT_WAKE_MIN_SECONDS="${TEACHER_SELF_WAKE_MIN_SECONDS:-300}"
            WORKER_NEXT_WAKE_MAX_SECONDS="${TEACHER_SELF_WAKE_MAX_SECONDS:-7200}"
            ;;
    esac
    append_cortex_worker_bwrap_rw "${CORTEX_DIR}/agents/student/inbox"
}

worker_teacher_append_bwrap_pid_args() {
    local pid_args_ref="$1"
    named_array_clear "${pid_args_ref}"
    worker_teacher_gpu_visible || named_array_append "${pid_args_ref}" --unshare-pid
    return 0
}

worker_teacher_append_bwrap_device_args() {
    local device_args_ref="$1"
    worker_teacher_gpu_visible || return 0
    security_bwrap_append_nvidia_device_binds "${device_args_ref}"
    [[ -d /sys ]] && named_array_append "${device_args_ref}" --ro-bind /sys /sys
    return 0
}

worker_teacher_active_mission() {
    worker_teacher_load_config || return 1
    local mission="${TEACHER_MISSION:-}"
    printf '%s' "${mission}"
}

# config.env is sourced by the launcher on the host and names the student's
# fence (agents/student/missions/<mission>.env): read-only in the sandbox.
worker_teacher_append_ro_binds() {
    worker_teacher_load_config || return 1
    worker_loop_append_ro_binds "$1"
}

worker_teacher_prepare_registration() {
    mkdir -p "${CORTEX_DIR}/agents/student/inbox" "${AGENT_DIR}/missions"

    worker_teacher_load_config || return 1
    local mission="${TEACHER_MISSION:-}" link="${AGENT_DIR}/mission"
    if [[ -z "${mission}" ]]; then
        [[ -L "${link}" ]] && rm -f "${link}"
        return 0
    fi
    if [[ -e "${link}" && ! -L "${link}" ]]; then
        printf '[cortex] %s exists and is not a symlink; leaving it\n' "${link}" >&2
        return 1
    fi
    mkdir -p "${AGENT_DIR}/missions/${mission}"
    ln -sfn "missions/${mission}" "${link}"
    [[ -e "${AGENT_DIR}/missions/${mission}/mission.md" ]] && return 0

    write_msg "${AGENT_DIR}/missions/${mission}/mission.md" <<'EOF'
# Teacher mission

# This file is the live standing task for the teacher/student loop.
# The teacher rereads it on every periodic check and normal wake.
# For paper/editorial missions, removing redundancy and unnecessary
# detail is a default goal unless the mission says otherwise.
#
# Empty or whitespace-only mission.md means the loop is idle.

SCOPE:
- repo / paths to inspect

MAX_LOOPS:
- unlimited, or a positive integer round cap

OBJECTIVE:
- desired end state

CONSTRAINTS:
- things not to touch
- scope limits

VERIFY:
- checks / tests to run if feasible

DONE_WHEN:
- explicit completion condition
EOF
}
