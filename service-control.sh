# Shared lifecycle for installers. Stop the timer before its oneshot service so
# it cannot start another scan while application files or the schema change.
# Callers use `set -e` and leave services stopped if installation fails.

kosync_stop_services() {
    kosync_api_was_active=false
    kosync_scan_was_active=false
    kosync_timer_was_active=false
    local unit load_state state
    local -a installed_units=()
    for unit in koreader-sync-mappings.timer koreader-sync-mappings.service koreader-sync.service; do
        load_state=$(systemctl show --property=LoadState --value "$unit") || {
            [[ "$load_state" == not-found ]] || return 1
        }
        [[ "$load_state" == not-found ]] && continue
        installed_units+=("$unit")
        state=$(systemctl show --property=ActiveState --value "$unit") || return 1
        case "$state" in
            active|activating|reloading)
                case "$unit" in
                    koreader-sync.service) kosync_api_was_active=true ;;
                    koreader-sync-mappings.service) kosync_scan_was_active=true ;;
                    koreader-sync-mappings.timer) kosync_timer_was_active=true ;;
                esac ;;
        esac
    done
    for unit in "${installed_units[@]}"; do
        systemctl stop "$unit" || return 1
    done
    for unit in "${installed_units[@]}"; do
        state=$(systemctl show --property=ActiveState --value "$unit") || return 1
        case "$state" in
            inactive|failed) ;;
            *) printf 'ERROR: %s is still %s; refusing to change application files or the database.\n' "$unit" "$state" >&2
               return 1 ;;
        esac
    done
}

kosync_resume_scanner() {
    if [[ "$kosync_scan_was_active" == true ]]; then
        # Do not wait for a potentially long scan. systemd coalesces requests if
        # restarting the timer also triggers this service immediately.
        systemctl start --no-block koreader-sync-mappings.service || return 1
    fi
    if [[ "$kosync_timer_was_active" == true ]]; then
        systemctl start koreader-sync-mappings.timer || return 1
    fi
}

kosync_resume_services() {
    if [[ "$kosync_api_was_active" == true ]]; then
        systemctl start koreader-sync.service || return 1
        systemctl is-active --quiet koreader-sync.service || return 1
    fi
    kosync_resume_scanner
}
