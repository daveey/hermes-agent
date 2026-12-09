#!/usr/bin/env bash
# Job-local apt routing: do not rewrite the runner image's source configuration.
set -euo pipefail

source_root=${1:-/etc/apt}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# apt's unprivileged _apt downloader must be able to traverse this directory.
chmod 755 "$work"
mkdir "$work/sources.list.d"

copy_source() {
  # Preserve suites, components, Signed-By and unrelated repositories. Both
  # cloud mirrors stalled on the Rust lane; use Ubuntu's signed archive instead.
  # Blacksmith images also hide the same cloud hosts behind a mirror+file URI.
  # Replace only that known Ubuntu list; never mutate the runner's mirror file.
  sed -E \
    -e 's@mirror\+file:/etc/apt/blacksmith-ubuntu-mirrors\.txt([[:space:]]|$)@https://archive.ubuntu.com/ubuntu\1@g' \
    -e 's@https?://([a-z0-9-]+\.)?ec2\.archive\.ubuntu\.com(/|[[:space:]]|$)@https://archive.ubuntu.com\2@g' \
    -e 's@https?://azure\.archive\.ubuntu\.com(/|[[:space:]]|$)@https://archive.ubuntu.com\1@g' \
    "$1" > "$2"
}

if [[ -f "$source_root/sources.list" ]]; then
  copy_source "$source_root/sources.list" "$work/sources.list"
else
  touch "$work/sources.list"
fi
for source in "$source_root"/sources.list.d/*.list "$source_root"/sources.list.d/*.sources; do
  [[ -f "$source" ]] || continue
  copy_source "$source" "$work/sources.list.d/$(basename "$source")"
done

apt_options=(
  -o "Dir::Etc::sourcelist=$work/sources.list"
  -o "Dir::Etc::sourceparts=$work/sources.list.d"
  -o Acquire::Retries=2
  -o Acquire::http::Timeout=20
  -o Acquire::https::Timeout=20
  -o APT::Update::Error-Mode=any
)
# Per-connection timeouts do not bound a sequence of slow downloads. Bound each
# whole command too. A cold Ubuntu index refresh can exceed two minutes while
# still making progress; allow four, leaving eighteen minutes for cargo.
sudo timeout --kill-after=10s 240s apt-get "${apt_options[@]}" update
sudo timeout --kill-after=10s 420s apt-get "${apt_options[@]}" install --no-install-recommends -y \
  libwebkit2gtk-4.1-dev \
  libappindicator3-dev \
  librsvg2-dev \
  libxdo-dev \
  libssl-dev \
  patchelf
