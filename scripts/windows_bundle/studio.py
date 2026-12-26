"""Local Web Studio. The user explicitly opens it after installation."""
from pathlib import Path
import socket
import sys
import threading
import time
import webbrowser

def main():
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
        url = f"http://{host}:{port}/{endpoint}"
        app = create_mcp_http_app(workspace)
        app.state.solidworks_local_port = port
        cfg = uvicorn.Config(app, host=host, port=port,
                             log_level="warning", access_log=False, proxy_headers=False)
        server = uvicorn.Server(cfg)
        def ready():
            for _ in range(300):
                if server.started:
                    print(f"\nCAD Skill 工作台已启动\n\n    {url}\n\n文件位置    {workspace}\n\n使用时请保持此窗口打开。按 Ctrl+C 停止服务。\n", flush=True)
                    if "--no-browser" not in sys.argv:
                        webbrowser.open_new_tab(url)
                    break
                if server.should_exit:
                    return
                time.sleep(0.1)
        threading.Thread(target=ready, daemon=True).start()
        server.run(sockets=[sock])

if __name__ == "__main__":
    main()
