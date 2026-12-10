import os
from pathlib import Path
import subprocess
import uuid
import zipfile


def run_probe(lab, build_path, output, class_name, *arguments):
    build = Path(build_path).resolve()
    source = (Path(__file__).resolve().parents[2] / "scripts/support" / (class_name + ".java"))
    runtime, classes = output / "runtime", output / "classes"
    runtime.mkdir(parents=True)
    classes.mkdir()
    with zipfile.ZipFile(build / "ai-task-platform-0.1.0-SNAPSHOT.jar") as archive:
        for name in archive.namelist():
            if name.startswith("BOOT-INF/lib/") and name.endswith(".jar"):
                (runtime / Path(name).name).write_bytes(archive.read(name))
    classpath = os.pathsep.join((str(build / "classes"), str(runtime.resolve() / "*")))
    subprocess.run(["javac", "--release", "17", "-cp", classpath, "-d", str(classes), str(source)], check=True)
    worker = lab.container("worker-a")
    remote = f"/tmp/p1-probe-{uuid.uuid4().hex[:12]}"
    lab.docker("exec", worker, "mkdir", remote)
    lab.docker("cp", str(classes.resolve()) + os.sep + ".", f"{worker}:{remote}")
    return lab.docker("exec", worker, "java", "-Xmx128m", "-XX:ActiveProcessorCount=2",
                      f"-Dloader.path={remote}", f"-Dloader.main=lease.{class_name}", "-cp",
                      "/opt/app/platform.jar", "org.springframework.boot.loader.launch.PropertiesLauncher",
                      *arguments, timeout=90)
