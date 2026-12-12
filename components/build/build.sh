#!/bin/sh
set -eu
cd "$(dirname "$0")"
recipe=$PWD
# shellcheck source=components/build/pins.env
. ./pins.env

usage() {
    printf 'Usage: %s paperclip|hermes baseline|managed|reporting-line IMAGE_TAG\n       %s check IMAGE_TAG\n' "$0" "$0" >&2
    exit 2
}

if [ "${1:-}" = check ]; then
    [ "$#" = 2 ] || usage
    umask 077
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    root=$(cd "$recipe/../.." && pwd)
    for value in CHECK_MISE_VERSION CHECK_MISE_SHA256 CHECK_GALAXY_COMMUNITY_DOCKER_SHA256 CHECK_GALAXY_LIBRARY_INVENTORY_FILTERING_SHA256; do
        eval "[ -n \"\${$value:-}\" ]" || {
            printf 'pins.env does not pin %s; pin it before building the check image\n' "$value" >&2
            exit 1
        }
    done
    for file in mise.toml mise.lock requirements.lock requirements-sandbox.txt requirements-dev.txt requirements.yml package.json package-lock.json qualification/check/campo-check examples/repository/.vale.ini; do
        mkdir -p "$work/context/$(dirname "$file")"
        cp "$root/$file" "$work/context/$file"
    done
    cp -R "$root/examples/repository/.vale" "$work/context/examples/repository/.vale"
    docker buildx build \
        --platform linux/amd64 \
        --target check \
        --build-arg "BASE_IMAGE=$HERMES_BASE_IMAGE" \
        --build-arg "SOURCE_DATE_EPOCH=$SOURCE_DATE_EPOCH" \
        --build-arg "MISE_VERSION=$CHECK_MISE_VERSION" \
        --build-arg "MISE_SHA256=$CHECK_MISE_SHA256" \
        --build-arg "GALAXY_COMMUNITY_DOCKER_SHA256=$CHECK_GALAXY_COMMUNITY_DOCKER_SHA256" \
        --build-arg "GALAXY_LIBRARY_INVENTORY_FILTERING_SHA256=$CHECK_GALAXY_LIBRARY_INVENTORY_FILTERING_SHA256" \
        --provenance=false \
        --output "type=docker,rewrite-timestamp=true,dest=$work/image.tar" \
        --tag "$2" \
        --metadata-file "$work/image.json" \
        --file "$recipe/check.Dockerfile" "$work/context"
    docker load -i "$work/image.tar"
    cat "$work/image.json"
    exit 0
fi

[ "$#" = 3 ] || usage
component=$1
variant=$2
tag=$3
case "$variant" in baseline|managed|reporting-line) ;; *) usage ;; esac

umask 077

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
context=$work/context
mkdir "$context"

checkout() {
    git init -q "$1"
    git -C "$1" fetch -q --depth=1 "$2" "$3"
    git -C "$1" checkout -q --detach "$3"
}

# Export only the files covered by the reviewed, release-specific overlay.
overlay() {
    source_dir=$1
    patch_file=$2
    git -C "$source_dir" apply "$component_dir/$patch_file"
    git -C "$source_dir" apply --numstat "$component_dir/$patch_file" |
        cut -f3 |
        while IFS= read -r file; do
            destination=$context/${file#server/src/}
            case "$file" in
                server/src/*) destination=$context/server/${file#server/src/} ;;
            esac
            mkdir -p "$(dirname "$destination")"
            cp "$source_dir/$file" "$destination"
        done
}

root=$(cd "$recipe/../.." && pwd)
case "$component" in
    paperclip)
        component_dir=$root/components/orchestration/paperclip/image
        base=$PAPERCLIP_BASE_IMAGE
        dockerfile=$component_dir/paperclip.Dockerfile
        target=paperclip
        checkout "$work/source" "$PAPERCLIP_SOURCE" "$PAPERCLIP_BASE_REVISION"
        overlay "$work/source" paperclip-readiness.patch
        overlay "$work/source" paperclip-hermes-cache-reads.patch
        overlay "$work/source" paperclip-hermes-served-model.patch
        overlay "$work/source" paperclip-hermes-cache-writes.patch
        overlay "$work/source" paperclip-self-blocked-no-rewake.patch
        case "$variant" in
            managed|reporting-line)
                dockerfile=$component_dir/paperclip-managed.Dockerfile
                overlay "$work/source" paperclip-managed-profile.patch
                overlay "$work/source" paperclip-forgejo-access.patch
                overlay "$work/source" paperclip-unblock-notification.patch
                if [ "$variant" = reporting-line ]; then
                    target=reporting-line
                    overlay "$work/source" paperclip-reporting-line.patch
                    overlay "$work/source" paperclip-workspace-handoff.patch
                fi
                ;;
        esac
        ;;
    hermes)
        [ "$variant" != reporting-line ] || usage
        component_dir=$root/components/agent-runtime/hermes/image
        base=$HERMES_BASE_IMAGE
        dockerfile=$component_dir/hermes.Dockerfile
        target=standing
        checkout "$work/source" "$HERMES_SOURCE" "$HERMES_BASE_REVISION"
        checkout "$work/adapter" "$HERMES_ADAPTER_SOURCE" "$HERMES_ADAPTER_REVISION"
        cp -R "$work/adapter/zulip" "$work/adapter/LICENSE" "$context/"
        overlay "$work/source" hermes-readiness.patch
        overlay "$work/source" hermes-served-runtime.patch
        overlay "$work/source" hermes-cache-tokens.patch
        overlay "$work/source" hermes-run-cost.patch
        if [ "$variant" = managed ]; then
            target=managed
            overlay "$work/source" hermes-managed-profile.patch
        fi
        ;;
    *) usage ;;
esac

# COPY preserves the staged modes. Normalize only the public inputs in the
# private context to match the modes used to record the image digests.
find "$context" -type d -exec chmod 0775 {} +
find "$context" -type f -exec chmod g+rwX,o+rX {} +

if [ "$component" = hermes ]; then
    (
        # Git generates its own mix of regular and read-only files for this
        # vendored repository. Keep their recorded creation modes.
        umask 002
        git init -q --bare "$context/hermes-otel.git"
        git -C "$context/hermes-otel.git" fetch -q --depth=1 --no-tags "$HERMES_OTEL_SOURCE" "$HERMES_OTEL_REVISION"
        git -C "$context/hermes-otel.git" tag "$HERMES_OTEL_TAG" "$HERMES_OTEL_REVISION"
        git -C "$context/hermes-otel.git" update-ref refs/heads/main "$HERMES_OTEL_REVISION"
        git -C "$context/hermes-otel.git" symbolic-ref HEAD refs/heads/main
        rm "$context/hermes-otel.git/FETCH_HEAD"
    )
fi

docker buildx build \
    --platform linux/amd64 \
    --target "$target" \
    --build-arg "BASE_IMAGE=$base" \
    --build-arg "SOURCE_DATE_EPOCH=$SOURCE_DATE_EPOCH" \
    --build-arg "CLAUDE_CODE_URL=$CLAUDE_CODE_URL" \
    --build-arg "CLAUDE_CODE_SHA256=$CLAUDE_CODE_SHA256" \
    --build-arg "CLAUDE_PLUGIN_ARCHIVE=$CLAUDE_PLUGIN_ARCHIVE" \
    --build-arg "CLAUDE_PLUGIN_SHA256=$CLAUDE_PLUGIN_SHA256" \
    --build-arg "CLAUDE_PLUGIN_REVISION=$CLAUDE_PLUGIN_REVISION" \
    --provenance=false \
    --output "type=docker,rewrite-timestamp=true,dest=$work/image.tar" \
    --tag "$tag" \
    --metadata-file "$work/image.json" \
    --file "$dockerfile" "$context"
docker load -i "$work/image.tar"
cat "$work/image.json"
