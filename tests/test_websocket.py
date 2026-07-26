"""Tests for WebSocket transport and Web UI."""

from pathlib import Path

import pytest


class TestUIServing:
    def test_ui_index_exists(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        assert ui_file.exists()

    def test_ui_index_has_mavlink_parser(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        assert "parseMavlink" in content
        assert "GLOBAL_POSITION_INT" in content

    def test_ui_index_has_control_channel(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        assert "/control" in content
        assert "sendCtrl" in content

    def test_ui_has_ownership_panel(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        assert "btn-claim" in content
        assert "btn-release" in content
        assert "btn-request" in content
        assert "ownership-status" in content

    def test_ui_has_attitude_indicator(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        assert "attitude" in content
        assert "adi-horizon" in content

    def test_ui_has_telemetry_cards(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        for val_id in ["val-alt-msl", "val-alt-agl", "val-speed", "val-hdg", "val-batt", "val-sats", "val-pos"]:
            assert val_id in content

    def test_ui_has_map_canvas(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        assert 'id="map"' in content
        assert "drawMap" in content
        assert "trail" in content

    def test_ui_parses_all_telem_messages(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        for msg in ["HEARTBEAT", "SYS_STATUS", "GPS_RAW_INT", "ATTITUDE", "GLOBAL_POSITION_INT", "VFR_HUD"]:
            assert msg in content

    def test_ui_has_copter_modes(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        for mode in ["STABILIZE", "ALT_HOLD", "LOITER", "RTL", "LAND", "AUTO", "GUIDED"]:
            assert mode in content

    def test_ui_has_responsive_layout(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        assert "@media" in content
        assert "max-width" in content

    def test_ui_has_event_log(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        assert "event-log" in content
        assert "logEvent" in content

    def test_ui_has_client_list(self):
        ui_file = Path(__file__).parent.parent / "mavguard" / "ui" / "index.html"
        content = ui_file.read_text()
        assert "client-list" in content
        assert "updateClientList" in content


class TestWebSocketTransportControlChannel:
    def test_websocket_module_has_control_methods(self):
        try:
            from mavguard.transports.websocket import WebSocketClientTransport, HAS_AIOHTTP
        except ImportError:
            pytest.skip("aiohttp not installed")
        if not HAS_AIOHTTP:
            pytest.skip("aiohttp not installed")
        t = WebSocketClientTransport("127.0.0.1", 0)
        assert hasattr(t, "set_control_handler")
        assert hasattr(t, "send_control")
        assert hasattr(t, "broadcast_control")
        assert hasattr(t, "_control_clients")
