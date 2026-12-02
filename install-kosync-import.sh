#!/usr/bin/env bash
# Update the importer and shared helpers, restarting previously active services.
set -Eeuo pipefail
[[ $EUID -eq 0 ]] || { echo 'Run as root: bash install-kosync-import.sh' >&2; exit 1; }
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
app_dir=/opt/koreader-sync
database=/var/lib/koreader-sync/sync.sqlite3
source "$source_dir/service-control.sh"
# An importer-only update must not pair new storage code with an older server.
# Full setup installs these files and dependencies before invoking this script.
for file in koreader_sync.py wsgi.py requirements.txt; do
    if ! cmp -s "$source_dir/$file" "$app_dir/$file"; then
        printf 'ERROR: Installed %s differs from this checkout. Run setup-koreader-sync.sh to update the complete installation.\n' "$file" >&2
        exit 1
    fi
done
[[ -f "$app_dir/koreader_sync.py" && -f "$database" ]] || {
    echo 'The existing SQLite KOReader sync installation was not found.' >&2; exit 1;
}
id herp >/dev/null
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'
python3 - "$source_dir/import_sidecars.py" <<'CHECK'
import pathlib, sys
path = pathlib.Path(sys.argv[1])
for source in (path, path.with_name('sync_storage.py'), path.with_name('scan_cache.py')):
    compile(source.read_text(), str(source), 'exec')
CHECK
runuser -u herp -- python3 - "$database" <<'CHECK_DB'
import pathlib, sqlite3, sys
db = sqlite3.connect(pathlib.Path(sys.argv[1]).as_uri() + '?mode=ro', uri=True)
try:
    db.execute('SELECT username FROM users LIMIT 1').fetchall()
    expected = {'username', 'document', 'progress', 'percentage', 'device', 'device_id', 'timestamp'}
    actual = {row[1] for row in db.execute('PRAGMA table_info(progress)')}
    if not expected <= actual:
        sys.exit('This is not the expected SQLite progress schema.')
    if db.execute('PRAGMA user_version').fetchone()[0] != 1:
        sys.exit('Run setup-koreader-sync.sh first to upgrade the server and database for shared book identities.')
finally:
    db.close()
CHECK_DB
temporary=$(mktemp -d "$app_dir/.import-update.XXXXXX")
services_stopped=false
cleanup() {
    local status=$?
    rm -rf -- "$temporary"
    if (( status != 0 )) && [[ "$services_stopped" == true ]]; then
        printf 'Update failed; services may remain stopped. Fix the error and run setup-koreader-sync.sh to recover.\n' >&2
    fi
}
trap cleanup EXIT
# Stage every replacement before interrupting the running services.
for file in import_sidecars.py sync_storage.py scan_cache.py; do
    install -o root -g root -m 0644 "$source_dir/$file" "$temporary/$file"
done
install -o root -g root -m 0644 "$source_dir/docs/SIDECAR-IMPORT.md" "$temporary/SIDECAR-IMPORT.md"
install -o root -g root -m 0755 "$source_dir/bin/kosync-import" "$temporary/kosync-import"
services_stopped=true
kosync_stop_services
for file in import_sidecars.py sync_storage.py scan_cache.py SIDECAR-IMPORT.md; do
    mv -f -- "$temporary/$file" "$app_dir/$file"
done
install -o root -g root -m 0755 "$temporary/kosync-import" /usr/local/bin/kosync-import
kosync_resume_services
services_stopped=false
printf '\nPreviously active API/scanner services have been restarted.\n'
printf '\nInstalled manual importer; no import has been performed.\n\n'
printf 'Preview:\n  runuser -u herp -- kosync-import /mnt/data/Reader_Sync\n\n'
printf 'Import:\n  runuser -u herp -- kosync-import /mnt/data/Reader_Sync --apply\n\n'
printf 'The sole KOReader account is selected automatically. For multiple accounts, add --user NAME.\n'
printf 'The next applied scan populates scan-cache.sqlite3; later scans reuse unchanged sidecars and book hashes.\n'
