#!/usr/bin/env bash

source "$(dirname "${BASH_SOURCE[0]}")/loop.common.sh"

# Optional per-deployment config (agents/student/config.env), same idea as
# agents/sweep/config.env. All keys are opt-in; without the file the student
# keeps its default per-round fenced sandbox.
#   STUDENT_PROVIDER / STUDENT_MODEL_TIER / STUDENT_CODEX_REASONING_EFFORT
#   STUDENT_COMMAND_MINUTES   per-COMMAND watchdog
#   STUDENT_RW_PATHS          colon list of standing writable paths
#   STUDENT_RO_PATHS          colon list re-protected read-only inside them
#                             (e.g. a frozen evaluator the student must not edit)
#   The fence keys belong to a mission: agents/student/missions/<mission>.env
#   (mission = TEACHER_MISSION in agents/teacher/config.env) is sourced
#   after config.env and overrides it. Both config files and the missions/
#   folder are read-only inside the student sandbox, and the teacher
#   cannot write agents/student/, so neither worker can widen its own fence.
#   STUDENT_GPU=yes           NVIDIA devices + /sys, host PID view, writable
#                             user screen dir (detached runs outlive a round)
#   STUDENT_EXPORT_WANDB_API_KEY_FROM_NETRC=1
# Active mission name uses the teacher's trusted shell-config semantics.
worker_student_active_mission() {
    worker_loop_load_teacher_config || return 1
    printf '%s' "${TEACHER_MISSION:-}"
}

worker_student_load_config() {
    local config_file="${CORTEX_DIR}/agents/student/config.env" mission
    if [[ -f "${config_file}" ]]; then
        # shellcheck disable=SC1090
        source "${config_file}" || return 1
    fi
    worker_loop_load_teacher_config || return 1
    mission="${TEACHER_MISSION:-}"
    [[ -n "${mission}" ]] || return 0
    config_file="${CORTEX_DIR}/agents/student/missions/${mission}.env"
    # The selected mission must provide its own fence, never inherit a previous one.
    unset STUDENT_RW_PATHS STUDENT_RO_PATHS
    # shellcheck disable=SC1090
    source "${config_file}" || return 1
    if [[ -z "${STUDENT_RW_PATHS:-}" ]]; then
        printf '[cortex] mission %s has no STUDENT_RW_PATHS; refusing an unfenced mission\n' "${mission}" >&2
        return 1
    fi
}

worker_student_gpu_enabled() {
    case "${STUDENT_GPU:-no}" in 1|yes|true) return 0 ;; esac
    return 1
}

worker_student_apply_defaults() {
    worker_student_load_config || return 1
    if [[ "${AGENT_PROVIDER_EXPLICIT}" -eq 0 && -n "${STUDENT_PROVIDER:-}" ]]; then
        AGENT_PROVIDER="${STUDENT_PROVIDER}"
        AGENT_PROVIDER_EXPLICIT=1
    fi
    worker_set_codex_defaults "${STUDENT_MODEL_TIER:-medium}" "${DEFAULT_WORKER_REVIEW_INTERVAL_DISABLED}" "${DEFAULT_WORKER_REVIEW_TIMEOUT_LONG_SECONDS}"
    if [[ -n "${STUDENT_CODEX_REASONING_EFFORT:-}" && "${CODEX_REASONING_EFFORT_EXPLICIT}" -eq 0 ]]; then
        CODEX_REASONING_EFFORT="${STUDENT_CODEX_REASONING_EFFORT}"
    fi
    if [[ "${STUDENT_COMMAND_MINUTES:-}" =~ ^[0-9]+$ ]]; then
        COMMAND_TIMEOUT="$(( STUDENT_COMMAND_MINUTES * 60 ))"
    fi
    append_cortex_worker_bwrap_rw "${CORTEX_DIR}/agents/teacher/inbox"
    if [[ "${STUDENT_EXPORT_WANDB_API_KEY_FROM_NETRC:-0}" == "1" ]]; then
        export CORTEX_WORKER_EXPORT_WANDB_API_KEY_FROM_NETRC=1
        worker_environment_export_wandb_api_key_from_netrc || return 1
    fi
}

worker_student_append_bwrap_pid_args() {
    local pid_args_ref="$1"
    named_array_clear "${pid_args_ref}"
    # Default worker isolation unless GPU runs are enabled: training launched in
    # a detached screen must survive the end of the student's round.
    worker_student_gpu_enabled || named_array_append "${pid_args_ref}" --unshare-pid
    return 0
}

worker_student_append_bwrap_device_args() {
    local device_args_ref="$1"
    worker_student_gpu_enabled || return 0
    security_bwrap_append_nvidia_device_binds "${device_args_ref}"
    [[ -d /dev/nvidia-caps ]] && named_array_append "${device_args_ref}" --dev-bind /dev/nvidia-caps /dev/nvidia-caps
    [[ -d /sys ]] && named_array_append "${device_args_ref}" --ro-bind /sys /sys
    return 0
}

worker_student_append_ro_binds() {
    local ro_binds_ref="$1"
    # The launcher sources these on the host: keep them out of the student's
    # reach (the agent dir itself is writable).
    worker_student_load_config || return 1
    worker_loop_append_ro_binds "${ro_binds_ref}" || return 1
    [[ -n "${STUDENT_RO_PATHS:-}" ]] || return 0
    local IFS=: path real
    for path in ${STUDENT_RO_PATHS}; do
        [[ -n "${path}" ]] || continue
        real="$(realpath_m_compat "${path}")"
        if [[ ! -e "${real}" ]]; then
            printf '[cortex] student read-only path does not exist: %s\n' "${path}" >&2
            return 1
        fi
        named_array_append "${ro_binds_ref}" --ro-bind "${real}" "${real}"
    done
    return 0
}

worker_student_append_ro_base() {
    local ro_binds_ref="$1"
    worker_student_gpu_enabled || return 0
    [[ -d /run/screen ]] && named_array_append "${ro_binds_ref}" --ro-bind /run/screen /run/screen
    return 0
}

worker_student_reset_round_scope() {
    STUDENT_RW_ALLOW_SENSITIVE="0"
    STUDENT_ROUND_RW_PATHS=()
}

worker_student_sensitive_scope_reason() {
    local candidate="$1" cortex_real="$2"
    local denied

    for denied in \
        "${cortex_real}/.git" \
        "${cortex_real}/roles" \
        "${cortex_real}/scripts" \
        "${cortex_real}/config" \
        "${cortex_real}/agents/teacher/config.env" \
        "${cortex_real}/agents/student/config.env" \
        "${cortex_real}/agents/student/missions" \
        "${cortex_real}/agents/conductor/secrets"
    do
        denied="$(realpath_m_compat "${denied}")" || { printf '%s' 'unresolvable protected path'; return 0; }
        if paths_overlap "${candidate}" "${denied}"; then
            printf '%s' "${denied}"
            return 0
        fi
    done

    local inbox_path
    shopt -s nullglob
    for inbox_path in "${cortex_real}"/agents/*/inbox; do
        [[ "${inbox_path}" == "${cortex_real}/agents/teacher/inbox" ]] && continue
        if paths_overlap "${candidate}" "${inbox_path}"; then
            printf '%s' "${inbox_path}"
            shopt -u nullglob
            return 0
        fi
    done
    shopt -u nullglob

    return 1
}

worker_student_collect_round_scope() {
    local body_raw="$1" from_name="$2"
    worker_student_reset_round_scope

    local allow_sensitive
    allow_sensitive="$(trim_whitespace "$(extract_command_control_field "STUDENT_RW_ALLOW_SENSITIVE" "${body_raw}")")"
    case "${allow_sensitive}" in
        1|true|TRUE|yes|YES)
            [[ "${from_name}" == "conductor" ]] && STUDENT_RW_ALLOW_SENSITIVE="1"
            ;;
    esac

    # A standing fence (STUDENT_RW_PATHS) is the whole sandbox: teacher
    # rounds cannot widen it. Only a direct conductor COMMAND may add paths.
    worker_student_load_config || return 1
    if [[ -n "${STUDENT_RW_PATHS:-}" && "${from_name}" != "conductor" ]]; then
        return 0
    fi

    local scope_block
    scope_block="$(extract_command_block "WRITABLE_PATHS" "${body_raw}")"
    if [[ -z "${scope_block}" ]]; then
        scope_block="$(extract_command_block "TARGETS" "${body_raw}")"
    fi
    [[ -n "${scope_block}" ]] || return 0

    local cortex_real raw_line candidate sensitive_reason
    cortex_real="$(realpath "${CORTEX_DIR}" 2>/dev/null || printf '%s' "${CORTEX_DIR}")"
    while IFS= read -r raw_line; do
        candidate="$(trim_whitespace "${raw_line}")"
        [[ -n "${candidate}" ]] || continue
        [[ "${candidate}" == \#* ]] && continue
        while [[ "${candidate}" == -* || "${candidate}" == \** ]]; do
            candidate="${candidate#?}"
            candidate="$(trim_whitespace "${candidate}")"
        done
        candidate="${candidate#\`}"
        candidate="${candidate%\`}"
        candidate="$(trim_whitespace "${candidate}")"
        [[ -n "${candidate}" ]] || continue

        if [[ "${candidate}" != /* ]]; then
            candidate="${cortex_real}/${candidate}"
        fi
        candidate="$(realpath_m_compat "${candidate}")" || return 1

        if [[ "${STUDENT_RW_ALLOW_SENSITIVE}" != "1" ]]; then
            if sensitive_reason="$(worker_student_sensitive_scope_reason "${candidate}" "${cortex_real}")"; then
                printf 'student writable scope denied for `%s` (overlaps `%s`); only a direct conductor COMMAND may set `STUDENT_RW_ALLOW_SENSITIVE: yes`.\n' \
                    "${candidate}" "${sensitive_reason}"
                return 1
            fi
        fi

        if [[ ! -e "${candidate}" ]]; then
            printf 'student writable path does not exist: `%s`; enumerate existing files or directories in `WRITABLE_PATHS:`.\n' "${candidate}"
            return 1
        fi

        local seen=0 existing
        for existing in "${STUDENT_ROUND_RW_PATHS[@]}"; do
            if [[ "${existing}" == "${candidate}" ]]; then
                seen=1
                break
            fi
        done
        (( seen == 0 )) && STUDENT_ROUND_RW_PATHS+=("${candidate}")
    done <<< "${scope_block}"

    return 0
}

worker_student_prepare_command_scope() {
    worker_student_collect_round_scope "$@"
}

worker_student_reset_scope() {
    worker_student_reset_round_scope
}

worker_student_append_rw_paths() {
    local rw_paths_ref="${2:-$1}"
    local student_path

    worker_student_load_config || return 1
    if [[ -n "${STUDENT_RW_PATHS:-}" ]]; then
        local -a standing_rw_paths=()
        append_rw_paths_from_spec "${STUDENT_RW_PATHS}" standing_rw_paths || return 1
        for student_path in "${standing_rw_paths[@]}"; do
            append_unique_path "${student_path}" "${rw_paths_ref}"
        done
    fi
    if worker_student_gpu_enabled; then
        local screen_dir="/run/screen/S-$(id -un)"
        [[ -d "${screen_dir}" ]] && append_unique_path "${screen_dir}" "${rw_paths_ref}"
    fi

    if (( $(bash_array_len STUDENT_ROUND_RW_PATHS) == 0 )); then
        return 0
    fi
    for student_path in "${STUDENT_ROUND_RW_PATHS[@]}"; do
        append_unique_path "${student_path}" "${rw_paths_ref}"
    done
}

worker_student_prepare_registration() {
    mkdir -p "${CORTEX_DIR}/agents/teacher/inbox"
}
