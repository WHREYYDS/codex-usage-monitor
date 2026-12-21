# Codex 桌面输入区域内嵌：兼容性说明

核对的本机版本为 ChatGPT Desktop Linux 26.1209.22210（随包 Codex CLI 0.177.1）。只查看软件包版本与随程序分发的插件清单字段；未读账号、真实会话或会话配置。随包的 Browser 和 Plan 等插件在 `interface` 中可提供一个 `composerIcon` 图标路径，不是输入框区域挂载组件、读数或更新回调的契约。

依据 OpenAI 的官方文档：
- [插件打包和清单](https://developers.openai.com/plugins/build/plugins)：清单描述图标、插件能力与运行时扩展；`apps` 是已登记的 MCP 服务器映射，hooks 是运行时生命周期处理，不承载输入框面板。
- [插件 UI 及其交互](https://developers.openai.com/plugins/build/chatgpt-ui) 与 [UI 容器指南](https://developers.openai.com/plugins/concepts/ui-guidelines)：工具结果可有可交互 UI；Inline 是消息内容区域，不是 composer 的持久控件。桌面 MCP widgets 仍是工具 UI，不是输入栏挂载位。
- [Codex Desktop 的 Widget 来源说明](https://developers.openai.com/plugins/guides/widget-origin-migration)：直接在 Codex Desktop 配置的 MCP 服务器可有注册级来源的 widget，这个来源规则不授予对原生输入区域的访问。

未找到当前版本对第三方公开的输入区域挂载契约，故本版不声称实现或测试原生输入区。未采用旧版私有桌面渲染方案；没有安装本地插件、注入代码、替换或改写客户端、代理模型请求，也没有绕过安全限制。

可复用的部分：PySide6 主窗口仍通过只接受授权的本地只读聚合响应显示日志额度，本机日志采集与视图分开。未将此内部端点暴露给 Codex，未增加新本地监听或协议。后续如果宿主明确提供输入区插槽，才适合在其公开 API 下复用只读聚合数据；真实入口验收应验证面板随输入区出现，不改输入内容、无模型工具调用、无额外后台副作用，且通过宿主方式可移除。
