# Steamworks SDK 环境

离线 `stage`、`check`、`plan`、`status`、`vdf` 不需要 Steamworks 动态库或桌面 Steam 会话。

## 1. 动态库查找顺序

执行 `upload` 时，脚本按以下顺序定位与当前 Python 架构匹配的 Steamworks 动态库：

1. 命令行 `--sdk <动态库绝对路径>`
2. 环境变量 `PROBABLY_STOLEN_STEAM_DYLIB`
3. Steam 库目录中《深空当铺》的标准路径：
   - **Windows**：`steamapps/common/Probably Stolen/steam_api64.dll`、`Probably Stolen_Data/Plugins/x86_64/steam_api64.dll` 等
   - **macOS**：`steamapps/common/Probably Stolen/Probably Stolen.app/Contents/MacOS/libsteam_api.dylib` 等
   - **Linux**：`steamapps/common/Probably Stolen/libsteam_api.so`、`Probably Stolen_Data/Plugins/x86_64/libsteam_api.so`
4. Steam 库目录中其它兼容的本机可再分发 Steamworks 动态库（优先检查 RimWorld 标准路径，如 macOS 的 `libsteam_api.dylib` / Windows 的 `steam_api64.dll`，再扫描 `steamapps/common` 下最多 5 层并验证是否导出 `SteamAPI_ManualDispatch_Init` 与 `ISteamUGC` 接口）。

> Valve 的可再分发 Steamworks 库本身是游戏无关的——脚本在临时工作目录写入 `steam_appid.txt`（内容为 `4348910`）并设置 `SteamAppId`/`SteamGameId` 后初始化桌面 Steam 会话，初始化后还会强制核对 `GetAppID() == 4348910`。

## 2. 接口版本兼容

- 初始化：优先使用 `SteamAPI_InitFlat`，如库较旧则自动回退到 `SteamAPI_Init`。
- 接口探测：自动按降序探测 `ISteamUGC`（`v021`–`v014`）、`ISteamUser`（`v023`–`v019`）与 `ISteamUtils`（`v010`–`v009`）。
- 仅支持 64 位小端平台（Windows x86_64、macOS x86_64/arm64、Linux x86_64）。

## 3. 桌面 Steam 会话要求

- 桌面 Steam 客户端必须正在运行且已登录拥有《深空当铺》（AppID `4348910`）的账号。
- 首次向该游戏提交创意工坊物品时，可能需要在 Steam 网页端/客户端接受一次创意工坊法律协议（`needsAgreement: true`）。
- 若需无桌面客户端发布，请使用 `publish.py vdf` 导出 `.vdf` 文件并交给 `steamcmd`。
- **绝对不要**在命令行或脚本中传入 Steam 密码、令牌或验证码，也不要把第三方来源不明的 `steam_api64.dll` 放进系统目录或模组目录。
