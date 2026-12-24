"""Opt-in Feishu web login. No real user data is stored in the rehearsal database."""
import base64
from hashlib import sha256
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

from .feishu_input import private_text
from .feishu_scope import Scope


AUTHORIZE = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
TOKEN = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
PROFILE = "https://open.feishu.cn/open-apis/authen/v1/user_info"
SESSION = "__Host-studio"
CHALLENGE = "__Host-studio-login"


def https_origin(value):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.port not in (443, None)
            or not re.fullmatch(r"[a-z0-9.-]+", url.hostname)
            or value != "https://"+url.hostname or "." not in url.hostname):
        raise ValueError("use an HTTPS origin without a path or port")
    return value


async def exchange(app_id, secret, redirect, code, verifier):
    from aiohttp import ClientSession, ClientTimeout
    async with ClientSession(timeout=ClientTimeout(total=8)) as client:
        form = dict(grant_type="authorization_code", client_id=app_id, client_secret=secret,
                    code=code, redirect_uri=redirect, code_verifier=verifier)
        async with client.post(TOKEN, json=form, allow_redirects=False) as response:
            if response.status != 200:
                raise PermissionError
            result = await response.json()
        token = result.get("access_token")
        if (result.get("code") != 0 or not isinstance(token, str) or not token
                or not token.isascii() or not token.isprintable()):
            raise PermissionError
        async with client.get(PROFILE, headers={"Authorization":"Bearer "+token},
                              allow_redirects=False) as response:
            if response.status != 200:
                raise PermissionError
            profile = await response.json()
        if profile.get("code") != 0:
            raise PermissionError
        return profile["data"]["tenant_key"], profile["data"]["open_id"]


class Portal:
    """One configured app, one bound chat. Callback state is short lived and single use."""
    def __init__(self, origin, app_id, secret, bot, *, lookup=exchange, clock=time.monotonic):
        self.origin = https_origin(origin)
        self.redirect = self.origin + "/oauth/callback"
        self.app_id, self.secret = app_id, secret
        self.lookup, self.clock = lookup, clock
        self.scope = Scope(bot["open_id"], bot["chat_id"], "p2p", "studio", bot["case_id"])
        self.tenant = bot["tenant_key"]
        self.age = min(bot["max_event_age_ms"], 30000)
        self.pending = {}
        self.seen = {}

    def start(self):
        now = self.clock()
        self.pending = {k:v for k,v in self.pending.items() if now < v[0]}
        if len(self.pending) >= 64:
            raise PermissionError
        key, state, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        self.pending[key] = now+180, state, verifier
        digest = sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        return key, AUTHORIZE + "?" + urlencode(dict(client_id=self.app_id, response_type="code",
            redirect_uri=self.redirect, state=state, code_challenge=challenge, code_challenge_method="S256"))

    async def verify(self, browser, state, code):
        attempt = self.pending.pop(browser, None)
        if (not attempt or self.clock() >= attempt[0] or not isinstance(state, str)
                or not state.isascii() or not secrets.compare_digest(state, attempt[1])
                or not isinstance(code, str) or not 0 < len(code) <= 1024):
            raise PermissionError
        try:
            identity = await self.lookup(self.app_id, self.secret, self.redirect, code, attempt[2])
        except Exception:
            raise PermissionError from None
        if self.clock() >= attempt[0] or identity != (self.tenant, self.scope.actor):
            raise PermissionError

    def request_card(self, payload, now, *, since=0):
        mid, at, command = private_text(payload, app_id=self.app_id, tenant_key=self.tenant,
                                        scope=self.scope, now_ms=now, max_age_ms=self.age)
        self.seen = {k:v for k,v in self.seen.items() if now-v < self.age}
        if at < since or command.strip() != "值守中心" or mid in self.seen:
            return None
        self.seen[mid] = at
        return {
            "header": {"template":"blue", "title":{"tag":"plain_text","content":"松果值守 · 模拟设备"}},
            "elements": [
                {"tag":"div", "text":{"tag":"plain_text",
                 "content":"查看合成画面、拍照和复查事件。仅限已绑定账号，未连接真机。"}},
                {"tag":"action", "actions":[{"tag":"button", "type":"primary",
                 "text":{"tag":"plain_text","content":"打开值守中心"}, "url":self.origin+"/"}]},
            ],
        }
