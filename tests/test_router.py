"""mavguard-router: attaching a vehicle the hub can't reach.

The hub dials devices with a routable address. A field kit — a laptop holding
a telemetry radio, on someone else's network or behind NAT — has none, so the
router connects outbound instead. These tests cover that direction working,
and the ways it should refuse.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct

import pytest
import pytest_asyncio

from mavguard.hub.logstore import LogConfig
from mavguard.hub.registry import Device, DeviceRegistry
from mavguard.router.bridge import decode, encode
from mavguard.router.sources import (
    TcpSource, UdpSource, build_source,
)
from mavguard.sim.fake_fc import SimulatedFC, build_v2_frame

aiohttp = pytest.importorskip("aiohttp")

from mavguard.hub.server import Hub, HubConfig  # noqa: E402
from mavguard.router.router import Router, RouterConfig  # noqa: E402


@pytest.fixture
def hub_config(tmp_path, unused_tcp_port_factory):
    return HubConfig(
        bind="127.0.0.1", port=unused_tcp_port_factory(),
        registry_file=str(tmp_path / "devices.json"),
        status_interval_s=0.3,
        log=LogConfig(directory=str(tmp_path / "logs")),
    )


async def wait_for(predicate, timeout=8.0, interval=0.05):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


# ── Source specs ─────────────────────────────────────────────────────


class TestSourceSpecs:
    @pytest.mark.parametrize("spec,expected", [
        ("udp:0.0.0.0:14550", "udp:0.0.0.0:14550"),
        ("udp:14550", "udp:0.0.0.0:14550"),
        ("tcp:127.0.0.1:5760", "tcp:127.0.0.1:5760"),
    ])
    def test_parses(self, spec, expected):
        assert build_source(spec).describe() == expected

    @pytest.mark.parametrize("spec", ["bogus:x", "tcp:", "serial:", ""])
    def test_rejects_nonsense(self, spec):
        with pytest.raises((ValueError, RuntimeError)):
            build_source(spec)

    def test_bare_udp_is_shorthand_for_the_default_gcs_port(self):
        """A radio that just starts emitting on 14550 is the common case."""
        assert build_source("udp").describe() == "udp:0.0.0.0:14550"

    def test_serial_spec_parses_baud(self):
        from mavguard.router import sources

        if not sources.HAS_SERIAL:
            pytest.skip("pyserial-asyncio not installed")
        assert build_source("serial:/dev/ttyUSB0@115200").describe() == \
            "serial:/dev/ttyUSB0@115200"

    def test_serial_defaults_to_57600(self):
        from mavguard.router import sources

        if not sources.HAS_SERIAL:
            pytest.skip("pyserial-asyncio not installed")
        assert "57600" in build_source("serial:/dev/ttyUSB0").describe()


# ── Device model ─────────────────────────────────────────────────────


class TestAgentDeviceModel:
    def test_agent_device_needs_no_host(self):
        d = Device(id="a", name="Field quad", host="", attach="agent",
                   source="serial:/dev/ttyUSB0@57600")
        d.validate()
        assert d.endpoint() == "serial:/dev/ttyUSB0@57600"

    def test_dialled_device_still_needs_a_host(self):
        with pytest.raises(ValueError):
            Device(id="a", name="X", host="", attach="dial").validate()

    def test_unknown_attach_rejected(self):
        with pytest.raises(ValueError):
            Device(id="a", name="X", host="h", attach="carrier-pigeon").validate()

    def test_agent_device_persists(self, tmp_path):
        path = tmp_path / "d.json"
        r1 = DeviceRegistry(path)
        r1.add(name="Field quad", host="", attach="agent",
               source="serial:/dev/ttyUSB0@57600", agent_id="kit-1")
        dev = DeviceRegistry(path).get("field-quad")
        assert dev.attach == "agent"
        assert dev.agent_id == "kit-1"


# ── Registration ─────────────────────────────────────────────────────


class TestAgentRegistration:
    @pytest.mark.asyncio
    async def test_agent_appears_in_the_roster(self, hub_config):
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as ws:
                    await ws.send_json({"op": "register", "name": "Field quad",
                                        "source": "serial:/dev/ttyUSB0@57600"})
                    reply = await asyncio.wait_for(ws.receive_json(), timeout=5)
                    assert reply["op"] == "registered"
                    assert reply["device_id"] == "field-quad"

                    dev = hub._registry.get("field-quad")
                    assert dev.attach == "agent"
                    assert hub._sessions["field-quad"].state.value == "connected"
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_registration_requires_a_name(self, hub_config):
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as ws:
                    await ws.send_json({"op": "register", "name": "  "})
                    reply = await asyncio.wait_for(ws.receive_json(), timeout=5)
                    assert reply["op"] == "error"
            assert len(hub._registry) == 0
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_token_is_enforced_when_configured(self, hub_config):
        hub_config.agent_tokens = ["s3cret"]
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as ws:
                    await ws.send_json({"op": "register", "name": "Intruder",
                                        "token": "wrong"})
                    reply = await asyncio.wait_for(ws.receive_json(), timeout=5)
                    assert reply["op"] == "error"
            assert len(hub._registry) == 0
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_correct_token_is_accepted(self, hub_config):
        hub_config.agent_tokens = ["s3cret"]
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as ws:
                    await ws.send_json({"op": "register", "name": "Field quad",
                                        "token": "s3cret"})
                    reply = await asyncio.wait_for(ws.receive_json(), timeout=5)
                    assert reply["op"] == "registered"
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_agent_cannot_hijack_a_dialled_device(self, hub_config):
        """A dialled entry must not be silently repointed at whoever
        registers a matching name."""
        hub = Hub(hub_config)
        hub._registry.add(name="Bench A", host="10.0.0.5")
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as ws:
                    await ws.send_json({"op": "register", "name": "Bench A"})
                    reply = await asyncio.wait_for(ws.receive_json(), timeout=5)
                    assert reply["op"] == "error"
            assert hub._registry.get("bench-a").attach == "dial"
            assert hub._registry.get("bench-a").host == "10.0.0.5"
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_returning_kit_reclaims_its_entry(self, hub_config):
        """Reconnecting must not accumulate field-quad-2, -3, -4…"""
        hub = Hub(hub_config)
        await hub.start()
        try:
            for _ in range(3):
                async with aiohttp.ClientSession() as http:
                    async with http.ws_connect(
                            f"http://127.0.0.1:{hub_config.port}/agent") as ws:
                        await ws.send_json({"op": "register",
                                            "name": "Field quad",
                                            "agent_id": "kit-1"})
                        await asyncio.wait_for(ws.receive_json(), timeout=5)
                await asyncio.sleep(0.2)
            assert len(hub._registry) == 1
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_entry_survives_disconnect_when_remembering(self, hub_config):
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as ws:
                    await ws.send_json({"op": "register", "name": "Field quad"})
                    await asyncio.wait_for(ws.receive_json(), timeout=5)
            assert await wait_for(lambda: "field-quad" not in hub._sessions)
            assert hub._registry.get("field-quad") is not None
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_entry_is_dropped_when_not_remembering(self, hub_config):
        hub_config.remember_agents = False
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as ws:
                    await ws.send_json({"op": "register", "name": "Ephemeral"})
                    await asyncio.wait_for(ws.receive_json(), timeout=5)
            assert await wait_for(lambda: len(hub._registry) == 0)
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_hub_never_dials_an_agent_device(self, hub_config):
        """An agent device has no address; trying to dial it would spin the
        backoff loop forever against nothing."""
        hub = Hub(hub_config)
        hub._registry.add(name="Offline kit", host="", attach="agent",
                          source="serial:/dev/ttyUSB0@57600")
        await hub.start()
        try:
            await asyncio.sleep(0.4)
            assert hub._sessions == {}
        finally:
            await hub.stop()


# ── Relay ────────────────────────────────────────────────────────────


class TestAgentRelay:
    @pytest.mark.asyncio
    async def test_telemetry_flows_agent_to_browser(self, hub_config):
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as agent:
                    await agent.send_json({"op": "register", "name": "Field quad"})
                    await asyncio.wait_for(agent.receive_json(), timeout=5)

                    async with http.ws_connect(
                            f"http://127.0.0.1:{hub_config.port}"
                            "/device/field-quad/mavlink") as browser:
                        hb = build_v2_frame(0, struct.pack(
                            "<IBBBBB", 5, 2, 3, 0x81, 4, 3))
                        await agent.send_bytes(hb)
                        msg = await asyncio.wait_for(browser.receive(), timeout=5)
                        assert msg.type == aiohttp.WSMsgType.BINARY
                        assert msg.data.startswith(b"\xfd")
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_commands_flow_browser_to_agent(self, hub_config):
        """The direction that matters for authority: an operator's command
        has to reach the vehicle through the agent."""
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as agent:
                    await agent.send_json({"op": "register", "name": "Field quad"})
                    await asyncio.wait_for(agent.receive_json(), timeout=5)

                    session = hub._sessions["field-quad"]
                    payload = struct.pack("<7f", 1, 0, 0, 0, 0, 0, 0) + \
                        struct.pack("<HBBB", 400, 1, 1, 0)
                    assert await session.send(build_v2_frame(76, payload)) is True

                    msg = await asyncio.wait_for(agent.receive(), timeout=5)
                    assert msg.type == aiohttp.WSMsgType.BINARY
                    # Frames to an agent are tagged so its broker can judge
                    # them; an untagged one is a command nobody can attribute.
                    client_id, data = decode(msg.data)
                    assert client_id is None      # broadcast, from the hub itself
                    assert struct.unpack_from("<H", data, 10 + 28)[0] == 400
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_telemetry_is_decoded_and_logged(self, hub_config):
        """An agent-attached vehicle gets the same roster state and flight log
        as a dialled one."""
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as agent:
                    await agent.send_json({"op": "register", "name": "Field quad"})
                    await asyncio.wait_for(agent.receive_json(), timeout=5)

                    armed = build_v2_frame(0, struct.pack(
                        "<IBBBBB", 5, 2, 3, 0x81, 4, 3))
                    await agent.send_bytes(armed)
                    session = hub._sessions["field-quad"]
                    assert await wait_for(
                        lambda: session.decoder.state.armed is True)
                    assert session.decoder.state.mode == "LOITER"

            log = hub._logs.for_device("field-quad")
            kinds = {r["kind"] for r in log.read()}
            assert "link_up" in kinds and "armed" in kinds
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_send_fails_cleanly_after_the_agent_goes(self, hub_config):
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as agent:
                    await agent.send_json({"op": "register", "name": "Field quad"})
                    await asyncio.wait_for(agent.receive_json(), timeout=5)
                    session = hub._sessions["field-quad"]
            await wait_for(lambda: not session.running)
            assert await session.send(b"\xfd\x00") is False
        finally:
            await hub.stop()


# ── The router process end to end ────────────────────────────────────


class TestRouterEndToEnd:
    @pytest.mark.asyncio
    async def test_router_carries_a_simulated_vehicle_to_a_hub(
            self, hub_config, unused_tcp_port):
        """Sim → router (TCP source) → hub → roster, which is the whole point
        of the component."""
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        hub = Hub(hub_config)
        await hub.start()

        router = Router(RouterConfig(
            hub_url=f"http://127.0.0.1:{hub_config.port}",
            name="Radio kit",
            source=f"tcp:127.0.0.1:{unused_tcp_port}",
        ))
        task = asyncio.create_task(router.run())
        try:
            assert await wait_for(lambda: "radio-kit" in hub._sessions, 10)
            session = hub._sessions["radio-kit"]
            assert await wait_for(lambda: session.bytes_rx > 0, 10)
            assert await wait_for(
                lambda: session.decoder.state.msg_count > 0, 10)

            dev = hub._registry.get("radio-kit")
            assert dev.attach == "agent"
            assert dev.source == f"tcp:127.0.0.1:{unused_tcp_port}"
            assert session.status()["attach"] == "agent"
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await router.stop()
            await hub.stop()
            await sim.stop()

    @pytest.mark.asyncio
    async def test_router_survives_the_hub_being_absent(self, unused_tcp_port):
        """A field kit that boots before the link comes up must keep trying,
        not exit."""
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        router = Router(RouterConfig(
            hub_url="http://127.0.0.1:1",           # nothing listening
            name="Orphan",
            source=f"tcp:127.0.0.1:{unused_tcp_port}",
        ))
        task = asyncio.create_task(router.run())
        try:
            await asyncio.sleep(1.5)
            assert not task.done(), "router gave up instead of retrying"
            # It still reads the vehicle while waiting for a hub.
            assert router.stats["received"] > 0
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await router.stop()
            await sim.stop()

    @pytest.mark.asyncio
    async def test_queue_drops_oldest_rather_than_blocking(self):
        """Telemetry is only useful live. A stalled hub must not back up into
        the vehicle read path."""
        router = Router(RouterConfig(max_queue=4))
        for i in range(10):
            router._on_local_data(bytes([i]))
        assert router._queue.qsize() == 4
        assert router.stats["dropped"] == 6
        # The survivors are the newest.
        newest = [router._queue.get_nowait() for _ in range(4)]
        assert newest == [bytes([6]), bytes([7]), bytes([8]), bytes([9])]


class TestAgentCommandGating:
    """An agent is a pipe to whatever is on the other end. If that end has no
    broker — a bare radio feed — nothing there can refuse a command, so the
    hub must not relay one. Shipped ungated once; pinned shut here."""

    @pytest.mark.asyncio
    async def test_commands_are_not_relayed_without_authority(self, hub_config):
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as agent:
                    # No capabilities advertised: telemetry only.
                    await agent.send_json({"op": "register", "name": "Bare radio"})
                    reply = await asyncio.wait_for(agent.receive_json(), timeout=5)
                    assert reply["command_relay"] is False

                    async with http.ws_connect(
                            f"http://127.0.0.1:{hub_config.port}"
                            "/device/bare-radio/mavlink") as browser:
                        payload = struct.pack("<7f", 0, 0, 0, 0, 0, 0, 0) + \
                            struct.pack("<HBBB", 400, 1, 1, 0)
                        await browser.send_bytes(build_v2_frame(76, payload))
                        # Nothing should reach the agent.
                        with pytest.raises(asyncio.TimeoutError):
                            await asyncio.wait_for(agent.receive(), timeout=2)
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_commands_relay_when_authority_is_advertised(self, hub_config):
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as agent:
                    await agent.send_json({"op": "register", "name": "Guarded",
                                           "capabilities": ["authority"]})
                    reply = await asyncio.wait_for(agent.receive_json(), timeout=5)
                    assert reply["command_relay"] is True

                    async with http.ws_connect(
                            f"http://127.0.0.1:{hub_config.port}"
                            "/device/guarded/mavlink?client_id=op-1") as browser:
                        payload = struct.pack("<7f", 1, 0, 0, 0, 0, 0, 0) + \
                            struct.pack("<HBBB", 400, 1, 1, 0)
                        await browser.send_bytes(build_v2_frame(76, payload))

                        # Skip the client_open notice, then take the command.
                        cmd = None
                        for _ in range(4):
                            msg = await asyncio.wait_for(agent.receive(), timeout=5)
                            if msg.type == aiohttp.WSMsgType.BINARY:
                                cmd = msg.data
                                break
                        assert cmd is not None
                        client_id, data = decode(cmd)
                        # Tagged with who sent it: the agent's broker gates
                        # per client, and an unattributed command can't be
                        # judged against a role or an ownership claim.
                        assert client_id == "op-1"
                        assert struct.unpack_from("<H", data, 10 + 28)[0] == 400

            # The agent, not the hub, is what gates it — the hub only decides
            # whether a gate exists at all.
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_roster_reports_whether_commands_are_relayed(self, hub_config):
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/agent") as agent:
                    await agent.send_json({"op": "register", "name": "Bare radio"})
                    await asyncio.wait_for(agent.receive_json(), timeout=5)
                    roster = hub._roster_message()
                    entry = next(d for d in roster["devices"]
                                 if d["id"] == "bare-radio")
                    assert entry["session"]["command_relay"] is False
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_dialled_devices_are_unaffected(self, hub_config, unused_tcp_port):
        """A dialled device has a broker behind it, so commands still flow."""
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        hub = Hub(hub_config)
        hub._registry.add(name="Bench", host="127.0.0.1", port=unused_tcp_port)
        await hub.start()
        try:
            assert await wait_for(lambda: "bench" in hub._sessions)
            assert hub._may_command(hub._sessions["bench"]) is True
        finally:
            await hub.stop()
            await sim.stop()


class TestRouterEnforcesAuthority:
    """The point of moving the broker into the router: a vehicle the hub
    cannot reach still has both gates, decided beside the aircraft rather
    than in the middle."""

    @pytest_asyncio.fixture
    async def rig(self, hub_config, unused_tcp_port, tmp_path):
        """Sim ← router (with a broker) → hub."""
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        hub = Hub(hub_config)
        await hub.start()

        router = Router(RouterConfig(
            hub_url=f"http://127.0.0.1:{hub_config.port}",
            name="Guarded kit",
            source=f"tcp:127.0.0.1:{unused_tcp_port}",
            trust_local=True,      # minimal tier, everyone a pilot
        ))
        task = asyncio.create_task(router.run())
        assert await wait_for(lambda: "guarded-kit" in hub._sessions, 10)
        assert await wait_for(
            lambda: hub._sessions["guarded-kit"].has_authority, 5)

        yield {"sim": sim, "hub": hub, "router": router,
               "port": hub_config.port}

        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await router.stop()
        await hub.stop()
        await sim.stop()

    @pytest.mark.asyncio
    async def test_hub_reports_commands_are_relayable(self, rig):
        entry = next(d for d in rig["hub"]._roster_message()["devices"]
                     if d["id"] == "guarded-kit")
        assert entry["session"]["command_relay"] is True

    @pytest.mark.asyncio
    async def test_claim_is_answered_by_the_router(self, rig):
        """Ownership is decided out at the vehicle; the hub only carries the
        conversation."""
        base = f"http://127.0.0.1:{rig['port']}/device/guarded-kit"
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(f"{base}/control") as ctl:
                await ctl.send_json({"op": "identify", "client_id": "op-1",
                                     "name": "Operator"})
                ack = await asyncio.wait_for(ctl.receive_json(), timeout=10)
                assert ack["result"] == "ok"

                await ctl.send_json({"op": "claim"})
                ack = await asyncio.wait_for(ctl.receive_json(), timeout=10)
                assert ack["result"] == "ok"
                assert ack["owner"] == "op-1"

                # And the router's own engine says so.
                assert rig["router"]._broker._ownership.owner_id == "op-1"

    @pytest.mark.asyncio
    async def test_a_second_operator_cannot_claim_while_owned(self, rig):
        base = f"http://127.0.0.1:{rig['port']}/device/guarded-kit"
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(f"{base}/control") as a:
                await a.send_json({"op": "identify", "client_id": "op-1",
                                   "name": "A"})
                await asyncio.wait_for(a.receive_json(), timeout=10)
                await a.send_json({"op": "claim"})
                assert (await asyncio.wait_for(a.receive_json(), timeout=10))["result"] == "ok"

                async with http.ws_connect(f"{base}/control") as b:
                    await b.send_json({"op": "identify", "client_id": "op-2",
                                       "name": "B"})
                    await asyncio.wait_for(b.receive_json(), timeout=10)
                    await b.send_json({"op": "claim"})
                    ack = await asyncio.wait_for(b.receive_json(), timeout=10)
                    assert ack["result"] == "denied"

    @pytest.mark.asyncio
    async def test_owner_commands_reach_the_vehicle(self, rig):
        base = f"http://127.0.0.1:{rig['port']}/device/guarded-kit"
        async with aiohttp.ClientSession() as http:
            mav = await http.ws_connect(f"{base}/mavlink?client_id=op-1")
            async with http.ws_connect(f"{base}/control") as ctl:
                await ctl.send_json({"op": "identify", "client_id": "op-1",
                                     "name": "Operator"})
                await asyncio.wait_for(ctl.receive_json(), timeout=10)
                await ctl.send_json({"op": "claim"})
                await asyncio.wait_for(ctl.receive_json(), timeout=10)

                payload = struct.pack("<7f", 1, 0, 0, 0, 0, 0, 0) + \
                    struct.pack("<HBBB", 400, 1, 1, 0)
                await mav.send_bytes(build_v2_frame(76, payload))
                assert await wait_for(lambda: rig["sim"]._state.armed, 10)
            await mav.close()

    @pytest.mark.asyncio
    async def test_a_non_owner_command_never_reaches_the_vehicle(self, rig):
        """The regression that mattered: an unauthorised client disarmed an
        aircraft through the hub because nothing out there could refuse it."""
        base = f"http://127.0.0.1:{rig['port']}/device/guarded-kit"
        async with aiohttp.ClientSession() as http:
            owner_mav = await http.ws_connect(f"{base}/mavlink?client_id=op-1")
            async with http.ws_connect(f"{base}/control") as ctl:
                await ctl.send_json({"op": "identify", "client_id": "op-1",
                                     "name": "Owner"})
                await asyncio.wait_for(ctl.receive_json(), timeout=10)
                await ctl.send_json({"op": "claim"})
                await asyncio.wait_for(ctl.receive_json(), timeout=10)

                payload = struct.pack("<7f", 1, 0, 0, 0, 0, 0, 0) + \
                    struct.pack("<HBBB", 400, 1, 1, 0)
                await owner_mav.send_bytes(build_v2_frame(76, payload))
                assert await wait_for(lambda: rig["sim"]._state.armed, 10)

                # Someone else, holding nothing, tries to disarm it.
                async with http.ws_connect(
                        f"{base}/mavlink?client_id=intruder") as bad:
                    disarm = struct.pack("<7f", 0, 0, 0, 0, 0, 0, 0) + \
                        struct.pack("<HBBB", 400, 1, 1, 0)
                    await bad.send_bytes(build_v2_frame(76, disarm))
                    await asyncio.sleep(2)
                    assert rig["sim"]._state.armed, \
                        "a non-owner disarmed the aircraft"
            await owner_mav.close()

    @pytest.mark.asyncio
    async def test_unattributed_commands_are_dropped(self, rig):
        """Without a client id there is nothing to judge, so nothing is
        forwarded — not even under trust-local."""
        base = f"http://127.0.0.1:{rig['port']}/device/guarded-kit"
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(f"{base}/mavlink") as anon:
                before = rig["sim"]._state.armed
                payload = struct.pack("<7f", 1 if not before else 0,
                                      0, 0, 0, 0, 0, 0) + \
                    struct.pack("<HBBB", 400, 1, 1, 0)
                await anon.send_bytes(build_v2_frame(76, payload))
                await asyncio.sleep(2)
                assert rig["sim"]._state.armed == before
