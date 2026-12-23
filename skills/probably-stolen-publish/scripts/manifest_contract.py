"""Verify and stage a Probably Stolen (深空当铺) mod folder for Steam Workshop."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import xml.etree.ElementTree as ET


class ModContractError(ValueError):
    """The selected folder cannot pass Probably Stolen Workshop compliance checks."""


@dataclass(frozen=True)
class VerifiedMod:
    content: Path
    mod_id: str
    name: str
    mod_version: str
    game_versions: tuple[str, ...]
    assemblies: tuple[str, ...]
    capabilities: tuple[str, ...]
    prerequisites: tuple[str, ...]
    digest: str
    file_count: int
    warnings: tuple[str, ...]


MAX_FILE_COUNT = 50_000

_MOD_ID = re.compile(r'^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}$')
_VERSION_PART = r'\d+\.\d+(?:\.\d+){0,2}'
_GAME_VERSION = re.compile(rf'^{_VERSION_PART}$')
_GAME_VERSION_RANGE = re.compile(rf'^({_VERSION_PART})\s*-\s*({_VERSION_PART})$')
_DEVICE = re.compile(r'^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])$', re.I)
_REPARSE = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)

ALLOWED_CAPABILITIES = frozenset({
    'files',
    'network',
    'process',
    'steam',
    'steam-auth',
    'window',
})

RETIRED_CAPABILITIES = frozenset({
    'dynamic-code',
    'native',
    'reflection-external',
    'threads',
})

FORBIDDEN_EXTENSIONS = frozenset({
    # Executables & scripts
    '.exe', '.bat', '.cmd', '.ps1', '.vbs', '.vbe', '.js', '.mjs', '.cjs',
    '.wsf', '.sh', '.command', '.lnk', '.msi', '.scr', '.com',
    # Archives
    '.zip', '.7z', '.rar', '.tar', '.gz', '.tgz', '.bz2', '.xz',
    # Art source files
    '.psd', '.psb', '.aseprite', '.ase', '.xcf', '.clip', '.kra', '.blend', '.ai',
    # Project / IDE build artifacts
    '.csproj', '.sln', '.user', '.suo',
})

_FORBIDDEN_ASSEMBLY_STEMS = frozenset({
    '0harmony',
    'assembly-csharp',
    'assembly-csharp-firstpass',
    'newtonsoft.json',
    'steamworks.net',
    'com.rlabrecque.steamworks.net',
    'mscorlib',
    'netstandard',
    'monomod.common',
    'monomod.runtime.detour',
    'monomod.utils',
    'mono.cecil',
    'qfsw.qc',
    'es3',
    'dsececil',
})

_FORBIDDEN_ASSEMBLY_PREFIXES = (
    'unityengine',
    'unity.',
    'system.',
    'microsoft.',
)

_STAGE_SKIP_DIRS = frozenset({'bin', 'obj'})


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ModContractError(message)


def _kind(path: Path) -> str:
    info = path.lstat()
    _require(
        not stat.S_ISLNK(info.st_mode) and not (getattr(info, 'st_file_attributes', 0) & _REPARSE),
        f'模组路径中不允许包含符号链接或重解析点：{path}',
    )
    if stat.S_ISDIR(info.st_mode):
        return 'directory'
    _require(stat.S_ISREG(info.st_mode), f'模组路径中包含非常规文件：{path}')
    _require(info.st_nlink <= 1, f'模组路径中不允许包含硬链接：{path}')
    return 'file'


def _directory(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    for component in (*reversed(path.parents), path):
        _require(_kind(component) == 'directory', f'需要有效的目录：{component}')
    return path.resolve(strict=True)


def _validate_relative(value: str, *, allow_dot_prefix: bool = False) -> str:
    _require(isinstance(value, str) and bool(value), '相对路径必须为非空字符串。')
    _require('\\' not in value, f'清单/路径请使用正斜杠或相对路径（不支持反斜杠）：{value!r}')
    for part in value.split('/'):
        _require(
            bool(part)
            and part not in ('.', '..')
            and part == part.rstrip(' .')
            and not any(ch in '<>:"\\|?*' or ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF for ch in part)
            and not _DEVICE.match(part.split('.', 1)[0].rstrip(' ')),
            f'不安全的相对路径：{value!r}',
        )
        if not allow_dot_prefix:
            _require(
                not part.startswith('.'),
                f'创意工坊会完整扫描隐藏文件/目录，请移除以 "." 开头的条目：{value!r}',
            )
    return value


def _normalize_assembly_path(raw: str, folder: str = '') -> str:
    cleaned = raw.strip().replace('\\', '/')
    _require(bool(cleaned), 'manifest.xml 中存在空的 <Assembly> 项。')
    _require(not cleaned.startswith('/') and not re.match(r'^[A-Za-z]:', cleaned),
             f'<Assembly> 必须为相对路径：{raw!r}')
    _require(cleaned.lower().endswith('.dll'), f'<Assembly> 必须以 .dll 结尾：{raw!r}')
    parts = cleaned.split('/')
    _require('..' not in parts and '.' not in parts, f'<Assembly> 不能包含 "." 或 ".."：{raw!r}')
    if folder:
        # Check if raw already starts with folder/
        folded_prefix = folder.casefold() + '/'
        candidate = cleaned if cleaned.casefold().startswith(folded_prefix) else f'{folder}/{cleaned}'
    else:
        candidate = cleaned
    return _validate_relative(candidate)


def _check_assembly_name(rel_path: str) -> None:
    stem = Path(rel_path).stem.casefold()
    _require(
        stem not in _FORBIDDEN_ASSEMBLY_STEMS
        and not any(stem.startswith(prefix) for prefix in _FORBIDDEN_ASSEMBLY_PREFIXES),
        f'不允许自带与游戏或框架重名的程序集：{rel_path}',
    )


def _file_hash(path: Path) -> str:
    _require(_kind(path) == 'file', f'文件在校验过程中发生变化：{path}')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _parse_version_tuple(version_str: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version_str.split('.'))


def _validate_game_version(entry: str) -> str:
    text = entry.strip()
    _require(bool(text), 'manifest.xml 的 <GameVersions> 中存在空的 <Version> 项。')
    if _GAME_VERSION.match(text):
        return text
    match = _GAME_VERSION_RANGE.match(text)
    if match:
        low, high = match.group(1), match.group(2)
        _require(
            _parse_version_tuple(low) <= _parse_version_tuple(high),
            f'<GameVersions> 区间下界大于上界：{text!r}',
        )
        return f'{low} - {high}'
    raise ModContractError(
        f'无效的 <GameVersions> 条目：{text!r}。'
        '请使用数字版本号（如 1.0.2 或 1.0）或闭区间（如 1.0.1 - 1.0.2），'
        '不要使用商店标签（如 102、100-Rev14）或开放区间（如 1.0 - *）。'
    )


def _collect_tree(content: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    folded: set[str] = set()
    stack: list[Path] = [content]
    while stack:
        parent = stack.pop()
        children = list(parent.iterdir())
        _require(children, f'模组目录中存在空文件夹：{parent}')
        for child in children:
            rel = _validate_relative(child.relative_to(content).as_posix())
            key = rel.casefold()
            _require(key not in folded, f'Windows 大小写路径冲突：{rel!r}')
            folded.add(key)
            if _kind(child) == 'directory':
                stack.append(child)
            else:
                ext = child.suffix.casefold()
                _require(
                    ext not in FORBIDDEN_EXTENSIONS,
                    f'创意工坊包中不允许包含该类型文件（{ext}）：{rel}',
                )
                files[rel] = child
                _require(
                    len(files) <= MAX_FILE_COUNT,
                    f'模组文件总数超过工坊扫描上限（{MAX_FILE_COUNT}）。',
                )
    return files


def _parse_manifest(raw: bytes, file_lookup: dict[str, str]) -> tuple[
    str, str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...], list[str]
]:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ModContractError(f'manifest.xml XML 解析失败：{exc}') from exc

    _require(root.tag == 'Manifest', f'manifest.xml 根标签必须为 <Manifest>，实际为 <{root.tag}>。')

    mod_id = (root.findtext('ID') or '').strip()
    _require(_MOD_ID.match(mod_id), (
        f'无效的 <ID>：{mod_id!r}。仅允许 ASCII 字母、数字、_、-、.，不能以 "." 开头，长度 1-64。'
    ))

    name = (root.findtext('Name') or '').strip()
    _require(bool(name), 'manifest.xml 缺少非空的 <Name>。')

    mod_version = (root.findtext('ModVersion') or '').strip()
    warnings: list[str] = []

    # GameVersions
    game_versions_list: list[str] = []
    gv_el = root.find('GameVersions')
    if gv_el is None:
        warnings.append('manifest.xml 缺少 <GameVersions>，游戏模组菜单可能显示版本警告。')
    else:
        for node in gv_el.findall('Version'):
            game_versions_list.append(_validate_game_version(node.text or ''))
        if not game_versions_list:
            warnings.append('manifest.xml 的 <GameVersions> 为空，游戏模组菜单可能显示版本警告。')

    # Capabilities (required)
    cap_el = root.find('Capabilities')
    _require(cap_el is not None, 'manifest.xml 缺少必填的 <Capabilities> 元素（无特殊权限时请保留 <Capabilities />）。')
    caps: list[str] = []
    seen_caps: set[str] = set()
    for node in cap_el:
        cap = (node.text or '').strip()
        _require(bool(cap), f'<Capabilities> 中存在空条目 <{node.tag}>。')
        if cap in RETIRED_CAPABILITIES:
            raise ModContractError(
                f'能力 {cap!r} 已于 2026-12-10 停用并一律拒绝，请移除相关代码并从 <Capabilities> 中删除。'
            )
        _require(
            cap in ALLOWED_CAPABILITIES,
            f'未知的能力声明：{cap!r}。仅允许：{", ".join(sorted(ALLOWED_CAPABILITIES))}。',
        )
        if cap not in seen_caps:
            seen_caps.add(cap)
            caps.append(cap)

    # Prerequisites
    prereqs: list[str] = []
    seen_prereqs: set[str] = set()
    prereq_el = root.find('Prerequisites')
    if prereq_el is not None:
        for node in prereq_el.findall('Mod'):
            dep = (node.text or '').strip()
            if dep and dep.casefold() not in seen_prereqs:
                seen_prereqs.add(dep.casefold())
                prereqs.append(dep)

    # Assemblies (root <Assemblies> and/or <VersionBuilds>/<Build>)
    assemblies: list[str] = []
    seen_asm: set[str] = set()

    def _add_assembly(rel_candidate: str) -> None:
        actual = file_lookup.get(rel_candidate.casefold())
        _require(actual is not None, f'manifest.xml 声明的程序集不存在：{rel_candidate}')
        _check_assembly_name(actual)
        key = actual.casefold()
        if key not in seen_asm:
            seen_asm.add(key)
            assemblies.append(actual)

    root_asm_el = root.find('Assemblies')
    if root_asm_el is not None:
        for node in root_asm_el.findall('Assembly'):
            rel = _normalize_assembly_path(node.text or '')
            _add_assembly(rel)

    vb_el = root.find('VersionBuilds')
    vb_found = False
    if vb_el is not None:
        builds = vb_el.findall('Build')
        for build in builds:
            vb_found = True
            folder_raw = (build.findtext('Folder') or '').strip().replace('\\', '/').strip('/')
            if folder_raw:
                _validate_relative(folder_raw)
            b_asm_el = build.find('Assemblies')
            _require(
                b_asm_el is not None,
                'manifest.xml 的 <VersionBuilds>/<Build> 缺少 <Assemblies> 元素。',
            )
            b_list = b_asm_el.findall('Assembly')
            _require(bool(b_list), 'manifest.xml 的 <VersionBuilds>/<Build>/<Assemblies> 至少需要一个 <Assembly>。')
            for node in b_list:
                raw_asm = (node.text or '').strip()
                # Resolve relative to <Folder> first; fall back to root if explicitly prefixed or located there.
                rel_in_folder = _normalize_assembly_path(raw_asm, folder_raw) if folder_raw else _normalize_assembly_path(raw_asm)
                if folder_raw and rel_in_folder.casefold() not in file_lookup:
                    rel_root = _normalize_assembly_path(raw_asm)
                    if rel_root.casefold() in file_lookup:
                        _add_assembly(rel_root)
                        continue
                _add_assembly(rel_in_folder)

    if not vb_found:
        _require(root_asm_el is not None, 'manifest.xml 缺少必填的 <Assemblies> 元素。')
    _require(bool(assemblies), 'manifest.xml 至少必须声明一个有效的 .dll 程序集。')

    return (
        mod_id,
        name,
        mod_version,
        tuple(game_versions_list),
        tuple(assemblies),
        tuple(caps),
        tuple(prereqs),
        warnings,
    )


def verify_mod_dir(content: Path) -> VerifiedMod:
    """Verify a Probably Stolen mod directory offline against Workshop scanner rules."""
    try:
        content = _directory(content)
        files = _collect_tree(content)
        file_lookup = {rel.casefold(): rel for rel in files}
        manifest_rel = file_lookup.get('manifest.xml')
        _require(manifest_rel is not None and manifest_rel == 'manifest.xml',
                 '模组根目录缺少 manifest.xml（文件名须为小写 manifest.xml）。')
        manifest_raw = files[manifest_rel].read_bytes()
        (
            mod_id,
            name,
            mod_version,
            game_versions,
            assemblies,
            capabilities,
            prerequisites,
            warnings,
        ) = _parse_manifest(manifest_raw, file_lookup)

        declared_dll_keys = {rel.casefold() for rel in assemblies}
        for rel in sorted(files):
            if rel.lower().endswith('.dll'):
                _check_assembly_name(rel)
                _require(
                    rel.casefold() in declared_dll_keys,
                    f'发现未在 manifest.xml <Assemblies> 中列出的 DLL（工坊扫描器会直接拒绝）：{rel}',
                )

        hashes: dict[str, str] = {}
        for rel, path in sorted(files.items()):
            if rel == manifest_rel:
                hashes[rel] = hashlib.sha256(manifest_raw).hexdigest()
            else:
                hashes[rel] = _file_hash(path)

        tree_payload = json.dumps(sorted(hashes.items()), ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        digest = hashlib.sha256(tree_payload).hexdigest()
        return VerifiedMod(
            content=content,
            mod_id=mod_id,
            name=name,
            mod_version=mod_version,
            game_versions=game_versions,
            assemblies=assemblies,
            capabilities=capabilities,
            prerequisites=prerequisites,
            digest=digest,
            file_count=len(files),
            warnings=tuple(warnings),
        )
    except ModContractError:
        raise
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ModContractError(f'无法校验模组目录：{exc}') from exc


def stage_mod_dir(source: Path, output: Path, *, force: bool = False) -> VerifiedMod:
    """Copy a clean Workshop payload from source to output, then run verify_mod_dir."""
    src = _directory(source)
    out = Path(os.path.abspath(output))
    _require(out != src, '输出目录不能与源目录相同。')
    _require(not out.is_relative_to(src), '输出目录不能位于源目录内部。')
    if out.exists():
        _require(force, f'输出目录已存在：{out}（如需覆盖请传入 --force）。')
        _kind(out)
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=False)

    try:
        copied_count = 0
        for root_str, dirnames, filenames in os.walk(src, topdown=True, followlinks=False):
            root_path = Path(root_str)
            # Prune dot-prefixed directories and build artifact folders in-place.
            dirnames[:] = [
                d for d in sorted(dirnames)
                if not d.startswith('.') and d.casefold() not in _STAGE_SKIP_DIRS
            ]
            for filename in sorted(filenames):
                if filename.startswith('.'):
                    continue
                src_file = root_path / filename
                rel = src_file.relative_to(src)
                if src_file.suffix.casefold() in FORBIDDEN_EXTENSIONS:
                    continue
                _kind(src_file)
                dest_file = out / rel
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dest_file)
                copied_count += 1
        _require(copied_count > 0, f'源目录中没有可打包的模组文件：{src}')
        # Remove any empty directories (unlikely with file-driven copy, kept as safeguard).
        for root_str, dirnames, filenames in os.walk(out, topdown=False):
            current = Path(root_str)
            if current != out and not dirnames and not filenames:
                current.rmdir()
        return verify_mod_dir(out)
    except Exception:
        if out.exists():
            shutil.rmtree(out, ignore_errors=True)
        raise
