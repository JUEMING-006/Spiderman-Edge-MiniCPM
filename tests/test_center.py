"""One synthetic Feishu operator and one local viewing session. No external I/O."""
from importlib.util import find_spec
import unittest


@unittest.skipUnless(all(find_spec(p) for p in ("aiohttp", "aiortc", "PIL")), "optional media")
class CenterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from aiohttp.test_utils import TestClient, TestServer
        from spiderman.app.center import Center

        self.center = Center()
        self.client = await self.enterAsyncContext(TestClient(TestServer(self.center.application())))
        self.headers = {"Origin": str(self.client.make_url("/")).rstrip("/")}
        auth = await self.post("enter", ticket=self.center.entry.token)
        self.headers["X-Studio"] = auth["session"]
        self.state = await self.post("state")

    async def post(self, op, status=200, **data):
        response = await self.client.post("/api", json=dict(op=op, **data), headers=self.headers)
        self.assertEqual(response.status, status)
        if status == 200:
            return await response.json()

    def button(self, name):
        return next(b["value"] for row in self.state["menu"]["elements"]
                    for b in row.get("actions", []) if b["value"]["command"] == name)

    async def test_event_list_has_ordered_synthetic_thumbnails(self):
        from base64 import b64decode
        from io import BytesIO
        from PIL import Image

        rows = self.state["events"]
        self.assertEqual([r["kind"] for r in rows], ["cover", "up", "person"])
        self.assertGreater(self.state["previewAt"], rows[0]["at"])
        self.assertGreater(rows[0]["at"], rows[1]["at"])
        for row in rows:
            with Image.open(BytesIO(b64decode(row["thumbnail"].split(",")[1]))) as thumb:
                self.assertEqual(thumb.size, (168, 126))
        await self.post("scene", kind="smoke")
        updated = await self.post("state")
        self.assertEqual(updated["events"][1:], rows)

    async def test_page_no_media_permissions_or_unbound_controls(self):
        root = await self.client.get("/")
        self.assertIn("microphone=()", root.headers["Permissions-Policy"])
        self.assertNotIn(self.center.entry.token, await root.text())
        for endpoint in ("/center.js", "/center.css"):
            self.assertEqual((await self.client.get(endpoint)).status, 200)
        await self.post("enter", 403, ticket=self.center.entry.token)
        resp = await self.client.post("/api", json={"op":"state"}, headers={"Origin":self.headers["Origin"]})
        self.assertEqual(resp.status, 403)
        resp = await self.client.post("/api", json={"op":"state"}, headers=self.headers | {"Origin":"null"})
        self.assertEqual(resp.status, 403)
        self.center.expires = 0
        await self.post("state", 403)

    async def test_control_menu_rotation_and_person_photo_refusal(self):
        button = self.button("拍照")
        await self.post("button", 409, value=button | {"code":"old"})
        await self.post("button", 400, value=button | {"command":"invalid"})
        photo = await self.post("button", value=button)
        self.assertTrue(photo["photo"].startswith("data:image/jpeg;base64,"))
        person = await self.post("scene", kind="person")
        self.assertEqual(person["events"][0]["kind"], "person")
        await self.post("button", 409, value=button)
        self.state = await self.post("button", value=self.button("关闭值守"))
        self.assertNotIn("preview", self.state)
        await self.post("scene", 409, kind="fire")
        self.state = await self.post("button", value=self.button("开启值守"))
        await self.post("button", 409, value=button)

    async def test_review_requires_later_distinct_frame_and_explicit_review(self):
        code = self.state["events"][0]["code"]
        original = (await self.post("detail", code=code))["detail"]
        handle, compare = original["buttons"]
        await self.post("event", 409, code=code, value=compare)
        await self.post("review", 409, code=code, result="已查看")
        await self.post("event", 400, code=code, value=handle | {"code":"Rbad"})
        for _ in range(2):
            record = (await self.post("event", code=code, value=handle))["detail"]
            self.assertIsNotNone(record["handled"])
            self.assertIsNone(record["compared"])
        result = (await self.post("event", code=code, value=compare))["detail"]
        row = self.center.studio.event(code)
        self.assertGreater(row["new_at"], row["requested"])
        self.assertNotEqual(row["new_task"], row["task"])
        self.assertNotEqual(row["new_evidence"], row["evidence"])
        self.assertNotEqual(result["original"], result["after"])
        self.assertEqual(result["review"], "待查看")
        await self.post("event", 409, code=code, value=compare)
        marked = await self.post("review", code=code, result="已查看")
        self.assertEqual(marked["detail"]["review"], "已查看")

    async def test_zones_and_urgent_events(self):
        window = dict(name="窗边", kind="ignore", left=0, top=0, right=20, bottom=40)
        await self.post("zones", 409, zones=[window | {"top": -1}])
        session = await self.post("button", value=self.button("查看现场"))
        self.assertIn("viewer", session)
        await self.post("zones", 409, zones=[window])
        self.center.media.grant.claim(session["viewer"])
        await self.post("zones", 409, zones=[window])
        await self.post("end")
        before = await self.post("zones", zones=[window])
        muted = await self.post("scene", kind="window")
        self.assertEqual(muted["notices"], before["notices"])
        self.assertEqual(muted["events"][0]["phase"], "仅记录")
        self.assertEqual(muted["notice"], "区域忽略")
        self.assertEqual((await self.post("scene", kind="up"))["notice"], "已提醒")
        await self.post("zones", zones=[window | {"right": 100, "bottom": 100}])
        for kind in ("fire", "smoke", "fire"):
            urgent = await self.post("scene", kind=kind)
            self.assertEqual(urgent["notice"], "已提醒")
            self.assertEqual(urgent["events"][0]["priority"], "紧急")

    async def test_privacy_covers_existing_and_future_media(self):
        from base64 import b64decode
        from io import BytesIO
        from PIL import Image

        def assert_masked(url):
            with Image.open(BytesIO(b64decode(url.split(",")[1]))) as image:
                pixel = image.getpixel((image.width//2, image.height//2))
                self.assertTrue(all(abs(a-b) < 4 for a,b in zip(pixel, (12,16,20))), pixel)

        code = self.state["events"][1]["code"]
        detail = (await self.post("inspect", code=code))["detail"]
        for value in detail["buttons"]:
            await self.post("event", code=code, value=value)
        mask = dict(name="屏幕", kind="privacy", left=30, right=70, top=20, bottom=80)
        self.state = await self.post("zones", zones=[mask])
        self.assertEqual(self.center.studio.video(0).getpixel((320,240)), (12,16,20))
        assert_masked(self.state["preview"])
        assert_masked(self.state["events"][1]["thumbnail"])
        assert_masked((await self.post("button", value=self.button("拍照")))["photo"])
        fresh = (await self.post("scene", kind="smoke"))["events"][0]
        assert_masked(fresh["thumbnail"])
        await self.post("zones", zones=[])
        for key in (fresh["code"], code):
            entry = (await self.post("detail", code=key))["detail"]
            assert_masked(entry["original"])
            if key == code:
                assert_masked(entry["after"])
            self.assertFalse(entry["observation"])
            await self.post("inspect", 409, code=key)

    async def test_model_cannot_replace_manual_review_or_follow_current_scene(self):
        from unittest.mock import patch
        from spiderman.mocks.center import simulate_observation

        code = self.state["events"][0]["code"]
        original = self.center.studio.event(code)
        changed = await self.post("scene", kind="fire")
        with patch("spiderman.mocks.center.simulate_observation", wraps=simulate_observation) as model:
            await self.post("inspect", 409, code=self.state["events"][2]["code"])
            for _ in range(2):
                result = await self.post("inspect", code=code)
                self.assertEqual(result["events"], changed["events"])
                self.assertEqual(result["notices"], changed["notices"])
                self.assertEqual(result["detail"]["observation"], "疑似遮挡")
                self.assertIsNone(result["detail"]["handled"])
                self.assertEqual(result["detail"]["review"], "待查看")
            model.assert_called_once_with(original["jpeg"], "cover")
        fire = changed["events"][0]["code"]
        with patch("spiderman.mocks.center.simulate_observation", side_effect=TimeoutError):
            await self.post("inspect", 409, code=fire)
        self.assertEqual((await self.post("state"))["events"], changed["events"])
        self.center.studio.evidence[fire].identity = ()
        await self.post("inspect", 409, code=fire)

    async def test_duplicate_scenarios_send_one_alert_and_limit_history(self):
        count = len(self.state["events"])
        for kind in ("fire","smoke","up","down","cover"):
            for _ in range(2):
                state = await self.post("scene", kind=kind)
            count += 1
            self.assertEqual(len(state["events"]), count)
            self.assertEqual(state["events"][0]["code"], state["notices"][0]["code"])
        for _ in range(12):
            self.center.studio.change("fire")
            self.center.studio.change("cover")
        self.assertEqual(len(self.center.studio.cards), 24)
        self.assertEqual(len(self.center.studio.thumbnails), 24)
        self.assertEqual(len(self.center.studio.history.recent()), 24)

    async def test_cooldown_suppresses_only_the_reminder_not_the_event(self):
        for kind in ("cover","person","up","fire","smoke"):
            await self.post("scene", kind="normal")
            first = await self.post("scene", kind=kind)
            self.assertEqual(first["notice"], "已提醒")
            await self.post("scene", kind="normal")
            again = await self.post("scene", kind=kind)
            latest = again["events"][0]
            self.assertNotEqual(first["events"][0]["code"],latest["code"])
            if kind in ("fire","smoke"):
                self.assertEqual(latest["priority"],"紧急")
                self.assertEqual(again["notice"],"已提醒")
            else:
                self.assertEqual(first["notices"],again["notices"])
                self.assertEqual(again["notice"],"冷却中")
            detail = (await self.post("detail",code=latest["code"]))["detail"]
            self.assertEqual(len(detail["buttons"]),2)

    async def test_settings_are_persisted_but_not_images_and_enforced_by_server(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from spiderman.app.center_settings import Preferences
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            self.center.studio.settings_path = path
            prefs = dict(name="北侧机位",cooldown=30,light=False,photos=False)
            for invalid in (dict(name=" "),dict(cooldown=False),dict(photos="no"),dict(extra=True)):
                await self.post("settings",409,preferences=prefs|invalid)
            self.assertFalse(path.exists())
            old = self.button("拍照")
            self.state = await self.post("settings", preferences=prefs)
            self.assertEqual(self.state["preferences"],prefs)
            self.assertEqual(Preferences.load(path).name,prefs["name"])
            self.assertNotIn("jpeg",path.read_text("utf-8"))
            await self.post("button",409,value=old)
            await self.post("button",409,value=self.button("异常") | {"command":"拍照"})
            light = await self.post("scene",kind="down")
            self.assertEqual(light["notice"],"仅记录")
            self.assertEqual(light["notices"],self.state["notices"])
            self.assertEqual(light["events"][0]["kind"],"down")

    def test_cooldown_boundary_and_distinct_sources(self):
        from spiderman.app.center_settings import Alerts, Preferences
        prefs = Preferences()
        alerts = Alerts()
        self.assertEqual(alerts.decide("first","up",10,prefs),"已提醒")
        self.assertEqual(alerts.decide("second","up",11,prefs),"已提醒")
        self.assertEqual(alerts.decide("first","up",60009,prefs),"冷却中")
        self.assertEqual(alerts.decide("first","up",60010,prefs),"已提醒")

    async def test_disconnect_revokes_view_and_recovery_does_not_arm(self):
        action = self.button("查看现场")
        opening = await self.post("button", value=action)
        view = self.center.media
        offer = await self.client.post("/offer", headers=self.headers, json={})
        self.assertEqual(offer.status, 403)
        view.grant.claim(opening["viewer"])
        await self.post("button", 409, value=action)
        disconnected = await self.post("connection", online=False)
        self.assertFalse(view.grant.active())
        self.assertIsNone(self.center.media)
        self.assertIn("心跳失联", disconnected["notices"][0]["text"])
        self.assertIsNotNone(disconnected["last"])
        restored = await self.post("connection", online=True)
        self.assertIn("心跳恢复", restored["notices"][0]["text"])
        self.assertFalse(restored["armed"])
        await self.post("button", 409, value=action)
