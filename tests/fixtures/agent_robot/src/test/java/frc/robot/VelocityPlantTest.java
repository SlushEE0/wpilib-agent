package frc.robot;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

import org.junit.jupiter.api.Test;

class VelocityPlantTest {
  @Test
  void stationaryWithoutDemand() {
    VelocityPlant plant = new VelocityPlant();
    for (int cycle = 0; cycle < 100; cycle++) {
      assertEquals(0.0, plant.update(0.0), 1e-12);
    }
  }

  @Test
  void followsFirstOrderForwardDemandAndRelease() {
    VelocityPlant plant = new VelocityPlant();
    double velocity = plant.update(0.6);
    assertEquals(0.6 * (1.0 - Math.exp(-0.02 / 0.2)), velocity, 1e-9);
    for (int cycle = 1; cycle < 50; cycle++) {
      velocity = plant.update(0.6);
    }
    assertEquals(0.6 * (1.0 - Math.exp(-1.0 / 0.2)), velocity, 1e-9);
    assertTrue(velocity > 0.45 && velocity < 0.7);
    for (int cycle = 0; cycle < 50; cycle++) {
      velocity = plant.update(0.0);
    }
    assertTrue(Math.abs(velocity) < 0.05);
  }

  @Test
  void reverseDemandHasNegativeResponse() {
    VelocityPlant plant = new VelocityPlant();
    assertTrue(plant.update(-0.4) < 0.0);
  }
}
