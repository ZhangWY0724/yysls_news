import threading
import webbrowser

import uvicorn

HOST = "127.0.0.1"
PORT = 8766
URL = f"http://{HOST}:{PORT}"


def _open_browser() -> None:
    try:
        webbrowser.open(URL)
    except Exception:
        pass


def main() -> None:
    print("正在启动 燕云十六声小助手（SnowLuma OneBot v11）...")
    print(f"管理 WebUI 地址: {URL}（即将自动在浏览器中打开）")
    print(f"反向 WebSocket 接入地址（如使用反向 WS）: ws://{HOST}:{PORT}/onebot/ws")
    threading.Timer(1.2, _open_browser).start()
    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False, use_colors=False)


if __name__ == "__main__":
    main()
