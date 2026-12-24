"""Build a local test APK with the installed Android SDK. No phone access."""
import os
from pathlib import Path
import secrets
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]


def build():
    sdk = Path(os.environ.get("ANDROID_HOME") or Path.home() / "AppData/Local/Android/Sdk")
    java = Path(os.environ.get("JAVA_HOME") or Path.home() / ".jdks/ms-21.0.12")
    tools = sdk / "build-tools/36.0.0"
    android = sdk / "platforms/android-35/android.jar"
    src = ROOT / "android"
    output = ROOT / ".spiderman/android"
    output.mkdir(parents=True, exist_ok=True)
    key, password = output / "dev.p12", output / "dev.password"
    apk = output / "EdgeWatch.apk"
    if not key.exists() and not password.exists():
        password.write_text(secrets.token_hex(24), "ascii")
    env = dict(os.environ, JAVA_HOME=str(java), EDGE_PASS=password.read_text("ascii"))
    suffix = ".bat" if os.name == "nt" else ""
    exe = ".exe" if os.name == "nt" else ""
    def run(*args):
        subprocess.run(list(map(str, args)), env=env, check=True)

    if not key.exists():
        run(java / ("bin/keytool"+exe), "-genkeypair", "-keystore", key, "-alias", "edge",
            "-dname", "CN=Local Edge Watch", "-keyalg", "RSA", "-keysize", "3072",
            "-validity", "3650", "-storepass:env", "EDGE_PASS")
    with TemporaryDirectory(dir=output) as tmp:
        work = Path(tmp)
        raw, aligned = work / "raw.apk", work / "aligned.apk"
        run(tools / ("aapt2"+exe), "link", "-I", android, "--manifest", src/"AndroidManifest.xml", "-o", raw)
        run(java / ("bin/javac"+exe), "-encoding", "UTF-8", "--release", "8",
            "-classpath", android, "-d", work, *sorted(src.glob("*.java")))
        run(tools / ("d8"+suffix), "--lib", android, "--min-api", "26", "--output", work,
            *work.rglob("*.class"))
        with ZipFile(raw, "a") as z:
            z.write(work / "classes.dex", "classes.dex")
        run(tools / ("zipalign"+exe), "-f", "4", raw, aligned)
        signer = tools / ("apksigner"+suffix)
        run(signer, "sign", "--ks", key, "--ks-pass", "env:EDGE_PASS", "--out", work/"signed.apk", aligned)
        run(signer, "verify", "--verbose", work/"signed.apk")
        shutil.copyfile(work/"signed.apk", apk)
    print(apk)


if __name__ == "__main__":
    build()
