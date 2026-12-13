# QQ 官方 V2 指令面板

在 AstrBot 4.30.4 或更高版本中安装包含 [PR #57](https://github.com/Astrhub/astrbot_plugin_qq_official_v2adapter/pull/57) 的 QQ 官方 V2 适配器，启用机器人后，用 Dashboard 管理员账号打开「插件视图 → QQ 指令面板」。

选择实例和场景，按需添加、排序或移除指令。群聊和单聊可指定最多 20 个在当前机器人下有聊天记录的 OpenID。生成预览，核对指令及来源后保存。每个面板最多 20 项，包括末尾的 `v2menu`。要让聊天中的 `v2menu` 有响应，请另装 QQ 官方 V2 扩展。

## 场景预留与核对

保存草稿后，在「场景预留」中勾选确认，点击「预留当前版本」。同一 AppID 和环境下，每个场景只允许一个实例预留。修改草稿后需重新预留；释放预留会保留草稿。这些操作不会发布到 QQ。

点击「核对状态」才会查询 QQ。工作区会统计该场景的面板数量；如果导入了旧面板，就按 ID 比对快照，不接管旧面板。若存在未决操作，工作区会核对适配器账本和面板详情。结果未知、部分成功或详情不一致时不能覆盖预留，也不会重发。

## 从适配器导入

1. 停用原实例各场景的面板托管，核对未决写入和手动覆盖。
2. 在已登录的 Dashboard 所在站点访问 `GET /api/v1/plugins/extensions/astrbot_plugin_qq_official_v2adapter/panels/export?platform_id=<实例 ID>`，将响应保存为 JSON。
3. 在对应实例的空工作区展开「从适配器导入快照」，选择文件（不超过 1 MiB），确认导入四个场景。逐个预览并重新确认指令来源。

草稿、快照和预留记录保存在 `data/plugin_data/astrbot_plugin_qq_official_v2panels/panels.sqlite3`。停用插件后再备份或恢复数据库。若有未决操作，请保留本插件和适配器的账本，按原操作 ID 核对。

## 隔离测试

在 Linux 上安装 bubblewrap，设置 `QQ_ADAPTER` 指向适配器仓库，`ASTRBOT_SOURCE` 指向 AstrBot 源码，`PYTHON_ENV` 指向装有宿主开发依赖的 Python 3.12 虚拟环境，然后运行 `bash scripts/test-isolated.sh -q`。

浏览器回归还需设置 `NODE_BIN`（Node 24 可执行文件）、`PLAYWRIGHT_CORE`（playwright-core 包目录）、`CHROMIUM_DIR`（包含 chrome-headless-shell 的目录）和 `BROWSER_RESULTS`（空的截图输出目录）。
