"""Synthetic login and card dispatch, never call Feishu or read a real binding."""
from importlib.util import find_spec
import json
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from spiderman.notifications.feishu_web import Portal, SESSION, CHALLENGE, AUTHORIZE


ORIGIN = "https://studio.example.org"
BOT = dict(tenant_key="tenant", open_id="ou_test", chat_id="oc_test", case_id="test",
           max_event_age_ms=30000)


def message(text="值守中心", actor="ou_test"):
    return dict(schema="2.0",
                header=dict(app_id="cli_example", tenant_key="tenant", event_id="delivery",
                            event_type="im.message.receive_v1", create_time=1000),
                event=dict(sender=dict(sender_type="user", tenant_key="tenant",
                                       sender_id=dict(open_id=actor)),
                           message=dict(message_type="text", message_id="fixture",
                                        chat_id="oc_test", chat_type="p2p", create_time=1000,
                                        content=json.dumps({"text": text}))))


class PortalTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.t = 1
        self.lookup = AsyncMock(return_value=("tenant","ou_test"))
        self.portal = Portal(ORIGIN,"cli_example","fixture-secret",BOT,lookup=self.lookup,
                             clock=lambda:self.t)

    def test_only_bound_new_command_can_get_card_with_no_credentials(self):
        for bad in ("http://studio.example.org", ORIGIN+"/path", "https://user@studio.example.org",
                    ORIGIN+"?x", ORIGIN+"#fragment", "https://studio.example.org:5000"):
            with self.assertRaises(ValueError):
                Portal(bad,"cli_example","fixture-secret",BOT)
        card = self.portal.request_card
        self.assertIsNone(card(message("状态"),1001))
        self.assertIsNone(card(message(),1001,since=1001))
        with self.assertRaises(PermissionError):
            card(message(actor="ou_other"),1001)
        with self.assertRaises(ValueError):
            card(message(),32000)
        reply = card(message(),1001)
        self.assertEqual(reply["elements"][1]["actions"][0]["url"],ORIGIN+"/")
        self.assertNotIn("fixture-secret",json.dumps(reply))
        self.assertIsNone(card(message(),1002))

    @skipUnless(all(find_spec(p) for p in ("aiohttp","aiortc","PIL")), "optional media")
    def test_team_login_requires_explicit_opt_in(self):
        from spiderman.app.feishu_center import login
        from spiderman.notifications.team_credentials import TeamLogin
        with patch("spiderman.app.feishu_center.TeamVault.local") as vault, patch.dict(
                "os.environ", FEISHU_APP_ID="cli_example", FEISHU_APP_SECRET="example"):
            self.assertEqual(login(False).app_id,"cli_example")
            vault.assert_not_called()
            vault.return_value.read.return_value = TeamLogin("cli_saved","fixture")
            self.assertEqual(login(True).app_id,"cli_saved")

    async def test_login_matches_user_tenant_browser_and_deadline(self):
        def begin():
            cookie, url = self.portal.start()
            self.assertTrue(url.startswith(AUTHORIZE+"?"))
            query = parse_qs(urlsplit(url).query)
            self.assertEqual(query["redirect_uri"],[ORIGIN+"/oauth/callback"])
            self.assertEqual(query["code_challenge_method"],["S256"])
            self.assertNotIn("fixture-secret",url)
            return cookie,query["state"][0]
        key,state = begin()
        with self.assertRaises(PermissionError):
            await self.portal.verify("other",state,"ok")
        with self.assertRaises(PermissionError):
            await self.portal.verify(key,"other","ok")
        self.lookup.assert_not_awaited()
        for profile in (("wrong","ou_test"),("tenant","ou_other")):
            self.lookup.return_value = profile
            with self.assertRaises(PermissionError):
                await self.portal.verify(*begin(),"ok")
        key,state = begin()
        self.t += 180
        with self.assertRaises(PermissionError):
            await self.portal.verify(key,state,"ok")

    @skipUnless(find_spec("aiohttp"), "optional media")
    async def test_exchange_uses_configured_app_and_fixed_endpoints(self):
        from spiderman.notifications.feishu_web import exchange, TOKEN, PROFILE
        with patch("aiohttp.ClientSession") as session:
            client = session.return_value.__aenter__.return_value = MagicMock()
            token = client.post.return_value.__aenter__.return_value
            token.status = 200
            token.json = AsyncMock(return_value={"code":0,"access_token":"synthetic"})
            info = client.get.return_value.__aenter__.return_value
            info.status = 200
            info.json = AsyncMock(return_value={"code":0,"data":BOT})
            self.assertEqual(await exchange("cli_example","example",self.portal.redirect,"code","test"),
                             ("tenant","ou_test"))
            self.assertEqual(client.post.call_args.args[0],TOKEN)
            self.assertEqual(client.post.call_args.kwargs["json"]["code_verifier"],"test")
            client.get.assert_called_once_with(PROFILE,headers={"Authorization":"Bearer synthetic"},
                                               allow_redirects=False)
            token.status = 302
            with self.assertRaises(PermissionError):
                await exchange("cli_example","example",self.portal.redirect,"code","test")
            client.get.assert_called_once()

    @skipUnless(all(find_spec(p) for p in ("aiohttp","aiortc","PIL")), "optional media")
    async def test_hosted_flow_without_public_port_or_real_user(self):
        from aiohttp.test_utils import TestClient, TestServer
        from spiderman.app.center import Center
        center = Center(portal=self.portal)
        headers = {"Host":"studio.example.org", "Origin":ORIGIN}
        async with TestClient(TestServer(center.application())) as client:
            async def post(op, **kwargs):
                return await client.post("/api", json={"op":op, **kwargs},headers=headers)
            self.assertEqual((await post("enter",ticket=center.entry.token)).status,403)
            self.assertEqual((await post("state")).status,403)
            start = await client.get("/",headers=headers,allow_redirects=False)
            self.assertEqual(start.status,302)
            state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
            headers["Cookie"] = CHALLENGE+"="+start.cookies[CHALLENGE].value
            callback = "/oauth/callback?code=synthetic&state="+state
            result = await client.get(callback,headers=headers,allow_redirects=False)
            self.assertEqual(result.status,303)
            self.assertTrue(result.cookies[SESSION]["httponly"])
            self.assertTrue(result.cookies[SESSION]["secure"])
            self.assertEqual(result.headers["Location"],"/")
            self.assertEqual((await client.get(callback,headers=headers,allow_redirects=False)).status,403)
            headers["Cookie"] = SESSION+"="+result.cookies[SESSION].value
            page = await client.get("/",headers=headers,allow_redirects=False)
            self.assertEqual(page.status,200)
            self.assertNotIn("fixture-secret",await page.text())
            self.assertEqual((await post("state")).status,200)
            self.assertEqual((await post("logout")).status,200)
            self.assertEqual((await post("state")).status,403)
