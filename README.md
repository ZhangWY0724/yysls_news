# B站 UP 主动态监控与拼图转发工具

基于 `bilibili-api-python` + `FastAPI` + `Pillow` 的本地部署工具，支持扫码登录、定时监控指定 UP 主动态、直接绘制高还原 B站动态风格长图，并通过 Webhook 推送。

## 快速启动

1. 安装依赖（已预建 `.venv` 虚拟环境可直接跳到第 2 步）：
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip install -r requirements.txt
   ```
2. 启动服务：
   ```powershell
   .\.venv\Scripts\python.exe run.py
   ```
   或直接双击 `start.bat`。
3. 浏览器访问：`http://127.0.0.1:8765`

## 功能说明

- **扫码登录**：WebUI 一键生成登录二维码，B站 App 扫码后自动保存 `Credential` 到 `data/credential.json` 并支持自动续期。
- **监控配置**：在 WebUI 添加/暂停/删除 UP 主 UID，设置轮询间隔、是否包含转发动态、首次跳过历史防刷屏。
- **高还原 B站动态拼图（Pillow 直接绘制）**：
  - 白色圆角动态卡片、圆形头像、大会员粉色昵称、发布时间与动作
  - 正文富文本自动换行、`@`/`#话题#` B站蓝高亮、B站自定义小表情行内绘制
  - 单图原比例自适应（超长图裁切+长图角标）、2/4 图两列排版、3/5~9 图九宫格排版
  - 视频投稿卡片（封面、时长、播放/弹幕数、BV号）、专栏卡片、直播卡片
  - 转发动态灰底嵌套卡片
  - 底部动态链接与扫码直达原动态二维码
- **Webhook 推送接口**：
  - `json` 模式：POST `application/json`，包含 `dynamic`、`author`、`image_base64` 等字段
  - `multipart` 模式：POST `multipart/form-data`，包含 `image` PNG 文件与 `payload` JSON 字符串
  - 支持自定义请求头与测试推送
