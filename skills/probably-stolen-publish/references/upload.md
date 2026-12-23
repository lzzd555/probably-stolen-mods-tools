# 上传与恢复流程

脚本位于当前技能目录下的 `scripts/publish.py`。运行前可用 `python3 <脚本路径> --help` 核对参数。

## 1. 离线清理打包与合规检查

不要直接把含 `.git`、源码或美术源文件的开发目录上传到创意工坊——《深空当铺》对本地 `Mods/` 会跳过点开头文件夹，但对**创意工坊物品会执行完整目录扫描**。

```bash
# 从开发/构建目录生成干净的发布目录，并自动执行 check
python3 <技能目录>/scripts/publish.py stage --source <源目录> --output <干净发布目录>

# 如输出目录已存在且确认覆盖
python3 <技能目录>/scripts/publish.py stage --source <源目录> --output <干净发布目录> --force

# 仅对现成发布目录执行离线合规校验
python3 <技能目录>/scripts/publish.py check --content <干净发布目录>
```

离线检查规则：
- 拒绝符号链接、硬链接、重解析点、Windows 非法字符/保留设备名、大小写冲突、空文件夹与超过 50,000 个文件。
- 拒绝任何以 `.` 开头的文件/目录以及 `.exe`/`.bat`/`.ps1`/`.js`/`.sh`/`.zip`/`.psd`/`.aseprite`/`.csproj`/`.sln` 等禁用扩展名。
- 校验 `manifest.xml`：`<ID>`、`<Name>`、`<GameVersions>`（数字版本或闭区间）、`<Capabilities>`（仅允许 `files`/`network`/`process`/`steam`/`steam-auth`/`window`；拒绝 2026-12-10 已停用的 `dynamic-code`/`native`/`reflection-external`/`threads`）、`<Assemblies>`（含可选 `<VersionBuilds>`）。
- 拒绝未列在 `<Assemblies>` 中的任何 `.dll`，以及与游戏/框架重名的 `.dll`（`0Harmony`、`Assembly-CSharp`、`Newtonsoft.Json`、`UnityEngine.*`、`System.*` 等）。

> 离线 `check` 不能替代游戏内字节码扫描。正式上传前请在游戏根目录放空文件 `dev.txt`，按 **F8** 运行 `mod-scan <你的模组ID>` 确认零违规。

## 2. 离线生成发布计划（`plan`）

`journal.json` **必须**保存在 `--content` 上传目录之外。

```bash
# 新建物品（必须提供 --title 和 --preview，未指定可见性时默认 private）
python3 <技能目录>/scripts/publish.py plan \
  --content <干净发布目录> \
  --journal <本地记录.json> \
  --acceptance '<验收范围、mod-scan 结果或已接受的未验证项>' \
  --create \
  --title '<标题>' \
  --preview <主图路径> \
  --description-file <描述文件.txt> \
  --changelog '<本次更新说明>'

# 更新已有物品（未指定的标题/描述/主图/可见性/截图保持原样）
python3 <技能目录>/scripts/publish.py plan \
  --content <干净发布目录> \
  --journal <本地记录.json> \
  --acceptance '<验收范围与证据>' \
  --item-id <工坊物品ID> \
  --changelog '<本次更新说明>'
```

### 页面字段参数表

| 变更 | 参数 | 约束 |
| --- | --- | --- |
| 标题、描述、主语言 | `--title`、`--description-file`、`--language` | 标题 < 128 UTF-8 字节，描述 < 8000 UTF-8 字节 |
| 主图与可见性 | `--preview`、`--visibility public\|friends-only\|private\|unlisted` | 新建默认 `private`；主图至少 512×512 PNG/JPEG，超 1 MB 自动重编码为 PNG |
| 更新说明 | `--changelog` | 仅本次提交日志，不修改页面描述 |
| 多语言槽 | 重复 `--locale LANGUAGE=FILE` | `FILE` 为 UTF-8 JSON，仅允许 `title` 和/或 `description` |
| 替换附加截图 | `--replace-screenshots <图1 图2 ...>` | 最多 20 张；不传参数表示清空；不传该标记表示不触碰图库；超 1 MB 自动压缩为 JPEG |
| 追加前置模组段 | `--append-requirements` | 读取 `manifest.xml` `<Prerequisites>`，并从本机已装工坊内容反查名称与链接，生成 BBCode 段追加到每个写入的描述末尾 |

压缩副本会保存到 `<journal>.assets/` 目录并记录 SHA-256，需要安装 Pillow（`python3 -m pip install pillow`）。

## 3. 执行上传与查看状态

```bash
python3 <技能目录>/scripts/publish.py upload --journal <本地记录.json>
python3 <技能目录>/scripts/publish.py status --journal <本地记录.json>
```

## 4. 异常与未知结果恢复

- **明确失败（`pending`）**：修复原因（如网络、权限、登录状态）且内容与计划未变时，可继续用原 journal 执行 `upload`。
- **结果未知（`unknown` / `in_flight`）**：脚本会锁止重传以防重复创建或覆盖。请先通过 Steam 客户端页面或 Steam `logs/workshop_log.txt` 核实该步真实结果，再执行：

```bash
python3 <技能目录>/scripts/publish.py resolve \
  --journal <本地记录.json> \
  --outcome completed|failed \
  --evidence '<核实证据说明>'
# 若是已确认成功的 create 步骤，还需补充 --item-id <新物品ID>
```

## 5. `steamcmd` `.vdf` 回退导出

如果当前环境没有桌面 Steam 会话，可离线从 `journal.json` 导出 `.vdf`：

```bash
python3 <技能目录>/scripts/publish.py vdf --journal <本地记录.json> --output <mod.vdf>
```

导出文件已预设 `"appid" "4348910"`，随后可按官方指引使用 `steamcmd +login <账号> +workshop_build_item "<mod.vdf>" +quit` 上传。
