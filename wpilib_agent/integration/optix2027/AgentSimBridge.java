package frc.robot.simagent;

import com.google.gson.Gson;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonPrimitive;
import com.google.gson.stream.JsonReader;
import com.google.gson.stream.JsonToken;
import org.littletonrobotics.junction.LogTable;
import org.littletonrobotics.junction.wpilog.WPILOGReader;
import org.wpilib.driverstation.DriverStation;
import org.wpilib.driverstation.Gamepad;
import org.wpilib.driverstation.GenericHID;
import org.wpilib.driverstation.POVDirection;
import org.wpilib.driverstation.RobotState;
import org.wpilib.framework.RobotBase;
import org.wpilib.hardware.hal.RobotMode;
import org.wpilib.hardware.hal.simulation.DriverStationDataJNI;
import org.wpilib.networktables.NetworkTableInstance;
import org.wpilib.networktables.StringPublisher;
import org.wpilib.simulation.DriverStationSim;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.StringReader;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.charset.CodingErrorAction;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashSet;
import java.util.Optional;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;

/** Reviewed desktop-only ingress. All HAL mutation and all AK logging occur on the robot thread. */
public final class AgentSimBridge implements AutoCloseable {
  private static final Gson JSON = new Gson();
  private static final int MAX_FRAME = 16384;
  private static final int NATIVE_POVS = 8;
  private static final String[] ENV = {"WPILIB_AGENT_MODE", "WPILIB_AGENT_PROTOCOL",
      "WPILIB_AGENT_SESSION_ID", "WPILIB_AGENT_BRIDGE_PORT", "WPILIB_AGENT_NONCE",
      "WPILIB_AGENT_NT_PERSISTENCE"};
  private static boolean prepared;
  private static boolean configured;

  private static String env(String name) { return System.getenv(name); }
  private static void require(boolean value, String message) {
    if (!value) throw new IllegalStateException("WPILib Agent: " + message);
  }

  public static String guardedMode() { return env(ENV[0]); }

  /** Call before startRobot; does not initialize HAL. */
  public static void validateLaunch() {
    String mode = guardedMode();
    boolean marked = Arrays.stream(ENV).anyMatch(key -> env(key) != null);
    if (!marked) return;
    require("sim".equals(mode) || "replay".equals(mode), "invalid launch mode");
    require("1".equals(env(ENV[1])), "unsupported protocol");
    require(env(ENV[2]) != null && UUID.fromString(env(ENV[2])).toString().equals(env(ENV[2])),
        "invalid session ID");
    require(env("HALSIM_EXTENSIONS") == null || env("HALSIM_EXTENSIONS").isEmpty(),
        "HAL extensions forbidden");
    require(System.getenv().keySet().stream().noneMatch(k -> k.startsWith("HALSIMWS_")),
        "HALSim WebSocket configuration forbidden");
    require(!"true".equalsIgnoreCase(env("REPLAY")), "inherited replay override forbidden");
    if ("sim".equals(mode)) {
      require(!Boolean.getBoolean("replay") && System.getProperty("replayLog") == null
          && System.getProperty("replayOutput") == null, "contradictory replay properties");
      require(env(ENV[3]) != null && env(ENV[3]).matches("[0-9]{1,5}"), "invalid port");
      int port = Integer.parseInt(env(ENV[3]));
      require(port > 0 && port <= 65535, "invalid port");
      require(port != 5810, "port 5810 is the reserved alpha NT port");
      require(env(ENV[4]) != null && env(ENV[4]).matches("[0-9a-f]{64}"), "invalid nonce");
      require(env(ENV[5]) != null && Path.of(env(ENV[5])).isAbsolute(), "absolute persistence required");
    } else {
      require(env(ENV[3]) == null && env(ENV[4]) == null && env(ENV[5]) == null,
          "replay must not receive bridge credentials");
      require(Boolean.getBoolean("replay"), "replay property required");
      for (String key : new String[] {"replayLog", "replayOutput"}) {
        String value = System.getProperty(key);
        require(value != null && Path.of(value).isAbsolute(), "absolute " + key + " required");
      }
      require(!Path.of(System.getProperty("replayLog")).normalize().equals(
          Path.of(System.getProperty("replayOutput")).normalize()), "replay output overwrites input");
    }
  }

  /** Call inside the startRobot supplier, before constructing Robot (and thus RobotBase). */
  public static void prepareRobot() {
    validateLaunch();
    if (guardedMode() == null) return;
    require(RobotBase.isSimulation(), "desktop simulation HAL required");
    require(!prepared, "duplicate preparation");
    NetworkTableInstance nt = NetworkTableInstance.getDefault();
    require(nt.getNetworkMode().isEmpty(), "NT already started before guarded preparation");
    nt.startLocal();
    prepared = true;
  }

  public static void requireMode(String actual) {
    if (guardedMode() != null) {
      require(guardedMode().equalsIgnoreCase(actual), "robot runtime mode mismatch");
      require(RobotBase.isSimulation(), "desktop simulation HAL required");
    }
  }

  /** Call in Robot constructor before starting its logger. Replay remains NT local-only. */
  public static void configureRobot() {
    if (guardedMode() == null) return;
    validateLaunch();
    require(prepared && !configured && RobotBase.isSimulation(), "invalid construction order");
    if ("sim".equals(guardedMode())) {
      NetworkTableInstance nt = NetworkTableInstance.getDefault();
      nt.stopLocal();
      nt.startServer(env(ENV[5]), "127.0.0.1", "", 5810);
    }
    configured = true;
  }

  public static void replayReady() {
    requireMode("replay");
    if ("replay".equals(guardedMode())) {
      require(configured, "replay not configured");
      System.out.println("WPILIB_AGENT_REPLAY_READY");
    }
  }

  public static AgentSimBridge open(RobotBase robot) {
    requireMode("sim");
    require("sim".equals(guardedMode()) && configured, "guarded SIM required");
    try { return new AgentSimBridge(robot); }
    catch (IOException ex) { throw new IllegalStateException("Agent bridge connection failed", ex); }
  }

  /** Guarded replay only: wrap the pinned reader to note observed EOF and print one end marker. */
  public static WPILOGReader replayReader(String input) {
    require("replay".equals(guardedMode()) && configured, "guarded REPLAY required");
    return new WPILOGReader(input) {
      private boolean ended;

      @Override public boolean updateTable(LogTable table) {
        boolean more = super.updateTable(table);
        if (!more) ended = true;
        return more;
      }

      @Override public void end() {
        super.end();
        if (ended) System.out.println("WPILIB_AGENT_REPLAY_END");
      }
    };
  }

  private final RobotBase robot;
  private final Socket socket = new Socket();
  private final ArrayBlockingQueue<JsonObject> inbound = new ArrayBlockingQueue<>(32);
  private final ArrayBlockingQueue<String> outbound = new ArrayBlockingQueue<>(32);
  private final String proof;
  private final StringPublisher proofPublisher;
  private final Thread reader;
  private final Thread writer;
  private final Thread watchdog;
  private final double[][] axes = new double[6][12];
  private final boolean[][] buttons = new boolean[6][32];
  private final long[][] povs = new long[6][12];
  private final ArrayList<String> events = new ArrayList<>(32);
  private volatile boolean closed;
  private volatile String failure;
  private volatile long lastHeartbeat = System.nanoTime();
  private volatile long lastTick = System.nanoTime();
  private volatile long failedAt;
  private long leaseDeadline = Long.MAX_VALUE;
  private long stateSeq;
  private long eventSequence;
  private long cycleSequence;
  private String lastEventKind = "";
  private JsonObject pending;
  private boolean stopping;
  private int stopCycles;
  private long robotThread;

  private AgentSimBridge(RobotBase robot) throws IOException {
    this.robot = robot;
    robotThread = Thread.currentThread().threadId();
    require(Gamepad.Button.FACE_DOWN.value == 0, "alpha button index contract changed");
    byte[] random = new byte[32];
    new SecureRandom().nextBytes(random);
    proof = java.util.HexFormat.of().formatHex(random);
    socket.connect(new InetSocketAddress(InetAddress.getByName("127.0.0.1"),
        Integer.parseInt(env(ENV[3]))), 1000);
    socket.setTcpNoDelay(true);
    proofPublisher = NetworkTableInstance.getDefault().getStringTopic("/WPILibAgent/SessionProof").publish();
    proofPublisher.set(proof);
    JsonObject hello = new JsonObject();
    hello.addProperty("v", 1);
    hello.addProperty("session_id", env(ENV[2]));
    hello.addProperty("nonce", env(ENV[4]));
    hello.addProperty("pid", ProcessHandle.current().pid());
    hello.addProperty("runtime_mode", "SIM");
    outbound.add(JSON.toJson(hello));
    neutral();
    for (int port = 0; port < 6; port++) {
      setAvailability(port, false);
    }
    reader = daemon("agent-bridge-reader", this::readLoop);
    writer = daemon("agent-bridge-writer", this::writeLoop);
    watchdog = daemon("agent-bridge-watchdog", this::watchLoop);
  }

  private static Thread daemon(String name, Runnable action) {
    Thread thread = new Thread(action, name);
    thread.setDaemon(true);
    thread.start();
    return thread;
  }

  private static void setAvailability(int port, boolean connected) {
    // Alpha's maximum-index methods build masks as (1 << value) - 1, so these are counts.
    DriverStationSim.setJoystickAxesMaximumIndex(port, connected ? 12 : 0);
    DriverStationSim.setJoystickButtonsMaximumIndex(port, connected ? 32 : 0);
    DriverStationSim.setJoystickPOVsMaximumIndex(port, connected ? NATIVE_POVS : 0);
  }

  private void fail(String reason) {
    if (failure == null) { failedAt = System.nanoTime(); failure = reason; }
  }

  private void readLoop() {
    try {
      InputStream input = socket.getInputStream();
      ByteArrayOutputStream bytes = new ByteArrayOutputStream(MAX_FRAME);
      long expected = 1;
      while (!closed) {
        int ch = input.read();
        if (ch < 0) throw new IOException("bridge EOF");
        if (ch != '\n') {
          if (bytes.size() >= MAX_FRAME) throw new IOException("frame too large");
          bytes.write(ch);
          continue;
        }
        String text = StandardCharsets.UTF_8.newDecoder().onMalformedInput(CodingErrorAction.REPORT)
            .onUnmappableCharacter(CodingErrorAction.REPORT).decode(ByteBuffer.wrap(bytes.toByteArray())).toString();
        bytes.reset();
        JsonObject frame = parse(text);
        fields(frame, "v", "seq", "kind", "payload");
        require(integer(frame.get("v")) == 1 && integer(frame.get("seq")) == expected++, "invalid sequence/version");
        String kind = string(frame.get("kind"));
        JsonObject payload = frame.getAsJsonObject("payload");
        validatePayload(kind, payload);
        if ("heartbeat".equals(kind)) lastHeartbeat = System.nanoTime();
        if (!inbound.offer(frame)) throw new IOException("command queue full");
      }
    } catch (Exception ex) { if (!closed) fail("invalid or disconnected bridge"); }
  }

  private void writeLoop() {
    try {
      OutputStream output = socket.getOutputStream();
      while (!closed) {
        String frame = outbound.poll(100, TimeUnit.MILLISECONDS);
        if (frame != null) {
          byte[] bytes = frame.getBytes(StandardCharsets.UTF_8);
          require(bytes.length <= MAX_FRAME, "outbound frame too large");
          output.write(bytes);
          output.write('\n');
          output.flush();
        }
      }
    } catch (Exception ex) { if (!closed) fail("bridge write failed"); }
  }

  private void watchLoop() {
    try {
      while (!closed) {
        long now = System.nanoTime();
        if (now - lastHeartbeat > 1_000_000_000L) fail("heartbeat expired");
        if (now - lastTick > 1_000_000_000L) fail("robot tick stalled");
        // No HAL/AK access here. A stalled robot cannot be trusted to release inputs.
        if (failure != null && now - failedAt > 1_000_000_000L) Runtime.getRuntime().halt(70);
        Thread.sleep(20);
      }
    } catch (InterruptedException ex) { Thread.currentThread().interrupt(); }
  }

  /** Must be the first operation in robotPeriodic. Never blocks on a socket or DS notification. */
  public void tick() {
    require(Thread.currentThread().threadId() == robotThread, "tick called off robot thread");
    if (closed) return;
    lastTick = System.nanoTime();
    events.clear();
    // Alpha Logger timestamps are nanoseconds; the bridge contract and all events are microseconds.
    long cycle = org.littletonrobotics.junction.Logger.getTimestamp() / 1000;
    JsonObject observed = observe();
    if (pending != null) {
      if ("state".equals(pending.get("kind").getAsString())) {
        for (JsonElement id : pending.getAsJsonObject("payload").getAsJsonArray("event_ids")) {
          JsonObject event = new JsonObject();
          event.addProperty("event_id", id.getAsString());
          event.addProperty("kind", "state.observed");
          event.addProperty("command_seq", integer(pending.get("seq")));
          addEvent(event, cycle);
        }
      }
      ack(pending, cycle, observed);
      pending = null;
    }
    if (failure != null) {
      if (!stopping) {
        neutral();
        stopping = true;
        stopCycles = 0;
        addDiagnostic(failure, cycle);
      }
    } else if (!stopping && System.nanoTime() >= leaseDeadline) {
      neutral();
      leaseDeadline = Long.MAX_VALUE;
      addDiagnostic("input lease expired", cycle);
    }
    if (stopping) {
      log(cycle, observed);
      // One complete disabled cycle must pass periodicAfterUser before stopping the notifier.
      if (++stopCycles >= 3) robot.endCompetition();
      return;
    }
    JsonObject frame;
    while ((frame = inbound.poll()) != null) {
      String kind = frame.get("kind").getAsString();
      JsonObject payload = frame.getAsJsonObject("payload");
      switch (kind) {
        case "heartbeat" -> ack(frame, cycle, observed);
        case "marker" -> {
          for (JsonElement event : payload.getAsJsonArray("events")) addEvent(event.getAsJsonObject(), cycle);
          ack(frame, cycle, observed);
        }
        case "state" -> {
          apply(payload);
          stateSeq = integer(frame.get("seq"));
          leaseDeadline = System.nanoTime() + integer(payload.get("lease_ms")) * 1_000_000L;
          pending = frame;
        }
        case "stop" -> {
          neutral();
          stateSeq = integer(frame.get("seq"));
          pending = frame;
          stopping = true;
          stopCycles = 0;
        }
        default -> throw new IllegalStateException("validated kind changed");
      }
      if (pending != null || stopping) break;
    }
    log(cycle, observed);
  }

  private void ack(JsonObject command, long cycle, JsonObject observed) {
    JsonObject ack = new JsonObject();
    ack.addProperty("v", 1);
    ack.add("seq", command.get("seq"));
    ack.add("kind", command.get("kind"));
    ack.addProperty("status", "ok");
    ack.addProperty("cycle_us", cycle);
    ack.add("observed", observed);
    if (!outbound.offer(JSON.toJson(ack))) fail("ack queue full");
  }

  private void addEvent(JsonObject source, long cycle) {
    JsonObject event = source.deepCopy();
    event.addProperty("session_id", env(ENV[2]));
    event.addProperty("observed_in_robot_at_us", cycle);
    event.addProperty("bridge_event_sequence", ++eventSequence);
    if (event.has("kind")) lastEventKind = event.get("kind").getAsString();
    events.add(JSON.toJson(event));
  }

  private void addDiagnostic(String reason, long cycle) {
    JsonObject event = new JsonObject();
    event.addProperty("kind", "diagnostic");
    event.addProperty("details", reason);
    addEvent(event, cycle);
  }

  private JsonObject observe() {
    JsonObject observed = new JsonObject();
    observed.addProperty("state_seq", stateSeq);
    observed.addProperty("mode", observedMode());
    observed.addProperty("enabled", RobotState.isEnabled());
    observed.addProperty("nt_proof", proof);
    JsonArray ports = new JsonArray();
    for (int p = 0; p < 6; p++) {
      GenericHID hid = DriverStation.getGenericHID(p);
      boolean connected = hid.isConnected();
      int axisMask = hid.getAxesAvailable();
      int povMask = hid.getPOVsAvailable();
      long buttonMask = hid.getButtonsAvailable();
      for (int i = 0; i < 12; i++) {
        axes[p][i] = (axisMask & (1 << i)) != 0 ? hid.getRawAxis(i) : 0;
        povs[p][i] = i < NATIVE_POVS && (povMask & (1L << i)) != 0
            ? povAngle(hid.getPOV(i)) : -1;
      }
      for (int i = 0; i < 32; i++) {
        // WPILib 2027 button indexes are zero-based on the wire-to-HAL boundary.
        buttons[p][i] = (buttonMask & (1L << i)) != 0 && hid.getRawButton(i);
      }
      JsonObject port = new JsonObject();
      port.addProperty("port", p);
      port.addProperty("connected", connected);
      port.add("axes", JSON.toJsonTree(axes[p]));
      port.add("buttons", JSON.toJsonTree(buttons[p]));
      port.add("povs", JSON.toJsonTree(povs[p]));
      ports.add(port);
    }
    observed.add("ports", ports);
    return observed;
  }

  private static String observedMode() {
    RobotMode mode = RobotState.getRobotMode();
    if (mode == RobotMode.AUTONOMOUS) return "autonomous";
    if (mode == RobotMode.TELEOPERATED) return "teleop";
    if (mode == RobotMode.UTILITY) return "test";
    return "disabled";
  }

  private static long povAngle(POVDirection direction) {
    if (direction == POVDirection.CENTER) return -1;
    Optional<org.wpilib.math.geometry.Rotation2d> angle = direction.getAngle();
    require(angle.isPresent(), "alpha POV has no angle");
    long degrees = Math.round(angle.get().getDegrees());
    return Math.floorMod(degrees, 360L);
  }

  private static POVDirection povDirection(long degrees) {
    // The wire carries rounded degrees; alpha POVDirection uses a DPAD bitmask, not degrees.
    return switch ((int) degrees) {
      case 0 -> POVDirection.UP;
      case 45 -> POVDirection.UP_RIGHT;
      case 90 -> POVDirection.RIGHT;
      case 135 -> POVDirection.DOWN_RIGHT;
      case 180 -> POVDirection.DOWN;
      case 225 -> POVDirection.DOWN_LEFT;
      case 270 -> POVDirection.LEFT;
      case 315 -> POVDirection.UP_LEFT;
      case -1 -> POVDirection.CENTER;
      default -> throw new IllegalStateException("WPILib Agent: invalid POV degrees");
    };
  }

  private void log(long cycle, JsonObject observed) {
    org.littletonrobotics.junction.Logger.recordOutput("WPILibAgent/CycleUs", cycle);
    // Contiguous count of logged robot cycles: a skipped number is a cycle the logger dropped.
    org.littletonrobotics.junction.Logger.recordOutput("WPILibAgent/CycleSequence", ++cycleSequence);
    org.littletonrobotics.junction.Logger.recordOutput("WPILibAgent/ObservedState", JSON.toJson(observed));
    org.littletonrobotics.junction.Logger.recordOutput("WPILibAgent/Events", events.toArray(String[]::new));
    org.littletonrobotics.junction.Logger.recordOutput("WPILibAgent/EventSequence", eventSequence);
    org.littletonrobotics.junction.Logger.recordOutput("WPILibAgent/LastEventKind", lastEventKind);
    for (int p = 0; p < 6; p++) {
      String key = "WPILibAgent/HID/" + p + "/";
      org.littletonrobotics.junction.Logger.recordOutput(key + "Axes", axes[p]);
      org.littletonrobotics.junction.Logger.recordOutput(key + "Buttons", buttons[p]);
      org.littletonrobotics.junction.Logger.recordOutput(key + "POVs", povs[p]);
      org.littletonrobotics.junction.Logger.recordOutput(key + "Connected",
          observed.getAsJsonArray("ports").get(p).getAsJsonObject().get("connected").getAsBoolean());
    }
  }

  private void apply(JsonObject state) {
    for (JsonElement element : state.getAsJsonArray("ports")) {
      JsonObject port = element.getAsJsonObject();
      int p = (int) integer(port.get("port"));
      boolean connected = port.get("connected").getAsBoolean();
      setAvailability(p, connected);
      DriverStationSim.setJoystickIsGamepad(p, connected);
      DriverStationSim.setJoystickGamepadType(p, connected ? GenericHID.HIDType.XBOX_360.value : 0);
      DriverStationSim.setJoystickName(p, connected ? "WPILib Agent Virtual Xbox" : "");
      for (int i = 0; i < 12; i++) {
        DriverStationSim.setJoystickAxis(p, i, connected ? port.getAsJsonArray("axes").get(i).getAsDouble() : 0);
        if (i < NATIVE_POVS) {
          DriverStationSim.setJoystickPOV(p, i,
              connected ? povDirection(port.getAsJsonArray("povs").get(i).getAsLong()) : POVDirection.CENTER);
        }
      }
      for (int i = 0; i < 32; i++) {
        DriverStationSim.setJoystickButton(p, i,
            connected && port.getAsJsonArray("buttons").get(i).getAsBoolean());
      }
    }
    applyModeAndEnable(state.get("mode").getAsString(), state.get("enabled").getAsBoolean());
    DriverStationDataJNI.notifyNewData();
  }

  private void applyModeAndEnable(String mode, boolean enabled) {
    require(!"disabled".equals(mode) || !enabled, "disabled cannot enable");
    DriverStationSim.setRobotMode(switch (mode) {
      case "autonomous" -> RobotMode.AUTONOMOUS;
      case "teleop" -> RobotMode.TELEOPERATED;
      case "test" -> RobotMode.UTILITY;
      default -> RobotMode.UNKNOWN;
    });
    DriverStationSim.setEnabled(enabled);
    DriverStationSim.setDsAttached(true);
    DriverStationSim.setFmsAttached(false);
    DriverStationSim.setEStop(false);
  }

  private void neutral() {
    applyModeAndEnable("disabled", false);
    for (int p = 0; p < 6; p++) {
      for (int i = 0; i < 12; i++) {
        DriverStationSim.setJoystickAxis(p, i, 0);
        if (i < NATIVE_POVS) DriverStationSim.setJoystickPOV(p, i, POVDirection.CENTER);
      }
      DriverStationDataJNI.setJoystickButtonsValue(p, 0L);
    }
    DriverStationDataJNI.notifyNewData();
  }

  @Override public void close() {
    if (closed) return;
    require(Thread.currentThread().threadId() == robotThread, "close called off robot thread");
    neutral();
    closed = true;
    try { socket.close(); } catch (IOException ignored) { /* Already failed/closed. */ }
    reader.interrupt();
    writer.interrupt();
    watchdog.interrupt();
    for (Thread thread : new Thread[] {reader, writer, watchdog}) {
      try { thread.join(250); } catch (InterruptedException ex) { Thread.currentThread().interrupt(); }
    }
    proofPublisher.close();
    NetworkTableInstance.getDefault().stopServer();
  }

  private static void validatePayload(String kind, JsonObject payload) {
    switch (kind) {
      case "heartbeat", "stop" -> fields(payload);
      case "marker" -> {
        fields(payload, "events");
        JsonArray events = payload.getAsJsonArray("events");
        require(events.size() <= 32, "too many events");
        for (JsonElement event : events) {
          require(event.isJsonObject(), "event must be object");
          JsonObject object = event.getAsJsonObject();
          require(object.has("kind") && string(object.get("kind")).length() <= 80, "invalid event kind");
          Set<String> allowed = Set.of("session_id", "run_id", "event_id", "kind", "origin",
              "host_monotonic_ns", "requested_at_ns", "accepted_at_ns", "observed_in_robot_at_us",
              "sim_time_us", "nt_server_time_us", "time_uncertainty_us", "details", "status");
          require(allowed.containsAll(object.keySet()), "unknown event field");
          if (object.has("session_id")) require(env(ENV[2]).equals(string(object.get("session_id"))), "foreign event");
        }
      }
      case "state" -> {
        fields(payload, "mode", "enabled", "ports", "lease_ms", "event_ids");
        String mode = string(payload.get("mode"));
        require(Set.of("disabled", "teleop", "autonomous", "test").contains(mode), "invalid mode");
        boolean enabled = bool(payload.get("enabled"));
        require(!mode.equals("disabled") || !enabled, "disabled cannot enable");
        long lease = integer(payload.get("lease_ms"));
        require(lease >= 40 && lease <= 5000, "invalid lease");
        JsonArray ids = payload.getAsJsonArray("event_ids");
        require(ids.size() <= 32, "too many event IDs");
        for (JsonElement id : ids) require(string(id).length() <= 128, "invalid event ID");
        JsonArray ports = payload.getAsJsonArray("ports");
        require(ports.size() == 6, "complete six-port state required");
        boolean[] seen = new boolean[6];
        for (JsonElement element : ports) {
          JsonObject port = element.getAsJsonObject();
          fields(port, "port", "connected", "axes", "buttons", "povs");
          long index = integer(port.get("port"));
          require(index >= 0 && index < 6 && !seen[(int) index], "invalid/repeated port");
          seen[(int) index] = true;
          bool(port.get("connected"));
          JsonArray axes = port.getAsJsonArray("axes");
          JsonArray buttons = port.getAsJsonArray("buttons");
          JsonArray povs = port.getAsJsonArray("povs");
          require(axes.size() == 12 && buttons.size() == 32 && povs.size() == 12, "invalid HID shape");
          for (JsonElement axis : axes) {
            require(axis.isJsonPrimitive() && axis.getAsJsonPrimitive().isNumber(), "axis must be number");
            double value = axis.getAsDouble();
            require(Double.isFinite(value) && value >= -1 && value <= 1, "invalid axis");
          }
          for (JsonElement button : buttons) bool(button);
          for (int i = 0; i < povs.size(); i++) {
            long value = integer(povs.get(i));
            require(value == -1 || (value >= 0 && value < 360 && value % 45 == 0), "invalid POV");
            require(i < NATIVE_POVS || value == -1, "alpha POV index unsupported");
          }
        }
      }
      default -> throw new IllegalStateException("unknown bridge kind");
    }
  }

  private static void fields(JsonObject object, String... names) {
    require(object != null && object.keySet().equals(Set.of(names)), "unexpected/missing fields");
  }
  private static String string(JsonElement value) {
    require(value != null && value.isJsonPrimitive() && value.getAsJsonPrimitive().isString(), "string required");
    return value.getAsString();
  }
  private static boolean bool(JsonElement value) {
    require(value != null && value.isJsonPrimitive() && value.getAsJsonPrimitive().isBoolean(), "boolean required");
    return value.getAsBoolean();
  }
  private static long integer(JsonElement value) {
    require(value != null && value.isJsonPrimitive() && value.getAsJsonPrimitive().isNumber()
        && value.getAsString().matches("-?(0|[1-9][0-9]*)"), "integer required");
    return Long.parseLong(value.getAsString());
  }

  /** Gson tree parsing alone silently overwrites duplicate keys; use a bounded strict reader. */
  private static JsonObject parse(String text) throws IOException {
    try (JsonReader reader = new JsonReader(new StringReader(text))) {
      reader.setStrictness(com.google.gson.Strictness.STRICT);
      JsonElement value = readValue(reader, 0);
      require(reader.peek() == JsonToken.END_DOCUMENT && value.isJsonObject(), "invalid JSON frame");
      return value.getAsJsonObject();
    }
  }
  private static JsonElement readValue(JsonReader reader, int depth) throws IOException {
    require(depth <= 16, "JSON nesting limit");
    return switch (reader.peek()) {
      case BEGIN_OBJECT -> {
        reader.beginObject();
        JsonObject object = new JsonObject();
        Set<String> names = new HashSet<>();
        while (reader.hasNext()) {
          String name = reader.nextName();
          require(names.add(name), "duplicate JSON key");
          object.add(name, readValue(reader, depth + 1));
        }
        reader.endObject();
        yield object;
      }
      case BEGIN_ARRAY -> {
        reader.beginArray();
        JsonArray array = new JsonArray();
        while (reader.hasNext()) array.add(readValue(reader, depth + 1));
        reader.endArray();
        yield array;
      }
      case STRING -> new JsonPrimitive(reader.nextString());
      case BOOLEAN -> new JsonPrimitive(reader.nextBoolean());
      case NUMBER -> new JsonPrimitive(new java.math.BigDecimal(reader.nextString()));
      case NULL -> { reader.nextNull(); yield com.google.gson.JsonNull.INSTANCE; }
      default -> throw new IOException("invalid JSON token");
    };
  }
}