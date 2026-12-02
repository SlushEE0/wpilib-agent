package frc.robot;

import edu.wpi.first.math.MatBuilder;
import edu.wpi.first.math.Nat;
import edu.wpi.first.math.numbers.N1;
import edu.wpi.first.math.system.LinearSystem;
import edu.wpi.first.wpilibj.simulation.LinearSystemSim;

/** Unit-gain first-order velocity response with a 0.2 second time constant. */
final class VelocityPlant {
  static final double TIME_CONSTANT_S = 0.2;
  static final double PERIOD_S = 0.02;

  private final LinearSystemSim<N1, N1, N1> simulation =
      new LinearSystemSim<>(
          new LinearSystem<>(
              MatBuilder.fill(Nat.N1(), Nat.N1(), -1.0 / TIME_CONSTANT_S),
              MatBuilder.fill(Nat.N1(), Nat.N1(), 1.0 / TIME_CONSTANT_S),
              MatBuilder.fill(Nat.N1(), Nat.N1(), 1.0),
              MatBuilder.fill(Nat.N1(), Nat.N1(), 0.0)));

  double update(double setpointMps) {
    simulation.setInput(0, setpointMps);
    simulation.update(PERIOD_S);
    return simulation.getOutput(0);
  }
}
