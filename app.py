import argparse
import socket
import sys
import time
import urllib.request

from config import ConfigManager


def _is_port_in_use(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind((host, port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def _is_already_running(host: str, port: int) -> bool:
    if not _is_port_in_use(host, port):
        return False
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=0.5) as r:
            return r.status == 200
    except Exception:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="PotPlayer 实时翻译 & 多源字幕助手")
    parser.add_argument("--headless", action="store_true", help="仅启动本地 HTTP 服务，不打开桌面窗口")
    parser.add_argument("--minimized", "--tray", action="store_true", help="后台静默启动到系统托盘，不弹出主窗口")
    args = parser.parse_args()

    cfg = ConfigManager()
    host = str(cfg.data.get("server_host", "127.0.0.1"))
    port = int(cfg.data.get("server_port", 18960))

    if args.headless:
        from providers import SubtitleAggregator
        from server import BridgeHTTPServer
        from translator import TranslatorService

        translator = TranslatorService(cfg)
        aggregator = SubtitleAggregator(cfg)
        srv = BridgeHTTPServer(cfg, translator, aggregator)
        ok, info = srv.start()
        if not ok:
            print(f"[ERROR] 启动失败: {info}", file=sys.stderr)
            return 1
        print(f"[OK] PotPlayer 本地字幕与翻译服务已启动: {info}", flush=True)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            srv.stop()
            return 0

    if _is_already_running(host, port):
        if args.minimized:
            return 0
        import tkinter as tk
        from tkinter import messagebox

        r = tk.Tk()
        r.withdraw()
        messagebox.showinfo(
            "已在运行",
            f"PotPlayer 实时翻译 & 字幕助手已在后台运行（http://{host}:{port}）。\n请检查右下角系统托盘图标。",
        )
        r.destroy()
        return 0

    from gui import PotPlayerSubApp

    app = PotPlayerSubApp(start_hidden=args.minimized)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
