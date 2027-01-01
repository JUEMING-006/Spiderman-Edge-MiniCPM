from io import BytesIO
from hashlib import sha256
import json
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from tools.verify_release import ROOT, check_archive, check_licenses, check_release_archive


class ReleaseTests(unittest.TestCase):
    def check_entry(self, name, payload=b"fixture"):
        with ZipFile(BytesIO(), "w") as archive:
            archive.writestr(name, payload)
            check_archive(archive)

    def test_only_reviewed_windows_setup_script_and_no_keys(self):
        name = "tools/WindowsReadOnly.ps1"
        self.check_entry(name, (ROOT / name).read_bytes())
        with self.assertRaises(ValueError):
            self.check_entry("tools/other.ps1")
        with self.assertRaises(ValueError):
            self.check_entry(name, b"-----BEGIN " + b"PRIVATE KEY-----")

    def test_allow_source_and_public_marker(self):
        for name in ("spiderman/app/lamp.py", "spiderman/app/media.html", "README.md", ".gitignore", "examples/marker.ppm"):
            self.check_entry(name)

    def test_exclude_private_material_even_in_nested_folders(self):
        for name in ("notes/.env", "a/captures/day.json", "board/source_id.txt", "bot.LOCAL.json",
                     ".spiderman/notes.md", "photo.jpeg", "other.html", "copy.sqlite", "id_rsa", "other.ppm",
                     "../hello.py", "C:/private.md", "x\\test.py", ".venv-test/test.py"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.check_entry(name)
        for content in (b"ghp_" + b"x" * 24, b"-----BEGIN " + b"PRIVATE KEY-----", b"a\x00b"):
            with self.assertRaises(ValueError):
                self.check_entry("config.txt", content)

    def test_license_inventory_requires_pins_and_intact_text(self):
        tmp = Path(self.enterContext(TemporaryDirectory()))
        for path in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md", "requirements.txt"):
            shutil.copyfile(ROOT / path, tmp / path)
        shutil.copytree(ROOT / "third_party", tmp / "third_party")
        self.assertGreater(check_licenses(tmp), 0)
        (tmp / "third_party/licenses/attrs/LICENSE").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "license mismatch"):
            check_licenses(tmp)
        (tmp / "requirements.txt").write_bytes(b"unknown==1")
        with self.assertRaisesRegex(ValueError, "requirements differ"):
            check_licenses(tmp)

    def test_reviewed_browser_resources_are_exact_utf8_paths(self):
        names = (
            "board/edge/lan_demo.html",
            "board/edge/lan_probe.html",
            "board/edge/lan_recording.js",
            "board/edge/lan_voice.js",
            "board/edge/web_center.css",
            "board/edge/web_center.html",
            "board/edge/web_center.js",
        )
        for name in names:
            self.check_entry(name, (ROOT / name).read_bytes())
            for variant in (name.removeprefix("board/"), name.replace("edge/", "edge/other/"),
                            name + ".extra", name.upper()):
                with self.subTest(name=name, variant=variant), self.assertRaises(ValueError):
                    self.check_entry(variant)
        with self.assertRaises(ValueError):
            self.check_entry("board/edge/styles.css", b"unreviewed")
        for payload in (b"\xff", b"text\x00more", b"ghp_" + b"x" * 24):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.check_entry(names[-1], payload)

    def test_reviewed_voice_assets_require_approved_bytes(self):
        names = sorted((ROOT / "board/edge/alert_audio").glob("*.pcm"))
        names.append(ROOT / "board/edge/manual_warning.pcm")
        self.assertEqual(len(names), 6)
        for path in names:
            name = path.relative_to(ROOT).as_posix()
            original = path.read_bytes()
            with self.subTest(name=name):
                self.check_entry(name, original)
                mutated = bytearray(original)
                mutated[len(mutated) // 2] ^= 1
                for payload in (b"", b"x", original[:-1], original + b"\x00\x00",
                                bytes(mutated), b"\x00\x00" * 16000):
                    with self.assertRaisesRegex(ValueError, "audio asset"):
                        self.check_entry(name, payload)
                renamed = name.replace(name.rsplit("/", 1)[-1], "other.pcm")
                for variant in (renamed, name.removeprefix("board/"),
                                name.replace(".pcm", ".wav"), "board/other/fire.pcm",
                                name.upper()):
                    with self.subTest(name=name, variant=variant), self.assertRaises(ValueError):
                        self.check_entry(variant, original)
                self.check_entry(name, original)

    def test_reviewed_brand_assets_require_approved_bytes(self):
        names = sorted((ROOT / "assets/branding").glob("*.svg"))
        names += sorted((ROOT / "assets/branding").glob("*.png"))
        names.append(ROOT / "board/edge/icon.png")
        self.assertEqual(len(names), 11)
        for path in names:
            name = path.relative_to(ROOT).as_posix()
            original = path.read_bytes()
            with self.subTest(name=name):
                self.check_entry(name, original)
                mutated = bytearray(original)
                mutated[len(mutated) // 2] ^= 1
                for payload in (b"", b"x", original[:-1], original + b"\x00", bytes(mutated)):
                    with self.assertRaisesRegex(ValueError, "brand asset"):
                        self.check_entry(name, payload)
                filename = name.rsplit("/", 1)[-1]
                renamed = name.replace(filename, "other" + Path(filename).suffix)
                variants = [renamed, name.upper()]
                if name.startswith("assets/"):
                    variants += [name.removeprefix("assets/"),
                                 name.replace("branding/", "branding/other/")]
                else:
                    variants += [name.replace("board/", "board/other/")]
                for variant in variants:
                    with self.subTest(name=name, variant=variant), self.assertRaises(ValueError):
                        self.check_entry(variant, original)
                self.check_entry(name, original)
        board_icon = (ROOT / "board/edge/icon.png").read_bytes()
        self.assertEqual(int.from_bytes(board_icon[16:20], "big"), 112)
        self.assertEqual(int.from_bytes(board_icon[20:24], "big"), 112)

    def test_brand_manifest_covers_assets_without_listing_itself(self):
        folder = ROOT / "assets/branding"
        manifest = json.loads((folder / "manifest.json").read_text("utf-8"))
        assets = {path.name: path for path in folder.iterdir()
                  if path.is_file() and path.name != "manifest.json"}
        self.assertEqual(len(assets), 10)
        self.assertEqual(set(manifest), set(assets))
        for name, path in assets.items():
            data = path.read_bytes()
            self.assertEqual(manifest[name], {"bytes": len(data), "sha256": sha256(data).hexdigest()})

    def test_wake_bank_is_pinned_to_one_path_and_content(self):
        name = "board/edge/wake_audio.bank"
        data = (ROOT / name).read_bytes()
        self.check_entry(name, data)
        with self.assertRaises(ValueError):
            self.check_entry(name, data[:-1])
        with self.assertRaises(ValueError):
            self.check_entry("board/edge/test.bank", data)

    def test_pet_image_is_pinned_to_one_small_jpeg(self):
        name = "board/edge/pet_bg.jpg"
        data = (ROOT / name).read_bytes()
        self.assertLessEqual(len(data), 32 * 1024)
        self.check_entry(name, data)
        mutated = bytearray(data)
        mutated[len(mutated) // 2] ^= 1
        with self.assertRaisesRegex(ValueError, "pet image"):
            self.check_entry(name, bytes(mutated))
        with self.assertRaises(ValueError):
            self.check_entry("board/edge/other.jpg", data)

    def test_release_requires_all_reviewed_resources_once(self):
        text_names = (
            "board/edge/lan_demo.html",
            "board/edge/lan_probe.html",
            "board/edge/lan_recording.js",
            "board/edge/lan_voice.js",
            "board/edge/web_center.css",
            "board/edge/web_center.html",
            "board/edge/web_center.js",
        )
        audio_names = tuple(path.relative_to(ROOT).as_posix()
                            for path in sorted((ROOT / "board/edge/alert_audio").glob("*.pcm")))
        audio_names += ("board/edge/manual_warning.pcm", "board/edge/wake_audio.bank",
                        "tools/generate_wake_audio.py")
        brand_names = tuple(path.relative_to(ROOT).as_posix() for path in
                            sorted((ROOT / "assets/branding").glob("*.svg")))
        brand_names += tuple(path.relative_to(ROOT).as_posix() for path in
                             sorted((ROOT / "assets/branding").glob("*.png")))
        brand_names += ("board/edge/icon.png",)
        pet_names = ("board/edge/pet_bg.jpg",)
        generator = "tools/generate_alert_audio.py"
        source_names = (generator, "board/edge/announcer.py")
        entries = {name: (ROOT / name).read_bytes().replace(b"\r\n", b"\n") if name in source_names
                   else (ROOT / name).read_bytes()
                    for name in text_names + audio_names + brand_names + pet_names
                    + (generator, "board/edge/announcer.py")}
        for missing in entries:
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "release asset"):
                with ZipFile(BytesIO(), "w") as archive:
                    for name, payload in entries.items():
                        if name != missing:
                            archive.writestr(name, payload)
                    check_release_archive(archive)
        with ZipFile(BytesIO(), "w") as archive:
            for name, payload in entries.items():
                archive.writestr(name, payload)
            archive.writestr("README.md", b"placeholder")
            check_release_archive(archive)
            with self.assertWarnsRegex(UserWarning, "Duplicate name"):
                archive.writestr(text_names[0], entries[text_names[0]])
            with self.assertRaisesRegex(ValueError, "duplicate"):
                check_release_archive(archive)
        with ZipFile(BytesIO(), "w") as archive:
            for name, payload in entries.items():
                archive.writestr(name, payload)
            link = "board/edge/alert_audio/fire.pcm"
            member = next(item for item in archive.infolist() if item.filename == link)
            member.external_attr = (stat.S_IFLNK | 0o777) << 16
            with self.assertRaises(ValueError):
                check_release_archive(archive)
        with ZipFile(BytesIO(), "w") as archive:
            for name, payload in entries.items():
                archive.writestr(name, b"# changed generator" if name == generator else payload)
            with self.assertRaisesRegex(ValueError, "audio generator"):
                check_release_archive(archive)
        with ZipFile(BytesIO(), "w") as archive:
            for name, payload in entries.items():
                archive.writestr(name, b"# changed prompt constants" if name == "board/edge/announcer.py" else payload)
            with self.assertRaisesRegex(ValueError, "audio prompt"):
                check_release_archive(archive)
        for alias in ("README.md", "LICENSE", "board/edge/web_center.html",
                      "board/edge/alert_audio/fire.pcm", "tools/generate_alert_audio.py"):
            with self.subTest(alias=alias), self.assertRaises(ValueError):
                with ZipFile(BytesIO(), "w") as archive:
                    for name, payload in entries.items():
                        archive.writestr(name, payload)
                    archive.writestr("./" + alias, b"different bytes to overwrite the verified member")
                    archive.writestr(alias.replace("/", "//"), b"another projection")
                    check_release_archive(archive)
        with ZipFile(BytesIO(), "w") as archive:
            for name in ("board/", "board/edge/", "board/edge/alert_audio/"):
                archive.writestr(name, b"")
            for name, payload in entries.items():
                archive.writestr(name, payload)
            check_release_archive(archive)
            archive.writestr("README.md", b"placeholder")
            archive.writestr("README.md/", b"")
            with self.assertRaisesRegex(ValueError, "duplicate"):
                check_release_archive(archive)

    def test_private_resources_stay_rejected(self):
        for name in ("board/edge/.spiderman/fire.pcm", "board/edge/captures/fire.pcm",
                     "board/edge/alert_audio/fire.pcm/extra", "board/edge/alert_audio/extra/fire.pcm",
                     "board/edge/alert_audio/../../private.pcm", "C:/board/edge/fire.pcm",
                     "./README.md", "board/edge/./lan_demo.html", "board//edge/lan_demo.js",
                     "./", ".", "board/edge/alert_audio/./fire.pcm",
                     "board/edge/fire.pcm", "board/edge/alert_audio/fire.pcm\\extra"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.check_entry(name, b"fixture")
