from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import Callable


class FcTransport(ABC):
    """Transport connecting to the flight controller."""

    @abstractmethod
    async def start(self, on_data: Callable[[bytes], None]) -> None:
        """Start reading from FC. Call on_data with raw bytes as they arrive."""

    @abstractmethod
    async def write(self, data: bytes) -> None:
        """Write raw bytes to the FC."""

    @abstractmethod
    async def stop(self) -> None:
        """Close the transport."""


class ClientTransport(ABC):
    """Transport accepting GCS client connections."""

    @abstractmethod
    async def start(
        self,
        on_connect: Callable[[str, asyncio.StreamWriter], None],
        on_data: Callable[[str, bytes], None],
        on_disconnect: Callable[[str], None],
    ) -> None:
        """Start listening. Callbacks receive a client_id string."""

    @abstractmethod
    async def send(self, client_id: str, data: bytes) -> None:
        """Send raw bytes to a specific client."""

    @abstractmethod
    async def broadcast(self, data: bytes) -> None:
        """Send raw bytes to all connected clients."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop listening and close all connections."""
