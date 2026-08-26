# Vizpower Backend

用 Python 实现的后端，多模块拆分。

Python 后端采用 MIT License。
`webgui-dist/` 是基于 WinUI on Web 的独立 GPL-3.0 WebUI 组件，适用其目录内单独的许可证。

## 快速开始

```bash
python run_server.py
```

启动成功会自动用默认浏览器打开 `http://127.0.0.1:8080/settings`
在 Web 登录 → 替代端口8080 打开开关后，页面会迁移到 `http://127.0.0.1:8081/settings`。

环境变量（均可选，优先级低于 `sim_config.json`）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `LOGIN_PORTS` | `4100` | 登录端口，可逗号分隔多开 |
| `MEETING_PORT` | `4101` | 会议端口 |
| `PUBLIC_SERVER_IP` | 自动探测局域网 IP | 下发给手机的会议ip |
| `DUAL_PORT` | `7000` | 登录服+会议服同端口按连接类型分流设 0 关闭 |
