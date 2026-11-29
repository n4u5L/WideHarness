# 上游署名与修改

WideHarness 的 Compose 组件包含来自 RikkaHub 及其贡献者的源码。固定版本是 RikkaHub 3.3.1，提交 `2435dbdf4690fe26d424b8d1ab778bcde9c6cd75`，许可为 GNU Affero General Public License v3.0。项目内保留[完整许可证](LICENSE)和上游文件中的版权声明。[固定提交的许可证](https://github.com/rikkahub/rikkahub/blob/2435dbdf4690fe26d424b8d1ab778bcde9c6cd75/LICENSE)

WideHarness 于 2026-11-27 移植并修改了源码注释中标记为 `Adapted by WideHarness` 的文件。改动包括使用组件属性与回调替换应用服务依赖，接入 WideHarness 的会话及模型标识，调整资源和业务文案，以及替换构建配置。复用源码的文件头记录了对应的上游路径。

分发派生组件时，保留版权、许可证、修改说明并按 AGPLv3 第 4–6 节提供对应源码。第 13 节允许与 GPLv3 作品组合，并规定修改版支持经网络远程交互时向这些用户提供对应源码的方式。分发配色、字体、脚本或图标时一并保留各自的许可文件。[AGPLv3 全文](https://github.com/rikkahub/rikkahub/blob/2435dbdf4690fe26d424b8d1ab778bcde9c6cd75/LICENSE)

## 随源码提供的依赖许可

| 资源 | 原始作者或项目 | 许可 |
| --- | --- | --- |
| Material Color Utilities | material-foundation，提交 `5b3618b16fdc3825e21d5679bafd144662088ea1` | [Apache 2.0](material3/material-color-utilities/kotlin/LICENSE) |
| Gradle Wrapper | Gradle | [Apache 2.0](material3/material-color-utilities/kotlin/LICENSE) |
| JetBrains Mono | JetBrains Mono Project Authors | [SIL OFL 1.1](licenses/JetBrainsMono-OFL.txt) |
| Mermaid 脚本 | Knut Sveidqvist 与 Mermaid 贡献者 | [MIT](licenses/Mermaid-MIT.txt)，打包脚本中保留第三方版权声明 |
| 模型和提供商图标 | LobeHub Icons 及各图标权利人 | [MIT](licenses/Lobe-Icons-MIT.txt)，图标对应的商标归各自权利人 |
| Emoji 数据 | RikkaHub 打包的 Unicode Emoji 数据 | [Unicode 数据许可](licenses/Unicode-3.0.txt) |
