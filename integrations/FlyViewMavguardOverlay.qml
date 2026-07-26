/*
 * QGroundControl Custom Build — Mavguard FlyView Overlay
 *
 * Shows ownership status and control buttons as a translucent panel
 * in the bottom-right of the Fly View.
 *
 * Install:
 *   1. Clone QGC source and create a custom build:
 *      https://docs.qgroundcontrol.com/master/en/qgc-dev-guide/custom_build/
 *   2. Copy this file to custom/res/
 *   3. In custom/qgroundcontrol.exclusion add FlyViewCustomLayer.qml
 *   4. In custom/CustomPlugin.qml set flyViewOverlay: "qrc:/custom/FlyViewMavguardOverlay.qml"
 *   5. Build QGC with cmake
 *
 * Runtime:
 *   The overlay connects to mavguard's WebSocket control channel at
 *   ws://<companion-ip>:5780/control. Set the address in the panel
 *   or via QGC's custom settings (General → Mavguard Host).
 */

import QtQuick          2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts  1.15
import QtWebSockets     1.15

Item {
    id: root
    anchors.fill: parent

    property string mavguardHost: "192.0.2.1"
    property int    mavguardPort: 5780
    property bool   isConnected: false
    property string ownershipStatus: "unowned"
    property string ownerName: ""
    property string myClientId: ""
    property string myRole: "observer"

    WebSocket {
        id: controlWs
        url: "ws://" + mavguardHost + ":" + mavguardPort + "/control"
        active: false

        onStatusChanged: {
            if (status === WebSocket.Open) {
                isConnected = true
                myClientId = "qgc-" + Qt.platform.os + "-" + Date.now() % 10000
                sendTextMessage(JSON.stringify({
                    op: "identify",
                    client_id: myClientId,
                    name: "QGroundControl"
                }))
                sendTextMessage(JSON.stringify({ op: "status" }))
            } else if (status === WebSocket.Closed || status === WebSocket.Error) {
                isConnected = false
                ownershipStatus = "unowned"
                ownerName = ""
            }
        }

        onTextMessageReceived: {
            try {
                var msg = JSON.parse(message)
                handleMessage(msg)
            } catch (e) {}
        }
    }

    function handleMessage(msg) {
        if (msg.op === "ack") {
            if (msg.ref === "identify") {
                myRole = msg.role || "observer"
            }
            controlWs.sendTextMessage(JSON.stringify({ op: "status" }))
        } else if (msg.op === "notify") {
            controlWs.sendTextMessage(JSON.stringify({ op: "status" }))
        } else if (msg.op === "status") {
            ownershipStatus = msg.status || "unowned"
            ownerName = msg.owner || ""
        }
    }

    function sendOp(op) {
        if (!isConnected) return
        controlWs.sendTextMessage(JSON.stringify({ op: op }))
    }

    // Overlay panel — bottom right
    Rectangle {
        id: panel
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.margins: 12
        width: 220
        height: col.height + 24
        radius: 8
        color: Qt.rgba(0.06, 0.08, 0.12, 0.85)
        border.color: Qt.rgba(0.2, 0.25, 0.35, 0.8)
        border.width: 1
        visible: true

        ColumnLayout {
            id: col
            anchors.centerIn: parent
            width: parent.width - 24
            spacing: 6

            // Title
            RowLayout {
                spacing: 6
                Rectangle {
                    width: 8; height: 8; radius: 4
                    color: isConnected ? "#22c55e" : "#ef4444"
                }
                Text {
                    text: "MAVGUARD"
                    font.pixelSize: 11
                    font.bold: true
                    font.letterSpacing: 1
                    color: "#94a3b8"
                }
                Item { Layout.fillWidth: true }
                Text {
                    text: myRole.toUpperCase()
                    font.pixelSize: 9
                    font.bold: true
                    color: myRole === "pilot" ? "#3b82f6" :
                           myRole === "payload-op" ? "#a855f7" : "#64748b"
                }
            }

            // Status
            Text {
                text: ownershipStatus === "unowned" ? "UNOWNED" :
                      ownerName === myClientId ? "YOU OWN" : "OWNED"
                font.pixelSize: 18
                font.bold: true
                color: ownershipStatus === "unowned" ? "#64748b" :
                       ownerName === myClientId ? "#22c55e" : "#f59e0b"
                Layout.alignment: Qt.AlignHCenter
            }

            Text {
                text: ownershipStatus === "unowned" ? "No owner" : ownerName
                font.pixelSize: 10
                color: "#94a3b8"
                Layout.alignment: Qt.AlignHCenter
                elide: Text.ElideRight
                Layout.maximumWidth: parent.width
            }

            // Buttons
            RowLayout {
                spacing: 4
                Layout.fillWidth: true

                Button {
                    text: "Claim"
                    enabled: isConnected
                    Layout.fillWidth: true
                    font.pixelSize: 10
                    font.bold: true
                    onClicked: sendOp("claim")
                    background: Rectangle {
                        radius: 4
                        color: parent.pressed ? "#1d4ed8" :
                               parent.hovered ? "#2563eb" : "#3b82f6"
                    }
                    contentItem: Text {
                        text: parent.text
                        color: parent.enabled ? "white" : "#64748b"
                        font: parent.font
                        horizontalAlignment: Text.AlignHCenter
                    }
                }

                Button {
                    text: "Release"
                    enabled: isConnected
                    Layout.fillWidth: true
                    font.pixelSize: 10
                    onClicked: sendOp("release")
                    background: Rectangle {
                        radius: 4
                        color: parent.pressed ? "#334155" :
                               parent.hovered ? "#475569" : "#64748b"
                    }
                    contentItem: Text {
                        text: parent.text
                        color: parent.enabled ? "white" : "#475569"
                        font: parent.font
                        horizontalAlignment: Text.AlignHCenter
                    }
                }
            }

            RowLayout {
                spacing: 4
                Layout.fillWidth: true

                Button {
                    text: "Request"
                    enabled: isConnected
                    Layout.fillWidth: true
                    font.pixelSize: 10
                    onClicked: sendOp("request")
                    background: Rectangle {
                        radius: 4
                        color: parent.pressed ? "#334155" :
                               parent.hovered ? "#475569" : "#64748b"
                    }
                    contentItem: Text {
                        text: parent.text
                        color: parent.enabled ? "white" : "#475569"
                        font: parent.font
                        horizontalAlignment: Text.AlignHCenter
                    }
                }

                Button {
                    text: "Force"
                    enabled: isConnected
                    Layout.fillWidth: true
                    font.pixelSize: 10
                    font.bold: true
                    onClicked: {
                        controlWs.sendTextMessage(JSON.stringify({
                            op: "force_claim", priority: 10
                        }))
                    }
                    background: Rectangle {
                        radius: 4
                        color: parent.pressed ? "#b91c1c" :
                               parent.hovered ? "#dc2626" : "#ef4444"
                    }
                    contentItem: Text {
                        text: parent.text
                        color: parent.enabled ? "white" : "#475569"
                        font: parent.font
                        horizontalAlignment: Text.AlignHCenter
                    }
                }
            }

            // Connect row
            RowLayout {
                spacing: 4
                Layout.fillWidth: true
                visible: !isConnected

                TextField {
                    id: hostField
                    text: mavguardHost
                    font.pixelSize: 10
                    Layout.fillWidth: true
                    color: "#e2e8f0"
                    placeholderText: "Host"
                    background: Rectangle {
                        radius: 3
                        color: "#111827"
                        border.color: "#1e293b"
                    }
                    onTextChanged: mavguardHost = text
                }

                Button {
                    text: "Connect"
                    font.pixelSize: 10
                    font.bold: true
                    onClicked: controlWs.active = true
                    background: Rectangle {
                        radius: 4
                        color: "#3b82f6"
                    }
                    contentItem: Text {
                        text: parent.text
                        color: "white"
                        font: parent.font
                        horizontalAlignment: Text.AlignHCenter
                    }
                }
            }

            // Disconnect button
            Button {
                text: "Disconnect"
                visible: isConnected
                Layout.fillWidth: true
                font.pixelSize: 10
                onClicked: controlWs.active = false
                background: Rectangle {
                    radius: 4
                    color: parent.hovered ? "#334155" : "transparent"
                    border.color: "#475569"
                }
                contentItem: Text {
                    text: parent.text
                    color: "#94a3b8"
                    font: parent.font
                    horizontalAlignment: Text.AlignHCenter
                }
            }
        }
    }
}
