"""Stage, verify, plan, publish, resume, and export VDF for Probably Stolen mods on Steam Workshop."""

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from xml.etree import ElementTree

from manifest_contract import ModContractError, VerifiedMod, stage_mod_dir, verify_mod_dir
from steam_backend import (
    APPID,
    DEFAULT_RUN_DIR,
    SteamworksError,
    SteamworksUGC,
    find_dylib,
    parse_file_id,
    workshop_mod_index,
)


VISIBILITY = {"public": 0, "friends-only": 1, "private": 2, "unlisted": 3}
WORKSHOP_URL = "https://steamcommunity.com/sharedfiles/filedetails/?id={}"
PUBLISH_ERRORS = (ModContractError, OSError, ValueError, SteamworksError, ElementTree.ParseError)
# Steam rejects every uploaded preview/screenshot at or above 1 MB.
IMAGE_BYTE_LIMIT = 1_000_000


class PublishError(ValueError):
    pass


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path, state):
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(state, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


@contextmanager
def lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+b") as stream:
        if sys.platform == "win32":
            import msvcrt
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            acquire = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            release = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(stream, fcntl.LOCK_UN)
        try:
            acquire()
        except OSError as error:
            raise PublishError("该 journal 当前正被另一个进程占用。") from error
        try:
            yield
        finally:
            release()


def content_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def image_size(path):
    body = path.read_bytes()
    if body.startswith(b"\x89PNG\r\n\x1a\n") and len(body) >= 33 and body[8:16] == b"\0\0\0\rIHDR":
        return struct.unpack_from(">II", body, 16)
    if not body.startswith(b"\xff\xd8"):
        return None
    offset = 2
    while offset + 9 <= len(body) and body[offset] == 0xFF:
        while offset + 9 <= len(body) and body[offset + 1] == 0xFF:
            offset += 1
        marker = body[offset + 1]
        if marker in (0xD9, 0xDA):
            break
        length = int.from_bytes(body[offset + 2:offset + 4], "big")
        if length < 2 or offset + 2 + length > len(body):
            break
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC) and length >= 7:
            height, width = struct.unpack_from(">HH", body, offset + 5)
            return width, height
        offset += 2 + length
    return None


def compress_image(source, main, assets, label):
    """Re-encode this exact picture under the 1 MB Workshop limit."""
    try:
        from PIL import Image
    except ImportError as error:
        raise PublishError(
            f"{source.name} 超过创意工坊 1 MB 上限。请安装 Pillow（python3 -m pip install pillow）以启用自动压缩，"
            f"或提供小于 1 MB 的 PNG/JPEG。"
        ) from error
    with Image.open(source) as picture:
        picture.load()
        assets.mkdir(parents=True, exist_ok=True)
        alpha = picture.mode in ("RGBA", "LA", "PA") or "transparency" in picture.info
        width, height = picture.size
        ladder = [1.0, 0.9, 0.8, 0.7, 0.6, 0.5]
        if main and min(width, height) > 0:
            floor = 512 / min(width, height)
            ladder = [scale for scale in ladder if scale >= floor] or [min(floor, 1.0)]
        encodings = (
            [("png", {})]
            if main
            else [
                ("jpg", {"quality": 90, "optimize": True}),
                ("jpg", {"quality": 70, "optimize": True}),
                ("jpg", {"quality": 50, "optimize": True}),
            ]
        )
        for scale in ladder:
            frame = picture if scale == 1.0 else picture.resize(
                (max(1, round(width * scale)), max(1, round(height * scale))), Image.LANCZOS
            )
            base = frame.convert("RGBA" if alpha else "RGB") if main else frame.convert("RGB")
            for suffix, options in encodings:
                candidate = assets / f"{label}.{suffix}"
                base.save(candidate, format="PNG" if suffix == "png" else "JPEG", **options)
                if candidate.stat().st_size < IMAGE_BYTE_LIMIT:
                    return {
                        "path": str(candidate),
                        "sha256": content_hash(candidate),
                        "compressedFrom": str(source),
                        "sourceBytes": source.stat().st_size,
                        "bytes": candidate.stat().st_size,
                    }
            if main:
                candidate = assets / f"{label}.png"
                base.quantize(colors=256, method=Image.MEDIANCUT, dither=Image.FLOYDSTEINBERG).save(
                    candidate, format="PNG", optimize=True
                )
                if candidate.stat().st_size < IMAGE_BYTE_LIMIT:
                    return {
                        "path": str(candidate),
                        "sha256": content_hash(candidate),
                        "compressedFrom": str(source),
                        "sourceBytes": source.stat().st_size,
                        "bytes": candidate.stat().st_size,
                        "quantized": True,
                    }
    raise PublishError(
        f"{source.name} 无法压缩到 1 MB 以下"
        + ("（同时保留 512x512 最小尺寸）" if main else "")
        + f"。请提供更小的{' PNG 主图' if main else '截图'}：{source}"
    )


def record_image(path, main, assets=None, label="image"):
    path = path.resolve(strict=True)
    if path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
        raise PublishError(f"请选择 PNG 或 JPEG 图片：{path}")
    if path.stat().st_size >= IMAGE_BYTE_LIMIT:
        if assets is None:
            raise PublishError(f"请选择小于 1 MB 的 PNG 或 JPEG 图片：{path}")
        record = compress_image(path, main, assets, label)
    else:
        record = {"path": str(path), "sha256": content_hash(path)}
    dimensions = image_size(Path(record["path"]))
    if not dimensions or min(dimensions) <= 0 or (main and min(dimensions) < 512):
        raise PublishError(f"图片尺寸无效（主图需要至少 512x512）：{path}")
    return record


def page_text(field, value):
    limit = 128 if field == "title" else 8000
    if not isinstance(value, str) or "\0" in value or len(value.encode("utf-8")) >= limit:
        raise PublishError(f"{field} 必须控制在 {limit - 1} UTF-8 字节以内且不含 NUL。")
    if field == "title" and not value.strip():
        raise PublishError("标题不能为空。")
    return value


def language_code(code):
    if not re.fullmatch(r"[a-z]{2,32}", code):
        raise PublishError("请使用 Steam API 语言代码，例如 english 或 schinese。")
    return code


def mod_summary(mod: VerifiedMod) -> dict:
    return {
        "content": str(mod.content),
        "modId": mod.mod_id,
        "name": mod.name,
        "modVersion": mod.mod_version,
        "gameVersions": list(mod.game_versions),
        "assemblies": list(mod.assemblies),
        "capabilities": list(mod.capabilities),
        "prerequisites": list(mod.prerequisites),
        "contentDigest": mod.digest,
        "fileCount": mod.file_count,
        "warnings": list(mod.warnings),
    }


def resolve_requirements(mod: VerifiedMod):
    if not mod.prerequisites:
        return []
    installed = workshop_mod_index(APPID)
    entries = []
    for mod_id in mod.prerequisites:
        found = installed.get(mod_id.casefold())
        entries.append({
            "modId": mod_id,
            "name": found[1] if found and found[1] else mod_id,
            "itemId": found[0] if found else None,
        })
    return entries


def requirements_section(entries, language):
    if not entries:
        return ""
    chinese = language in ("schinese", "tchinese")
    lines = []
    for entry in entries:
        if entry["itemId"]:
            lines.append(f"[*][url={WORKSHOP_URL.format(entry['itemId'])}]{entry['name']}[/url]")
        elif entry["name"] != entry["modId"]:
            lines.append(f"[*]{entry['name']} ({entry['modId']})")
        else:
            lines.append(f"[*]{entry['modId']}")
    header = "[b]前置模组[/b]" if chinese else "[b]Required Mods[/b]"
    return "\n".join([header, "[list]", *lines, "[/list]"])


def append_requirements(text, section):
    return text.rstrip() + "\n\n" + section if section else text


def cmd_check(args):
    return mod_summary(verify_mod_dir(args.content))


def cmd_stage(args):
    return mod_summary(stage_mod_dir(args.source, args.output, force=args.force))


def plan(args):
    mod = verify_mod_dir(args.content)
    journal = args.journal.resolve()
    if journal.is_relative_to(mod.content):
        raise PublishError("请将 journal 保存在上传内容目录之外。")
    if not args.acceptance.strip():
        raise PublishError("请通过 --acceptance 记录本次版本的验收范围或已接受的未验证项。")
    if args.create and (args.title is None or args.preview is None):
        raise PublishError("新建创意工坊物品必须显式指定 --title 与 --preview。")

    primary_language = "english" if args.language is None else language_code(args.language)
    requirements = resolve_requirements(mod) if args.append_requirements else None
    primary_section = requirements_section(requirements, primary_language) if requirements is not None else ""
    assets = journal.parent / (journal.name + ".assets")
    fields = {}
    if args.title is not None:
        fields["title"] = page_text("title", args.title)
    if args.description_file is not None:
        fields["description"] = page_text(
            "description",
            append_requirements(args.description_file.read_text(encoding="utf-8-sig"), primary_section),
        )
    if args.language is not None:
        if not fields:
            raise PublishError("--language 必须与 --title 或 --description-file 一同使用。")
        fields["language"] = primary_language
    if args.preview is not None:
        fields["preview"] = record_image(args.preview, main=True, assets=assets, label="preview")
    if args.visibility or args.create:
        fields["visibility"] = args.visibility or "private"
    if args.replace_screenshots is not None:
        if len(args.replace_screenshots) > 20:
            raise PublishError("最多支持替换 20 张附加截图。")
        fields["screenshots"] = [
            record_image(path, main=False, assets=assets, label=f"screenshot-{index}")
            for index, path in enumerate(args.replace_screenshots)
        ]
    if "\0" in args.changelog:
        raise PublishError("更新说明不能包含 NUL。")

    steps = [{"operation": "create", "state": "pending"}] if args.create else []
    steps.append({"operation": "content", "state": "pending", "fields": fields})
    languages = {primary_language}
    for spec in args.locale:
        code, separator, filename = spec.partition("=")
        if not separator or not filename:
            raise PublishError("请按 LANGUAGE=FILE 格式提供 --locale。")
        code = language_code(code)
        if code in languages:
            raise PublishError(f"语言 {code} 重复计划了多次更新。")
        languages.add(code)
        entry = read_json(Path(filename))
        if not isinstance(entry, dict) or not entry or entry.keys() - {"title", "description"}:
            raise PublishError("locale JSON 文件只能包含 title 和/或 description 字段。")
        if requirements is not None and "description" in entry:
            entry["description"] = append_requirements(entry["description"], requirements_section(requirements, code))
        translated = {key: page_text(key, value) for key, value in entry.items()}
        steps.append({"operation": "locale", "state": "pending", "fields": {"language": code, **translated}})
    if args.append_requirements and "description" not in fields and not any(
        "description" in step["fields"] for step in steps if step["operation"] == "locale"
    ):
        raise PublishError("--append-requirements 需要同时指定描述更新（--description-file 或含 description 的 --locale）。")

    state = {
        "schema": 1,
        "appId": APPID,
        "modId": mod.mod_id,
        "content": str(mod.content),
        "contentDigest": mod.digest,
        "gameVersions": list(mod.game_versions),
        "capabilities": list(mod.capabilities),
        "acceptance": args.acceptance,
        "changelog": args.changelog,
        "itemId": None if args.create else args.item_id,
        "accountId": None,
        "needsAgreement": False,
        "requirements": {"entries": requirements} if requirements is not None else None,
        "warnings": list(mod.warnings),
        "steps": steps,
    }
    with lock(journal):
        if journal.exists():
            raise PublishError("journal 已存在。请使用 status/upload 继续执行，或指定新的 journal 路径。")
        save(journal, state)
    return state


def load(journal):
    state = read_json(journal)
    if state.get("schema") != 1 or state.get("appId") != APPID:
        raise PublishError("无法识别的《深空当铺》发布 journal。")
    return state


def public_status(state):
    state = dict(state)
    state["complete"] = all(step["state"] == "done" for step in state["steps"])
    if state["itemId"]:
        state["workshopUrl"] = WORKSHOP_URL.format(state["itemId"])
    return state


def prepare(state, directory):
    mod = verify_mod_dir(Path(state["content"]))
    if mod.mod_id != state["modId"]:
        raise PublishError("模组 <ID> 与计划批准时不一致，请重新执行 plan。")
    if mod.digest != state["contentDigest"]:
        raise PublishError("模组内容自 plan 以来发生变化，请重新核验并生成新计划。")
    content = None
    images = {}
    for step in state["steps"]:
        if step["state"] == "done" or step["operation"] != "content":
            continue
        content = directory / "artifact" / mod.content.name
        shutil.copytree(mod.content, content, symlinks=True)
        if verify_mod_dir(content).digest != state["contentDigest"]:
            raise PublishError("复制后的临时发布目录内容校验不一致。")
        fields = step["fields"]
        assets = fields.get("screenshots", [])
        if "preview" in fields:
            assets = [fields["preview"], *assets]
        for index, asset in enumerate(assets):
            original = Path(asset["path"])
            copied = directory / ("page-" + str(index) + original.suffix)
            shutil.copyfile(original, copied)
            if content_hash(copied) != asset["sha256"]:
                raise PublishError(f"页面图片自 plan 以来发生变化：{original}")
            images[asset["path"]] = copied
    return content, images


def check_item(steam, item_id, account):
    details = steam.query_details(item_id)
    if (
        details.get("fileId") != item_id
        or details.get("consumerAppId") != APPID
        or details.get("ownerSteamId") != account
    ):
        raise PublishError("目标工坊物品必须属于当前登录的 Steam 账号以及《深空当铺》(4348910)。")
    return details


def stage_steam_update(steam, item_id, step, details, content, images):
    fields = step["fields"]
    handle = steam.start_update(item_id)
    if "language" in fields:
        steam.set_update_language(handle, fields["language"])
    if "title" in fields:
        steam.set_title(handle, fields["title"])
    if "description" in fields:
        steam.set_description(handle, fields["description"])
    if "visibility" in fields:
        steam.set_visibility(handle, VISIBILITY[fields["visibility"]])
    if "preview" in fields:
        steam.set_preview(handle, images[fields["preview"]["path"]])
    if "screenshots" in fields:
        previews = details["screenshots"]
        image_indices = sorted((preview["index"] for preview in previews if preview["type"] == 0), reverse=True)
        if len(previews) - len(image_indices) + len(fields["screenshots"]) > 20:
            raise PublishError("替换后的截图与保留的其他预览总数将超过 20 张上限。")
        for index in image_indices:
            steam.remove_screenshot(handle, index)
        for entry in fields["screenshots"]:
            steam.add_screenshot(handle, images[entry["path"]])
    if step["operation"] == "content":
        steam.set_content(handle, content)
    return handle


def mutation(journal, state, step, perform):
    step["state"] = "in_flight"
    attempt = {"startedAt": datetime.now(timezone.utc).isoformat(), "state": "in_flight"}
    step.setdefault("attempts", []).append(attempt)
    save(journal, state)
    try:
        perform()
    except SteamworksError as error:
        step["state"] = "unknown" if error.outcome_unknown else "pending"
        attempt.update(state=step["state"], error=str(error), resultCode=error.result_code)
        save(journal, state)
        raise
    step["state"] = "done"
    attempt["state"] = "done"
    save(journal, state)


def run_steps(journal, state, steam, content, images, item_lock):
    if not steam.logged_on():
        raise PublishError("请先在桌面 Steam 客户端登录账号后再上传。")
    account = steam.steam_id()
    if not account or state["accountId"] not in (None, account):
        raise PublishError("必须使用与此前相同的 Steam 账号恢复该 journal。")
    state["accountId"] = account
    save(journal, state)
    if state["itemId"]:
        item_lock(state["itemId"])
    for step in state["steps"]:
        if step["state"] == "done":
            continue
        if step["operation"] == "create":
            def create():
                item_id, agreement = steam.create_item()
                state["itemId"] = item_id
                state["needsAgreement"] = agreement
            mutation(journal, state, step, create)
            item_lock(state["itemId"])
            continue
        item_id = state["itemId"]
        details = check_item(steam, item_id, account)
        handle = stage_steam_update(steam, item_id, step, details, content, images)
        if "screenshots" in step["fields"] and check_item(steam, item_id, account)["screenshots"] != details["screenshots"]:
            raise PublishError("准备期间工坊图库发生变更，请确认后再重试。")
        note = state["changelog"] if step["operation"] == "content" else ""

        def submit():
            result = steam.submit(handle, note)
            if result.get("fileId") != item_id:
                raise SteamworksError("Steam 返回了意外的物品 ID。", outcome_unknown=True)
            state["needsAgreement"] |= result["needsAccept"]
        mutation(journal, state, step, submit)


def upload(args, backend=SteamworksUGC):
    journal = args.journal.resolve()
    with lock(journal):
        state = load(journal)
        if any(step["state"] in {"unknown", "in_flight"} for step in state["steps"]):
            raise PublishError("上一步可能已由 Steam 生效。请先核实真实结果，再执行 resolve。")
        if all(step["state"] == "done" for step in state["steps"]):
            return public_status(state)
        sdk_path = find_dylib(args.sdk)
        if not sdk_path:
            raise PublishError(
                "未找到兼容的 Steamworks 动态库。请通过 --sdk 指定路径，"
                "或导出 PROBABLY_STOLEN_STEAM_DYLIB 环境变量。"
            )
        lock_dir = DEFAULT_RUN_DIR / "publish-locks"
        mod_key = hashlib.sha256(state["modId"].casefold().encode("utf-8")).hexdigest()
        with ExitStack() as stack:
            stack.enter_context(lock(lock_dir / ("mod-" + mod_key)))
            temporary = stack.enter_context(TemporaryDirectory(prefix="ps-workshop-", dir=journal.parent))
            content, images = prepare(state, Path(temporary))
            steam = stack.enter_context(backend(sdk_path.resolve(), DEFAULT_RUN_DIR, timeout=args.timeout))
            run_steps(
                journal,
                state,
                steam,
                content,
                images,
                lambda item: stack.enter_context(lock(lock_dir / ("item-" + str(item)))),
            )
    return public_status(state)


def resolve(args):
    with lock(args.journal):
        state = load(args.journal)
        step = next((entry for entry in state["steps"] if entry["state"] in {"in_flight", "unknown"}), None)
        if step is None:
            raise PublishError("当前 journal 没有等待核实的步骤。")
        if not args.evidence.strip():
            raise PublishError("请提供用于核实结果的证据说明。")
        recovered_creation = step["operation"] == "create" and args.outcome == "completed"
        if recovered_creation != bool(args.item_id):
            raise PublishError("仅在恢复已确认成功的 create 步骤时才需要传入 --item-id。")
        if recovered_creation:
            state["itemId"] = args.item_id
        step["state"] = "done" if args.outcome == "completed" else "pending"
        step.setdefault("resolutions", []).append({
            "resolvedAt": datetime.now(timezone.utc).isoformat(),
            "outcome": args.outcome,
            "evidence": args.evidence,
            "itemId": args.item_id,
        })
        save(args.journal, state)
    return public_status(state)


def _vdf_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\r\n", "\n")


def export_vdf(args):
    state = load(args.journal.resolve())
    content_step = next((s for s in state["steps"] if s["operation"] == "content"), None)
    fields = content_step["fields"] if content_step else {}
    entries = [
        ("appid", str(APPID)),
        ("publishedfileid", str(state["itemId"] or 0)),
        ("contentfolder", state["content"]),
    ]
    if "preview" in fields:
        entries.append(("previewfile", fields["preview"]["path"]))
    if "visibility" in fields:
        entries.append(("visibility", str(VISIBILITY[fields["visibility"]])))
    if "title" in fields:
        entries.append(("title", fields["title"]))
    if "description" in fields:
        entries.append(("description", fields["description"]))
    if state.get("changelog"):
        entries.append(("changenote", state["changelog"]))

    lines = ['"workshopitem"', "{"]
    for key, val in entries:
        lines.append(f'    "{key}"\t\t"{_vdf_escape(val)}"')
    lines.append("}")
    body = "\n".join(lines) + "\n"

    output_path = args.output.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(body, encoding="utf-8")
    return {
        "vdf": str(output_path),
        "appId": APPID,
        "publishedFileId": state["itemId"] or 0,
        "contentFolder": state["content"],
        "steamcmdExample": f'steamcmd +login <Steam账号> +workshop_build_item "{output_path}" +quit',
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    check_cmd = commands.add_parser("check", help="离线校验模组目录是否符合工坊扫描规则")
    check_cmd.add_argument("--content", required=True, type=Path)

    stage_cmd = commands.add_parser("stage", help="清理并打包生成干净的发布目录")
    stage_cmd.add_argument("--source", required=True, type=Path)
    stage_cmd.add_argument("--output", required=True, type=Path)
    stage_cmd.add_argument("--force", action="store_true")

    for name in ("plan", "upload", "status", "resolve", "vdf"):
        command = commands.add_parser(name)
        command.add_argument("--journal", required=True, type=Path)
        if name == "plan":
            command.add_argument("--content", required=True, type=Path)
            command.add_argument("--acceptance", required=True)
            mode = command.add_mutually_exclusive_group(required=True)
            mode.add_argument("--create", action="store_true")
            mode.add_argument("--item-id", type=parse_file_id)
            command.add_argument("--title")
            command.add_argument("--description-file", type=Path)
            command.add_argument("--preview", type=Path)
            command.add_argument("--visibility", choices=VISIBILITY)
            command.add_argument("--language")
            command.add_argument("--changelog", default="")
            command.add_argument("--locale", action="append", default=[])
            command.add_argument("--append-requirements", action="store_true")
            command.add_argument("--replace-screenshots", nargs="*", type=Path)
        elif name == "upload":
            command.add_argument("--sdk", type=Path)
            command.add_argument("--timeout", type=int, default=600)
        elif name == "resolve":
            command.add_argument("--outcome", required=True, choices=("completed", "failed"))
            command.add_argument("--evidence", required=True)
            command.add_argument("--item-id", type=parse_file_id)
        elif name == "vdf":
            command.add_argument("--output", required=True, type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            result = cmd_check(args)
        elif args.command == "stage":
            result = cmd_stage(args)
        elif args.command == "plan":
            result = public_status(plan(args))
        elif args.command == "upload":
            if args.timeout <= 0:
                raise PublishError("--timeout 必须为正整数。")
            result = upload(args)
        elif args.command == "status":
            result = public_status(load(args.journal))
        elif args.command == "resolve":
            result = resolve(args)
        else:
            result = export_vdf(args)
    except PUBLISH_ERRORS as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
