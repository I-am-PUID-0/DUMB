#!/bin/bash
# Build the Linux mount helpers with the same dependency floors at image
# creation and on a managed Clyde source update. Never edit upstream modules.
set -euo pipefail
component=$1
source_or_tag=$2
shift 2

workspace=$(mktemp -d)
trap 'rm -rf -- "$workspace"' EXIT
export GOWORK=off
case "$component" in
    clyde)
        source_dir=$(cd -- "$source_or_tag" && pwd -P)
        export CGO_ENABLED=1
        ldflags='-s -w'
        ;;
    rclone)
        # Fetch the same release CI resolved, verified through Go's checksum
        # database. The upstream image has already linked its older modules.
        tag=${source_or_tag#v}
        if [[ $tag != latest ]]; then
            [[ $tag =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo 'Invalid rclone release' >&2; exit 2; }
            tag=v$tag
        fi
        module=github.com/rclone/rclone
        version=$(go -C "$workspace" list -m -f '{{.Version}}' "$module@$tag")
        [[ $version =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ && ( $tag == latest || $version == "$tag" ) ]]
        go -C "$workspace" mod download "$module@$version"
        source_dir="$(go env GOMODCACHE)/$module@$version"
        export CGO_ENABLED=0
        ldflags="-s -w -X $module/fs.Version=$version"
        ;;
    *) echo 'Unknown mount helper' >&2; exit 2 ;;
esac

# Go selects the highest required version across workspace modules, so a
# newer upstream requirement wins. The temporary workspace owns go.work.sum.
cat >"$workspace/go.mod" <<'EOF'
module build.invalid/dumb

go 1.26.0

require (
    github.com/klauspost/compress v1.20.3
    golang.org/x/net v0.64.0
    golang.org/x/text v0.44.0
)
EOF
go -C "$workspace" work init "$workspace" "$source_dir"
export GOWORK="$workspace/go.work"
go -C "$source_dir" build -trimpath -buildvcs=false -ldflags="$ldflags" "$@"
