import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtWebEngine
import QtWebChannel

Window {
    id: window
    objectName: "usageWindow"
    visible: true
    title: "Codex · 用量统计"
    width: 1180
    height: 850
    minimumWidth: 360
    minimumHeight: 460
    property string viewError: ""

    function reloadUi() {
        usageBridge.cancelReads()
        viewError = ""
        webLoader.active = false
        Qt.callLater(function() { webLoader.active = true })
    }

    Shortcut {
        sequence: "Ctrl+R"
        context: Qt.WindowShortcut
        onActivated: window.reloadUi()
    }

    Rectangle {
        id: toolbar
        anchors.top: parent.top
        width: parent.width
        height: 40
        color: reloadButton.palette.window

        Button {
            id: reloadButton
            objectName: "reloadUsageUi"
            anchors.left: parent.left
            anchors.leftMargin: 8
            anchors.verticalCenter: parent.verticalCenter
            text: "重载界面"
            Accessible.description: "仅重载监控界面，保留当前筛选。快捷键 Ctrl+R"
            onClicked: window.reloadUi()
        }

        Label {
            anchors.right: parent.right
            anchors.left: reloadButton.right
            anchors.margins: 10
            anchors.verticalCenter: parent.verticalCenter
            text: window.viewError
            color: "#ad4a16"
            elide: Text.ElideRight
        }
    }

    WebChannel {
        id: channel
        Component.onCompleted: registerObject("usage", usageBridge)
    }

    Loader {
        id: webLoader
        objectName: "usageWebLoader"
        anchors.top: toolbar.bottom
        anchors.bottom: parent.bottom
        width: parent.width
        sourceComponent: Component {
            WebEngineView {
                objectName: "usageWebView"
                profile: WebEngineProfile { offTheRecord: true }
                webChannel: channel
                settings.localContentCanAccessRemoteUrls: false
                settings.javascriptCanOpenWindows: false
                url: dashboardUrl
                onNavigationRequested: function(request) {
                    if (request.url.toString() !== dashboardUrl.toString())
                        request.reject()
                }
                onLoadingChanged: function(info) {
                    if (info.status === WebEngineView.LoadFailedStatus)
                        window.viewError = "界面加载失败，可点击「重载界面」重试。"
                    else if (info.status === WebEngineView.LoadSucceededStatus)
                        window.viewError = ""
                }
                onRenderProcessTerminated: function(status, code) {
                    usageBridge.cancelReads()
                    window.viewError = "统计界面已停止，可点击「重载界面」恢复。"
                }
            }
        }
    }
}
