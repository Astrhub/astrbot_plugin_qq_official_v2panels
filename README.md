# QQ 官方 V2 指令面板

本插件通过 QQ V2 适配器的公开服务管理指令目录、草稿、预览和迁移快照。

第一阶段只写入插件自己的 SQLite，默认不创建、更新或删除 QQ 远端面板，也不自动接管旧面板。远端写入须在目录、迁移、所有权和未知结果回归稳定后单独启用。

插件数据保存于 AstrBot 的 `data/plugin_data/astrbot_plugin_qq_official_v2panels/panels.sqlite3`。插件不导入适配器私有模块，不读取适配器数据库，不保存 `owner_token` 或 QQ 凭据。
