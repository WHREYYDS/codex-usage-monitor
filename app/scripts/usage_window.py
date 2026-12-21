#!/usr/bin/python3
"""Native statistics window. Only the local Qt bridge can read the backend token."""
import argparse
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from PySide6.QtCore import QByteArray, QObject, QSocketNotifier, QUrl, Property, Signal, Slot
from PySide6.QtGui import QGuiApplication, QWindow
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkRequest
from PySide6.QtQml import QQmlApplicationEngine

ROOT = Path(__file__).resolve().parents[1]
READ = re.compile(r"/(?:compact|dashboard|health|projects|threads|models|model-choices|reconciliation|usage|pricing/status|responses|routing|storage|speed/throughput)")
WRITE = re.compile(r"/(?:threads/[a-zA-Z0-9_-]+/assignment|cache/clear)")


class Usage(QObject):
    response = Signal(int, str, arguments=["id", "result"])
    threadChanged = Signal(str)
    viewStateChanged = Signal(str)
    windowVisibilityChanged = Signal(bool, arguments=["visible"])

    def __init__(self, runtime, thread, *, endpoint=None):
        super().__init__()
        self.runtime = runtime
        self.endpoint = endpoint
        self.thread = thread
        self.manager = QNetworkAccessManager(self)
        self.manager.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self.replies = {}
        self.read_requests = set()
        self.saved_view_state = ""
        self.window_visible = True

    @Property(str, notify=threadChanged)
    def initialThread(self):
        return self.thread

    @Property(str, notify=viewStateChanged)
    def viewState(self):
        return self.saved_view_state

    @Property(bool, notify=windowVisibilityChanged)
    def windowVisible(self):
        return self.window_visible

    def setWindowVisible(self, visible):
        if visible != self.window_visible:
            self.window_visible = visible
            self.windowVisibilityChanged.emit(visible)

    @Slot(str)
    def saveState(self, state):
        if len(state) > 32768 or state == self.saved_view_state:
            return
        try:
            value = json.loads(state)
        except ValueError:
            return
        if not isinstance(value, dict):
            return
        self.saved_view_state = state
        self.viewStateChanged.emit(state)

    def send(self, request_id, status, data):
        self.response.emit(request_id, json.dumps({"status": status, "data": data}))

    @Slot(int)
    def cancel(self, request_id):
        self.read_requests.discard(request_id)
        reply = self.replies.pop(request_id, None)
        if reply is not None:
            reply.abort()

    @Slot()
    def cancelReads(self):
        for request_id in list(self.read_requests):
            self.cancel(request_id)
        # Let submitted changes finish, but never deliver their old UI replies to
        # a newly loaded page which may reuse the same numeric request IDs.
        for reply in self.replies.values():
            reply.setProperty("usageRetired", True)

    @Slot(int, str, str)
    def request(self, request_id, path, body):
        # Qt can hide before the renderer receives windowVisibilityChanged.
        if not body and not self.window_visible:
            self.send(request_id, 499, {"error": {"message": "窗口已隐藏，读取已取消。"}})
            return
        parsed = urlsplit(path)
        allowed = WRITE if body else READ
        if (parsed.netloc or parsed.scheme or parsed.fragment or
                not allowed.fullmatch(parsed.path) or len(path) > 4096 or len(body) > 4096):
            self.send(request_id, 400, {"error": {"message": "此视图不支持该请求。"}})
            return
        port, token = self.endpoint
        request = QNetworkRequest(QUrl(f"http://127.0.0.1:{port}/api/v1{path}"))
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        request.setRawHeader(b"Authorization", f"Bearer {token}".encode())
        completion = parsed.path == '/dashboard' and parse_qs(parsed.query).get('complete') == ['true']
        request.setTransferTimeout(60000 if completion else 8000)
        if body:
            request.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json")
            reply = self.manager.post(request, QByteArray(body.encode()))
        else:
            reply = self.manager.get(request)
            self.read_requests.add(request_id)
        self.replies[request_id] = reply

        def finish():
            if self.replies.get(request_id) is not reply:
                reply.deleteLater()
                return
            self.replies.pop(request_id)
            self.read_requests.discard(request_id)
            if reply.property("usageRetired"):
                reply.deleteLater()
                return
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) or 0
            try:
                data = json.loads(bytes(reply.readAll()))
            except (UnicodeError, ValueError):
                data = None
            self.send(request_id, status, data)
            reply.deleteLater()

        reply.finished.connect(finish)


