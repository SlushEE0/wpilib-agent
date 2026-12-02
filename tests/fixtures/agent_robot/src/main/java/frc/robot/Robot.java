package frc.robot;

import edu.wpi.first.wpilibj.DriverStation;
import edu.wpi.first.wpilibj.RobotBase;
import edu.wpi.first.wpilibj2.command.CommandScheduler;
import edu.wpi.first.wpilibj2.command.Commands;
import edu.wpi.first.wpilibj2.command.SubsystemBase;
import edu.wpi.first.wpilibj2.command.button.Trigger;
import frc.robot.simagent.AgentSimBridge;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;
import org.littletonrobotics.junction.LogTable;
import org.littletonrobotics.junction.LoggedRobot;
import org.littletonrobotics.junction.Logger;
import org.littletonrobotics.junction.inputs.LoggableInputs;
import org.littletonrobotics.junction.networktables.NT4Publisher;
import org.littletonrobotics.junction.wpilog.WPILOGReader;
import org.littletonrobotics.junction.wpilog.WPILOGWriter;
import org.littletonrobotics.junction.wpilog.WPILOGWriter.AdvantageScopeOpenBehavior;

/** Real WPILib scheduling and AK logging, with synthetic desktop IO only. */
public final class Robot extends LoggedRobot {
  private final boolean replay = Boolean.getBoolean("replay");
  private final VelocityPlant plant = new VelocityPlant();
  private final VelocityInputs inputs = new VelocityInputs();
  private AgentSimBridge bridge;
  private final SubsystemBase drive;
  private double setpointMps;
  private String command = "idle";

  public Robot() {
    AgentSimBridge.requireMode(replay ? "replay" : "sim");
    AgentSimBridge.configureRobot();
    if (!RobotBase.isSimulation()) {
      throw new IllegalStateException("The fixture has no physical IO implementation");
    }

    Logger.recordMetadata("Fixture", "WPILib Agent native fixture");
    Logger.recordMetadata("RuntimeMode", replay ? "REPLAY" : "SIM");
    if (replay) {
      Path source = requiredPath("replayLog");
      Path output = requiredPath("replayOutput");
      if (!Files.isRegularFile(source, LinkOption.NOFOLLOW_LINKS)
          || Files.exists(output, LinkOption.NOFOLLOW_LINKS)
          || source.equals(output)
          || !source.toString().endsWith(".wpilog")
          || !output.toString().endsWith(".wpilog")) {
        throw new IllegalArgumentException("Replay requires an existing input and a new .wpilog output");
      }
      setUseTiming(false);
      Logger.setReplaySource(
          new WPILOGReader(source.toString()) {
            @Override
            public void end() {
              super.end();
              System.out.println("WPILIB_AGENT_REPLAY_END");
            }
          });
      Logger.addDataReceiver(new WPILOGWriter(output.toString(), AdvantageScopeOpenBehavior.NEVER));
    } else {
      Path directory = requiredPath("logDirectory");
      Path output = directory.resolve("robot.wpilog");
      if (!Files.isDirectory(directory, LinkOption.NOFOLLOW_LINKS)
          || Files.exists(output, LinkOption.NOFOLLOW_LINKS)) {
        throw new IllegalArgumentException("SIM requires a run-owned directory with no existing robot.wpilog");
      }
      Logger.addDataReceiver(new WPILOGWriter(output.toString(), AdvantageScopeOpenBehavior.NEVER));
      Logger.addDataReceiver(new NT4Publisher());
    }
    Logger.start();
    if (replay) {
      AgentSimBridge.replayReady();
    }
    System.out.println("WPILIB_AGENT_FIXTURE_CONSOLE_MARKER");

    drive = new SubsystemBase() {};
    drive.setName("FixtureVelocity");
    new Trigger(() -> DriverStation.isTeleopEnabled() && button(1))
        .whileTrue(
            Commands.runEnd(
                    () -> setDemand(-axis1(), "forward"),
                    () -> setDemand(0.0, "idle"),
                    drive)
                .withName("FixtureForward"));
    new Trigger(() -> DriverStation.isTeleopEnabled() && button(2))
        .whileTrue(
            Commands.runEnd(
                    () -> setDemand(-0.4, "reverse"),
                    () -> setDemand(0.0, "idle"),
                    drive)
                .withName("FixtureReverse"));
  }

  private static Path requiredPath(String property) {
    String value = System.getProperty(property);
    if (value == null || value.isBlank()) {
      throw new IllegalArgumentException("Missing required system property: " + property);
    }
    Path path = Path.of(value).normalize();
    if (!path.isAbsolute()) {
      throw new IllegalArgumentException(property + " must be absolute");
    }
    return path;
  }

  private static double axis1() {
    return DriverStation.getStickAxisCount(0) > 1 ? DriverStation.getStickAxis(0, 1) : 0.0;
  }

  private static boolean button(int index) {
    return DriverStation.getStickButtonCount(0) >= index && DriverStation.getStickButton(0, index);
  }

  private void setDemand(double value, String name) {
    setpointMps = value;
    command = name;
  }

  @Override
  public void simulationInit() {
    if (!replay && RobotBase.isSimulation() && "sim".equals(AgentSimBridge.guardedMode())) {
      bridge = AgentSimBridge.open(this);
    }
  }

  @Override
  public void robotPeriodic() {
    if (bridge != null) {
      bridge.tick();
    }
    CommandScheduler.getInstance().run();
    // Cancellation and disabled transitions cannot leave demand latched.
    if (!DriverStation.isTeleopEnabled()) {
      setDemand(0.0, "idle");
    }
    if (!replay) {
      inputs.velocityMps = plant.update(setpointMps);
    }
    Logger.processInputs("Fixture/IO", inputs);
    Logger.recordOutput("Fixture/SetpointMps", setpointMps, "m/s");
    Logger.recordOutput("Fixture/VelocityMps", inputs.velocityMps, "m/s");
    Logger.recordOutput("Fixture/Command", command);
    Logger.recordOutput("Fixture/Axis1", axis1());
    Logger.recordOutput("Fixture/Button1", button(1));
    Logger.recordOutput("Fixture/Button2", button(2));
    Logger.recordOutput("Fixture/Pov0", DriverStation.getStickPOVCount(0) > 0
        ? DriverStation.getStickPOV(0, 0) : -1);
    Logger.recordOutput("Fixture/Enabled", DriverStation.isEnabled());
    Logger.recordOutput("Fixture/Mode", DriverStation.isDisabled() ? "disabled"
        : DriverStation.isAutonomous() ? "autonomous"
        : DriverStation.isTest() ? "test" : "teleop");
  }

  @Override
  public void close() {
    if (bridge != null) {
      bridge.close();
    }
    CommandScheduler.getInstance().cancelAll();
    CommandScheduler.getInstance().unregisterSubsystem(drive);
    Logger.end();
    super.close();
  }

  private static final class VelocityInputs implements LoggableInputs {
    private double velocityMps;

    @Override
    public void toLog(LogTable table) {
      table.put("VelocityMps", velocityMps);
    }

    @Override
    public void fromLog(LogTable table) {
      velocityMps = table.get("VelocityMps", 0.0);
    }
  }
}
