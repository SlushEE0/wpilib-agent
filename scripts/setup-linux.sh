#!/usr/bin/env bash
# Prepare a Linux x86_64 checkout of WPILib Agent for the 2027 alpha desktop profile.
#
# Installs only this Agent (user-local, no administrator access): reuses or caches a
# working JDK 25 and uv under the platform user data directory, then syncs the
# project environment from the lock file. Re-running is safe and reuses valid tools.
set -euo pipefail
unset CDPATH

ROOT="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
if [[ "${XDG_DATA_HOME:-}" = /* ]]; then
  DATA_DIR="${XDG_DATA_HOME}/wpilib-agent"
else
  DATA_DIR="$HOME/.local/share/wpilib-agent"
fi
TOOLS_DIR="$DATA_DIR/tools"
STAGING_DIR=""
MARKER_TMP=""
STAGE="prerequisites"

UV_VERSION="0.13.10"
UV_SHA256="bf65ac1a0af10f92c522d91ac096c7c0a39657647b155577e7836c2cbbb4526c"
UV_URL="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz"
UV_HOME="$TOOLS_DIR/uv-${UV_VERSION}"

JDK_VERSION="25.0.5.1+2"
JDK_NAME="jdk-25.0.5.1+2"
JDK_SHA256="760f91b22c3efc9bd1b64ff950598231be82928cc807e30691a0e7a2995a62c0"
JDK_URL="https://github.com/adoptium/temurin25-binaries/releases/download/jdk-25.0.5.1%2B2/OpenJDK25U-jdk_x64_linux_hotspot_25.0.5.1_2.tar.gz"
JDK_HOME_DIR="$TOOLS_DIR/$JDK_NAME"

MARKER="$ROOT/.venv/wpilib-agent-java-home"

die() {
  printf 'wpilib-agent setup failed [%s]: %s\n' "$STAGE" "$*" >&2
  exit 1
}

cleanup() {
  if [ -n "$MARKER_TMP" ]; then
    rm -f -- "$MARKER_TMP" || true
  fi
  if [ -n "$STAGING_DIR" ] && [ -d "$STAGING_DIR" ]; then
    rm -rf -- "$STAGING_DIR" || true
  fi
}

on_error() {
  local status=$?
  die "command failed (exit status $status)"
}

trap on_error ERR
trap cleanup EXIT

canonical_dir() {
  (cd -P -- "$1" && pwd -P)
}

# Absolute path for a command found through a PATH that may contain relative entries.
absolute_path() {
  case "$1" in
    /*) printf '%s\n' "$1" ;;
    *)
      printf '%s/%s\n' "$(cd -P -- "$(dirname -- "$1")" && pwd -P)" "$(basename -- "$1")"
      ;;
  esac
}

# A usable JDK 25 for this Linux x64 host: java and javac run, report major 25, and
# the JVM itself is a native x86_64 Linux build.
is_jdk25() {
  local home="$1" out javac_out dir
  [ -x "$home/bin/java" ] && [ -x "$home/bin/javac" ] || return 1
  out="$("$home/bin/java" -version 2>&1)" || return 1
  printf '%s\n' "$out" | grep -Eq 'version "25[."]' || return 1
  javac_out="$("$home/bin/javac" -version 2>&1)" || return 1
  printf '%s\n' "$javac_out" | grep -Eq '(^|[[:space:]])javac[[:space:]]+25([.]|$)' || return 1
  dir="$(mktemp -d "$DATA_DIR/probe.XXXXXX")" || return 1
  cat >"$dir/Probe.java" <<'JAVA'
public final class Probe {
  public static void main(String[] args) {
    System.out.println(System.getProperty("os.name") + "/" + System.getProperty("os.arch"));
  }
}
JAVA
  if ! "$home/bin/javac" -d "$dir" "$dir/Probe.java" >/dev/null 2>&1; then
    rm -rf -- "$dir" || true
    return 1
  fi
  if ! out="$("$home/bin/java" -cp "$dir" Probe 2>/dev/null)"; then
    rm -rf -- "$dir" || true
    return 1
  fi
  rm -rf -- "$dir" || true
  case "$out" in
    Linux/amd64 | Linux/x86_64) return 0 ;;
    *) return 1 ;;
  esac
}

version_at_least() {
  [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n 1)" = "$1" ]
}

uv_version() {
  local output version
  output="$("$1" --version 2>/dev/null)" || return 1
  version="$(printf '%s\n' "$output" | awk 'NR==1 {print $2}')"
  printf '%s\n' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || return 1
  printf '%s\n' "$version"
}

is_uv() {
  [ -x "$1" ] || return 1
  local version
  version="$(uv_version "$1")" || return 1
  [ -n "$version" ] && version_at_least "0.13.10" "$version"
}

fetch() {
  curl -fsSL --retry 3 --proto '=https' --tlsv1.2 -o "$2" "$1" ||
    die "download failed: $1"
}

verify_sha256() {
  local expected="$1" file="$2"
  printf '%s  %s\n' "$expected" "$file" | sha256sum -c - >/dev/null 2>&1 ||
    die "SHA-256 mismatch for $file"
}

# ---------------------------------------------------------------- prerequisites

for cmd in bash git curl tar sha256sum flock; do
  command -v "$cmd" >/dev/null 2>&1 || die "required command not found: $cmd"
done

case "$(uname -s)/$(uname -m)" in
  Linux/x86_64) ;;
  *) die "unsupported host $(uname -s)/$(uname -m); Linux x86_64 is required" ;;
esac

glibc_version="$(getconf GNU_LIBC_VERSION 2>/dev/null | awk '{print $2}')" || true
[ -n "$glibc_version" ] || die "could not determine glibc version"
version_at_least "2.39" "$glibc_version" ||
  die "glibc $glibc_version is too old; 2.39 or later is required"

mkdir -p -- "$DATA_DIR"
chmod 700 -- "$DATA_DIR"
[ ! -L "$DATA_DIR/setup.lock" ] || die "setup lock must not be a symbolic link: $DATA_DIR/setup.lock"
exec 9>>"$DATA_DIR/setup.lock"
flock -n 9 || die "another setup is running (lock: $DATA_DIR/setup.lock)"

# ------------------------------------------------------------------------ JDK 25

STAGE="java"
JDK_HOME=""
if [ -n "${JAVA_HOME:-}" ]; then
  if is_jdk25 "$JAVA_HOME"; then
    JDK_HOME="$(canonical_dir "$JAVA_HOME")"
    printf 'Using JDK 25 from JAVA_HOME: %s\n' "$JDK_HOME"
  else
    printf 'Ignoring JAVA_HOME (%s): not a working JDK 25.\n' "$JAVA_HOME" >&2
  fi
fi

if [ -z "$JDK_HOME" ]; then
  if [ -L "$JDK_HOME_DIR" ] || [ -e "$JDK_HOME_DIR" ]; then
    is_jdk25 "$JDK_HOME_DIR" ||
      die "cached JDK is not a working JDK 25: $JDK_HOME_DIR (remove it and re-run this script)"
    JDK_HOME="$(canonical_dir "$JDK_HOME_DIR")"
    printf 'Using cached JDK 25: %s\n' "$JDK_HOME"
  else
    mkdir -p -- "$TOOLS_DIR"
    STAGING_DIR="$(mktemp -d "$TOOLS_DIR/staging-jdk.XXXXXX")"
    printf 'Downloading Temurin JDK %s ...\n' "$JDK_VERSION"
    fetch "$JDK_URL" "$STAGING_DIR/jdk.tar.gz"
    verify_sha256 "$JDK_SHA256" "$STAGING_DIR/jdk.tar.gz"
    tar -xzf "$STAGING_DIR/jdk.tar.gz" -C "$STAGING_DIR"
    [ -x "$STAGING_DIR/$JDK_NAME/bin/java" ] ||
      die "downloaded JDK archive does not contain $JDK_NAME/bin/java"
    is_jdk25 "$STAGING_DIR/$JDK_NAME" ||
      die "downloaded JDK at $STAGING_DIR/$JDK_NAME is not a working Linux x64 JDK 25"
    mv -- "$STAGING_DIR/$JDK_NAME" "$JDK_HOME_DIR"
    JDK_HOME="$(canonical_dir "$JDK_HOME_DIR")"
    printf 'Installed JDK 25: %s\n' "$JDK_HOME"
    rm -rf -- "$STAGING_DIR"
    STAGING_DIR=""
  fi
fi

# --------------------------------------------------------------------------- uv

STAGE="uv"
UV_BIN=""
uv_candidate="$(command -v uv || true)"
if [ -n "$uv_candidate" ] && is_uv "$uv_candidate"; then
  UV_BIN="$(absolute_path "$uv_candidate")"
  is_uv "$UV_BIN" || die "could not reuse uv from PATH: $UV_BIN"
  printf 'Using uv from PATH: %s\n' "$UV_BIN"
elif [ -L "$UV_HOME/uv" ] || [ -e "$UV_HOME/uv" ]; then
  is_uv "$UV_HOME/uv" ||
    die "cached uv is not a working uv >= 0.13.10: $UV_HOME/uv (remove it and re-run this script)"
  UV_BIN="$UV_HOME/uv"
  printf 'Using cached uv: %s\n' "$UV_BIN"
else
  mkdir -p -- "$TOOLS_DIR"
  STAGING_DIR="$(mktemp -d "$TOOLS_DIR/staging-uv.XXXXXX")"
  printf 'Downloading uv %s ...\n' "$UV_VERSION"
  fetch "$UV_URL" "$STAGING_DIR/uv.tar.gz"
  verify_sha256 "$UV_SHA256" "$STAGING_DIR/uv.tar.gz"
  tar -xzf "$STAGING_DIR/uv.tar.gz" -C "$STAGING_DIR"
  [ -x "$STAGING_DIR/uv-x86_64-unknown-linux-gnu/uv" ] ||
    die "downloaded uv archive does not contain uv-x86_64-unknown-linux-gnu/uv"
  is_uv "$STAGING_DIR/uv-x86_64-unknown-linux-gnu/uv" ||
    die "downloaded uv does not report version >= 0.13.10"
  mkdir -p -- "$UV_HOME"
  mv -- "$STAGING_DIR/uv-x86_64-unknown-linux-gnu/uv" "$UV_HOME/uv"
  UV_BIN="$UV_HOME/uv"
  printf 'Installed uv: %s\n' "$UV_BIN"
  rm -rf -- "$STAGING_DIR"
  STAGING_DIR=""
fi

# ------------------------------------------------------------------- environment

STAGE="sync"
cd -P -- "$ROOT"
UV_PROJECT_ENVIRONMENT="$ROOT/.venv" JAVA_HOME="$JDK_HOME" "$UV_BIN" sync --locked --python 3.12 --extra runtime2027 ||
  die "uv sync --locked --python 3.12 --extra runtime2027 failed"

[ -x "$ROOT/.venv/bin/wpilib-agent" ] ||
  die "environment sync finished without $ROOT/.venv/bin/wpilib-agent"
"$ROOT/.venv/bin/wpilib-agent" --help >/dev/null 2>&1 ||
  die "installed wpilib-agent command does not start (see $ROOT/.venv/bin/wpilib-agent)"

STAGE="record"
[ ! -d "$MARKER" ] ||
  die "marker path is a directory: $MARKER (remove it and re-run this script)"
marker_tmp="$(mktemp "$ROOT/.venv/.wpilib-agent-java-home.tmp.XXXXXX")" ||
  die "could not create Java home marker temporary file in $ROOT/.venv"
printf '%s\n' "$JDK_HOME" >"$marker_tmp"
mv -T -- "$marker_tmp" "$MARKER" || die "could not publish Java home marker: $MARKER"
MARKER_TMP=""
[ "$(cat -- "$MARKER" 2>/dev/null || true)" = "$JDK_HOME" ] ||
  die "published Java home marker does not match $JDK_HOME: $MARKER"

STAGE="done"
LAUNCHER="$ROOT/scripts/agent-linux.sh"
mcp_json="$("$ROOT/.venv/bin/python" -c '
import json, sys
print(json.dumps({
    "command": "bash",
    "args": [sys.argv[1], "mcp", "--project", "/absolute/path/to/robot", "--allow-execution"],
}))
' "$LAUNCHER")" || die "could not format the MCP configuration"

printf '\nWPILib Agent is set up.\n'
printf '  Java:         %s\n' "$JDK_HOME"
printf '  Launcher:     bash %q\n' "$LAUNCHER"
printf '  Doctor:       bash %q doctor --project /absolute/path/to/robot\n' "$LAUNCHER"
printf '  MCP (stdio):  %s\n' "$mcp_json"
printf '  Verify Team:  bash %q\n' "$ROOT/scripts/verify-template.sh"
printf '\nDiagnostics and logs: %s\n' "$DATA_DIR"
