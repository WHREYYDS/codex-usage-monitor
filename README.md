# Codex 用量监控 0.2.4（Linux 独立桌面版）
适用于 Ubuntu / Kubuntu 26.04、有桌面环境并装有 Codex 的用户。无需管理员权限运行；安装 DEB 需要按系统提示授权。只支持本机可读的标准用量日志，不需要账号登录，不代表云端总用量。

## 安装与使用
1. 下载 DEB，运行 `sudo apt install ./codex-usage-monitor-desktop_0.2.4-1_all.deb`。APT 从系统仓库补齐 PySide6 和 Qt QML 插件，首次安装可能需要联网。
2. 在应用菜单搜索 **Codex 用量统计** 或运行 `codex-usage-monitor-desktop`。主窗口支持用量汇总、时间/模型/聊天筛选、任务吞吐、项目归属和本地诊断。启动时扫描日志，窗口打开期间约每 30 秒扫描；数据较多时首次索引可能较久。
3. 数据来源是 `$CODEX_HOME/sessions` 和 `archived_sessions` 内的用量日志；未设置时使用标准 Codex 用户目录。历史额度不是实时剩余额度；未记录的项目、型号和计时不猜测。数字只覆盖本机，缓存从日志独立重建，不迁移旧版账户或配置。内置参考价格未联网更新。
4. 用 `sudo apt remove codex-usage-monitor-desktop` 卸载。账本默认保留在 `$XDG_DATA_HOME/codex-usage-monitor-desktop-local`（默认数据根目录 ~/.local/share）；如不再需要可自行删除此专用目录。

## Codex 输入区域内嵌
0.2.4 保留独立主窗口，并移除了浮动小窗。未实现输入栏内嵌：按当前公开扩展契约，没有受支持的常驻输入区域挂载点。详见 [输入区域兼容性说明](COMPOSER-COMPATIBILITY.md)。

## 从源码复现
解压源码 ZIP 后，在源码根目录运行 `python3 packaging/build.py ../codex-usage-monitor-desktop_0.2.4-1_all.deb`。需要 Python 3.14、dpkg-deb 与标准库，构建过程不下载任何组件。安装了列明依赖以及 bubblewrap、desktop-file-utils 后，可执行 `bash packaging/verify.sh ../codex-usage-monitor-desktop_0.2.4-1_all.deb`，在临时目录和断网命名空间内验证。此发行包不含 Codex 或 Qt 二进制。许可与替换说明见 THIRD_PARTY_NOTICES.md。

