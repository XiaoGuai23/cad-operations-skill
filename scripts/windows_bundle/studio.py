"""Local Web Studio. The user explicitly opens it after installation."""
import http.client
import mmap
import os
from pathlib import Path
import re
import socket
import sys
import threading
import time


def _page_ready(port, endpoint):
    # Bypass proxy settings and never follow redirects outside our own socket.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/" + endpoint)
        response = conn.getresponse()
        return (response.status == 200
                and response.getheader("Content-Type", "").split(";")[0] == "text/html"
                and bool(response.read()))
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _notify_installer(port):
    # The installer can reopen this exact server while its process is alive.
    # A private, transient 4-byte mapping carries only the loopback port.
    token = os.environ.pop("CAD_STUDIO_READY_ID", "")
    if os.name == "nt" and re.fullmatch("[0-9a-f]{32}", token):
        try:
            with mmap.mmap(-1, 4, tagname="Local\\CADStudio-" + token) as shared:
                shared[:] = port.to_bytes(4, "little")
        except OSError:
            pass  # The installer can be closed without closing Studio.


def _open_browser(url):
    try:
        if os.name == "nt":
            os.startfile(url)  # Windows URL association, independent of PATH and BROWSER.
            return True
        import webbrowser
        return webbrowser.open_new_tab(url)
    except OSError:
        return False


def _ready(server, port, endpoint, workspace, auto_open):
    url = f"http://127.0.0.1:{port}/{endpoint}"
    started = time.monotonic()
    warned = False
    while not server.should_exit:
        if server.started and _page_ready(port, endpoint):
            if server.should_exit:
                return
            _notify_installer(port)
            print(f"\nCAD Skill 工作台已启动\n\n    {url}\n\n文件位置    {workspace}\n\n"
                  "使用时请保持此窗口打开。按 Ctrl+C 停止服务。\n", flush=True)
            if auto_open and not _open_browser(url):
                print(f"未能打开默认浏览器。请将以下地址复制到浏览器，或在安装完成页点“重新打开”。\n{url}", flush=True)
                if sys.stdin and sys.stdin.isatty():
                    try:
                        input("按回车键再试一次。")
                    except (EOFError, OSError):
                        return
                    if not server.should_exit and not _open_browser(url):
                        print(f"请手动打开 {url}", flush=True)
            return
        if not warned and time.monotonic() - started >= 30:
            print(f"仍在等待工作台页面就绪，请稍候。待访问地址 {url}", flush=True)
            warned = True
        time.sleep(1 if warned else 0.2)


def main():
    print("正在启动本地工作台，请保持此窗口打开。", flush=True)
    import uvicorn
    from cad_skill_core.mcp.http_app import create_mcp_http_app

    root = Path(__file__).resolve().parents[2]
    workspace = root / "workspace"
    workspace.mkdir(exist_ok=True)
    host = "127.0.0.1"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        port = sock.getsockname()[1]
        endpoint = "solidworks" if "--solidworks" in sys.argv else "studio"
        app = create_mcp_http_app(workspace)
        app.state.solidworks_local_port = port
        cfg = uvicorn.Config(app, host=host, port=port,
                             log_level="warning", access_log=False, proxy_headers=False)
        server = uvicorn.Server(cfg)
        threading.Thread(target=_ready, daemon=True, args=(
            server, port, endpoint, workspace, "--no-browser" not in sys.argv,
        )).start()
        server.run(sockets=[sock])

if __name__ == "__main__":
    main()
