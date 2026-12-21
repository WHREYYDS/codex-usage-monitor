"""Standalone XDG desktop entry for Codex Usage Monitor."""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import signal
import threading
import sys

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QGuiApplication, QIcon, QWindow
from PySide6.QtNetwork import QLocalServer, QLocalSocket, QNetworkProxy
from PySide6.QtQml import QQmlApplicationEngine

from usage_monitor.http import Server
from usage_monitor.service import LocalLedger
from scripts.usage_window import Usage

APP = "codex-usage-monitor-desktop"
STATE = APP + "-local"
TITLE = "Codex 用量统计"
ROOT = Path(__file__).resolve().parent


def xdg(name, fallback):
    path = Path(os.environ.get(name) or fallback)
    return path if path.is_absolute() else Path(fallback)


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if path.is_symlink() or not path.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("监控专用目录须由当前用户独占：%s" % path)
    return path


def show_startup_error(app, message):
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("startupError", str(message))
    engine.loadData("""
        import QtQuick
        import QtQuick.Window
        import QtQuick.Controls
        Window {
            width: 540; height: 190; visible: true; title: "Codex Usage Monitor"
            Column {
                anchors.fill: parent; anchors.margins: 20; spacing: 20
                Label {
                    text: startupError; width: parent.width
                    wrapMode: Text.Wrap; textFormat: Text.PlainText
                    Accessible.name: text
                }
                Button { text: "关闭"; onClicked: Qt.quit() }
            }
        }
    """.encode())
    if engine.rootObjects():
        app.exec()
    return 1


def instance_socket(state):
    candidate = xdg("XDG_RUNTIME_DIR", state)
    if candidate != state:
        candidate = private_dir(candidate / STATE)
    name = "focus-" + hashlib.sha256(str(state.resolve()).encode()).hexdigest()[:20]
    return str(candidate / name)


def focus_existing(endpoint):
    conn = QLocalSocket()
    conn.connectToServer(endpoint)
    if conn.waitForConnected(1500):
        conn.write(b"focus\n")
        conn.waitForBytesWritten(800)
        conn.disconnectFromServer()


def launch(app, args, data, config):
    endpoint = instance_socket(data)
    lock = open(data / "instance.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        focus_existing(endpoint)
        lock.close()
        return 0

    local = QLocalServer()
    local.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    QLocalServer.removeServer(endpoint)
    if not local.listen(endpoint):
        lock.close()
        raise RuntimeError("无法创建启动窗口入口：" + local.errorString())

    service = backend = thread = None
    window = None
    try:
        logical_home = Path.home()
        codex_home = Path(os.environ.get("CODEX_HOME") or (logical_home / ".codex"))
        if not codex_home.is_absolute():
            codex_home = logical_home / ".codex"
        service = LocalLedger(data,codex_home)
        token = secrets.token_urlsafe(32)
        backend = Server(("127.0.0.1", 0), service, token)
        service.start()
        thread = threading.Thread(target=backend.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        engine = QQmlApplicationEngine()
        usage = Usage(None, "", endpoint=(backend.server_port, token))
        ctx = engine.rootContext()
        ctx.setContextProperty("usageBridge", usage)
        ctx.setContextProperty("dashboardUrl", QUrl.fromLocalFile(str(ROOT / "frontend/index.html")))
        engine.load(QUrl.fromLocalFile(str(ROOT / "frontend/window.qml")))
        if not engine.rootObjects():
            raise RuntimeError("无法加载桌面界面。请确认发行版 Qt 依赖已完整安装。")
        window = engine.rootObjects()[0]

        def visible():
            usage.setWindowVisible(window.isVisible() and window.visibility() != QWindow.Visibility.Minimized)

        def focus():
            while local.hasPendingConnections():
                peer = local.nextPendingConnection()
                peer.disconnectFromServer()
                peer.deleteLater()
            window.showNormal()
            window.requestActivate()

        window.visibilityChanged.connect(visible)
        visible()
        local.newConnection.connect(focus)

        # Process signals on the Qt main thread while its event loop is running.
        events = QTimer()
        events.setInterval(250)
        events.timeout.connect(lambda: None)
        events.start()
        signal.signal(signal.SIGTERM, lambda *_: app.quit())
        signal.signal(signal.SIGINT, lambda *_: app.quit())
        return app.exec()
    finally:
        if backend:
            backend.stopping = True
            if thread:
                backend.shutdown()
                thread.join()
            backend.server_close()
        if service:
            service.close()
        local.close()
        QLocalServer.removeServer(endpoint)
        lock.close()


def main():
    p = argparse.ArgumentParser(description="Standalone Codex Usage Monitor")
    args = p.parse_args()
    os.umask(0o077)
    # Reuse the Qt window workaround for KDE sessions with XWayland available.
    if os.environ.get("XDG_SESSION_TYPE") == "wayland" and os.environ.get("DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM","xcb")
    # Keep WebEngine's sandbox enabled.
    app = QGuiApplication(["codex-usage-monitor"])
    app.setApplicationDisplayName(TITLE)
    app.setDesktopFileName(APP)
    app.setWindowIcon(QIcon.fromTheme(APP))
    QNetworkProxy.setApplicationProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
    try:
        home = Path.home()
        data = private_dir(xdg("XDG_DATA_HOME", home / ".local/share") / STATE)
        config = private_dir(xdg("XDG_CONFIG_HOME", home / ".config") / STATE)
        return launch(app, args, data, config)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Codex Usage Monitor: {exc}", file=sys.stderr)
        return show_startup_error(app, exc)


if __name__ == "__main__":
    raise SystemExit(main())
