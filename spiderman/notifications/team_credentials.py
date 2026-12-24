"""One opt-in Feishu team login per local workspace and Windows user."""
from dataclasses import dataclass, field
from hashlib import sha256
import os
import re


class VaultError(Exception):
    """No native error details or credential data are exposed to the UI."""


@dataclass(frozen=True)
class TeamLogin:
    app_id: str = field(repr=False)
    secret: str = field(repr=False)

    def __post_init__(self):
        if (not isinstance(self.app_id, str) or not re.fullmatch(r"cli_[A-Za-z0-9_-]+", self.app_id)
                or not isinstance(self.secret, str) or not self.secret.strip()
                or not self.secret.isprintable()):
            raise ValueError("invalid Feishu application credentials")


class TeamVault:
    def __init__(self, folder, api):
        workspace = os.path.normcase(str(folder.resolve()))
        self.target = "Spiderman-Edge/FeishuTeam/" + sha256(workspace.encode()).hexdigest()[:24]
        self.api = api

    @classmethod
    def local(cls, folder):
        if os.name != "nt":
            return None
        try:
            from win32ctypes.pywin32 import win32cred
        except (ImportError, OSError):
            return None
        return cls(folder, win32cred)

    def read(self):
        try:
            item = self.api.CredRead(self.target, self.api.CRED_TYPE_GENERIC)
            if item is None:
                return None
            return TeamLogin(item["UserName"], item["CredentialBlob"].decode("utf-16-le"))
        except Exception as exc:
            if getattr(exc, "winerror", None) == 1168:  # ERROR_NOT_FOUND
                return None
            raise VaultError("cannot read team login") from None

    def save(self, login: TeamLogin):
        try:
            self.api.CredWrite(dict(Type=self.api.CRED_TYPE_GENERIC, TargetName=self.target,
                                    UserName=login.app_id, CredentialBlob=login.secret,
                                    Persist=self.api.CRED_PERSIST_LOCAL_MACHINE))
        except Exception:
            raise VaultError("cannot save team login") from None

    def clear(self):
        try:
            self.api.CredDelete(self.target, self.api.CRED_TYPE_GENERIC)
        except Exception as exc:
            if getattr(exc, "winerror", None) != 1168:
                raise VaultError("cannot clear team login") from None
