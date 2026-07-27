"""Cross-language check: the browser's frame building against the simulator.

The Python tests and the JavaScript can each be internally consistent and
still disagree on the wire — a CRC_EXTRA typo or a field offset off by two
produces frames the other side silently discards. Nothing on either side
alone would catch that, so this drives the *actual* builders out of
index.html against the *actual* simulator over a real socket.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from mavguard.sim.fake_fc import SimulatedFC

CLIENT = Path(__file__).parent / "js" / "mission_client.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is required for interop tests")


@pytest.mark.asyncio
async def test_browser_mission_round_trips_through_the_simulator(unused_tcp_port):
    """Upload a 4-item plan with the UI's own encoder, download it back, and
    require every field to survive."""
    sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
    await sim.start()
    try:
        proc = await asyncio.create_subprocess_exec(
            "node", str(CLIENT), str(unused_tcp_port),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=40)
    finally:
        await sim.stop()

    assert stdout, f"no output from the JS client; stderr: {stderr.decode()[:800]}"
    result = json.loads(stdout.decode().strip().splitlines()[-1])

    assert "error" not in result, f"{result} / stderr: {stderr.decode()[:800]}"
    assert result["uploaded"] == 4
    assert result["downloaded"] == 4
    assert result["match"] is True, "a field changed in transit"
    assert len(sim._mission) == 4
    assert [i["command"] for i in sim._mission] == [22, 16, 16, 21]


MERCATOR = Path(__file__).parent / "js" / "mercator_check.js"


def test_web_mercator_projection_matches_reference():
    """The map's projection has to be the same one the tiles are cut on.

    A projection that is merely close renders the aircraft slightly off its
    real position over the imagery — which looks entirely plausible and is
    wrong, so the checks are exact round-trips and known scale constants
    rather than eyeballing.
    """
    out = subprocess.run(["node", str(MERCATOR)], capture_output=True,
                         timeout=60)
    assert out.returncode == 0, out.stderr.decode()[:800]
    results = json.loads(out.stdout.decode())
    failures = [r for r in results if not r["pass"]]
    assert not failures, "; ".join(
        f"{r['name']}: {r.get('detail', '')}" for r in failures)
    assert len(results) >= 25
