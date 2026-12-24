"""Deterministic fixtures only. No credentials or external transports."""
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from spiderman.agent.minicpm import MiniCPM
from spiderman.app.watch import WatchError
from spiderman.app.watch_zones import assess, load_zones, parse_zones


WINDOW = dict(kind="ignore", name="窗边", left=0, top=0, right=20, bottom=40)
DESK = dict(kind="focus", name="工作台", left=40, top=40, right=70, bottom=75)
MASK = dict(kind="privacy", name="屏幕", left=30, top=30, right=70, bottom=80)


class RuleTests(unittest.TestCase):
    def test_region_validation(self):
        for invalid in (None, {}, [WINDOW]*7, [WINDOW, WINDOW | {"name": " 窗边 "}],
                        [WINDOW | {"kind": "everything"}], [WINDOW | {"bottom": 101}],
                        [WINDOW | {"top": False}], [WINDOW | {"right": 1}],
                        [WINDOW | {"right": 1.2}], [WINDOW | {"name": ""}],
                        [WINDOW | {"unexpected": 1}], [{}]):
            with self.subTest(invalid=invalid), self.assertRaises(WatchError):
                parse_zones(invalid)
        self.assertEqual(parse_zones([WINDOW])[0].pixels((101, 101)), (0, 0, 21, 41))

    def test_only_fully_enclosed_local_light_can_be_muted(self):
        zones = parse_zones([WINDOW])
        box = (0, 0, 20, 40)
        self.assertTrue(assess("up", [box], zones).muted)
        for boxes in ([], [(0, 0, 21, 40)], [box, (50, 50, 60, 60)]):
            self.assertFalse(assess("up", boxes, zones).muted)
        for kind in ("person", "cover", "fire", "smoke"):
            self.assertFalse(assess(kind, [box], zones).muted)
        overlap = parse_zones([WINDOW, DESK | {"left": 19, "top": 39}])
        risk = assess("up", [box], overlap)
        self.assertFalse(risk.muted)
        self.assertEqual(risk.level, "重点")
        self.assertIn("工作台", risk.reasons[0])

    def test_corrupt_file_fails_closed(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.zones.json"
            for value in ("{", "{}", '{"zones":[],"zones":[]}'):
                path.write_text(value, encoding="utf8")
                with self.assertRaises(WatchError):
                    load_zones(path)

    def test_model_accepts_only_watch_cues(self):
        def call(content, model="fixture", finish="stop"):
            def transport(payload):
                text, image = payload["messages"][0]["content"]
                self.assertIn("watch-scene", text["text"])
                self.assertEqual(image["image_url"]["url"], "data:image/jpeg;base64,YWJj")
                return dict(model=model, choices=[dict(message=dict(content=content), finish_reason=finish)])
            return MiniCPM(model_id="fixture", transport=transport).inspect_watch(b"abc")
        good = json.dumps(dict(target="watch-scene", state="reflection"))
        self.assertEqual(call(good), "疑似反光")
        for bad in (good.replace("reflection", "safe"), good.replace("watch-scene", "desk-lamp"),
                    good[:-1]+', "state": "smoke"}', good[:-1]+', "command": "close"}', "invalid"):
            with self.assertRaises(ValueError):
                call(bad)
        with self.assertRaises(ValueError):
            call(good, model="other")
        with self.assertRaises(ValueError):
            call(good, finish="length")


@unittest.skipUnless(find_spec("PIL"), "optional imaging")
class StudioTests(unittest.TestCase):
    def test_persistence_and_failed_write_are_atomic(self):
        from spiderman.mocks.center import Studio
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            s = Studio(settings_path=path)
            self.addCleanup(s.history.db.close)
            s.set_zones([MASK])
            with patch("spiderman.app.center_settings.os.replace", side_effect=OSError):
                with self.assertRaises(WatchError):
                    s.set_zones([])
            other = Studio(settings_path=path, seed=True)
            self.addCleanup(other.history.db.close)
            self.assertEqual(other.zones, s.zones)
            self.assertEqual(other.video(0).getpixel((320, 240)), (12, 16, 20))
            self.assertEqual(json.loads(s.zone_path.read_text("utf8")), {"zones": [MASK]})

    def test_risk_uses_a_limited_window_and_preserves_priority(self):
        from spiderman.mocks.center import Studio
        s = Studio(clock=lambda: 0)
        self.addCleanup(s.history.db.close)
        s.change("person")
        s.offset += 60000
        s.change("cover")
        first = s.state()["events"][0]
        self.assertEqual(first["priority"], "紧急")
        s.change("normal")
        s.offset += 1
        s.change("cover")
        self.assertEqual(s.state()["events"][0]["priority"], "重点")
        s.set_zones([DESK])
        s.change("person")
        self.assertEqual(s.state()["events"][0]["priority"], "紧急")
        s.set_zones([])
        self.assertEqual(s.state()["events"][0]["priority"], "紧急")
        s.change("cover")
        self.assertEqual(s.state()["events"][0]["alert"], "已提醒")
        s.connection(False)
        s.connection(True)
        self.assertIsNone(s.last_person)
