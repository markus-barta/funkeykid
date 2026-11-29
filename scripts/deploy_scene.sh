#!/usr/bin/env bash
# Put the Pixoo scene of a released funkeykid image on the display host (FUNK-102). Runs ON hsb1:
#
#   ssh mba@hsb1.lan 'bash -s' -- ghcr.io/markus-barta/funkeykid@sha256:<digest> <sha256 of scene/funkeykid.js> \
#     < scripts/deploy_scene.sh
#
# The scene comes out of exactly that image (nothing of it is run) and must have exactly that checksum: take it at
# the release's tag (shasum -a 256 scene/funkeykid.js). The directory is mounted read-only into pixdcon2-edge and
# NOT into funkeykid: the web app must never be able to write code another container runs. pixdcon2-edge notices
# the new file by itself. The file that was there is kept in backup/.
set -euo pipefail

fail() { echo "deploy_scene: $1" >&2; exit "${2:-1}"; }

main() {
  local image=${1:-} want=${2:-} dir=${3:-/home/mba/docker/mounts/funkeykid-scene} have
  [[ $image =~ ^ghcr\.io/markus-barta/funkeykid@sha256:[0-9a-f]{64}$ ]] || fail "the image must be ghcr.io/markus-barta/funkeykid@sha256:<digest>" 2
  [[ $want =~ ^[0-9a-f]{64}$ ]] || fail "the second argument is the sha256 of scene/funkeykid.js at the release's tag" 2
  [[ $dir == /* ]] || fail "the directory must be absolute" 2
  case "$dir/" in
    */mounts/funkeykid/*) fail "$dir is inside funkeykid's writable data" 2 ;;
  esac

  mkdir -p "$dir"
  [ ! -L "$dir" ] && [ "$(cd "$dir" && pwd -P)" = "$dir" ] || fail "$dir is or goes through a symlink"
  [ -O "$dir" ] || fail "$dir is not owned by this user"
  [ ! -L "$dir/.lock" ] && { [ ! -e "$dir/.lock" ] || [ -f "$dir/.lock" ]; } || fail "$dir/.lock is not a regular file"
  exec 9>> "$dir/.lock"                     # append: never truncates anything
  flock -w 60 9 || fail "another deployment holds $dir/.lock"
  for have in images backup; do             # images/ is the mountpoint of funkeykid's pictures
    [ ! -L "$dir/$have" ] || fail "$dir/$have is a symlink"
    mkdir -p "$dir/$have"
  done
  if [ -e "$dir/funkeykid.js" ] || [ -L "$dir/funkeykid.js" ]; then
    [ -f "$dir/funkeykid.js" ] && [ ! -L "$dir/funkeykid.js" ] || fail "$dir/funkeykid.js is not a regular file"
  fi

  new=$(mktemp "$dir/.funkeykid.XXXXXXXX")
  container="funkeykid-scene-$$-$RANDOM"
  trap 'rm -f "$new"; docker rm -f "$container" >/dev/null 2>&1 || true' EXIT
  docker create --name "$container" "$image" true >/dev/null
  docker cp -q "$container:/app/scene/funkeykid.js" "$new"
  [ -f "$new" ] && [ ! -L "$new" ] || fail "the image has no scene file"
  have=$(sha256sum "$new" | cut -c1-64)
  [ "$have" = "$want" ] || fail "the image's scene is $have, not $want"
  chmod 0644 "$new"

  if [ -f "$dir/funkeykid.js" ]; then
    if cmp -s "$new" "$dir/funkeykid.js"; then
      echo "unchanged: $have"
      return 0
    fi
    # time and checksum: never overwrites another backup
    have=$(sha256sum "$dir/funkeykid.js" | cut -c1-12)
    cp -p "$dir/funkeykid.js" "$dir/backup/funkeykid.$(date -u +%Y%m%dT%H%M%SZ).$have.bak"
  fi
  mv -f "$new" "$dir/funkeykid.js"          # one rename: the watcher never reads half a file
  echo "deployed: $want"
}

main "$@"                                   # last line: a cut-off upload runs nothing
