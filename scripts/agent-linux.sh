#!/usr/bin/env bash
# Foreground launcher: runs the checkout's wpilib-agent with the JDK selected by
# scripts/setup-linux.sh. Emits nothing on success and keeps the CLI's exit status.
set -euo pipefail
unset CDPATH

ROOT="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
MARKER="$ROOT/.venv/wpilib-agent-java-home"

fail() {
  printf 'wpilib-agent launcher: %s\nRun: bash %q\n' "$*" "$ROOT/scripts/setup-linux.sh" >&2
  exit 1
}

[ -f "$MARKER" ] || fail "no recorded Java home at $MARKER"
[ -x "$ROOT/.venv/bin/wpilib-agent" ] || fail "missing $ROOT/.venv/bin/wpilib-agent"

JDK_PATH=""
IFS= read -r JDK_PATH <"$MARKER" || true
JDK_PATH="${JDK_PATH%$'\r'}"
[ -n "$JDK_PATH" ] || fail "empty Java home in $MARKER"
[ -x "$JDK_PATH/bin/java" ] && [ -x "$JDK_PATH/bin/javac" ] ||
  fail "recorded Java home is not a usable JDK: $JDK_PATH"

export JAVA_HOME="$JDK_PATH"
export PATH="$JAVA_HOME/bin:$PATH"
exec "$ROOT/.venv/bin/wpilib-agent" "$@"
