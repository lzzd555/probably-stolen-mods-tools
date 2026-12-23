"""Offline unit tests for probably-stolen-publish."""
from __future__ import annotations

import json
import os
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import manifest_contract as mc
import publish
import steam_backend as sb


def _make_manifest(
    mod_id="my_test_mod",
    name="My Test Mod",
    version="1.0.0",
    game_versions="<Version>1.0.2</Version>",
    assemblies="<Assembly>MyTestMod.dll</Assembly>",
    capabilities="",
    prerequisites="",
    version_builds="",
) -> str:
    gv_block = f"<GameVersions>{game_versions}</GameVersions>" if game_versions is not None else ""
    asm_block = f"<Assemblies>{assemblies}</Assemblies>" if assemblies is not None else ""
    cap_block = (
        f"<Capabilities>{capabilities}</Capabilities>"
        if capabilities is not None
        else ""
    )
    prereq_block = f"<Prerequisites>{prerequisites}</Prerequisites>" if prerequisites else "<Prerequisites />"
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<Manifest>\n"
        f"  <ID>{mod_id}</ID>\n"
        f"  <Name>{name}</Name>\n"
        f"  <ModVersion>{version}</ModVersion>\n"
        f"  {gv_block}\n"
        f"  {prereq_block}\n"
        f"  {asm_block}\n"
        f"  {cap_block}\n"
        f"  {version_builds}\n"
        "</Manifest>\n"
    )


def _create_valid_mod(root: Path, **manifest_kwargs) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.xml").write_text(_make_manifest(**manifest_kwargs), encoding="utf-8")
    (root / "MyTestMod.dll").write_bytes(b"FAKE-DLL-BYTES")
    return root


def _make_png(path: Path, size=(512, 512), noisy=False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if noisy:
        rng = random.Random(42)
        raw = bytes(rng.randrange(256) for _ in range(size[0] * size[1] * 3))
        img = Image.frombytes("RGB", size, raw)
    else:
        img = Image.new("RGB", size, (18, 34, 68))
    img.save(path, format="PNG")
    return path


class FakeSteamBackend:
    """In-memory stand-in for SteamworksUGC."""

    fail_next_submit_unknown = False
    fail_next_create_unknown = False
    created_id = 999888777
    calls = []
    items = {}
    owner = 76561198000000001

    def __init__(self, dylib, run_dir, timeout=600):
        self.dylib = dylib
        self.run_dir = run_dir
        self.timeout = timeout
        self._handles = {}
        self._next_handle = 10

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def logged_on(self):
        return True

    def steam_id(self):
        return self.owner

    def create_item(self):
        self.calls.append(("create_item",))
        if self.fail_next_create_unknown:
            self.__class__.fail_next_create_unknown = False
            raise sb.SteamworksError("simulated timeout", outcome_unknown=True)
        item_id = self.created_id
        self.items[item_id] = {
            "fileId": item_id,
            "consumerAppId": sb.APPID,
            "ownerSteamId": self.owner,
            "screenshots": [],
        }
        return item_id, False

    def query_details(self, file_id, language="english"):
        self.calls.append(("query_details", file_id))
        return dict(self.items[file_id])

    def start_update(self, file_id):
        handle = self._next_handle
        self._next_handle += 1
        self._handles[handle] = {"fileId": file_id}
        self.calls.append(("start_update", file_id, handle))
        return handle

    def set_update_language(self, handle, language):
        self._handles[handle]["language"] = language

    def set_title(self, handle, text):
        self._handles[handle]["title"] = text

    def set_description(self, handle, text):
        self._handles[handle]["description"] = text

    def set_visibility(self, handle, value):
        self._handles[handle]["visibility"] = value

    def set_preview(self, handle, path):
        self._handles[handle]["preview"] = path

    def set_content(self, handle, path):
        self._handles[handle]["content"] = path

    def remove_screenshot(self, handle, index):
        self.calls.append(("remove_screenshot", handle, index))

    def add_screenshot(self, handle, path):
        self.calls.append(("add_screenshot", handle, path))

    def submit(self, handle, changenote=""):
        info = self._handles.pop(handle)
        self.calls.append(("submit", info, changenote))
        if self.fail_next_submit_unknown:
            self.__class__.fail_next_submit_unknown = False
            raise sb.SteamworksError("simulated disconnect", outcome_unknown=True)
        return {"result": 1, "needsAccept": False, "fileId": info["fileId"]}


class ManifestContractTests(unittest.TestCase):
    def test_valid_mod_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = _create_valid_mod(Path(tmp).resolve() / "MyMod")
            result = mc.verify_mod_dir(mod_dir)
            self.assertEqual(result.mod_id, "my_test_mod")
            self.assertEqual(result.assemblies, ("MyTestMod.dll",))
            self.assertEqual(result.capabilities, ())
            self.assertEqual(result.file_count, 2)
            self.assertEqual(result.warnings, ())

    def test_missing_manifest_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp).resolve() / "NoManifest"
            mod_dir.mkdir()
            (mod_dir / "MyTestMod.dll").write_bytes(b"dll")
            with self.assertRaises(mc.ModContractError):
                mc.verify_mod_dir(mod_dir)

    def test_invalid_id_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = _create_valid_mod(Path(tmp).resolve() / "BadId", mod_id=".hidden_mod")
            with self.assertRaises(mc.ModContractError):
                mc.verify_mod_dir(mod_dir)

    def test_invalid_game_versions_rejected(self):
        for bad in ("<Version>102</Version>", "<Version>100-Rev14</Version>", "<Version>1.0 - *</Version>"):
            with tempfile.TemporaryDirectory() as tmp:
                mod_dir = _create_valid_mod(Path(tmp).resolve() / "BadVer", game_versions=bad)
                with self.assertRaises(mc.ModContractError, msg=bad):
                    mc.verify_mod_dir(mod_dir)

    def test_valid_game_version_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = _create_valid_mod(
                Path(tmp).resolve() / "RangeVer",
                game_versions="<Version>1.0.1 - 1.0.2</Version>",
            )
            result = mc.verify_mod_dir(mod_dir)
            self.assertEqual(result.game_versions, ("1.0.1 - 1.0.2",))

    def test_retired_capabilities_rejected(self):
        for cap in ("threads", "reflection-external", "dynamic-code", "native"):
            with tempfile.TemporaryDirectory() as tmp:
                mod_dir = _create_valid_mod(
                    Path(tmp).resolve() / "RetiredCap",
                    capabilities=f"<Capability>{cap}</Capability>",
                )
                with self.assertRaisesRegex(mc.ModContractError, "2026-12-10"):
                    mc.verify_mod_dir(mod_dir)

    def test_allowed_capability_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = _create_valid_mod(
                Path(tmp).resolve() / "ValidCap",
                capabilities="<Capability>files</Capability>",
            )
            result = mc.verify_mod_dir(mod_dir)
            self.assertEqual(result.capabilities, ("files",))

    def test_unlisted_dll_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = _create_valid_mod(Path(tmp).resolve() / "Unlisted")
            (mod_dir / "Extra.dll").write_bytes(b"extra")
            with self.assertRaisesRegex(mc.ModContractError, "未在 manifest.xml"):
                mc.verify_mod_dir(mod_dir)

    def test_colliding_dll_rejected(self):
        for name in ("0Harmony.dll", "Newtonsoft.Json.dll", "UnityEngine.CoreModule.dll"):
            with tempfile.TemporaryDirectory() as tmp:
                mod_dir = _create_valid_mod(
                    Path(tmp).resolve() / "Collision",
                    assemblies=f"<Assembly>{name}</Assembly>",
                )
                (mod_dir / "MyTestMod.dll").unlink()
                (mod_dir / name).write_bytes(b"bad")
                with self.assertRaisesRegex(mc.ModContractError, "重名的程序集"):
                    mc.verify_mod_dir(mod_dir)

    def test_forbidden_files_rejected(self):
        cases = [
            (".git/HEAD", b"ref: refs/heads/main"),
            (".DS_Store", b"x"),
            ("source.psd", b"psd"),
            ("helper.bat", b"@echo off"),
            ("archive.zip", b"PK"),
        ]
        for rel, data in cases:
            with tempfile.TemporaryDirectory() as tmp:
                mod_dir = _create_valid_mod(Path(tmp).resolve() / "Forbidden")
                target = mod_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                with self.assertRaises(mc.ModContractError, msg=rel):
                    mc.verify_mod_dir(mod_dir)

    def test_version_builds_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp).resolve() / "MultiBuild"
            mod_dir.mkdir()
            (mod_dir / "build102").mkdir()
            (mod_dir / "build102" / "MyTestMod.dll").write_bytes(b"dll102")
            (mod_dir / "manifest.xml").write_text(
                _make_manifest(
                    assemblies=None,
                    version_builds=(
                        "<VersionBuilds>"
                        "<Build><MinGameVersion>1.0.2</MinGameVersion>"
                        "<Folder>build102</Folder>"
                        "<Assemblies><Assembly>MyTestMod.dll</Assembly></Assemblies>"
                        "</Build></VersionBuilds>"
                    ),
                ),
                encoding="utf-8",
            )
            result = mc.verify_mod_dir(mod_dir)
            self.assertEqual(result.assemblies, ("build102/MyTestMod.dll",))

    def test_stage_strips_dirty_files_and_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            src = _create_valid_mod(base / "Src")
            (src / ".git").mkdir()
            (src / ".git" / "config").write_text("git", encoding="utf-8")
            (src / ".DS_Store").write_bytes(b"mac")
            (src / "art.psd").write_bytes(b"psd")
            (src / "build.bat").write_text("echo", encoding="utf-8")
            (src / "bin").mkdir()
            (src / "bin" / "Unused.dll").write_bytes(b"unused")
            (src / "empty_dir").mkdir()
            (src / "Textures" / "Items").mkdir(parents=True)
            (src / "Textures" / "Items" / "tape.png").write_bytes(b"png")

            out = base / "Staged"
            result = mc.stage_mod_dir(src, out)
            self.assertEqual(result.file_count, 3)
            self.assertTrue((out / "Textures" / "Items" / "tape.png").is_file())
            self.assertFalse((out / ".git").exists())
            self.assertFalse((out / "art.psd").exists())
            self.assertFalse((out / "bin").exists())
            self.assertFalse((out / "empty_dir").exists())


class PublishWorkflowTests(unittest.TestCase):
    def setUp(self):
        FakeSteamBackend.calls = []
        FakeSteamBackend.items = {}
        FakeSteamBackend.fail_next_submit_unknown = False
        FakeSteamBackend.fail_next_create_unknown = False

    def test_create_upload_locale_requirements_and_compression(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            mod_dir = _create_valid_mod(
                base / "Mod",
                prerequisites="<Mod>dep_mod_a</Mod>",
            )
            big_preview = _make_png(base / "big_preview.png", size=(700, 700), noisy=True)
            self.assertGreaterEqual(big_preview.stat().st_size, publish.IMAGE_BYTE_LIMIT)
            desc = base / "desc.txt"
            desc.write_text("English description.", encoding="utf-8")
            zh_file = base / "zh.json"
            zh_file.write_text(json.dumps({"title": "中文标题", "description": "中文说明。"}), encoding="utf-8")
            journal = base / "state" / "publish.json"
            fake_sdk = base / "libsteam_api.dylib"
            fake_sdk.write_bytes(b"stub")

            with patch.object(publish, "workshop_mod_index", return_value={"dep_mod_a": (123456, "Dep Mod A")}):
                code = publish.main([
                    "plan",
                    "--content", str(mod_dir),
                    "--journal", str(journal),
                    "--acceptance", "offline unit test",
                    "--create",
                    "--title", "Cassette Vault",
                    "--description-file", str(desc),
                    "--preview", str(big_preview),
                    "--locale", f"schinese={zh_file}",
                    "--append-requirements",
                    "--changelog", "Initial upload",
                ])
            self.assertEqual(code, 0)
            planned = json.loads(journal.read_text(encoding="utf-8"))
            self.assertEqual(planned["appId"], 4348910)
            self.assertEqual(planned["steps"][1]["fields"]["visibility"], "private")
            preview_info = planned["steps"][1]["fields"]["preview"]
            self.assertLess(Path(preview_info["path"]).stat().st_size, publish.IMAGE_BYTE_LIMIT)
            self.assertIn("[url=https://steamcommunity.com/sharedfiles/filedetails/?id=123456]Dep Mod A[/url]",
                          planned["steps"][1]["fields"]["description"])
            self.assertIn("[b]前置模组[/b]", planned["steps"][2]["fields"]["description"])

            args = type("Args", (), {"journal": journal, "sdk": fake_sdk, "timeout": 30})()
            with patch.object(publish, "DEFAULT_RUN_DIR", base / "run"):
                status = publish.upload(args, backend=FakeSteamBackend)
            self.assertTrue(status["complete"])
            self.assertEqual(status["itemId"], FakeSteamBackend.created_id)
            self.assertIn("steamcommunity.com/sharedfiles/filedetails/?id=999888777", status["workshopUrl"])

            # Export VDF from journal
            vdf_path = base / "mod.vdf"
            self.assertEqual(publish.main(["vdf", "--journal", str(journal), "--output", str(vdf_path)]), 0)
            vdf_text = vdf_path.read_text(encoding="utf-8")
            self.assertIn('"appid"\t\t"4348910"', vdf_text)
            self.assertIn('"publishedfileid"\t\t"999888777"', vdf_text)
            self.assertIn('"visibility"\t\t"2"', vdf_text)

    def test_tamper_detection_blocks_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            mod_dir = _create_valid_mod(base / "Mod")
            journal = base / "journal.json"
            fake_sdk = base / "libsteam_api.dylib"
            fake_sdk.write_bytes(b"stub")
            FakeSteamBackend.items[555] = {
                "fileId": 555,
                "consumerAppId": sb.APPID,
                "ownerSteamId": FakeSteamBackend.owner,
                "screenshots": [],
            }
            self.assertEqual(
                publish.main([
                    "plan",
                    "--content", str(mod_dir),
                    "--journal", str(journal),
                    "--acceptance", "test",
                    "--item-id", "555",
                ]),
                0,
            )
            # Tamper after plan
            (mod_dir / "MyTestMod.dll").write_bytes(b"MODIFIED-DLL")
            args = type("Args", (), {"journal": journal, "sdk": fake_sdk, "timeout": 30})()
            with patch.object(publish, "DEFAULT_RUN_DIR", base / "run"):
                with self.assertRaisesRegex(publish.PublishError, "发生变化"):
                    publish.upload(args, backend=FakeSteamBackend)

    def test_unknown_outcome_blocks_retry_until_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            mod_dir = _create_valid_mod(base / "Mod")
            journal = base / "journal.json"
            fake_sdk = base / "libsteam_api.dylib"
            fake_sdk.write_bytes(b"stub")
            FakeSteamBackend.items[777] = {
                "fileId": 777,
                "consumerAppId": sb.APPID,
                "ownerSteamId": FakeSteamBackend.owner,
                "screenshots": [],
            }
            self.assertEqual(
                publish.main([
                    "plan",
                    "--content", str(mod_dir),
                    "--journal", str(journal),
                    "--acceptance", "test",
                    "--item-id", "777",
                    "--changelog", "v1.0.1",
                ]),
                0,
            )
            FakeSteamBackend.fail_next_submit_unknown = True
            args = type("Args", (), {"journal": journal, "sdk": fake_sdk, "timeout": 30})()
            with patch.object(publish, "DEFAULT_RUN_DIR", base / "run"):
                with self.assertRaises(sb.SteamworksError):
                    publish.upload(args, backend=FakeSteamBackend)
                # Second attempt must be refused
                with self.assertRaisesRegex(publish.PublishError, "resolve"):
                    publish.upload(args, backend=FakeSteamBackend)

            # Resolve as failed (verified not applied) and resume
            self.assertEqual(
                publish.main([
                    "resolve",
                    "--journal", str(journal),
                    "--outcome", "failed",
                    "--evidence", "Checked workshop_log.txt: rejected before commit",
                ]),
                0,
            )
            with patch.object(publish, "DEFAULT_RUN_DIR", base / "run"):
                status = publish.upload(args, backend=FakeSteamBackend)
            self.assertTrue(status["complete"])


if __name__ == "__main__":
    unittest.main()
