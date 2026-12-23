---
name: probably-stolen-publish
description: 将《深空当铺：可能是偷的》（Probably Stolen，AppID 4348910）模组离线清理打包、校验并直接通过 Steamworks ISteamUGC API 上传或更新到 Steam 创意工坊；支持断点恢复与 steamcmd .vdf 回退导出。
---

# 深空当铺工坊发布

用于《深空当铺：可能是偷的》（*Probably Stolen*，Steam AppID `4348910`）创意工坊模组的清理打包、合规检查、离线计划与 Steamworks `ISteamUGC` API 直连上传。

1. **离线清理与合规检查（`stage` / `check`）**：按 [上传与恢复](references/upload.md) 清理掉 `.git`、`.DS_Store`、`.vs`、`bin`/`obj`、脚本、压缩包、美术源文件与空目录，校验 `manifest.xml` 的 `<ID>`、`<Name>`、`<GameVersions>`、`<Assemblies>`、`<Capabilities>` 与 `<Prerequisites>`，确保无未列出 DLL 或与游戏/框架重名的 DLL。正式上传前提醒用户在游戏根目录放置空 `dev.txt` 并按 **F8** 执行 `mod-scan <modId>` 完成字节码级静态扫描。
2. **离线计划（`plan`）**：在上传内容目录之外保存 `journal.json`，记录内容树 SHA-256、`--acceptance` 验收说明、创建或更新目标、页面变更与保留项。首次创建必须显式指定 `--title` 与 `--preview` 且默认设为 `private`（私密）；更新默认保留未显式指定的既有标题、描述、主图、可见性与截图。超过 1 MB 的主图/截图自动同图重编码压缩（需 Pillow，主图保持 PNG 且至少 512×512）。`--append-requirements` 会将 `manifest.xml` 的 `<Prerequisites>` 追加为描述末尾的前置模组段。
3. **获得用户明确授权后上传（`upload --journal`）**：按 [Steamworks SDK 环境](references/sdk-env.md) 复用本机已登录的桌面 Steam 会话直连 AppID `4348910` 上传。已经明确授权同一份计划时不重复询问；新增创建、转公开或扩大写入范围前先向用户确认。若当前环境无法使用桌面 Steam，可用 `vdf` 子命令离线导出供 `steamcmd` 使用。
4. **报告与恢复**：按 `journal.json` 报告物品 ID、工坊链接、已完成与未完成步骤。若出现 `unknown` 或 `in_flight` 状态（例如超时、断连），严禁盲目重试或新建 journal 重复创建；先人工核实真实结果，再用 `resolve` 记录证据后决定是否继续。

代理不收集 Steam 密码、令牌或验证码；验证工具行为时仅使用离线检查或模拟后端，不对生产工坊物品试跑。
