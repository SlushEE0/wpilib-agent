"""Run recorded, bounded stimulus against one owned desktop session."""
import asyncio
import hashlib
from itertools import groupby
import json
import math
from pathlib import Path
import time
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .assertions import Assertion, evaluate
from . import native
from .clock import ClockMap
from .jobs import _finish as complete_cleanup
from .nt_process import ObserverProcess
from .simulation import neutral, patched_port
from .telemetry import _struct_units
from .workspace import OperationError

PORT = Annotated[int, Field(ge=0, le=5)]
NT_PREFIX = "/AdvantageKit"
OBSERVED = "/RealOutputs/WPILibAgent/ObservedState"
MARKERS = "/RealOutputs/WPILibAgent/Events"
CYCLES = "/RealOutputs/WPILibAgent/CycleSequence"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    at_s: float = Field(ge=0)


class Hid(Input):
    kind: Literal["hid"]
    port: PORT
    axes: dict[str, float] = Field(default_factory=dict, max_length=12)
    buttons: dict[str, bool] = Field(default_factory=dict, max_length=32)
    povs: dict[str, int] = Field(default_factory=dict, max_length=12)
    connected: bool | None = None


class Mode(Input):
    kind: Literal["mode"]
    mode: Literal["disabled", "teleop", "autonomous", "test"]
    enabled: bool


class Release(Input):
    kind: Literal["release"]
    port: PORT | None = None


class Scenario(BaseModel):
    model_config = Input.model_config
    name: str = Field(min_length=1, max_length=80)
    duration_s: float = Field(ge=.1, le=120)
    inputs: list[Annotated[Hid | Mode | Release, Field(discriminator="kind")]] = Field(max_length=512)
    observe: list[Annotated[str, Field(min_length=1, max_length=512, pattern=r"^/[^*?\[\]]+$")]] = Field(min_length=1, max_length=32)
    assertions: list[Assertion] = Field(max_length=32)

    @model_validator(mode="after")
    def schedule_is_valid(self):
        times = [action.at_s for action in self.inputs]
        if times != sorted(times) or (times and times[-1] >= self.duration_s):
            raise ValueError("Inputs must be ordered and strictly before experiment end")
        if len(set(self.observe)) != len(self.observe):
            raise ValueError("Observe topics must be unique")
        limit = native.pov_limit()
        for action in self.inputs:
            if isinstance(action, Hid):
                for key in action.povs:
                    try:
                        index = int(key)
                    except (TypeError, ValueError, OverflowError):
                        raise ValueError("POV index must be an integer") from None
                    if str(index) != key:
                        raise ValueError("POV index must be an integer")
                    if index >= limit:
                        raise ValueError(f"POV index {index} is unavailable for this runtime")
        for assertion in self.assertions:
            if assertion.window_s[1] > self.duration_s:
                raise ValueError("Assertion windows must be inside the experiment")
        for _, actions in groupby(self.inputs, key=lambda action: action.at_s):
            try:
                _merge([neutral(p) for p in range(6)], "disabled", False, list(actions))
            except OperationError as error:
                raise ValueError(str(error)) from error
        return self


def _merge(ports, mode, enabled, actions):
    ports = list(ports)
    touched = set()
    events = []
    for action in actions:
        if isinstance(action, Mode):
            if "mode" in touched or (action.mode == "disabled" and action.enabled):
                raise OperationError("INVALID_ARGUMENT", "Conflicting or invalid mode")
            touched.add("mode")
            mode, enabled = action.mode, action.enabled
            events.append(("mode.request", {"mode": mode, "enabled": enabled}))
            continue
        selected = range(6) if action.port is None else (action.port,)
        for port in selected:
            if isinstance(action, Release):
                if any(key[0] == port for key in touched if isinstance(key, tuple)):
                    raise OperationError("INVALID_ARGUMENT", "Release conflicts with equal-time input")
                touched.add((port, "all"))
                ports[port] = neutral(port, ports[port]["connected"])
                continue
            changes = [(name, key, value) for name in ("axes", "buttons", "povs") for key, value in getattr(action, name).items()]
            if action.connected is not None:
                changes.append(("connected", "", action.connected))
            if ((port, "all") in touched or (action.connected is False and any(key[0] == port for key in touched if isinstance(key, tuple))) or
                    (not ports[port]["connected"] and (port, "connected", "") in touched)):
                raise OperationError("INVALID_ARGUMENT", "Conflicting equal-time HID state")
            for name, key, value in changes:
                identity = (port, name, key)
                if identity in touched:
                    raise OperationError("INVALID_ARGUMENT", "Conflicting equal-time HID control")
                touched.add(identity)
                kind = {"axes": "hid.axis.set", "buttons": "hid.button.press" if value else "hid.button.release",
                        "povs": "hid.pov.set", "connected": "hid.connection"}[name]
                events.append((kind, {"port": port, "index": key, "value": value}))
            ports[port] = patched_port(ports[port], **action.model_dump(include={"axes", "buttons", "povs", "connected"}))
        if isinstance(action, Release):
            events.append(("hid.release_all", {"port": action.port}))
    return ports, mode, enabled, events


def _event(session, run, kind, *, requested=None, accepted=None, observed=None, details=None, status="observed"):
    return {"session_id": session.id, "run_id": run.run_id, "event_id": str(uuid4()), "kind": kind,
            "origin": "host", "host_monotonic_ns": time.monotonic_ns(), "requested_at_ns": requested,
            "accepted_at_ns": accepted, "observed_in_robot_at_us": observed, "sim_time_us": None,
            "nt_server_time_us": None, "time_uncertainty_us": None, "details": details, "status": status}


async def _markers(session, events):
    for index in range(0, len(events), 8):
        async with session.lock:
            await session.exchange("marker", {"events": events[index:index + 8]})


def _samples(path, clock, start_ns):
    rows, missing = [], set()
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if row.get("kind") != "sample":
                continue
            stamp = row.get("server_time_us")
            mapped = clock.at_cycle(stamp) if stamp is not None else None
            if mapped is None:
                continue
            value = row["value"]
            epoch = [row["connection_generation"], row["generation"]]
            at = (mapped["host_ns"] - start_ns) / 1e9
            topic = row["topic"]
            evidence = {"capture_path": str(path), "seq": row["seq"], "server_time_us": stamp}
            unit = row.get("unit") or "unitless"
            if topic == NT_PREFIX + OBSERVED:
                for port in json.loads(value)["ports"]:
                    rows.append(dict(topic=f'/WPILibAgent/HID/{port["port"]}', value=port, at_s=at,
                                     unit="unitless", epoch=epoch, initial=row["initial"], evidence=evidence))
            else:
                rows.append(dict(topic=topic, value=value, at_s=at, unit=unit, epoch=epoch,
                                 initial=row["initial"], evidence=evidence))
    rows.sort(key=lambda row: row["at_s"])
    return rows


def _reconcile(path, expected):
    from . import native
    from .logs import validate_log

    adapter = native.wpilog()
    evidence = validate_log(Path(path))
    entries, markers, hid_cycles = {}, {}, set()
    for record in adapter.records(adapter.open(path)):
        if adapter.is_start(record):
            item = adapter.get_start_data(record)
            entries[item.entry] = item.name
        elif not adapter.is_control(record):
            name = entries.get(adapter.get_entry(record))
            if name == MARKERS:
                for event in adapter.get_string_array(record):
                    decoded = json.loads(event)
                    if decoded.get("event_id") in expected and decoded.get("origin") == "host":
                        markers[decoded["event_id"]] = adapter.get_timestamp(record)
            elif name == OBSERVED:
                hid_cycles.add(adapter.get_timestamp(record))
    deltas = [abs(markers[key] - stamp) for key, stamp in expected.items() if key in markers and stamp in hid_cycles]
    return {"log_sha256": evidence["sha256"], "marker_count": len(markers), "expected_markers": len(expected),
            "max_hid_marker_delta_us": max(deltas, default=None),
            "verified": len(deltas) == len(expected) and max(deltas, default=0) <= 40000}


def _log_unit(type_str, metadata, schemas):
    try:
        declared = json.loads(metadata or "{}").get("unit")
    except (ValueError, AttributeError):
        declared = None
    return declared or _struct_units(type_str, schemas) or "unitless"


def _recorded(path, observe, clock, start_ns, duration_s):
    """Rebuild per-cycle state from the robot log, or return None without a cycle counter.

    AdvantageKit queues a full snapshot each cycle and its writer appends only
    fields that changed, so a value holds until its next record. That is exact
    at every logged cycle, even after a drop, because the writer compares with
    the last snapshot it received. The bridge's contiguous counter proves which
    cycles were logged. A held value is the robot's last recorded output; it
    does not prove that robot code recorded it again in that cycle.
    """
    from .logs import Decoder

    adapter = native.wpilog()
    wanted = {topic.removeprefix(NT_PREFIX): topic for topic in observe if topic.startswith(NT_PREFIX + "/")}
    entries, schemas, state, pending, rows, cycles = {}, {}, {}, {}, [], []

    def flush(stamp, sequence):
        # Decode at the end of the cycle: a schema may follow its first value.
        for name, (item, raw, changed, index) in pending.items():
            value = Decoder.decode(item.type, raw, schemas)
            if name == OBSERVED:
                value = json.loads(value)
            state[name] = (value, _log_unit(item.type, item.metadata, schemas), changed, index)
        pending.clear()
        if sequence is None:
            return
        mapped = clock.at_cycle(stamp)
        if mapped is None:
            return
        at = (mapped["host_ns"] - start_ns) / 1e9
        cycles.append((at, sequence))
        for name, (value, unit, changed, index) in state.items():
            evidence = {"basis": "recorded_cycle_state", "log_timestamp_us": stamp, "cycle_sequence": sequence,
                        "value_recorded_at_us": changed, "record_index": index, "held": changed != stamp}
            if name == OBSERVED:
                rows.extend(dict(topic=f'/WPILibAgent/HID/{port["port"]}', value=port, at_s=at, unit="unitless",
                                 epoch=["log"], initial=False, evidence=evidence) for port in value["ports"])
            else:
                rows.append(dict(topic=wanted[name], value=value, at_s=at, unit=unit, epoch=["log"],
                                 initial=False, evidence=evidence))

    stamp = sequence = None
    for index, record in enumerate(adapter.records(adapter.open(path))):
        if adapter.is_start(record):
            item = adapter.get_start_data(record)
            entries[item.entry] = item
            continue
        if adapter.is_control(record):
            continue
        item = entries.get(adapter.get_entry(record))
        if item is None:
            continue
        name = item.name
        if "/.schema/" in name:
            schemas[name.split("/.schema/", 1)[1]] = bytes(adapter.get_raw(record))
        elif name == "/Timestamp":
            # The writer appends the timestamp first, so it closes the previous cycle.
            if stamp is not None:
                flush(stamp, sequence)
            stamp, sequence = adapter.get_timestamp(record), None
        elif name == CYCLES:
            sequence = Decoder.decode(item.type, adapter.get_raw(record))
        elif name == OBSERVED or name in wanted:
            pending[name] = (item, bytes(adapter.get_raw(record)), adapter.get_timestamp(record), index)
    if stamp is not None:
        flush(stamp, sequence)
    if not cycles:
        return None
    window = [item for item in cycles if 0 <= item[0] <= duration_s]
    lost = sum(max(0, b[1] - a[1] - 1) for a, b in zip(window, window[1:]))
    ordered = all(b[1] > a[1] for a, b in zip(window, window[1:]))
    gaps = [b[0] - a[0] for a, b in zip(window, window[1:])]
    covered = bool(window and window[0][0] <= .1 and window[-1][0] >= duration_s - .1)
    return {"rows": rows, "cycles": len(window), "lost_cycles": lost, "max_cycle_gap_s": max(gaps, default=None),
            "complete": bool(covered and ordered and not lost and max(gaps, default=1.) <= .1)}


def _judge_recorded(scenario, recorded, live, *, schedule_complete, clock_uncertainty_s):
    """Evaluate the recorded cycles; live NT evidence may only weaken the result."""
    rows = recorded["rows"]
    missing = set(scenario.observe) - {row["topic"] for row in rows}
    sound = recorded["complete"] and schedule_complete
    topics = set(scenario.observe) | {f"/WPILibAgent/HID/{port}" for port in range(6)}
    evaluation = evaluate(scenario.assertions, rows, missing=missing, uncertain=() if sound else topics,
                          possible_loss=bool(recorded["lost_cycles"]), upstream_loss_count=recorded["lost_cycles"],
                          clock_uncertainty_s=clock_uncertainty_s)
    status = evaluation["status"]
    if status == "passed" and not sound:
        status = "inconclusive"
    for item, observed in zip(evaluation["assertions"], live):
        if item["status"] == "passed" and observed["status"] == "failed":
            item.update(status="inconclusive", reason="live observation contradicts the recorded log")
            status = "inconclusive" if status == "passed" else status
    return evaluation["assertions"], status, missing


def _capture_ended(capture):
    if capture.cancelled():
        raise OperationError("NT_DISCONNECTED", "Capture was cancelled before the scenario completed")
    error = capture.exception()
    if error is not None:
        raise error
    raise OperationError("NT_DISCONNECTED", "Capture ended before the scenario completed")


async def _wait_until(capture, deadline_ns, stop_event=None):
    """Wait for a schedule offset or the capture's early terminal-acquisition signal."""
    if stop_event is not None and stop_event.is_set():
        return
    delay = (deadline_ns - time.monotonic_ns()) / 1e9
    if delay > 0:
        sleeper = asyncio.ensure_future(asyncio.sleep(delay))
        stopper = asyncio.ensure_future(stop_event.wait()) if stop_event is not None else None
        tasks = {sleeper, capture}
        if stopper is not None:
            tasks.add(stopper)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            if stopper is not None:
                stopper.cancel()
            await asyncio.gather(*(task for task in (sleeper, stopper) if task is not None),
                                 return_exceptions=True)
        if stop_event is not None and stop_event.is_set():
            return
        if capture not in done:
            return
    if capture.done():
        _capture_ended(capture)

def _neutral_observed(observed):
    ports = observed.get("ports") or []
    return (observed.get("mode") == "disabled" and not observed.get("enabled") and len(ports) == 6
            and all(port == neutral(port["port"], port["connected"]) for port in ports))


async def _neutralize(sim, session):
    """Discard all prior manual state before the scenario clock starts."""
    async with session.lock:
        sim.active(session.id)
        session.mode_until = session.hid_until = None
        session.ports = [neutral(port["port"], port["connected"]) for port in session.ports]
        session.mode, session.enabled = "disabled", False
        await session.send_state(.04)
    deadline = time.monotonic() + 1.5
    while True:
        async with session.lock:
            observed = (await session.exchange("heartbeat", {}))["observed"]
        if _neutral_observed(observed):
            return
        if time.monotonic() >= deadline:
            raise OperationError("SCENARIO_INCONCLUSIVE", "Simulator never observed the neutral baseline")
        await asyncio.sleep(.04)


def _diagnose(result, code, message):
    """Record a cleanup problem without hiding the primary failure."""
    result.setdefault("cleanup_errors", []).append({"code": code, "message": message})


async def _teardown(sim, session, run, result, events, capture, observer, *, owned=True):
    """Stop the owned simulator and persist evidence whatever failed."""
    if capture is not None:
        if not capture.done():
            capture.cancel()
        await asyncio.gather(capture, return_exceptions=True)
        if capture.done() and not capture.cancelled():
            # Retrieve the terminal error so asyncio does not report it as unhandled.
            capture.exception()
    if observer is not None:
        try:
            await observer.close()
        except Exception as error:
            _diagnose(result, getattr(error, "code", "NT_DISCONNECTED"), f"Observation cleanup failed: {error}")
    # The writer lease stays held until the simulator is stopped, so no manual
    # input can race the shutdown. Each step survives the previous one failing.
    try:
        if owned and session.state not in {"STOPPED", "FAILED", "CANCELLED"}:
            await sim.stop(session.id, cancel=True)
    except Exception as error:
        _diagnose(result, getattr(error, "code", "SIM_STALL"), f"Simulator cleanup failed: {error}")
    try:
        async with session.lock:
            if owned:
                session.experiment_reserved = False
                session.experiment_until = None
                session.mode_until = session.hid_until = None
                session.ports = [neutral(port["port"], port["connected"]) for port in session.ports]
                session.mode, session.enabled = "disabled", False
    except Exception as error:
        _diagnose(result, getattr(error, "code", "SIM_STALL"), f"Lease release failed: {error}")
        if owned:
            session.experiment_reserved = False
            session.experiment_until = None
    timeline = [*events, *({"kind": "clock.anchor", **anchor} for anchor in list(session.anchors))]
    try:
        run.write("timeline.jsonl", "".join(json.dumps(event, allow_nan=False) + "\n" for event in timeline),
                  media_type="application/x-ndjson")
        result["timeline_index_path"] = str(run.path / "timeline.jsonl")
    except Exception as error:
        _diagnose(result, getattr(error, "code", "SCENARIO_INCONCLUSIVE"),
                  f"Timeline evidence was not written: {error}")
    if result.get("cleanup_errors"):
        if result["outcome"] == "passed":
            result["outcome"] = "inconclusive"
        result["confidence"] = "limited"
    result["run_manifest_path"] = str(run.path / "run_manifest.json")
    experiment_evidence = None
    evidence_error = None
    try:
        evidence = json.dumps(result, ensure_ascii=False, allow_nan=False,
                              separators=(",", ":")).encode("utf-8")
        run.write("experiment-result.json", evidence, media_type="application/json")
        experiment_evidence = {"artifact_path": "experiment-result.json",
                               "sha256": hashlib.sha256(evidence).hexdigest(),
                               "size_bytes": len(evidence),
                               "outcome": result.get("outcome"),
                               "confidence": result.get("confidence")}
    except Exception as error:
        code = getattr(error, "code", "SCENARIO_INCONCLUSIVE")
        message = f"Experiment result evidence was not written: {error}"
        _diagnose(result, code, message)
        result["outcome"] = "error"
        result["confidence"] = "limited"
        evidence_error = {"code": code, "message": message}
        result.setdefault("diagnostic_summary", evidence_error)
    try:
        manifest_experiment = experiment_evidence or {"outcome": result.get("outcome"),
                                                       "confidence": result.get("confidence")}
        if evidence_error is not None:
            manifest_experiment["error"] = evidence_error
        run.update(experiment=manifest_experiment)
    except Exception as error:
        message = f"Manifest update failed: {error}"
        _diagnose(result, "SCENARIO_INCONCLUSIVE", message)
        result["outcome"] = "error"
        result["confidence"] = "limited"
        result.setdefault("diagnostic_summary", {"code": "SCENARIO_INCONCLUSIVE", "message": message})
    try:
        partial = result["outcome"] in {"interrupted", "error"}
        run.finish({"interrupted": "cancelled", "error": "failed"}.get(result["outcome"], "completed"),
                   partial=partial, error=result.get("diagnostic_summary") if partial else None)
    except Exception as error:
        message = f"Manifest finalization failed: {error}"
        _diagnose(result, "SCENARIO_INCONCLUSIVE", message)
        result["outcome"] = "error"
        result["confidence"] = "limited"
        result.setdefault("diagnostic_summary", {"code": "SCENARIO_INCONCLUSIVE", "message": message})
async def execute(sim, session, run, scenario, raw):
    observer = None
    capture = None
    expected = {}
    events = []
    jitter = []
    schedule_complete = True
    result = {"experiment_id": run.run_id, "session_id": session.id, "outcome": "error", "confidence": "limited",
              "time_basis": "wall-clock with measured jitter"}
    try:
        owned = getattr(session, "experiment_reserved", False) is True
        if not owned:
            raise OperationError("BUSY", "Simulator input lease is owned by another operation")
        sim.active(session.id)
        if getattr(session, "run", None) is not None:
            session.run.update(linked_experiment_id=run.run_id)
        source = json.dumps(raw, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        run.write("scenario.json", source, media_type="application/json")
        result["scenario_sha256"] = hashlib.sha256(source.encode()).hexdigest()
        observer = await ObserverProcess.open("127.0.0.1", 5810)
        for _ in range(40):
            catalog = await observer.request("list_topics", prefix=NT_PREFIX + "/Timestamp")
            if catalog.get("connected"):
                break
            await asyncio.sleep(.05)
        telemetry = list(dict.fromkeys([*scenario.observe, NT_PREFIX + OBSERVED, NT_PREFIX + "/Timestamp"]))
        capture = asyncio.create_task(observer.request("capture", root=str(run.store.root),
            data_dir=str(run.store.directory.parent.parent), topics=telemetry,
            duration_s=scenario.duration_s + 2.4, sample_limit=100000, max_rate_hz=200))
        await _wait_until(capture, time.monotonic_ns() + 500_000_000, observer.capture_stopped)
        # Neutralize only once capture is warm so the baseline is the last state
        # preceding the stimulus; any manual state is discarded here.
        await _neutralize(sim, session)
        start_ns = time.monotonic_ns()
        end_ns = start_ns + round(scenario.duration_s * 1e9)
        async with session.lock:
            sim.active(session.id)
            # The timed window starts only now, after the neutral baseline.
            session.experiment_until = end_ns / 1e9
            remaining = session.experiment_until - time.monotonic()
            if remaining < .04:
                raise OperationError("SCENARIO_INCONCLUSIVE", "Scenario deadline passed before the baseline transfer")
            await session.send_state(min(1., remaining))
        opening = [_event(session, run, kind) for kind in ("session.start", "build.done", "sim.ready", "nt.capture.start")]
        await _markers(session, opening)
        events.extend(opening)
        for at, group in groupby(scenario.inputs, key=lambda action: action.at_s):
            deadline = start_ns + round(at * 1e9)
            await _wait_until(capture, deadline, observer.capture_stopped)
            if observer.capture_stopped.is_set():
                schedule_complete = False
                break
            jitter.append(max(0, time.monotonic_ns() - deadline) / 1e6)
            result["max_input_jitter_ms"] = round(max(jitter), 3)
            async with session.lock:
                sim.active(session.id)
                ports, mode, enabled, changes = _merge(session.ports, session.mode, session.enabled, list(group))
                # Check the absolute deadline under the lease lock immediately before
                # mutating or transmitting: a late enabled-state lease is never sent.
                remaining = session.experiment_until - time.monotonic()
                if remaining < .04:
                    raise OperationError("SCENARIO_INCONCLUSIVE", "Scenario deadline passed before input transmission")
                session.ports, session.mode, session.enabled = ports, mode, enabled
                accepted = time.monotonic_ns()
                ack = await session.send_state(remaining)
                stamped = [_event(session, run, kind, requested=deadline, accepted=accepted,
                                  observed=ack["cycle_us"], details=details) for kind, details in changes]
                for index in range(0, len(stamped), 8):
                    await session.exchange("marker", {"events": stamped[index:index + 8]})
            events.extend(stamped)
            expected.update({event["event_id"]: ack["cycle_us"] for event in stamped})
        await _wait_until(capture, end_ns, observer.capture_stopped)
        if observer.capture_stopped.is_set():
            schedule_complete = False
        # Final neutralization is a disabled-only release: it never grants or renews an
        # enabled lease, and it precedes simulator shutdown that logs the neutral cycle.
        async with session.lock:
            session.mode, session.enabled = "disabled", False
            session.ports = [neutral(p["port"], p["connected"]) for p in session.ports]
            await session.send_state(.04)
        summary = await capture
        await asyncio.sleep(1.05)
        artifact = run.store.resolve_file(run.store.runs_dir / summary["run_id"] / summary["path"])
        with artifact.open("rb") as stream:
            run.write("capture.jsonl", stream.read(32 * 1024**2 + 1), media_type="application/x-ndjson")
        clock = ClockMap(session.anchors)
        rows = await asyncio.to_thread(_samples, artifact, clock, start_ns)
        missing = set(scenario.observe) - {row["topic"] for row in rows}
        uncertain = set(scenario.observe) if (summary["partial"] or summary["possible_upstream_loss"] or any(summary["filtered"].values())) else set()
        quality = clock.quality()
        cycle_times = sorted(row["at_s"] for row in rows if row["topic"] == NT_PREFIX + "/Timestamp")
        cycle_continuous = bool(cycle_times and cycle_times[0] <= .1 and cycle_times[-1] >= scenario.duration_s - .1
                                and all(b - a <= .1 for a, b in zip(cycle_times, cycle_times[1:])))
        evaluation = evaluate(scenario.assertions, rows, missing=missing, uncertain=uncertain,
                              ak_continuous=cycle_continuous, possible_loss=summary["possible_upstream_loss"],
                              upstream_loss_count=summary.get("upstream_loss_count"),
                              clock_uncertainty_s=(quality["uncertainty_us"] / 1e6 if quality.get("uncertainty_us") is not None else None))
        assertions = evaluation["assertions"]
        decision = evaluation["status"]
        if not quality["valid"] and decision == "passed":
            decision = "inconclusive"
        closing = [_event(session, run, "nt.capture.stop")]
        for item in assertions:
            label = {"passed": "pass", "failed": "fail"}.get(item["status"], item["status"])
            closing.append(_event(session, run, "assert." + label, details={"name": item.get("name"), "basis": "live_nt"}))
        closing.append(_event(session, run, "session.stop"))
        await _markers(session, closing)
        events.extend(closing)
        stopped = await sim.stop(session.id)
        log_path = stopped.get("robot_wpilog_path")
        log_copy = None
        if log_path is not None:
            with Path(log_path).open("rb") as source_log:
                log_copy = run.file("robot.wpilog")
                with log_copy.open("xb") as target:
                    while chunk := source_log.read(1024 * 1024):
                        run.check_quota(len(chunk))
                        target.write(chunk)
            run.register("robot.wpilog", media_type="application/x-wpilog")
        if stopped["state"] != "STOPPED":
            raise OperationError("SIM_STALL", "Experiment could not verify clean simulator shutdown",
                                 session_state=stopped["state"], robot_wpilog_path=log_path)
        if log_copy is None:
            raise OperationError("LOG_FORMAT", "Experiment did not produce a robot WPILOG")
        same_log = await asyncio.to_thread(_reconcile, str(log_copy), expected)
        uncertainty = quality["uncertainty_us"] / 1e6 if quality.get("uncertainty_us") is not None else None
        recorded = await asyncio.to_thread(_recorded, str(log_copy), scenario.observe, clock, start_ns, scenario.duration_s)
        result["evidence_basis"] = "live_nt"
        if recorded is not None:
            live = assertions
            assertions, decision, missing = _judge_recorded(scenario, recorded, live,
                                                            schedule_complete=schedule_complete,
                                                            clock_uncertainty_s=uncertainty)
            if not quality["valid"] and decision == "passed":
                decision = "inconclusive"
            result.update(evidence_basis="recorded_cycle_state",
                          recorded_cycles={key: recorded[key] for key in ("cycles", "lost_cycles", "max_cycle_gap_s", "complete")},
                          live_observation={"status": evaluation["status"], "partial": summary["partial"],
                                            "error": summary.get("error"),
                                            "possible_upstream_loss": summary["possible_upstream_loss"],
                                            "assertions": [{key: item.get(key) for key in ("name", "status", "reason")} for item in live]})
            for item in assertions:
                label = {"passed": "pass", "failed": "fail"}.get(item["status"], item["status"])
                events.append(_event(session, run, "assert." + label,
                                     details={"name": item.get("name"), "basis": "recorded_cycle_state"}))
        result["schedule_complete"] = schedule_complete
        if not schedule_complete and decision == "passed":
            decision = "inconclusive"
        if not same_log["verified"]:
            decision = "inconclusive" if decision == "passed" else decision
        result.update(outcome=decision, confidence="full" if decision == "passed" else "limited",
                      assertions=assertions, available_topics=sorted(set(scenario.observe) - missing),
                      missing_topics=sorted(missing), clock_sync_quality=quality, same_log=same_log,
                      marker_preliminary=not same_log["verified"],
                      robot_wpilog_path=str(log_copy), capture_path=str(run.path / "capture.jsonl"))
    except asyncio.CancelledError:
        result["outcome"] = "interrupted"
        raise
    except Exception as error:
        code = getattr(error, "code", "SCENARIO_INCONCLUSIVE")
        result["outcome"] = "inconclusive" if code in {"SCENARIO_INCONCLUSIVE", "CLOCK_UNSYNCED"} else "error"
        result["diagnostic_summary"] = {"code": code, "message": str(error)}
    finally:
        # Teardown must finish even under repeated cancellation, and each step must
        # survive an earlier cleanup failure (observer, simulator, artifacts).
        teardown = asyncio.ensure_future(_teardown(sim, session, run, result, events, capture, observer, owned=owned))
        try:
            await complete_cleanup(teardown)
        except asyncio.CancelledError:
            result["outcome"] = "interrupted"
            raise
    return result
