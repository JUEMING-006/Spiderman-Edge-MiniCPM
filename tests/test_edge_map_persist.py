"""Persistent MAP key opt-in must keep the same per-device binding."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from board.edge import map_session

CONFIG = {"source_id": "src", "app_id": "app", "tenant_key": "tenant",
          "chat_id": "chat", "open_id": "user"}


class MapPersistTests(unittest.TestCase):
    def test_persistent_key_is_bound_private_and_has_no_local_quota(self):
        with TemporaryDirectory() as folder:
            home = Path(folder)
            (home / "settings.json").write_text(json.dumps(CONFIG), "utf-8")
            binding = sha256(json.dumps([CONFIG[k] for k in (
                "source_id", "app_id", "tenant_key", "chat_id", "open_id")]).encode()).hexdigest()
            stream = BytesIO(b"fake-key\n")
            original_lstat = Path.lstat
            def private_lstat(path):
                if path.name == "map_key.json":
                    return SimpleNamespace(st_mode=0o100600, st_uid=0)
                return original_lstat(path)
            with patch.object(Path, "lstat", private_lstat):
                map_session.prepare_map(home, stream, persist=True)()
                self.assertEqual(stream.read(), b"")
                path = home / "map_key.json"
                data = json.loads(path.read_text("utf-8"))
                self.assertEqual(data, {"binding": binding, "key": "fake-key", "mode": "per-photo"})
                session = map_session.MapSession(binding, path=path)
                self.assertIsNone(session.check())
                with self.assertRaises(PermissionError):
                    map_session.MapSession("wrong-binding", path=path).check()


if __name__ == "__main__":
    unittest.main()
