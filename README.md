# Vizpower Backend

面向无限宝客户端的 Python 模拟后端，提供登录、会议交互、回放（支持mp4转wrf）和 Web 管理界面。

## 特色功能

支持模拟更新app，支持mp4转wrf，支持聊天区。。。

## 快速开始

建议使用 Python 3.10+，在项目根目录执行：

```bash
python run_server.py
```

启动后默认自动打开 [管理页面](http://127.0.0.1:8080/settings)。在「Web 登录」中开启「替代端口8080」，HTTP 服务与管理页面会切换到 `8081`。

手机与电脑处于同一局域网时，在客户端填写 `http://<电脑局域网IP>:8080`；启用替代端口后改用 `8081`。下发给客户端的服务器地址可在管理页面中修改。

后端主要使用 Python 标准库，`pyDes` 已内置；MP4 转 WRF 功能另需 FFmpeg。

## 配置

基础配置位于 `sim_config.json`，网页修改保存在 `settings_overrides.json`，重启后仍生效。配置覆盖顺序为：默认值 → 基础配置 → 环境变量（服务器与日志项）→ 网页设置。HTTP 端口最终由「替代端口8080」开关决定。

常用环境变量（均可选）：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `LOGIN_PORTS` | `4100` | 登录端口，多个端口用逗号分隔 |
| `MEETING_PORT` | `4101` | 会议端口 |
| `PUBLIC_SERVER_IP` | 配置中的地址或自动探测 | 下发给客户端的服务器 IP 或域名 |
| `DUAL_PORT` | `7000` | 登录与会议共用端口，设为 `0` 关闭 |
| `SIM_CONFIG` | 项目根目录的 `sim_config.json` | 指定基础配置文件 |
| `SIM_NO_BROWSER` | 未设置 | 设为 `1` 禁止启动时自动打开浏览器 |

模块划分与协议细节见 [架构笔记](docs/architecture-notes.md)。

## 许可证

Python 后端采用 [MIT License](LICENSE)。`webgui-dist/` 基于 WinUI on Web，采用独立的 [GPL-3.0 许可证](webgui-dist/LICENSE)，详见 [WebUI 声明](webgui-dist/NOTICE.md)。
