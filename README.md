# 深空当铺工坊发布（`probably-stolen-publish`）

为《深空当铺：可能是偷的》（*Probably Stolen*，Steam AppID `4348910`）打造的 Antigravity 插件：直接通过 **Steamworks `ISteamUGC` C API** 复用本机已登录的桌面 Steam 会话，完成模组的离线清理打包、合规校验、计划生成、直连上传、断点恢复以及 `steamcmd` `.vdf` 回退导出。

> **注意**：官方禁止的是**模组 DLL 在游戏内**调用 `SteamUGC` 上传/修改工坊物品；本插件是外部独立 Python 工具，直接与本机已登录的桌面 Steam 通信，不受游戏内扫描器限制。

## 主要功能

所有脚本位于 `skills/probably-stolen-publish/scripts/publish.py`：

| 子命令 | 说明 |
| --- | --- |
| `stage` | 从源目录复制出干净的发布目录（自动剔除 `.git`/`.DS_Store`/`.vs`/`bin`/`obj`/脚本/压缩包/美术源文件/空目录），并立即执行 `check` 合规校验 |
| `check` | 离线校验目录是否符合游戏加载器与 2026-12 创意工坊扫描器规则，输出 JSON 报告与 SHA-256 树摘要 |
| `plan` | 生成离线发布计划与 `journal.json`（不连接 Steam）；新建默认 `private`，更新默认保留未指定字段；超过 1 MB 的主图/截图自动同图压缩 |
| `upload` | 复用桌面 Steam 会话，通过 Steamworks `ISteamUGC` 按 journal 分步创建/更新并提交到 AppID `4348910` |
| `status` | 读取并展示 `journal.json` 当前进度、物品 ID 与工坊链接 |
| `resolve` | 在人工核实 `unknown`/`in_flight` 步骤真实结果后记录裁决并解锁恢复 |
| `vdf` | 从 `journal.json` 离线导出 `steamcmd` 兼容的 `workshopitem` `.vdf` 描述文件（桌面 Steam 不可用时的回退方案） |

## 离线校验覆盖的 2026-12 工坊扫描器规则

- **无链接与安全路径**：拒绝符号链接、硬链接（`nlink > 1`）、Windows 重解析点、大小写冲突、保留设备名与非法字符。
- **文件数量与隐藏文件**：不超过 50,000 个文件；拒绝任何以 `.` 开头的文件/目录（如 `.git`、`.vs`、`.idea`、`.DS_Store`）。
- **禁用扩展名**：拒绝可执行/脚本（`.exe`、`.bat`、`.cmd`、`.ps1`、`.js`、`.sh`、`.lnk` 等）、压缩包（`.zip`、`.7z`、`.rar` 等）、美术源文件（`.psd`、`.aseprite`、`.xcf`、`.blend` 等）、工程文件（`.csproj`、`.sln` 等）。
- **`manifest.xml` 契约**：
  - 根标签 `<Manifest>`，合法 `<ID>`（最多 64 位，不以 `.` 开头）与非空 `<Name>`。
  - `<GameVersions>` 格式校验（如 `1.0.2` 或闭区间 `1.0.1 - 1.0.2`；拒绝 `102`、`100-Rev14` 或 `1.0 - *`）。
  - `<Assemblies>` 与 `<VersionBuilds>`：所有目录内 `.dll` 必须显式列出，拒绝未列出 DLL 及与游戏/框架重名的 DLL（如 `0Harmony.dll`、`Assembly-CSharp.dll`、`Newtonsoft.Json.dll`、`UnityEngine.*`、`System.*` 等）。
  - `<Capabilities>` 必填：仅允许 `files`、`network`、`process`、`steam`、`steam-auth`、`window`；明确拒绝 2026-12-10 已停用的 `dynamic-code`、`native`、`reflection-external`、`threads`。
  - `<Prerequisites>`：提取依赖列表，支持 `--append-requirements` 自动拼接 BBCode 前置段。

## Steamworks SDK 查找顺序

1. 命令行 `--sdk <绝对路径>`
2. 环境变量 `PROBABLY_STOLEN_STEAM_DYLIB`
3. Steam 库目录中《深空当铺》自带的 `steam_api64.dll` / `libsteam_api.dylib` / `libsteam_api.so`
4. Steam 库目录中其它兼容的本机可再分发 Steamworks 动态库（优先 RimWorld 标准路径，其次扫描 `steamapps/common` 下导出 `SteamAPI_ManualDispatch_Init` 的匹配架构库）

> 离线 `stage`、`check`、`plan`、`status`、`vdf` **不依赖** Steamworks 库或桌面 Steam。
> 正式上传前建议仍在游戏内按 **F8** 运行 `mod-scan <你的模组ID>` 完成字节码级静态扫描。

## 运行测试

```bash
python3 -m unittest discover -s skills/probably-stolen-publish/scripts -p "test_*.py" -v
```
