"""Built-in MAVLink simulation, for running mavguard without a vehicle."""

from mavguard.sim.fake_fc import PATTERNS, SimulatedFC

__all__ = ["SimulatedFC", "PATTERNS"]
