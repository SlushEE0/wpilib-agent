#!/usr/bin/env bash
# Verify the pinned Team template in an owned Linux desktop runtime.
#
# The script creates a disposable clone, applies only the packaged Optix 2027
# integration, and runs the Agent's fixed build/test/desktop/replay commands.
# Every CLI response, diagnostic, and reviewed artifact is retained under the
# verification directory for owner inspection.
set -euo pipefail

readonly AGENT_ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
readonly LAUNCHER="$AGENT_ROOT/scripts/agent-linux.sh"
readonly PYTHON="$AGENT_ROOT/.venv/bin/python"
readonly TEMPLATE_URL="https://github.com/Team-Optix-3749/Robot-Code-Template.git"
readonly TEMPLATE_BRANCH="2026-revamp"
readonly TEMPLATE_SHA="1e35c174c73c8fb71595c1b8a2e82b4883fb12e8"
readonly INTEGRATION="$AGENT_ROOT/wpilib_agent/integration/optix2027"
readonly BRIDGE_SOURCE="$INTEGRATION/AgentSimBridge.java"
readonly PATCH_SOURCE="$INTEGRATION/template-hooks.patch"
readonly SCENARIO_SOURCE="$INTEGRATION/forward-release.json"
readonly SCENARIO_NAME="forward-release.json"
readonly BRIDGE_TARGET="src/main/java/frc/robot/simagent/AgentSimBridge.java"

stage="initialization"
root=""
clone=""
scenario=""
original_log=""
replay_log=""
scenario_sha=""
same_log_sha=""

fail() {
  local code="$1"
  shift
  printf 'FAIL stage=%s code=%s %s\n' "$stage" "$code" "$*" >&2
  if [[ -n "$root" ]]; then
    printf 'Diagnostics retained: %s\n' "$root" >&2
  fi
  exit 1
}

# Read one dotted JSON path. Strings are printed verbatim; other JSON values
# are printed as compact JSON so Bash comparisons see the real value.
json_get() {
  "$PYTHON" - "$@" <<'PY'
import json
import sys

path, expression = sys.argv[1:3]
with open(path, encoding="utf-8") as stream:
    value = json.load(stream)
for part in expression.split("."):
    value = value[int(part)] if isinstance(value, list) else value[part]
if isinstance(value, str):
    sys.stdout.write(value + "\n")
else:
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
PY
}

# Read one dotted JSON path only if the document is complete and the path exists.
json_optional() {
  "$PYTHON" - "$@" <<'PY'
import json
import sys

path, expression = sys.argv[1:3]
try:
    with open(path, encoding="utf-8") as stream:
        value = json.load(stream)
    for part in expression.split("."):
        value = value[int(part)] if isinstance(value, list) else value[part]
except (OSError, ValueError, KeyError, IndexError, TypeError):
    raise SystemExit(1)
if isinstance(value, str):
    sys.stdout.write(value + "\n")
else:
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
PY
}

json_test() {
  "$PYTHON" - "$@" <<'PY'
import json
import sys

path, expression = sys.argv[1:3]
with open(path, encoding="utf-8") as stream:
    value = json.load(stream)
for part in expression.split("."):
    value = value[int(part)] if isinstance(value, list) else value[part]
raise SystemExit(0 if value else 1)
PY
}

# SHA-256 of one regular file through the requirement-checked utility.
sha256() {
  local digest
  digest="$(sha256sum -- "$1")" || return 1
  printf '%s\n' "${digest%% *}"
}

# Find the artifact run ID in a job response, including a failed CLI envelope
#whose details carry the run that produced the diagnostics. Experiments name
# their artifact run experiment_id instead of run_id.
run_id_of() {
  "$PYTHON" - "$1" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as stream:
        document = json.load(stream)
except (OSError, ValueError):
    raise SystemExit(1)
for section in (document.get("result"), (document.get("error") or {}).get("details")):
    if not isinstance(section, dict):
        continue
    for key in ("run_id", "experiment_id"):
        value = section.get(key)
        if isinstance(value, str) and value:
            print(value)
            break
    else:
        continue
    break
else:
    raise SystemExit(1)
PY
}

# Run one execution command and retain its exact JSON response, exit status, and
# artifacts. Evidence retention happens before any failure exit, including a
# failed suite whose CLI envelope omits the run ID.
job_command() {
  local output="$1" label="$2" kind="$3" suite="${4:-}"
  shift 4
  local status=0
  bash "$LAUNCHER" "$@" >"$output" 2>"$output.stderr" || status=$?
  printf '%s\n' "$status" >"$output.status"
  local run_id="" retained="" retention_error=""
  run_id="$(run_id_of "$output" 2>/dev/null)" || run_id=""
  if [[ -n "$run_id" ]]; then
    retained="$(retain_cli_run "$run_id" "$clone" "$root/artifact-runs/$label" 2>/dev/null)" \
      || retention_error="could not retain $label run $run_id"
  elif ! retained="$(retain_latest_run "$clone" "$root/artifact-runs/$label" "$kind" "$suite" 2>/dev/null)"; then
    retention_error="could not retain any $label run"
  fi
  if [[ -n "$retention_error" ]]; then
    if (( status != 0 )); then
      fail "CLI_EXIT_$status" "command=$* output=$output; $retention_error"
    fi
    fail ARTIFACT_RETENTION "$retention_error; see $output"
  fi
  [[ -n "$retained" && -d "$retained" ]] \
    || fail ARTIFACT_RETENTION "$label evidence is not a directory: $retained"
  printf '%s\n' "$retained" >"$output.run_dir"
  if [[ "$kind" == "experiment" || "$kind" == "simulation" ]]; then
    # An experiment owns a separately persisted simulation run. Its session ID
    # is the simulation run ID, so retain that run directly instead of guessing
    # from a potentially stale directory listing.
    local session_id="" sim_run="" sim_error=""
    session_id="$(json_optional "$output" result.session_id)" || session_id=""
    [[ -n "$session_id" ]] || session_id="$(json_optional "$output" error.details.session_id 2>/dev/null)" || session_id=""
    if [[ -n "$session_id" ]]; then
      sim_run="$(retain_cli_run "$session_id" "$clone" "$root/artifact-runs/simulation" 2>/dev/null)" \
        || sim_error="could not retain simulator console run $session_id"
    elif ! sim_run="$(retain_latest_run "$clone" "$root/artifact-runs/simulation" simulation 2>/dev/null)"; then
      sim_error="could not retain simulator console evidence"
    fi
    if [[ -n "$sim_error" ]]; then
      if (( status != 0 )); then
        fail "CLI_EXIT_$status" "command=$* output=$output; $sim_error"
      fi
      fail ARTIFACT_RETENTION "$sim_error; see $output"
    fi
    [[ -n "$sim_run" && -d "$sim_run" ]] \
      || fail ARTIFACT_RETENTION "simulator evidence is not a directory: $sim_run"
    printf '%s\n' "$sim_run" >"$output.simulation_dir"
  fi
  if (( status != 0 )); then
    fail "CLI_EXIT_$status" "command=$* output=$output"
  fi
}

# Require a successful CLI envelope after evidence retention. This is separate
# from the job exit status so a failed suite's reports remain reviewable.
require_cli_ok() {
  local response="$1"
  json_test "$response" ok || fail CLI_CONTRACT "command response is not ok=true: $response"
}

# doctor and inspect print bare result documents rather than {"ok": ...}.
agent_plain() {
  local output="$1"
  shift
  local status=0
  bash "$LAUNCHER" "$@" >"$output" 2>"$output.stderr" || status=$?
  if (( status != 0 )); then
    fail "CLI_EXIT_$status" "command=$* output=$output"
  fi
  "$PYTHON" - "$output" <<'PY' || fail CLI_CONTRACT "command did not return a JSON object"
import json
import sys
with open(sys.argv[1], encoding="utf-8") as stream:
    value = json.load(stream)
if not isinstance(value, dict):
    raise SystemExit(1)
PY
}

# Copy the newest artifact-store run of a kind (and optional suite) for the
# project. This is the only way to retain evidence for a failed CLI envelope,
# which omits the run ID. Run kinds are stored at the manifest top level for
# simulation and experiment runs, and in metadata for build and test runs.
retain_latest_run() {
  local project="$1" destination="$2" kind="$3" suite="${4:-}"
  "$PYTHON" - "$project" "$destination" "$kind" "$suite" <<'PY'
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

import platformdirs

project, destination, kind, suite = sys.argv[1:5]
root = str(Path(project).resolve())
key = hashlib.sha256(os.fsencode(root)).hexdigest()
runs = Path(platformdirs.user_data_path("wpilib-agent")) / "workspaces" / key / "runs"
candidates = []
for path in runs.iterdir() if runs.is_dir() else ():
    manifest = path / "run_manifest.json"
    try:
        value = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        continue
    metadata = value.get("metadata") or {}
    run_kind = value.get("kind") or metadata.get("kind")
    if run_kind != kind:
        continue
    if suite and metadata.get("suite") != suite:
        continue
    candidates.append((value.get("created_at", ""), value.get("finished_at") or "", path.name))
if not candidates:
    raise SystemExit(1)
_, _, run_id = max(candidates)
target = Path(destination) / run_id
target.parent.mkdir(parents=True, exist_ok=True)
shutil.copytree(runs / run_id, target, dirs_exist_ok=True)
print(target)
PY
}

# JUnit completion alone is insufficient: each suite must execute at least one
# test, report zero failures and errors, and its reported artifacts must exist in
# the retained run tree.
require_nonzero_tests() {
  local response="$1" suite="$2"
  json_test "$response" ok || fail TEST_ASSERTION "$suite failed: $response"
  json_test "$response" result.report_complete || fail TEST_CONTRACT "$suite report_complete is false"
  json_test "$response" result.report_paths || fail TEST_CONTRACT "$suite has no JUnit artifacts"
  local tests skipped failures errors
  tests="$(json_get "$response" result.tests)"
  [[ "$tests" =~ ^[0-9]+$ ]] || fail TEST_CONTRACT "$suite tests is not an integer"
  (( tests > 0 )) || fail TEST_EMPTY "$suite tests == 0 even though report_complete=true"
  failures="$(json_get "$response" result.failures)"
  errors="$(json_get "$response" result.errors)"
  [[ "$failures" =~ ^[0-9]+$ ]] || fail TEST_CONTRACT "$suite failures is not an integer"
  [[ "$errors" =~ ^[0-9]+$ ]] || fail TEST_CONTRACT "$suite errors is not an integer"
  (( failures == 0 && errors == 0 )) \
    || fail TEST_ASSERTION "$suite reports $failures failures and $errors errors"
  skipped="$(json_get "$response" result.skipped)"
  [[ "$skipped" =~ ^[0-9]+$ ]] || fail TEST_CONTRACT "$suite skipped is not an integer"
  (( tests > skipped )) || fail TEST_SKIPPED "$suite executed 0 tests ($tests total, $skipped skipped)"
  local retained
  retained="$(<"$response.run_dir")"
  [[ -n "$retained" && -d "$retained" ]] || fail TEST_EVIDENCE "$suite retained run is missing"
  "$PYTHON" - "$response" "$retained" <<'PY' \
    || fail TEST_EVIDENCE "$suite report artifacts are missing from the retained run"
import json
import sys
from pathlib import Path

response, retained = sys.argv[1:3]
root = Path(retained).resolve()
with open(response, encoding="utf-8") as stream:
    document = json.load(stream)
paths = (document.get("result") or {}).get("report_paths") or []
if not paths:
    raise SystemExit(1)
for item in paths:
    if not isinstance(item, str) or not item:
        raise SystemExit(1)
    candidate = (root / item).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        raise SystemExit(1)
PY
}


# Validate the complete retained run tree, including every manifest reference.
require_retained_run() {
  local response="$1" suffix="${2:-}" label="$3"
  local retained
  if [[ -n "$suffix" ]]; then
    retained="$(<"$response.$suffix")"
  else
    retained="$(<"$response.run_dir")"
  fi
  [[ -n "$retained" && -d "$retained" ]] || fail REVIEW_EVIDENCE "$label retained run is missing"
  require_review_evidence "$retained" no
}

# Copy the complete run tree so every path referenced by run_manifest.json
# remains resolvable from the review directory. Do not retain transient locks
# or symlinks.
retain_run() {
  local source_dir="$1" destination="$2"
  "$PYTHON" - "$source_dir" "$destination" <<'PY' || fail REVIEW_EVIDENCE "could not retain review evidence from $source_dir"
import shutil
import sys
from pathlib import Path

source = Path(sys.argv[1]).resolve()
destination = Path(sys.argv[2])
if not source.is_dir():
    raise SystemExit(1)
destination.mkdir(parents=True, exist_ok=True)

def ignore(directory, names):
    return [name for name in names if name.startswith(".") or (Path(directory) / name).is_symlink()]

shutil.copytree(source, destination, dirs_exist_ok=True, ignore=ignore)
PY
}

# Fail if the retained manifest references evidence that did not make it into
# the self-contained review copy. Experiment result bytes must match its digest.
require_review_evidence() {
  local destination="$1" expect_experiment="$2"
  "$PYTHON" - "$destination" "$expect_experiment" <<'PY' || fail REVIEW_EVIDENCE "review directory $destination is missing referenced evidence"
import hashlib
import json
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
expect_experiment = sys.argv[2] == "yes"
manifest = root / "run_manifest.json"
if not manifest.is_file():
    print("run_manifest.json is missing", file=sys.stderr)
    raise SystemExit(1)
try:
    value = json.loads(manifest.read_text(encoding="utf-8"))
except ValueError as error:
    print(f"run_manifest.json is unreadable: {error}", file=sys.stderr)
    raise SystemExit(1)
metadata = value.get("metadata") or {}
references = [entry.get("path") for entry in value.get("artifacts", [])]
references.extend((item.get("provenance") or {}).get("path") for item in metadata.get("stages", []))
missing = []
for reference in references:
    if not isinstance(reference, str) or not reference:
        missing.append(str(reference))
        continue
    candidate = (root / reference).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        missing.append(reference)
if expect_experiment:
    experiment = metadata.get("experiment")
    if not isinstance(experiment, dict) or not isinstance(experiment.get("artifact_path"), str):
        print("experiment result artifact is not registered", file=sys.stderr)
        raise SystemExit(1)
    artifact = (root / experiment["artifact_path"]).resolve()
    if not artifact.is_relative_to(root) or not artifact.is_file():
        print(f"experiment result artifact is missing: {experiment['artifact_path']}", file=sys.stderr)
        raise SystemExit(1)
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    if experiment.get("sha256") != digest:
        print("experiment result artifact digest does not match the manifest", file=sys.stderr)
        raise SystemExit(1)
if missing:
    print("missing referenced evidence: " + ", ".join(missing), file=sys.stderr)
    raise SystemExit(1)
PY
}


# Copy a complete artifact-store run (JUnit XML, Gradle logs, manifest) into
# the verification directory. The store is private to this workspace root.
retain_cli_run() {
  local run_id="$1" project="$2" destination="$3"
  "$PYTHON" - "$run_id" "$project" "$destination" <<'PY'
import hashlib
import os
import shutil
import sys
from pathlib import Path

import platformdirs

run_id, project, destination = sys.argv[1:4]
root = str(Path(project).resolve())
key = hashlib.sha256(os.fsencode(root)).hexdigest()
store = Path(platformdirs.user_data_path("wpilib-agent")) / "workspaces" / key / "runs" / run_id
if store.is_dir():
    target = Path(destination) / run_id
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(store, target, dirs_exist_ok=True)
    print(target)
else:
    raise SystemExit(1)
PY
}

[[ -f "$LAUNCHER" ]] || fail ENVIRONMENT "missing launcher $LAUNCHER"
[[ -x "$PYTHON" ]] || fail ENVIRONMENT "run bash scripts/setup-linux.sh first"
for file in "$BRIDGE_SOURCE" "$PATCH_SOURCE" "$SCENARIO_SOURCE"; do
  [[ -f "$file" ]] || fail INTEGRATION_CONTRACT "missing packaged integration file $file"
done
command -v git >/dev/null || fail ENVIRONMENT "git is required"
command -v mktemp >/dev/null || fail ENVIRONMENT "mktemp is required"
command -v sha256sum >/dev/null || fail ENVIRONMENT "sha256sum is required"

stage="verification-directory"
base="${XDG_DATA_HOME:-$HOME/.local/share}/wpilib-agent/verification"
mkdir -p -- "$base"
root="$(mktemp -d "$base/template.XXXXXXXX")"
root="$(CDPATH= cd -- "$root" && pwd -P)"
printf 'stage=%s verification_dir=%s\n' "$stage" "$root"

stage="clone"
clone="$root/template"
GIT_TERMINAL_PROMPT=0 git clone --quiet --branch "$TEMPLATE_BRANCH" --single-branch "$TEMPLATE_URL" "$clone" \
  || fail GIT_CLONE "could not clone $TEMPLATE_BRANCH"
GIT_TERMINAL_PROMPT=0 git -C "$clone" checkout --quiet --detach "$TEMPLATE_SHA" \
  || fail GIT_CHECKOUT "could not detach at $TEMPLATE_SHA"
actual_sha="$(git -C "$clone" rev-parse HEAD)"
[[ "$actual_sha" == "$TEMPLATE_SHA" ]] \
  || fail SOURCE_REVISION "expected $TEMPLATE_SHA, got $actual_sha"
printf 'stage=%s source_sha=%s\n' "$stage" "$actual_sha"

stage="doctor"
agent_plain "$root/doctor.json" doctor --project "$clone"

stage="inspect"
agent_plain "$root/inspect.json" inspect --project "$clone"

stage="integration-patch"
GIT_TERMINAL_PROMPT=0 git -C "$clone" apply --check "$PATCH_SOURCE" \
  || fail PATCH_CHECK "packaged patch does not apply exactly to $TEMPLATE_SHA"
GIT_TERMINAL_PROMPT=0 git -C "$clone" apply "$PATCH_SOURCE" \
  || fail PATCH_APPLY "could not apply packaged patch"
mkdir -p -- "$clone/$(dirname -- "$BRIDGE_TARGET")"
cp -- "$BRIDGE_SOURCE" "$clone/$BRIDGE_TARGET"
cp -- "$SCENARIO_SOURCE" "$clone/$SCENARIO_NAME"
scenario="$clone/$SCENARIO_NAME"
scenario_sha="$(sha256 "$scenario")"
patch_sha="$(sha256 "$PATCH_SOURCE")"
bridge_sha="$(sha256 "$BRIDGE_SOURCE")"
printf 'stage=%s scenario_sha256=%s\n' "$stage" "$scenario_sha"
# Record the exact upstream revision and the exact integration inputs that
# produced the acceptance artifacts. The upstream SHA alone cannot identify the
# patched tree.
{
  printf 'source_sha=%s\n' "$actual_sha"
  printf 'source_branch=%s\n' "$TEMPLATE_BRANCH"
  printf 'patch_sha256=%s\n' "$patch_sha"
  printf 'bridge_sha256=%s\n' "$bridge_sha"
  printf 'scenario_sha256=%s\n' "$scenario_sha"
  printf 'bridge_target=%s\n' "$BRIDGE_TARGET"
} >"$root/provenance.txt"
"$PYTHON" - "$root/provenance.json" "$actual_sha" "$TEMPLATE_BRANCH" "$patch_sha" "$bridge_sha" "$scenario_sha" "$BRIDGE_TARGET" <<'PY' \
  || fail PROVENANCE_CONTRACT "could not record integration provenance"
import json
import sys

path, source_sha, branch, patch_sha, bridge_sha, scenario_sha, bridge_target = sys.argv[1:8]
with open(path, "w", encoding="utf-8") as stream:
    json.dump({"source_sha": source_sha, "source_branch": branch, "patch_sha256": patch_sha,
               "bridge_sha256": bridge_sha, "scenario_sha256": scenario_sha,
               "bridge_target": bridge_target}, stream, indent=2)
    stream.write("\n")
PY

stage="scenario-criteria"
# Record the acceptance criteria before running, and reject a packaged scenario
# that cannot demonstrate them.
"$PYTHON" - "$scenario" "$root/scenario-criteria.json" <<'PY' \
  || fail SCENARIO_CONTRACT "packaged scenario does not encode the required drive criteria"
import json
import sys

source, criteria_path = sys.argv[1:3]
with open(source, encoding="utf-8") as stream:
    scenario = json.load(stream)

problems = []
duration = scenario.get("duration_s")
if (not isinstance(duration, (int, float)) or isinstance(duration, bool)
        or abs(float(duration) - 5.0) >= 1e-9):
    problems.append("duration_s must be exactly 5.0 seconds")

observe = list(scenario.get("observe") or [])

inputs = scenario.get("inputs") or []


def close(left, right):
    return (isinstance(left, (int, float)) and not isinstance(left, bool)
            and isinstance(right, (int, float)) and abs(float(left) - float(right)) < 1e-9)


def matches(action, kind, at, fields):
    if action.get("kind") != kind or not close(action.get("at_s"), at):
        return False
    if kind == "mode":
        return (action.get("mode"), action.get("enabled")) == (fields["mode"], fields["enabled"])
    if kind == "hid":
        axes = action.get("axes") or {}
        keys = list(axes)
        return (action.get("port") == fields["port"] and len(axes) == 1
                and str(keys[0]) == "1" and close(axes[keys[0]], fields["axis"])
                and not (action.get("buttons") or {}) and not (action.get("povs") or {})
                and action.get("connected") is None)
    return action.get("port") == fields["port"]


# The template maps port 0 buttons to robot commands, so the schedule is pinned
# to exactly the five drive-only actions: no button press may enter the run.
EXPECTED = [
    ("mode", 0.0, {"mode": "disabled", "enabled": False}),
    ("mode", 0.5, {"mode": "teleop", "enabled": True}),
    ("hid", 1.0, {"port": 0, "axis": -0.6}),
    ("release", 3.0, {"port": 0}),
    ("mode", 4.5, {"mode": "disabled", "enabled": False}),
]
if len(inputs) != len(EXPECTED) or not all(matches(action, *expected)
                                           for action, expected in zip(inputs, EXPECTED)):
    problems.append("inputs must be exactly five actions: disabled 0.0, teleop 0.5, "
                    "port 0 axis 1 -0.6 at 1.0, release at 3.0, disabled 4.5")

assertions = scenario.get("assertions") or []


def ranges(topic, window):
    found = []
    for item in assertions:
        if (item.get("type") == "range" and item.get("topic") == topic
                and item.get("field") == "vx" and item.get("unit") == "m/s"
                and isinstance(item.get("min"), (int, float)) and not isinstance(item.get("min"), bool)
                and isinstance(item.get("max"), (int, float)) and not isinstance(item.get("max"), bool)
                and isinstance(item.get("tolerance", 0.0), (int, float))
                and not isinstance(item.get("tolerance", 0.0), bool)
                and isinstance(item.get("window_s"), list) and len(item["window_s"]) == 2
                and close(item["window_s"][0], window[0]) and close(item["window_s"][1], window[1])):
            found.append(item)
    return found


request_topic = "/AdvantageKit/RealOutputs/Drive/RequestedSpeeds"
measured_topic = "/AdvantageKit/RealOutputs/Drive/MeasuredSpeeds"
if request_topic not in observe or measured_topic not in observe:
    problems.append(f"observe must include {request_topic} and {measured_topic}")


# The evaluator widens both bounds by assertion.tolerance, so criteria are
# checked on the effective bounds that actually decide the outcome.
def zero_band(items):
    for item in items:
        low = float(item["min"]) - float(item.get("tolerance", 0.0))
        high = float(item["max"]) + float(item.get("tolerance", 0.0))
        if low >= -0.05 and high <= 0.05 and float(item["min"]) <= 0.0 <= float(item["max"]):
            return True
    return False


def positive(items):
    return any(float(item["min"]) - float(item.get("tolerance", 0.0)) > 0.05 for item in items)


if not ranges(request_topic, [1.5, 2.8]):
    problems.append("scenario needs a requested vx range assertion in m/s over [1.5, 2.8]")
if not ranges(measured_topic, [1.5, 2.8]):
    problems.append("scenario needs a measured vx range assertion in m/s over [1.5, 2.8]")
for items, label in ((ranges(request_topic, [1.5, 2.8]), "requested"),
                     (ranges(measured_topic, [1.5, 2.8]), "measured")):
    if not positive(items):
        problems.append(f"scenario needs a positive {label}-speed threshold above 0.05 "
                        "after applying tolerance")
if not zero_band(ranges(request_topic, [3.5, 4.4])):
    problems.append("scenario needs a zero requested-speed assertion over [3.5, 4.4] "
                    "that stays within +/-0.05 after applying tolerance")
if not zero_band(ranges(request_topic, [0.1, 0.4])):
    problems.append("scenario needs a disabled zero-request assertion over [0.1, 0.4] "
                    "that stays within +/-0.05 after applying tolerance")
neutral = [item for item in assertions
           if item.get("type") == "input_zero_after" and item.get("port") == 0]
if not any(isinstance(item.get("window_s"), list) and len(item["window_s"]) == 2
           and close(item["window_s"][0], 3.5) and close(item["window_s"][1], 4.4)
           for item in neutral):
    problems.append("scenario needs a port 0 input_zero_after assertion over [3.5, 4.4]")

criteria = {
    "source": source,
    "duration_s": duration,
    "observe": observe,
    "requested_topic": request_topic,
    "measured_topic": measured_topic,
    "criteria": [
        "no motion request before enable (0.1-0.4 s zero band within +/-0.05 after tolerance)",
        "positive requested vx while the input is held (1.5-2.8 s, above 0.05 after tolerance)",
        "positive measured vx while the input is held (1.5-2.8 s, above 0.05 after tolerance)",
        "requested vx returns to zero after release (3.5-4.4 s, within +/-0.05 after tolerance)",
        "neutral port 0 HID after release (3.5-4.4 s)",
        "clean shutdown with same-log HID/marker alignment within 40 ms",
        "replay reports readiness and observed EOF, leaves the input SHA unchanged",
    ],
    "problems": problems,
}
with open(criteria_path, "w", encoding="utf-8") as stream:
    json.dump(criteria, stream, ensure_ascii=False, indent=2, allow_nan=False)
    stream.write("\n")
if problems:
    for problem in problems:
        print("scenario problem:", problem, file=sys.stderr)
    raise SystemExit(1)
PY

stage="build"
job_command "$root/build.json" build build "" build run --project "$clone" --allow-execution --target classes
require_cli_ok "$root/build.json"
require_retained_run "$root/build.json" "" build

stage="unit-test"
job_command "$root/test.json" test test test test run --project "$clone" --allow-execution --suite test
require_nonzero_tests "$root/test.json" test

stage="robot-smoke-test"
job_command "$root/robotSmokeTest.json" robotSmokeTest test robotSmokeTest test run --project "$clone" --allow-execution --suite robotSmokeTest
require_nonzero_tests "$root/robotSmokeTest.json" robotSmokeTest
require_retained_run "$root/test.json" "" test
require_retained_run "$root/robotSmokeTest.json" "" robotSmokeTest

stage="experiment"
job_command "$root/experiment.json" experiment experiment "" \
  sim experiment --project "$clone" --allow-execution --file "$scenario"
require_cli_ok "$root/experiment.json"
outcome="$(json_get "$root/experiment.json" result.outcome)"
[[ "$outcome" == "passed" ]] \
  || fail "EXPERIMENT_OUTCOME" "experiment outcome=$outcome"
json_test "$root/experiment.json" result.same_log.verified \
  || fail EXPERIMENT_CONTRACT "HID/marker same-log reconciliation is not verified"
delta="$(json_get "$root/experiment.json" result.same_log.max_hid_marker_delta_us)"
[[ "$delta" =~ ^[0-9]+$ ]] || fail EXPERIMENT_CONTRACT "same-log delta is missing"
(( delta <= 40000 )) || fail EXPERIMENT_CONTRACT "HID/marker delta $delta us exceeds 40000 us"
json_test "$root/experiment.json" result.clock_sync_quality.valid \
  || fail EXPERIMENT_CONTRACT "experiment clock mapping is not valid"
original_log="$(json_get "$root/experiment.json" result.robot_wpilog_path)"
[[ -f "$original_log" ]] || fail EXPERIMENT_CONTRACT "missing original WPILOG $original_log"
same_log_sha="$(json_get "$root/experiment.json" result.same_log.log_sha256)"
[[ "$same_log_sha" =~ ^[0-9a-f]{64}$ ]] \
  || fail EXPERIMENT_CONTRACT "experiment same-log digest is missing"
[[ "$(sha256 "$original_log")" == "$same_log_sha" ]] \
  || fail EXPERIMENT_CONTRACT "experiment WPILOG differs from the copy it reconciled"
capture_path="$(json_get "$root/experiment.json" result.capture_path)"
timeline_path="$(json_get "$root/experiment.json" result.timeline_index_path)"
[[ -f "$capture_path" ]] || fail EXPERIMENT_CONTRACT "missing capture $capture_path"
[[ -f "$timeline_path" ]] || fail EXPERIMENT_CONTRACT "missing timeline $timeline_path"
printf 'stage=%s experiment_outcome=%s original_wpilog=%s\n' "$stage" "$outcome" "$original_log"
require_retained_run "$root/experiment.json" "" experiment
require_retained_run "$root/experiment.json" simulation_dir simulation

stage="replay"
# The replay input must be the artifact-store path so the Agent's evidence
# ownership check accepts it; the verified copy below is for owner review.
job_command "$root/replay.json" replay replay "" replay run --project "$clone" --allow-execution --input "$original_log"
require_cli_ok "$root/replay.json"
json_test "$root/replay.json" result.replay_ready || fail REPLAY_CONTRACT "replay readiness marker missing"
json_test "$root/replay.json" result.eof || fail REPLAY_CONTRACT "observed replay EOF marker missing"
json_test "$root/replay.json" result.input_unchanged || fail REPLAY_CONTRACT "replay changed its input"
[[ "$(json_get "$root/replay.json" result.input_sha256_before)" == "$same_log_sha" ]] \
  || fail REPLAY_CONTRACT "replay input SHA differs from the experiment's reconciled WPILOG"
[[ "$(json_get "$root/replay.json" result.input_sha256_after)" == "$same_log_sha" ]] \
  || fail REPLAY_CONTRACT "replay input SHA changed"
[[ "$(sha256 "$original_log")" == "$same_log_sha" ]] \
  || fail REPLAY_CONTRACT "experiment WPILOG was replaced before replay"
replay_log="$(json_get "$root/replay.json" result.output_path)"
[[ -f "$replay_log" ]] || fail REPLAY_CONTRACT "missing replay WPILOG $replay_log"
[[ -s "$replay_log" ]] || fail REPLAY_CONTRACT "replay WPILOG is empty"
printf 'stage=%s replay_wpilog=%s\n' "$stage" "$replay_log"
require_retained_run "$root/replay.json" "" replay

stage="review-retention"
# Preserve complete run trees and verify every relative manifest reference resolves.
retain_run "$(dirname -- "$original_log")" "$root/experiment"
retain_run "$(dirname -- "$replay_log")" "$root/replay"
require_review_evidence "$root/experiment" yes
require_review_evidence "$root/replay" no
cp -- "$original_log" "$root/original.wpilog"
cp -- "$replay_log" "$root/replay.wpilog"
[[ "$(sha256 "$root/original.wpilog")" == "$same_log_sha" ]] \
  || fail REVIEW_EVIDENCE "reviewed original WPILOG does not match the reconciled digest"
printf 'stage=%s retained_under=%s\n' "$stage" "$root"

stage="complete"
printf 'TEMPLATE_WORKFLOW_PASS source_sha=%s verification_dir=%s\n' "$TEMPLATE_SHA" "$root"
printf 'remaining_gates=mcp_owned_sessions,occupied_port_and_host_loss,owner_advantagescope_review\n'
printf 'original_wpilog=%s\nreplay_wpilog=%s\n' "$root/original.wpilog" "$root/replay.wpilog"
