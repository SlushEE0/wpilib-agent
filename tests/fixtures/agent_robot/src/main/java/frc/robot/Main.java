package frc.robot;

import edu.wpi.first.wpilibj.RobotBase;
import frc.robot.simagent.AgentSimBridge;

/** Desktop-only native fixture; it cannot be launched as an unowned robot. */
public final class Main {
  private Main() {}

  public static void main(String... args) {
    AgentSimBridge.validateLaunch();
    if (AgentSimBridge.guardedMode() == null) {
      throw new IllegalStateException("The agent fixture requires an owned sim or replay launch");
    }
    RobotBase.startRobot(
        () -> {
          AgentSimBridge.prepareRobot();
          return new Robot();
        });
  }
}
