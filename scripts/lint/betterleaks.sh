#!/usr/bin/env bash
# Scan only the selected tracked files; never scan local credentials or caches.
set -euo pipefail

if [[ $# -eq 0 ]]; then
    exit 0
fi
scan_dir="$(mktemp -d)"
trap 'rm -rf "$scan_dir"' EXIT
for file in "$@"; do
    if [[ "${BETTERLEAKS_ALL_FILES:-false}" == "true" ]]; then
        [[ -f "$file" ]] || continue
        mkdir -p "$scan_dir/$(dirname "$file")"
        cp "$file" "$scan_dir/$file"
    else
        git cat-file -e ":$file" 2>/dev/null || continue
        mkdir -p "$scan_dir/$(dirname "$file")"
        # Read the index so partially staged secrets cannot escape detection.
        git show ":$file" > "$scan_dir/$file"
    fi
done
# Findings and diagnostics can both contain secrets, so show only a fixed result (see .standards/rules.md).
scan_status=0
betterleaks fs --silent --redact --exit-code 1 --validate=false --analyze=false "$scan_dir" >/dev/null 2>&1 || scan_status=$?
if [[ "$scan_status" -eq 0 ]]; then
    echo "Secret scan passed."
else
    echo "Secret scan failed (finding or scanner error); inspect locally in a private terminal."
fi
exit "$scan_status"
