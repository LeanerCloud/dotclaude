#!/usr/bin/env bash
# Create a standard work dir under $WORK_ROOT (default ~/work) with a .work-meta file and print its path.
# Layout:
#   build/<repo>/<slug>              build trees (cmake/ninja/make output)
#   prefixes/<lane>/<name>           app/emulator prefixes (for example Darling prefix + dprefix)
#   downloads/<app>/<version>        installers and archives, with their source URL
#   scratch/<lane>/<YYYYMMDD>-<topic> experiments, probes, run output, logs
#   archive/<YYYYMMDD>/<name>        inactive dirs kept on purpose (created by hand)
# Usage:
#   work-dir.sh build     <repo> <slug>            [purpose]
#   work-dir.sh prefix    <lane> <name>            [purpose]
#   work-dir.sh download  <app>  <version> <url>   [purpose]
#   work-dir.sh scratch   <lane> <topic>           [purpose]
# Env: WORK_LANE (lane for build/download; default "manual"), WORK_REGENERABLE=yes|no (default yes; no for prefixes).
set -euo pipefail
export LC_ALL=C

root=${WORK_ROOT:-$HOME/work}
die() { echo "work-dir.sh: $*" >&2; exit 2; }
seg() { [[ ${#1} -le 255 && $1 =~ ^[A-Za-z0-9._+][A-Za-z0-9._+-]*$ && $1 != . && $1 != .. ]] || die "bad path segment: '$1'"; }
oneline() { [[ $1 != *$'\n'* && $1 != *$'\r'* ]] || die "value contains a newline: '$1'"; }

now=$(date -Iseconds) || die "date failed"
day=$(date +%Y%m%d) || die "date failed"

kind=${1:-}; shift || true
regen=${WORK_REGENERABLE:-yes}
source_url=""
case $kind in
  build)    [ $# -ge 2 ] || die "build <repo> <slug>"; seg "$1"; seg "$2"; dir=$root/build/$1/$2; lane=${WORK_LANE:-manual}; shift 2 ;;
  prefix)   [ $# -ge 2 ] || die "prefix <lane> <name>"; seg "$1"; seg "$2"; dir=$root/prefixes/$1/$2; lane=$1; regen=${WORK_REGENERABLE:-no}; shift 2 ;;
  download) [ $# -ge 3 ] || die "download <app> <version> <url>"; seg "$1"; seg "$2"; [ -n "$3" ] || die "empty url"
            dir=$root/downloads/$1/$2; lane=${WORK_LANE:-manual}; source_url=$3; shift 3 ;;
  scratch)  [ $# -ge 2 ] || die "scratch <lane> <topic>"; seg "$1"; seg "$2"; dir=$root/scratch/$1/$day-$2; lane=$1; shift 2 ;;
  *) die "kind must be build, prefix, download or scratch" ;;
esac
[[ $regen == yes || $regen == no ]] || die "WORK_REGENERABLE must be yes or no"
purpose=${*:-unspecified}
for v in "$lane" "$purpose" "$source_url"; do oneline "$v"; done

[ -e "$dir" ] && [ ! -d "$dir" ] && die "exists and is not a directory: $dir"
mkdir -p "$dir" || die "mkdir failed: $dir"
meta=$dir/.work-meta
[ -L "$meta" ] && die "refusing symlinked meta file: $meta"
# noclobber opens with O_EXCL, so an existing meta is kept and a racing writer can't be followed through.
( set -C
  {
    echo "lane: $lane"
    echo "kind: $kind"
    echo "purpose: $purpose"
    echo "created: $now"
    echo "regenerable: $regen"
    [ -z "$source_url" ] || echo "source: $source_url"
  } >"$meta" ) 2>/dev/null || { [ -f "$meta" ] && [ ! -L "$meta" ] && grep -q '^created: ' "$meta"; } || die "could not write $meta"
echo "$dir"
