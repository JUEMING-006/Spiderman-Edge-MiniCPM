"""Compile the pure-Java EDGE2 ticket parser and exercise synthetic tickets.

No APK install, phone, network or real credential is involved.
"""
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
PIN = "a" * 64
TOKEN = "A" * 43
DEADLINE = "2000000000000"  # fixed future epoch ms for synthetic tests


def ticket(*, version="EDGE2", ip="192.168.1.7", port="45678", pin=PIN, token=TOKEN,
           purpose="video", flags="VPS", deadline=DEADLINE):
    if version == "EDGE1":
        return f"EDGE1|{ip}|{port}|{pin}|{token}"
    return f"EDGE2|{ip}|{port}|{pin}|{token}|{purpose}|{flags}|{deadline}"


HARNESS = r"""
package cn.spiderman.edgewatch;

public class ParserTest {
  static void ok(String label, String message, String purpose, String flags) {
    Session.Ticket t = Session.parseTicket(message, 1700000000000L);
    if (t == null) throw new AssertionError("rejected " + label);
    if (!purpose.equals(t.purpose) || !flags.equals(t.flags))
      throw new AssertionError("fields " + label + " " + t.purpose + " " + t.flags);
    if ("video".equals(purpose) != t.canVideo()) throw new AssertionError("video " + label);
    if (!t.line.startsWith(purpose.equals("video") && label.startsWith("legacy") ? "EDGE1|" : "EDGE2|"))
      throw new AssertionError("line " + label);
    if (Session.ticket(message) == null) throw new AssertionError("ticket() " + label);
  }
  static void bad(String label, String message) {
    if (Session.parseTicket(message, 1700000000000L) != null)
      throw new AssertionError("accepted " + label);
  }
  public static void main(String[] args) {
    String pin = "a".repeat(64), token = "A".repeat(43), dl = "2000000000000";
    String base = "EDGE2|192.168.1.7|45678|" + pin + "|" + token + "|";
    ok("video", base + "video|VPS|" + dl, "video", "VPS");
    ok("video-v", base + "video|V|" + dl, "video", "V");
    ok("video-vp", base + "video|VP|" + dl, "video", "VP");
    ok("video-vs", base + "video|VS|" + dl, "video", "VS");
    ok("speak", base + "speak|P|" + dl, "speak", "P");
    ok("talk", base + "talk|PS|" + dl, "talk", "PS");
    ok("legacy", "EDGE1|192.168.1.7|45678|" + pin + "|" + token, "video", "VPS");
    ok("prefixed-multiline", "【松果独立值守】" + base + "speak|P|" + dl + "\n语音喊话：120 秒内有效", "speak", "P");
    ok("loopback", "EDGE2|127.0.0.1|45678|" + pin + "|" + token + "|talk|PS|" + dl, "talk", "PS");
    bad("speak-video-flag", base + "speak|VP|" + dl);
    bad("speak-no-flag", base + "speak|-|" + dl);
    bad("talk-missing-site", base + "talk|P|" + dl);
    bad("talk-missing-phone", base + "talk|S|" + dl);
    bad("video-missing-v", base + "video|P|" + dl);
    bad("video-wrong-order", base + "video|VSP|" + dl);
    bad("expired", base + "speak|P|1699999999999");
    bad("public-ip", "EDGE2|8.8.8.8|45678|" + pin + "|" + token + "|talk|PS|" + dl);
    bad("bad-port", "EDGE2|192.168.1.7|65536|" + pin + "|" + token + "|talk|PS|" + dl);
    bad("short-pin", "EDGE2|192.168.1.7|45678|abc|" + token + "|talk|PS|" + dl);
    bad("short-token", "EDGE2|192.168.1.7|45678|" + pin + "|abc|talk|PS|" + dl);
    bad("unknown-purpose", base + "listen|P|" + dl);
    bad("trailing-junk", base + "talk|PS|" + dl + " extra");
    bad("edg1-as-audio", "EDGE1|192.168.1.7|45678|" + pin + "|" + token + " extra");
    System.out.println("parser-ok");
  }
}
"""


class AndroidReleaseTests(unittest.TestCase):
    def test_manifest_tracks_board_release_and_upgrades_old_apk(self):
        app = (ROOT / "board/edge/app.yaml").read_text("utf-8").splitlines()
        version = next(line.split(":", 1)[1].strip() for line in app if line.startswith("version:"))
        manifest = ElementTree.parse(ROOT / "android/AndroidManifest.xml").getroot()
        android = "{http://schemas.android.com/apk/res/android}"
        self.assertEqual(manifest.get(android + "versionName"), version)
        self.assertGreater(int(manifest.get(android + "versionCode")), 2)


@unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "JDK needed for Java parser check")
class AndroidTicketTests(unittest.TestCase):
    def test_edge2_and_legacy_ticket_parsing(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            harness = folder / "ParserTest.java"
            harness.write_text(HARNESS, "utf-8")
            subprocess.run(["javac", "-encoding", "UTF-8", "-d", tmp,
                            str(ROOT / "android/Session.java"), str(harness)],
                           check=True, capture_output=True, timeout=40)
            result = subprocess.run(["java", "-cp", tmp, "cn.spiderman.edgewatch.ParserTest"],
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr[-800:])
            self.assertIn("parser-ok", result.stdout)


if __name__ == "__main__":
    unittest.main()
