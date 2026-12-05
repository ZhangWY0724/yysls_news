import threading
import webbrowser

import uvicorn

HOST = "127.0.0.1"
PORT = 8765
URL = f"http://{HOST}:{PORT}"


def _open_browser() -> None:
    try:
        webbrowser.open(URL)
    except Exception:
        pass


def main() -> None:
    print("正在启动 B站动态监控与拼图转发服务...")
    print(f"WebUI 地址: {URL}（即将自动在浏览器中打开）")
    threading.Timer(1.2, _open_browser).start()
    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False, use_colors=False)


if __name__ == "__main__":
    main()
