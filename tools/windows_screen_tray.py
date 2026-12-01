"""Start and stop a private Screen collector from the Windows notification area."""

import argparse
import http.client
import ipaddress
import json
import logging
import msvcrt
from pathlib import Path
import subprocess
from threading import Event, Lock, Thread

from PIL import Image, ImageDraw
from pystray import Icon, Menu, MenuItem

from remote_screen_collector import capture_desktop, make_server


log = logging.getLogger("companion.screen.tray")
LABEL = "大肥鱼看屏"


class TailnetUnavailable(ValueError):
    pass


def monitor_icon(color):
    canvas = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((6, 9, 58, 46), radius=6, outline=color, width=5)
    draw.line((32, 45, 32, 53), fill=color, width=5)
    draw.rounded_rectangle((19, 53, 45, 57), radius=2, fill=color)
    draw.ellipse((25, 20, 39, 34), fill=color)
    return canvas


class ScreenSharing:
    def __init__(self, config):
        local = ipaddress.IPv4Address(config["listen"])
        peer = ipaddress.IPv4Address(config["allowed_peer"])
        tailnet = ipaddress.IPv4Network("100.64.0.0/10")
        if local not in tailnet or peer not in tailnet:
            raise ValueError("collector and allowed peer must use Tailscale IPv4 addresses")
        self.config = config
        self.server = None
        self.thread = None

    def tailscale_status(self):
        output = subprocess.run([self.config["tailscale_executable"], "status", "--json"], capture_output=True,
                                check=True, timeout=3, creationflags=subprocess.CREATE_NO_WINDOW)
        status = json.loads(output.stdout)
        return status

    def tailscale_ready(self, status):
        return (status.get("BackendState") == "Running"
                and self.config["listen"] in (status.get("TailscaleIPs") or ()))

    def start(self, *, capture=capture_desktop):
        status = self.tailscale_status()
        if status.get("BackendState") == "Stopped" and status.get("HaveNodeKey") and not status.get("AuthURL"):
            try:
                # Plain `up` restores the saved connection without changing its preferences.
                subprocess.run([self.config["tailscale_executable"], "up"], capture_output=True,
                               check=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW)
            except subprocess.SubprocessError as error:
                raise TailnetUnavailable("自动连接 Tailscale 失败。请在 Tailscale 中连接后再试。") from error
            status = self.tailscale_status()
        if not self.tailscale_ready(status):
            raise TailnetUnavailable("请打开 Tailscale 连接或重新登录，再点一下开始共享。")
        server = make_server(self.config, capture=capture)
        allowed = (self.config["listen"], self.config["allowed_peer"])
        server.verify_request = lambda _request, client: client[0] in allowed
        self.server = server
        self.thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        try:
            connection.request("GET", "/health", headers={"Authorization": "Bearer " + self.config["token"]})
            response = connection.getresponse()
            health = json.loads(response.read())
            if (response.status != 200 or health.get("device_id") != self.config["device_id"]
                    or health.get("status") != "ready" or not health.get("session_id")):
                raise ValueError("采集器没有通过本地就绪检查。")
        except (OSError, ValueError, http.client.HTTPException):
            self.stop()
            raise
        finally:
            connection.close()
        log.info("screen sharing started")

    def stop(self):
        if self.server is None:
            return
        self.server.collector.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.server = None
        self.thread = None
        log.info("screen sharing stopped")


def run_tray(sharing):
    off = monitor_icon("#838b96")
    on = monitor_icon("#1fbd79")
    finished = Event()
    lock = Lock()

    def refresh(icon):
        active = sharing.server is not None
        icon.icon = on if active else off
        icon.title = f"{LABEL} · {'正在共享主屏，单击停止' if active else '共享已关闭，单击开始'}"
        icon.update_menu()

    def toggle(icon, _item):
        with lock:
            if sharing.server is not None:
                sharing.stop()
            else:
                icon.title = f"{LABEL} · 正在准备共享"
                try:
                    sharing.start()
                except TailnetUnavailable as error:
                    icon.notify(str(error), LABEL)
                except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as error:
                    log.warning("could not start sharing: %s", type(error).__name__)
                    icon.notify("启动失败，请确认 Tailscale 已连接且共享端口空闲。", LABEL)
            refresh(icon)

    def exit_tray(icon, _item):
        finished.set()
        icon.stop()

    def watch_network(icon):
        icon.visible = True
        while not finished.wait(5):
            with lock:
                if sharing.server is None:
                    continue
                try:
                    ready = sharing.tailscale_ready(sharing.tailscale_status())
                except (OSError, ValueError, subprocess.SubprocessError):
                    ready = False
                if not ready:
                    sharing.stop()
                    refresh(icon)
                    icon.notify("Tailscale 已断开，共享已关闭。重新连接后可单击开始。", LABEL)

    icon = Icon("companion-screen", off, f"{LABEL} · 共享已关闭，单击开始", menu=Menu(
        MenuItem(lambda _: "停止共享" if sharing.server is not None else "开始共享主屏", toggle, default=True),
        MenuItem("退出", exit_tray),
    ))
    log.info("screen tray started with sharing off")
    try:
        icon.run(setup=watch_network)
    finally:
        finished.set()
        with lock:
            sharing.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(filename=args.config.with_name("tray.log"), level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    with args.config.with_name("tray.lock").open("a+b") as instance:
        try:
            msvcrt.locking(instance.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return
        run_tray(ScreenSharing(json.loads(args.config.read_text(encoding="utf-8"))))


if __name__ == "__main__":
    main()
