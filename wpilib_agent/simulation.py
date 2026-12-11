"""Own one guarded desktop JVM and one authenticated loopback bridge."""
import asyncio
from dataclasses import dataclass, field
import hmac
import json
import math
from pathlib import Path
import secrets
import time
from uuid import uuid4
import socket

from . import native
from .desktop import check_runtime, desktop_profile, prepare
from .jobs import spawn_process
from .project import inspect_project
from .workspace import OperationError

PROOF = "/WPILibAgent/SessionProof"
TIMESTAMP = "/AdvantageKit/Timestamp"
MODES = {"disabled", "teleop", "autonomous", "test"}
MAX_FRAME = 16384
TERMINAL = {"STOPPED", "FAILED", "CANCELLED"}

NT_LISTEN_PORTS = {
    "2026.2.1": (1735, 5810),
    "2027.0.0-alpha-8": (5810,),
}


def _listen_ports(profile):
    """Return only the loopback ports required by one trusted desktop profile."""
    ports = NT_LISTEN_PORTS.get(profile.get("profile") if isinstance(profile, dict) else None)
    if ports is None:
        raise OperationError("RUNTIME_UNAVAILABLE", "Unsupported desktop runtime profile")
    return ports


def _require_profile_bindings(profile):
    """The native reader must match the JVM generation the project profile launches."""
    generation = {"2026.2.1": "2026", "2027.0.0-alpha-8": "2027"}.get(
        profile.get("profile") if isinstance(profile, dict) else None)
    if generation is None:
        raise OperationError("RUNTIME_UNAVAILABLE", "Unsupported desktop runtime profile")
    try:
        installed = native.require_supported_bindings()
    except OperationError:
        raise
    except ImportError as error:
        raise OperationError("RUNTIME_UNAVAILABLE", "Install the pinned runtime extra") from error
    if installed != generation:
        raise OperationError("RUNTIME_UNAVAILABLE", "Native runtime does not match the desktop profile",
                             installed_generation=installed, required_generation=generation)


def neutral(port, connected=False):
    return {"port": port, "connected": connected, "axes": [0.] * 12,
            "buttons": [False] * 32, "povs": [-1] * 12}


def _natural_exit(result):
    """A truthful STOPPED needs a natural zero exit, not an enforced kill."""
    return bool(isinstance(result, dict) and result.get("reason") == "exited" and
                result.get("returncode") == 0 and not result.get("timed_out"))


def _patch(target, values, *, first=0, check):
    for key, value in (values or {}).items():
        try:
            index = int(key)
            valid = str(index) == key and 0 <= index - first < len(target) and check(value)
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            raise OperationError("INVALID_ARGUMENT", "Invalid indexed HID value", index=key)
        target[index - first] = value


def patched_port(old, *, axes=None, buttons=None, povs=None, connected=None):
    if connected is False and any((axes, buttons, povs)):
        raise OperationError("INVALID_ARGUMENT", "Disconnect cannot carry input values")
    if connected is False:
        return neutral(old["port"])
    limit = native.pov_limit()
    for key in (povs or {}):
        try:
            index = int(key)
        except (TypeError, ValueError, OverflowError):
            continue
        if str(index) == key and index >= limit:
            raise OperationError("INVALID_ARGUMENT", "POV index is unavailable for this runtime", index=key)
    result = {**old, "connected": True, "axes": list(old["axes"]), "buttons": list(old["buttons"]), "povs": list(old["povs"])}
    _patch(result["axes"], axes, check=lambda x: type(x) in (int, float) and math.isfinite(x) and -1 <= x <= 1)
    _patch(result["buttons"], buttons, first=1, check=lambda x: type(x) is bool)
    _patch(result["povs"], povs, check=lambda x: type(x) is int and (x == -1 or 0 <= x < 360 and x % 45 == 0))
    return result


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


async def read_frame(reader):
    try:
        line = await reader.readline()
        if not line or not line.endswith(b"\n") or len(line) > MAX_FRAME:
            raise ValueError("Frame size or EOF")
        result = json.loads(line, object_pairs_hook=_object, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Not finite")))
        if not isinstance(result, dict):
            raise ValueError("Frame must be an object")
        return result
    except (ValueError, OSError, ConnectionError) as error:
        raise OperationError("HALSIM_INIT", "Invalid or closed guarded simulator transport") from error


@dataclass
class Session:
    run: object
    started: float = field(default_factory=time.monotonic)
    state: str = "NEW"
    mode: str = "disabled"
    enabled: bool = False
    ports: list = field(default_factory=lambda: [neutral(i) for i in range(6)])
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stopping: asyncio.Lock = field(default_factory=asyncio.Lock)
    seq: int = 0
    process: object = None
    listener: object = None
    finish_task: asyncio.Task | None = None
    reader: object = None
    writer: object = None
    nt: object = None
    nt_timestamp: object = None
    monitor: asyncio.Task | None = None
    startup: str | None = None
    cleanup: dict | None = None
    error: dict | None = None
    observed: dict | None = None
    log_path: str | None = None
    released_confirmed: bool = False
    hid_until: float | None = None
    mode_until: float | None = None
    experiment_until: float | None = None
    experiment_reserved: bool = False


    anchors: list = field(default_factory=list)

    @property
    def id(self):
        return self.run.run_id

    def status(self):
        observed = self.observed or {}
        return {"session_id": self.id, "run_id": self.id, "state": self.state,
                "mode": observed.get("mode", "disabled") if self.state not in TERMINAL else "disabled",
                "enabled": observed.get("enabled", False) if self.state not in TERMINAL else False,
                "requested_mode": self.mode, "requested_enabled": self.enabled,
                "experiment_reserved": self.experiment_reserved,
                "age_s": time.monotonic() - self.started,
                "child_pid": self.process.pid if self.process else None,
                "ready": self.state in {"READY", "RUNNING"},
                "endpoint": "127.0.0.1:5810" if self.nt is not None else None,
                "observed": {key: value for key, value in observed.items() if key != "nt_proof"} if observed else None,
                "cleanup": self.cleanup, "error": self.error,
                "released_confirmed": self.released_confirmed, "robot_wpilog_path": self.log_path}

    async def exchange(self, kind, payload):
        self.seq += 1
        seq = self.seq
        data = json.dumps({"v": 1, "seq": seq, "kind": kind, "payload": payload},
                          allow_nan=False, separators=(",", ":")).encode() + b"\n"
        if len(data) > MAX_FRAME:
            raise OperationError("INVALID_ARGUMENT", "Simulator command exceeds frame limit")
        sent = time.monotonic_ns()
        try:
            async with asyncio.timeout(.5):
                self.writer.write(data)
                await self.writer.drain()
                response = await read_frame(self.reader)
        except (OSError, TimeoutError) as error:
            raise OperationError("SIM_STALL", "Simulator did not acknowledge command") from error
        received = time.monotonic_ns()
        if (set(response) != {"v", "seq", "kind", "status", "cycle_us", "observed"} or
                response["v"] != 1 or response["seq"] != seq or response["kind"] != kind or response["status"] != "ok" or
                type(response["cycle_us"]) is not int or not isinstance(response["observed"], dict)):
            raise OperationError("SIM_STALL", "Invalid, late or unmatched simulator acknowledgement")
        self.observed = response["observed"]
        if kind == "heartbeat" and (not self.anchors or received - self.anchors[-1]["host_receive_ns"] >= 900_000_000):
            self.anchors.append({"cycle_us": response["cycle_us"], "host_send_ns": sent,
                                 "host_receive_ns": received, "seq": seq})
        return response

    async def send_state(self, hold, event_ids=()):
        result = await self.exchange("state", {"mode": self.mode, "enabled": self.enabled, "ports": self.ports,
                                               "lease_ms": max(40, min(5000, round(hold * 1000))), "event_ids": list(event_ids)})
        if self.state != "STOPPING":
            self.state = "RUNNING" if self.enabled else "READY"
        return result


class Simulator:
    def __init__(self, jobs, store):
        self.jobs = jobs
        self.store = store
        self.sessions = {}
        self.current = None

    def get(self, session_id):
        session = self.sessions.get(session_id)
        if session is None or (self.current is not session and session.state not in TERMINAL):
            raise OperationError("SESSION_NOT_OWNED", "Session is not owned by this host")
        return session

    def active(self, session_id):
        session = self.get(session_id)
        if session is not self.current or session.state in TERMINAL:
            raise OperationError("SESSION_NOT_OWNED", "Session is no longer active")
        if session.state not in {"READY", "RUNNING"}:
            raise OperationError("SIM_NOT_READY", "Session is not ready")
        return session

    @staticmethod
    def _terminated(session):
        """Only verified teardown evidence permits launching another child."""
        if session.process is None:
            return True
        evidence = session.cleanup
        cleanup = evidence.get("cleanup") if isinstance(evidence, dict) else None
        return isinstance(cleanup, dict) and cleanup.get("verified") is True

    async def reserve(self, session_id):
        """Take the sole writer lease for one scenario, with no held state."""
        session = self.active(session_id)
        failure = None
        async with session.lock:
            self.active(session_id)
            if session.experiment_reserved:
                raise OperationError("BUSY", "A scenario already owns this simulator")
            session.experiment_reserved = True
            session.experiment_until = None
            session.mode, session.enabled = "disabled", False
            session.mode_until = session.hid_until = None
            session.ports = [neutral(port["port"], port["connected"]) for port in session.ports]
            try:
                await session.send_state(.04)
            except BaseException as error:
                session.experiment_reserved = False
                failure = error
        if failure is not None:
            # An unacknowledged neutral baseline leaves input state ambiguous;
            # tear down the owned session rather than let a scenario proceed.
            session.error = {"code": "SIM_STALL", "message": "Neutral reservation baseline was not acknowledged"}
            await self._finish(session, "FAILED")
            raise failure
        return {"session_id": session.id, "experiment_reserved": True}

    async def release(self, session_id):
        session = self.get(session_id)
        failure = None
        async with session.lock:
            session.mode, session.enabled = "disabled", False
            session.mode_until = session.hid_until = None
            session.ports = [neutral(port["port"], port["connected"]) for port in session.ports]
            session.experiment_until = None
            if session.state not in TERMINAL:
                try:
                    await session.send_state(.04)
                except BaseException as error:
                    failure = error
            if failure is None:
                session.experiment_reserved = False
        if failure is not None:
            session.error = {"code": "SIM_STALL", "message": "Neutral reservation release was not acknowledged"}
            await self._finish(session, "FAILED")
            raise failure
        return {"session_id": session.id, "experiment_reserved": False}

    def start(self, root: Path):
        if self.current is not None:
            if self.current.state not in TERMINAL:
                raise OperationError("BUSY", "Host already owns a simulator")
            if not self._terminated(self.current):
                raise OperationError(
                    "BUSY", "Previous simulator process termination is unverified; refusing to start another",
                    session_id=self.current.id)
        run = self.store.create(kind="simulation", metadata={"workspace": str(root)})
        session = self.current = Session(run)
        if len(self.sessions) >= 20:
            del self.sessions[next(iter(self.sessions))]
        self.sessions[session.id] = session
        session.state = "PREPARING"
        job = self.jobs.start("sim_start", lambda _: self._startup(session, root))
        session.startup = job.id
        return {"job_id": job.id, "session_id": session.id}

    async def _startup(self, session, root):
        try:
            report = await asyncio.to_thread(inspect_project, root)
            profile = desktop_profile(report)
            # Validate the installed bindings against this exact selection before
            # probing its ports or handing the profile to preparation.
            _require_profile_bindings(profile)
            check_runtime(profile)
            listen_ports = _listen_ports(profile)
            try:
                nt = native.ntcore()
                native.wpilog()  # the exact generation must be usable before launch
            except OperationError:
                raise
            except ImportError as error:
                raise OperationError("RUNTIME_UNAVAILABLE", "Install the pinned runtime extra") from error
            for listen_port in listen_ports:
                with socket.socket() as check:
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    else:
                        check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        check.bind(("127.0.0.1", listen_port))
                    except OSError as error:
                        raise OperationError("NT4_CONNECTION", "Owned simulator port is unavailable", port=listen_port) from error
            java, entry, env = await prepare(root, session.run, report=report, profile=profile)
            session.state = "STARTING"
            proof = asyncio.get_running_loop().create_future()
            nonce = secrets.token_hex(32)
            pid_ready = asyncio.Event()
            rejected = []

            async def hello(reader, writer):
                try:
                    async with asyncio.timeout(2):
                        msg = await read_frame(reader)
                        await pid_ready.wait()
                    if (set(msg) != {"v", "session_id", "nonce", "pid", "runtime_mode"} or msg["v"] != 1 or
                            msg["session_id"] != session.id or msg["pid"] != session.process.pid or
                            msg["runtime_mode"] != "SIM" or not isinstance(msg["nonce"], str) or
                            not hmac.compare_digest(msg["nonce"], nonce) or proof.done()):
                        if len(rejected) < 4:
                            rejected.append({"pid_match": msg.get("pid") == session.process.pid,
                                             "session_match": msg.get("session_id") == session.id,
                                             "mode_match": msg.get("runtime_mode") == "SIM",
                                             "version_match": msg.get("v") == 1})
                        return
                    session.reader, session.writer = reader, writer
                    proof.set_result(None)
                except (OperationError, TimeoutError) as error:
                    if len(rejected) < 4:
                        rejected.append({"error": str(error)})
                finally:
                    if session.writer is not writer:
                        writer.close()

            session.listener = await asyncio.start_server(hello, "127.0.0.1", 0, limit=MAX_FRAME)
            port = session.listener.sockets[0].getsockname()[1]
            env.update(WPILIB_AGENT_MODE="sim", WPILIB_AGENT_PROTOCOL="1", WPILIB_AGENT_SESSION_ID=session.id,
                       WPILIB_AGENT_BRIDGE_PORT=str(port), WPILIB_AGENT_NONCE=nonce,
                       WPILIB_AGENT_NT_PERSISTENCE=str(session.run.file("networktables.json")))
            session.process = await spawn_process([*java, f"-DlogDirectory={session.run.path}", *entry], cwd=root,
                                                  env=env, stdout=session.run.file("robot.stdout.txt"),
                                                  stderr=session.run.file("robot.stderr.txt"), timeout=1830)
            pid_ready.set()
            session.run.update(child_pid=session.process.pid)
            wait_process = asyncio.create_task(session.process.wait())
            try:
                async with asyncio.timeout(30):
                    done, _ = await asyncio.wait({proof, wait_process}, return_when=asyncio.FIRST_COMPLETED)
                    if wait_process in done:
                        raise OperationError("SIM_CRASHED", "Simulator exited before authenticated hello", process=await wait_process)
                    session.listener.close()
                    instance = session.nt = nt.create_instance()
                    nt.set_server(instance, "127.0.0.1", 5810)
                    nt.start_client(instance, "wpilib-agent-" + session.id)
                    nt_proof = nt.subscribe(nt.get_string_topic(instance, PROOF), "")
                    session.nt_timestamp = nt.subscribe(nt.get_integer_topic(instance, TIMESTAMP), 0)
                    try:
                        initial = None
                        while True:
                            if wait_process.done():
                                raise OperationError("SIM_CRASHED", "Simulator exited before telemetry readiness", process=await wait_process)
                            ack = await session.exchange("heartbeat", {})
                            nonce_proof = ack["observed"].get("nt_proof")
                            if nonce_proof and nt_proof.get() == nonce_proof and nt.is_connected(instance):
                                cycle = session.nt_timestamp.get()
                                if initial is not None and cycle > initial > 0:
                                    break
                                initial = cycle
                            await asyncio.sleep(.125)
                    finally:
                        nt_proof.close()
            finally:
                wait_process.cancel()
                await asyncio.gather(wait_process, return_exceptions=True)
            session.state = "READY"
            session.monitor = asyncio.create_task(self._monitor(session))
            return session.status()
        except asyncio.CancelledError:
            await self._finish(session, "CANCELLED")
            raise
        except Exception as error:
            if isinstance(error, TimeoutError):
                error = OperationError("SIM_NOT_READY", "Timed out proving simulator readiness",
                                       bridge_authenticated=session.writer is not None, rejected=rejected,
                                       nt_connected=bool(session.nt and native.ntcore().is_connected(session.nt)))
            session.error = {"code": getattr(error, "code", "HALSIM_INIT"), "message": str(error),
                             "details": getattr(error, "details", {})}
            await self._finish(session, "FAILED")
            raise OperationError(session.error["code"], session.error["message"],
                                 **{**session.error.get("details", {}), "run_id": session.id}) from error

    async def _monitor(self, session):
        try:
            while True:
                await asyncio.sleep(.125)
                if session.state in TERMINAL | {"STOPPING"}:
                    return
                async with session.lock:
                    if session.state == "STOPPING":
                        return
                    now = time.monotonic()
                    if now - session.started > 1800:
                        raise OperationError("SIM_STALL", "Simulator session lease expired")
                    if not native.ntcore().is_connected(session.nt):
                        raise OperationError("NT4_CONNECTION", "Owned simulator telemetry disconnected")
                    window = session.experiment_until
                    if session.experiment_reserved and window is not None and math.isfinite(window) and now < window:
                        # Only the timed scenario window refreshes held state; a
                        # reservation alone must never keep stale inputs alive.
                        await session.send_state(min(1., window - now))
                        await session.exchange("heartbeat", {})
                    elif not session.experiment_reserved and any(
                            deadline is not None and deadline <= now for deadline in (session.mode_until, session.hid_until)):
                        session.mode = "disabled"
                        session.enabled = False
                        session.ports = [neutral(p["port"], p["connected"]) for p in session.ports]
                        session.mode_until = session.hid_until = None
                        await session.send_state(.04)
                    else:
                        await session.exchange("heartbeat", {})
                    session.run.check_quota()
        except asyncio.CancelledError:
            raise
        except (OperationError, OSError) as error:
            if session.state == "STOPPING":
                return
            session.error = {"code": getattr(error, "code", "SIM_CRASHED"), "message": str(error)}
            await self._finish(session, "FAILED")

    async def apply(self, session_id, *, mode=None, enabled=None, port=None, hold_s=1., release=False, patch=None, experiment=False):
        session = self.active(session_id)
        try:
            async with session.lock:
                self.active(session_id)
                if (session.experiment_reserved or session.experiment_until is not None) and not experiment:
                    raise OperationError("BUSY", "Simulator input lease is occupied")
                now = time.monotonic()
                # Expired manual ownership is cleared before applying any new
                # command, so a sparse patch cannot resurrect cached controls.
                if any(deadline is not None and deadline <= now for deadline in (session.mode_until, session.hid_until)):
                    session.mode = "disabled"
                    session.enabled = False
                    session.ports = [neutral(p["port"], p["connected"]) for p in session.ports]
                    session.mode_until = session.hid_until = None
                if mode is not None:
                    if mode not in MODES or (mode == "disabled" and enabled):
                        raise OperationError("INVALID_ARGUMENT", "Invalid mode and enabled combination")
                    session.mode, session.enabled = mode, enabled
                    session.mode_until = now + 5 if enabled else None
                if release:
                    session.ports = [neutral(p["port"], p["connected"]) if port is None or p["port"] == port else p for p in session.ports]
                    if port is None:
                        session.hid_until = None
                if patch is not None:
                    session.ports[port] = patched_port(session.ports[port], **patch)
                    session.hid_until = now + hold_s
                    if session.enabled:
                        session.mode_until = now + 5
                event_id = str(uuid4())
                deadlines = [x for x in (session.hid_until, session.mode_until) if x is not None]
                hold = min(deadlines) - now if deadlines else .04
                ack = await session.send_state(hold, [event_id])
                return {"event_id": event_id, "accepted_at": time.monotonic_ns(), "observed_at": ack["cycle_us"], "observed": ack["observed"]}
        except OperationError as error:
            if error.code not in {"INVALID_ARGUMENT", "BUSY", "SESSION_NOT_OWNED", "SIM_NOT_READY"}:
                session.error = {"code": error.code, "message": str(error)}
                await self._finish(session, "FAILED")
            raise
        except asyncio.CancelledError:
            session.error = {"code": "CANCELLED", "message": "Input request interrupted before acknowledgement"}
            await self._finish(session, "CANCELLED")
            raise

    async def stop(self, session_id, *, cancel=False):
        session = self.get(session_id)
        if session.state in TERMINAL:
            return session.status()
        final = "CANCELLED" if cancel else "STOPPED"
        if session.state in {"PREPARING", "STARTING"} and session.startup:
            await self.jobs.cancel(session.startup)
        return await self._finish(session, final)

    async def _finish(self, session, final):
        from .jobs import _finish as complete_cleanup

        if session.finish_task is None:
            caller = asyncio.current_task()
            session.state = "STOPPING"
            session.finish_task = asyncio.create_task(self._finalize(session, final, caller))
        return await complete_cleanup(session.finish_task)

    async def _finalize(self, session, final, caller):
        async with session.stopping:
            if session.state in TERMINAL:
                return session.status()
            session.state = "STOPPING"
            if session.monitor is not None and session.monitor is not caller:
                # Wait for the in-flight heartbeat, so its ACK cannot be mistaken for stop's.
                await asyncio.gather(session.monitor, return_exceptions=True)
            observed_release = False
            try:
                if session.writer is not None:
                    try:
                        if final != "FAILED":
                            async with session.lock:
                                ack = await session.exchange("stop", {})
                                ports = ack["observed"].get("ports", [])
                                observed_release = not ack["observed"].get("enabled", True) and len(ports) == 6 and all(
                                    p == neutral(p["port"], p["connected"]) for p in ports)
                    except (OperationError, OSError, TimeoutError):
                        observed_release = False
                    finally:
                        try:
                            session.writer.transport.abort()
                        except (OSError, AttributeError):
                            pass
                        session.writer = None
                if session.process is not None:
                    try:
                        # A healthy stop ends the JVM on its own within the grace
                        # window; only then could STOPPED be truthful.
                        async with asyncio.timeout(3):
                            await session.process.wait()
                    except (OperationError, OSError, TimeoutError):
                        pass
            except Exception as error:
                final = "FAILED"
                session.error = session.error or {
                    "code": getattr(error, "code", "UNKNOWN_PROCESS_FAILURE"),
                    "message": str(error) or "Simulator shutdown failed"}
            if session.listener is not None:
                listener, session.listener = session.listener, None
                try:
                    listener.close()
                except Exception as error:
                    final = "FAILED"
                    session.error = session.error or {
                        "code": getattr(error, "code", "SIM_STALL"),
                        "message": str(error) or "Bridge listener close failed"}
                try:
                    async with asyncio.timeout(2.5):
                        await listener.wait_closed()
                except Exception as error:
                    final = "FAILED"
                    session.error = session.error or {
                        "code": "SIM_STALL", "message": "Bridge stream did not drain at shutdown"}
            if session.nt is not None:
                instance, session.nt = session.nt, None
                try:
                    nt = native.ntcore()
                except Exception as error:
                    nt = None
                    final = "FAILED"
                    session.error = session.error or {
                        "code": "NT4_CONNECTION", "message": str(error) or "NetworkTables client unavailable for teardown"}
                try:
                    if session.nt_timestamp is not None:
                        session.nt_timestamp.close()
                except Exception as error:
                    final = "FAILED"
                    session.error = session.error or {
                        "code": "NT4_CONNECTION", "message": str(error) or "Timestamp subscription close failed"}
                finally:
                    session.nt_timestamp = None
                if nt is not None:
                    try:
                        nt.stop_client(instance)
                    except Exception as error:
                        final = "FAILED"
                        session.error = session.error or {
                            "code": "NT4_CONNECTION", "message": str(error) or "NetworkTables client stop failed"}
                    try:
                        nt.destroy_instance(instance)
                    except Exception as error:
                        final = "FAILED"
                        session.error = session.error or {
                            "code": "NT4_CONNECTION", "message": str(error) or "NetworkTables instance destroy failed"}
            if session.process is not None:
                # Child cleanup is mandatory and independent of bridge, listener,
                # and telemetry teardown outcomes.
                try:
                    session.cleanup = await session.process.close()
                except OperationError as error:
                    session.error = {"code": error.code, "message": str(error), "details": error.details}
                    final = "FAILED"
                except Exception as error:
                    session.error = {"code": "UNKNOWN_PROCESS_FAILURE",
                                     "message": str(error) or "Simulator process cleanup failed"}
                    final = "FAILED"
                cleanup = session.cleanup.get("cleanup") if isinstance(session.cleanup, dict) else None
                if not isinstance(cleanup, dict) or cleanup.get("verified") is not True:
                    final = "FAILED"
            if final == "STOPPED" and not _natural_exit(session.cleanup):
                final = "FAILED"
                session.error = session.error or {
                    "code": "SIM_STALL",
                    "message": "Simulator did not exit with zero status after confirmed release"}
            try:
                for path in (session.run.path / "robot.stdout.txt", session.run.path / "robot.stderr.txt"):
                    if path.is_file():
                        session.run.register(path.name, media_type="text/plain")
                logs = list(session.run.path.glob("*.wpilog"))
                if len(logs) == 1:
                    adapter = native.wpilog()
                    log = adapter.open(logs[0])
                    if adapter.is_valid(log):
                        session.run.register(logs[0].name, media_type="application/x-wpilog")
                        session.log_path = str(logs[0])
                        session.released_confirmed = observed_release and await asyncio.to_thread(_logged_release, log)
                if final == "STOPPED" and session.process is not None and (not session.log_path or not session.released_confirmed):
                    final = "FAILED"
                    session.error = {"code": "LOG_FORMAT", "message": "Clean neutral shutdown was not confirmed in WPILOG"}
            except (OperationError, OSError, RuntimeError, ValueError, KeyError) as error:
                final = "FAILED"
                session.error = {"code": getattr(error, "code", "LOG_FORMAT"), "message": str(error)}
            session.mode, session.enabled = "disabled", False
            session.experiment_reserved = False
            session.experiment_until = None
            session.state = final
            session.run.update(cleanup=session.cleanup, released_confirmed=session.released_confirmed)
            session.run.finish({"STOPPED": "stopped", "CANCELLED": "cancelled", "FAILED": "failed"}[final],
                               partial=final != "STOPPED", error=session.error)
            return session.status()

    async def close(self):
        if self.current is not None and self.current.state not in TERMINAL:
            await self.stop(self.current.id, cancel=True)


def _logged_release(log):
    adapter = native.wpilog()
    selected = None
    observed = None
    for record in adapter.records(log):
        if adapter.is_start(record):
            start = adapter.get_start_data(record)
            if start.name.endswith("/WPILibAgent/ObservedState"):
                selected = start.entry
        elif not adapter.is_control(record) and selected is not None and adapter.get_entry(record) == selected:
            observed = json.loads(adapter.get_string(record))
    return bool(observed and not observed["enabled"] and len(observed["ports"]) == 6 and all(
        p == neutral(p["port"], p["connected"]) for p in observed["ports"]))
