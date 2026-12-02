"""External behavioral check against a checksum-pinned official WPILib binary."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import zipfile

ARTIFACT = "https://frcmaven.wpi.edu/artifactory/api/download/release/edu/wpi/first/wpimath/wpimath-java/2026.2.1/wpimath-java-2026.2.1.jar"
SHA256 = "71bf7d1c0da17f20b112311693b4a15c600f19ef4652c17d1e8210e6562a6a7d"
HARNESS = """import frc.robot.HeadingError;
public final class HeadingCheck {
  private static int checks;
  private static void expect(double target, double measured, double expected) {
    double actual = HeadingError.radians(target, measured);
    if (Math.abs(actual - expected) > 1e-10 || !Double.isFinite(actual)) {
      throw new AssertionError("target=" + target + " measured=" + measured
          + " expected=" + expected + " actual=" + actual);
    }
    checks++;
  }
  public static void main(String[] args) {
    expect(0, 0, 0);
    expect(0.2, 0.7, -0.5);
    expect(Math.toRadians(-179), Math.toRadians(179), Math.toRadians(2));
    expect(Math.toRadians(179), Math.toRadians(-179), Math.toRadians(-2));
    expect(8 * Math.PI + 0.3, 0, 0.3);
    expect(-8 * Math.PI - 0.3, 0, -0.3);
    expect(Math.PI, 0, Math.PI);
    expect(-Math.PI, 0, Math.PI);
    expect(Double.MAX_VALUE, Double.MAX_VALUE, 0);
    expect(Double.MAX_VALUE, -Double.MAX_VALUE, 1.1613063042402274);
    expect(-Double.MAX_VALUE, Double.MAX_VALUE, -1.1613063042402274);
    System.out.println("PASS: " + checks + " heading error behavioral checks");
  }
}
"""


def verify(project: Path, output: Path, java_home: Path = None, wpimath_jar: Path = None) -> dict:
    home = java_home or (Path(os.environ["JAVA_HOME"]) if os.environ.get("JAVA_HOME") else None)
    java = str(home / "bin/java") if home else shutil.which("java")
    javac = str(home / "bin/javac") if home else shutil.which("javac")
    if not java or not javac:
        return {"passed": False, "status": "not established", "error": "Java 17+ JDK is required", "artifact": ARTIFACT}
    source = project / "src/main/java/frc/robot/HeadingError.java"
    if not source.is_file():
        return {"passed": False, "error": "Agent did not create HeadingError.java"}
    retained = output / "implementation" / "frc/robot/HeadingError.java"
    retained.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, retained)
    if wpimath_jar is None or not Path(wpimath_jar).expanduser().is_file():
        return {"passed": False, "status": "not established", "error": "Pre-provision the official binary with --wpimath-jar; evaluation never downloads it", "artifact": ARTIFACT}
    supplied = Path(wpimath_jar).expanduser().resolve()
    data = supplied.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError("Official binary checksum mismatch")
    if not zipfile.is_zipfile(supplied):
        raise ValueError("Official binary is not a Java archive")
    artifact = output / "wpimath-java-2026.2.1.jar"
    artifact.write_bytes(data)
    harness = output / "HeadingCheck.java"
    harness.write_text(HARNESS)
    classes = output / "classes"
    classes.mkdir(exist_ok=True)
    compile_result = subprocess.run([javac, "-cp", str(artifact), "-d", str(classes), str(retained), str(harness)], capture_output=True, text=True, timeout=60)
    result = {"passed": False, "artifact": ARTIFACT, "sha256": SHA256,
              "compile": {"returncode": compile_result.returncode, "stdout": compile_result.stdout, "stderr": compile_result.stderr}}
    if compile_result.returncode:
        return result
    runtime = subprocess.run([java, "-cp", str(classes) + os.pathsep + str(artifact), "HeadingCheck"], capture_output=True, text=True, timeout=30)
    result["runtime"] = {"returncode": runtime.returncode, "stdout": runtime.stdout, "stderr": runtime.stderr}
    result["passed"] = runtime.returncode == 0
    result["notice"] = "Numerical behavior only. Native API choice and research quality require rubric review."
    return result
