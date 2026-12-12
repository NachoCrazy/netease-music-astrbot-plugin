# AstrBot 豪华网易云点歌插件

[![version](https://img.shields.io/badge/version-2.1.0-blue.svg)](https://github.com/NachoCrazy/netease-music-astrbot-plugin)
[![license](https://img.shields.io/github/license/NachoCrazy/netease-music-astrbot-plugin.svg)](LICENSE)

这是一款为 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 设计的，功能强大且体验豪华的网易云音乐点歌插件。

## ✨ 功能亮点

- **交互式点歌**：通过关键词搜索歌曲，机器人会返回一个列表供您选择。
- **豪华信息卡片**：播放时，会发送包含**歌曲封面**、**详细信息**（歌名、歌手、专辑、时长、音质）的精美图文卡片。
- **语音播放**：直接发送可播放的语音消息。OneBot v11（NapCat / Lagrange 等）下改为让端侧按 URL 拉流，避免把整首歌 base64 塞进 WebSocket 触发大小限制。
- **音质自动回退**：优先请求您设定的音质，不可用时逐级降级（详见下方「音质等级与中文显示」）。
- **试听识别**：会员曲只拿到试听片段时不再当作整首播放，按状态给出「需要会员 / 付费专辑 / 无版权 / 服务不可用」等具体提示。
- **多人同时点歌互不干扰**：搜索结果的等待状态按「群 + 发送者」隔离，别人回数字不会抢走你的歌。
- **多种触发方式**：支持命令（如 `/点歌`）和自然语言（如 `来一首...`）两种方式点歌。
- **WebUI 配置**：可在 AstrBot 的网页后台轻松配置各项参数，封面与文字可独立开关。

## ⚙️ 安装与配置

### 依赖

本插件依赖一个外部的 **Netease Cloud Music API (增强版)** 服务。请您务必先根据其文档自行部署该服务。

- **API 仓库地址**: [https://github.com/neteasecloudmusicapienhanced/api-enhanced](https://github.com/neteasecloudmusicapienhanced/api-enhanced)

推荐的部署方式是使用 Docker。

### 安装

1. 在 AstrBot 的插件商店中搜索 `astrbot_plugin_netease_music` 并安装。
2. 或者，直接将本项目克隆到您的 AstrBot `data/plugins` 目录下。

### 配置

安装并重启 AstrBot 后，在网页后台的 **插件配置** -> **`astrbot_plugin_netease_music`** 中进行设置：

| 配置项 | 键名 | 说明 | 默认值 |
| --- | --- | --- | --- |
| 网易云 API 地址 | `api_url` | 您部署的 API 服务地址 | `http://127.0.0.1:3000` |
| 优先音质 | `quality` | 下拉选择，见下方音质表 | `exhigh` |
| 搜索结果数量 | `search_limit` | 每次展示给用户的歌曲选项数（1–50） | `5` |
| 发送封面图 | `send_cover` | 仅控制专辑封面，不影响文字与音频 | 开 |
| 发送歌曲信息 | `send_song_info` | 控制歌名/歌手/专辑/时长/音质的文字卡片 | 开 |
| 网易云 Cookie | `cookie` | 填写登录后的 Cookie 可播放会员曲 | 空 |

配置项使用 AstrBot 标准元数据：`description` 为简短名称，`hint` 为名称下方的使用说明，避免把整段说明挤在单行标题里。

封面与歌曲信息开关相互独立，也不影响音频发送：

| 发送封面图 | 发送歌曲信息 | 播放时发送的内容 |
| --- | --- | --- |
| 开 | 开 | 封面、歌曲信息、音频 |
| 开 | 关 | 封面、音频 |
| 关 | 开 | 歌曲信息、音频 |
| 关 | 关 | 仅音频，不发空消息 |

如果语音发送因缺少 FFmpeg 而失败，仍沿用原有的音频链接回退逻辑。旧配置未包含这两个开关时默认均开启，保持原有行为。

**关于 Cookie**：Cookie 通过 HTTP 请求头（`Cookie:`）传递给 API，不拼接进查询串——查询串会进日志、进错误信息、进缓存键，等于把用户凭据写出去。异常日志只记录异常类型与 HTTP 状态码。

### 音质等级与中文显示

「优先音质」使用下拉选择，显示中文名称、客户端英文名称及参考规格；保存和请求 API 时使用原有英文代码，兼容旧配置。代码层同时识别中文名称、API 代码以及 HQ、SQ、Master 等展示名称。

| 中文名称 | 展示名称 | API 代码 | 参考规格 |
| --- | --- | --- | --- |
| 标准 | Standard | `standard` | 128kbps |
| 较高 | Higher | `higher` | API 额外档位，通常 192kbps |
| 极高 | HQ | `exhigh` | 320kbps |
| 无损 | SQ | `lossless` | 44.1–48kHz / 16bit / 2 声道 |
| 高解析度无损 | Hi-Res | `hires` | 48–192kHz / 24bit / 2 声道 |
| 高清臻音 | Spatial Audio | `jyeffect` | 96kHz / 24bit / 2 声道 |
| 杜比全景声 | Dolby Atmos | `dolby` | 48kHz / 最高 7.1.4 声道 |
| 臻音全景声 | Audio Vivid | `vivid` | 44.1kHz / 16bit / 最高 7.1.4 声道 |
| 超清母带 | Master | `jymaster` | 192kHz / 24bit / 2 声道 |
| 沉浸环绕声 | Surround Audio | `sky` | 44.1kHz / 16bit / 5.1 或 2 声道 |

以上规格根据客户端规格表整理，仅为档位参考，不是对每首歌的实测值或保证。`kbps` 是码率，不是采样频率；实际采样率、位深、声道和可用音质以接口返回的音源、歌曲版权及账号权限为准。QQ 等平台发送语音时可能再次转码，选择高规格源文件不代表最终语音保留该规格。

普通音质按 `hires → lossless → exhigh → higher → standard` 向下降级，从所选档位开始，不反向升级。特殊声效/环绕格式不视为严格的高低顺序：先请求所选格式，不可用时再尝试上述普通音质序列。空音源及 400、403、404 响应可继续降级；整段取流有 40 秒总预算，超时按「上游不可用」处理，避免长时间静默。

播放卡片里的「音质」显示的是**实际拿到的** `level / 格式 / 码率`（例如 `极高（exhigh） / mp3 320k`），而不是配置里的偏好值；取不到时才退回配置值并标注 `(配置)`。

### 可选：解灰（unblock）

API 服务若支持 `unblock=true`，插件会在「官方各档都拿不到整首」时尝试一次解灰补全，并对返回结果复用同一套试听/残片校验，避免把解灰失败的东西当整首发出去。该请求单独限时 30 秒，官方三档全部超时或报错时**不会**再发解灰请求。不支持的 API 会直接失败并回落到普通提示。

## 🧪 测试

测试全部离线运行：不启动 AstrBot、不访问网络、不需要额外依赖（`tests/_support.py` 用最小 stub 顶掉 AstrBot）。

```bash
pip install pytest pytest-asyncio
python -m pytest tests -q
```

用例覆盖：cookie 传输与日志脱敏、空 JSON 防御、惰性 session 与 terminate、`GreedyStr` 命令参数、群内按人隔离、试听/残片识别、解灰预算与回落、音质档位与降级顺序、封面/文字开关组合、OneBot 语音 URL 传输。

## 📝 使用方法

- **命令点歌**：
  ```
  /点歌 歌曲名
  ```
  (别名: `/music`, `/听歌`, `/网易云`)

- **自然语言点歌**：
  ```
  来一首 晴天
  播放 稻香
  听听 七里香
  ```

- **选择歌曲**：
  在机器人返回搜索列表后，直接回复您想听的歌曲对应的**数字**即可。搜索结果的有效期为 **60 秒**，超时后需要重新点歌。

## 💖 致谢

感谢 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 提供了如此强大的机器人框架。

---
*Made with ❤️ by NachoCrazy*
