#!/bin/sh
set -eu

destination=${1:-/out/licenses}
work=$(mktemp -d)

cleanup() {
    for file in "$work"/*; do
        if [ -f "$file" ]; then
            rm "$file"
        fi
    done
    rmdir "$work"
}

trap cleanup EXIT

copy_notices() {
    source_directory=$1
    notice_directory=$2
    mkdir -p "$notice_directory"
    license_found=false
    for notice in "$source_directory"/LICENSE* "$source_directory"/LICENCE* \
        "$source_directory"/NOTICE* "$source_directory"/COPYING* \
        "$source_directory"/PATENTS* "$source_directory"/COPYRIGHT*; do
        if [ -f "$notice" ]; then
            cp "$notice" "$notice_directory/"
            case "${notice##*/}" in
                LICENSE*|LICENCE*|COPYING*) license_found=true ;;
            esac
        fi
    done
    if [ "$license_found" = false ]; then
        printf 'Missing license files in %s\n' "$source_directory" >&2
        exit 1
    fi
}

go_root=$(go env GOROOT)
go_version=$(go env GOVERSION)
go list -mod=readonly -deps -f '{{if .Module}}{{if not .Module.Main}}{{.Module.Path}}|{{.Module.Version}}|{{.Module.Dir}}{{end}}{{else}}{{if eq (printf "%.7s" .ImportPath) "vendor/"}}{{.ImportPath}}{{end}}{{end}}' . > "$work/dependencies"
LC_ALL=C sort -u "$work/dependencies" > "$work/unique"

mkdir -p "$destination"
copy_notices "$go_root" "$destination/standard-library"
printf '# Source code for the WhatsApp client dependencies\n\nThe Go standard library version is `%s`. [Download the Go source code](https://go.dev/dl/%s.src.tar.gz).\n\n' \
    "$go_version" "$go_version" > "$destination/SOURCE.md"
cat >> "$destination/SOURCE.md" <<'EOF'
The Go source code includes the modules listed under Go standard library modules. For a module listed under Client modules, run `go mod download -json MODULE@VERSION`. Use the path and version from this list. The `Zip` field gives the path to the source archive.

## Client modules

EOF

while IFS='|' read -r module version module_directory; do
    case "$module" in
        '') continue ;;
        vendor/*) printf '%s\n' "${module#vendor/}" >> "$work/vendor-packages" ;;
        *)
            if [ -z "$version" ] || [ -z "$module_directory" ]; then
                exit 1
            fi
            copy_notices "$module_directory" "$destination/modules/$module"
            printf -- '- `%s@%s`\n' "$module" "$version" >> "$destination/SOURCE.md"
            ;;
    esac
done < "$work/unique"

if [ -s "$work/vendor-packages" ]; then
    awk '
        FILENAME == ARGV[1] { package_used[$0] = 1; next }
        /^# / { module = $2; version = $3; next }
        $0 in package_used {
            printf "%s|%s\n", module, version
            delete package_used[$0]
        }
        END { for (package in package_used) exit 1 }
    ' "$work/vendor-packages" "$go_root/src/vendor/modules.txt" > "$work/vendor-modules"
    LC_ALL=C sort -u "$work/vendor-modules" > "$work/vendor-unique"
    printf '\n## Go standard library modules\n\n' >> "$destination/SOURCE.md"
    while IFS='|' read -r module version; do
        if [ -z "$module" ] || [ -z "$version" ]; then
            exit 1
        fi
        copy_notices "$go_root/src/vendor/$module" "$destination/standard-library/modules/$module"
        printf -- '- `%s@%s`\n' "$module" "$version" >> "$destination/SOURCE.md"
    done < "$work/vendor-unique"
fi
