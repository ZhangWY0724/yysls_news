# yyslsnews

本仓库包含两个平级独立子项目：

## 目录结构

```text
yyslsnews/
├── newsinfo/                  # B站 UP 主动态监控与拼图转发工具
│   ├── app/                   # FastAPI 后端、动态监控与长图渲染
│   ├── web/                   # WebUI 管理界面
│   ├── run.py / start.bat     # 启动入口
│   └── README.md
│
└── yysls_assistant/           # 燕云十六声 QQ 机器人小助手
    ├── app/                   # 指令系统、定时巡查、12流派毕业率计算与超清长图渲染
    ├── web/                   # WebUI 控制台
    ├── docs/                  # 角色接口字段说明
    ├── token_tool/            # 微信小程序 Token 本地获取助手（可打包为 YYSLSTokenHelper.exe）
    ├── run.py / start.bat     # 启动入口
    └── README.md
```

## 快速启动
- **B站动态监控**：进入 `newsinfo/` 运行 `start.bat`（详见 [newsinfo/README.md](newsinfo/README.md)）。
- **燕云十六声小助手**：进入 `yysls_assistant/` 运行 `start.bat`（详见 [yysls_assistant/README.md](yysls_assistant/README.md)）。
- **Token 获取助手（exe 源码）**：进入 `yysls_assistant/token_tool/` 运行 `build_exe.bat` 打包（详见 [yysls_assistant/token_tool/README.md](yysls_assistant/token_tool/README.md)）。
