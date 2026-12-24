#!/usr/bin/env bash
# Build the Debian/Ubuntu binary package.
#
# Run this on an amd64 Debian-family system with gcc, gettext, make,
# python3-build, python3-installer, python3-setuptools, python3-wheel and
# dpkg-dev installed.  The GitHub release workflow runs it in Ubuntu 24.04.
set -euo pipefail
export LC_ALL=C

repo_root=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)
output_dir=${1:-"$repo_root/dist/packages"}

version=$(python3 "$repo_root/packaging/common/release_version.py")
arch=$(dpkg --print-architecture)
if [[ $arch != amd64 ]]; then
  echo "error: building the Debian package requires amd64 (detected $arch)" >&2
  exit 1
fi

build_root=$(mktemp -d "${TMPDIR:-/tmp}/ppm-deb.XXXXXX")
cleanup() {
  rm -rf -- "$build_root"
}
trap cleanup EXIT INT TERM

# Force a fresh relay and catalogs without clearing other platforms' outputs.
make -C "$repo_root" -B WERROR=1 all

# Setuptools can reuse obsolete modules from build/lib. Build from the current
# package sources in isolation and only consider wheels created by this run.
wheel_root=$build_root/wheel
mkdir -p "$wheel_root/src"
install -m644 "$repo_root"/{pyproject.toml,README.md,LICENSE} "$wheel_root/"
cp -R "$repo_root/src/panasonic_posture" "$wheel_root/src/"
(
  cd "$wheel_root"
  build_args=(--wheel)
  if [[ ${PPM_BUILD_NO_ISOLATION:-0} == 1 ]]; then
    build_args+=(--no-isolation)
  fi
  python3 -m build "${build_args[@]}"
)

wheels=("$wheel_root"/dist/panasonic_posture_manager-"$version"-*.whl)
if [[ ${#wheels[@]} -ne 1 || ! -f ${wheels[0]} ]]; then
  echo "error: expected exactly one wheel for $version in $wheel_root/dist/" >&2
  exit 1
fi

stage=$build_root/root
bash "$repo_root/packaging/linux/scripts/stage-install-tree.sh" "$stage" "${wheels[0]}"

docdir=$stage/usr/share/doc/panasonic-posture-manager
install -d "$docdir"
install -Dm644 "$repo_root/packaging/linux/deb/copyright" "$docdir/copyright"

cat >"$build_root/changelog.Debian" <<EOF
panasonic-posture-manager (${version}-1) unstable; urgency=medium

  * Automated package build for upstream release ${version}.

 -- adogecheems <adogecheems@outlook.com>  $(date -R)
EOF
gzip -9n -c "$build_root/changelog.Debian" >"$docdir/changelog.Debian.gz"

mkdir -p "$stage/DEBIAN"
installed_size=$(du -sk "$stage" | cut -f1)
sed \
  -e "s/@VERSION@/${version}/g" \
  -e "s/@ARCH@/${arch}/g" \
  -e "s/@INSTALLED_SIZE@/${installed_size}/g" \
  "$repo_root/packaging/linux/deb/control.in" >"$stage/DEBIAN/control"

for script in postinst prerm postrm; do
  install -Dm755 "$repo_root/packaging/linux/deb/$script" "$stage/DEBIAN/$script"
done

(
  cd "$stage"
  find usr -type f -print0 | sort -z | xargs -0 -r md5sum >DEBIAN/md5sums
)

mkdir -p "$output_dir"
output_dir=$(CDPATH='' cd -- "$output_dir" && pwd)
package=$output_dir/panasonic-posture-manager_${version}-1_${arch}.deb
dpkg-deb --build --root-owner-group "$stage" "$package" >/dev/null
dpkg-deb --info "$package" >/dev/null
dpkg-deb --contents "$package" >/dev/null
printf '%s\n' "$package"
