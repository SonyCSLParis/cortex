#!/usr/bin/env bash

# Both loop workers consume the same trusted, host-sourced operator config.
# Unset the selection first so a removed assignment cannot retain an old fence.
worker_loop_load_teacher_config() {
    local config_file="${CORTEX_DIR}/agents/teacher/config.env" mission
    unset TEACHER_MISSION
    if [[ -e "${config_file}" || -L "${config_file}" ]]; then
        if [[ ! -f "${config_file}" || ! -r "${config_file}" ]]; then
            printf '[cortex] unreadable teacher config: %s\n' "${config_file}" >&2
            return 1
        fi
        source "${config_file}" || return 1
    fi
    mission="${TEACHER_MISSION:-}"
    if [[ -n "${mission}" && ! "${mission}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
        printf '[cortex] invalid TEACHER_MISSION; expected a simple mission name\n' >&2
        return 1
    fi
    if [[ "${WORKER_LOOP_MISSION_BOUND:-0}" == 1 && "${mission}" != "${WORKER_LOOP_BOUND_MISSION}" ]]; then
        printf '[cortex] teacher mission changed; restart both loop workers before continuing\n' >&2
        return 1
    fi
    local fence="${CORTEX_DIR}/agents/student/missions/${mission}.env"
    if [[ -n "${mission}" && ( ! -f "${fence}" || ! -r "${fence}" ) ]]; then
        printf '[cortex] missing student permission file for mission %s\n' "${mission}" >&2
        return 1
    fi
    WORKER_LOOP_BOUND_MISSION="${mission}"
    WORKER_LOOP_MISSION_BOUND=1
}

# These overlays follow writable mounts, including broad standing project fences.
worker_loop_append_ro_binds() {
    local ro_binds_ref="$1" path real
    for path in "${CORTEX_DIR}/scripts" "${CORTEX_DIR}/config" "${CORTEX_DIR}/roles" \
        "${CORTEX_DIR}/agents/teacher/config.env" \
        "${CORTEX_DIR}/agents/student/config.env" "${CORTEX_DIR}/agents/student/missions"; do
        # A mounted empty file/directory also prevents creation through a writable parent.
        case "${path}" in
            */config.env)
                if [[ ! -e "${path}" && ! -L "${path}" ]]; then
                    mkdir -p "$(dirname "${path}")" || return 1
                    : > "${path}" || return 1
                fi
                [[ -f "${path}" && -r "${path}" ]] || return 1
                ;;
            */missions) mkdir -p "${path}" || return 1 ;;
        esac
        [[ -e "${path}" ]] || continue
        real="$(realpath_m_compat "${path}")" || return 1
        named_array_append "${ro_binds_ref}" --ro-bind "${real}" "${path}"
        if [[ "${real}" != "${path}" ]]; then
            named_array_append "${ro_binds_ref}" --ro-bind "${real}" "${real}"
        fi
    done
}
