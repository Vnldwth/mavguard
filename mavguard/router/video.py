"""Runs the encoders on the companion computer.

One ffmpeg per camera, supervised. The router already owns the "keep an
outbound link to the ground alive across a flaky radio" problem for MAVLink;
this is the same problem for video, and it gets the same answer — restart with
backoff, log the transition, never give up.

Deliberately *not* in the MAVLink path. An encoder that dies, wedges, or eats
the CPU must not be able to interrupt telemetry or command relay: those are
what keep the aircraft controllable. So each encoder is an isolated
subprocess, its stderr is drained (a full pipe buffer is a classic silent
hang), and nothing here can block the router's event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from mavguard.video import CameraSpec, VideoConfigError, ffmpeg_publish_command

log = logging.getLogger(__name__)

# Same shape as the source reconnect ladder. A camera that is unplugged should
# not be retried every 100ms for an hour.
ENCODER_BACKOFF = (1, 2, 5, 10, 20, 30)

# An encoder that runs at least this long counts as a success, so an
# intermittent fault doesn't ratchet the backoff to 30s permanently.
STABLE_RUN_S = 30.0


class EncoderSupervisor:
    """Keeps one ffmpeg alive for one camera."""

    def __init__(self, cam: CameraSpec, dest_url: str):
        self._cam = cam
        self._dest = dest_url
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task | None = None
        self._running = False
        self._restarts = 0
        self._last_error = ""

    @property
    def camera(self) -> CameraSpec:
        return self._cam

    def status(self) -> dict:
        alive = self._proc is not None and self._proc.returncode is None
        return {
            "id": self._cam.id,
            "name": self._cam.name,
            "publishing": alive,
            "restarts": self._restarts,
            "last_error": self._last_error,
        }

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._supervise())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._kill()

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            # ffmpeg occasionally ignores SIGTERM while draining a device.
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()

    async def _supervise(self) -> None:
        attempt = 0
        try:
            while self._running:
                started = asyncio.get_running_loop().time()
                try:
                    await self._run_once()
                except VideoConfigError as exc:
                    # Config errors do not get better by retrying.
                    self._last_error = str(exc)
                    log.error("Camera %s: %s", self._cam.id, exc)
                    return
                except Exception as exc:
                    self._last_error = str(exc)
                    log.warning("Camera %s encoder failed: %s", self._cam.id, exc)

                if not self._running:
                    return
                ran_for = asyncio.get_running_loop().time() - started
                attempt = 0 if ran_for >= STABLE_RUN_S else attempt + 1
                self._restarts += 1
                delay = ENCODER_BACKOFF[min(attempt, len(ENCODER_BACKOFF) - 1)]
                log.info("Camera %s restarting in %ss", self._cam.id, delay)
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise

    async def _run_once(self) -> None:
        cmd = ffmpeg_publish_command(self._cam, self._dest)
        log.info("Camera %s → %s", self._cam.id, self._dest)
        log.debug("exec: %s", " ".join(cmd))
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        drain = asyncio.create_task(self._drain(self._proc))
        rc = await self._proc.wait()
        drain.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await drain
        if rc != 0 and self._running:
            raise RuntimeError(f"ffmpeg exited {rc}: {self._last_error or 'no detail'}")

    async def _drain(self, proc) -> None:
        """Read stderr so the pipe never fills, and keep the last real line.

        Without this an ffmpeg that logs steadily fills its 64KB pipe buffer
        and blocks forever — a hang with no error, which is the worst kind.
        """
        assert proc.stderr is not None
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return
                text = line.decode("utf-8", "replace").strip()
                if text:
                    self._last_error = text
                    log.debug("[%s] %s", self._cam.id, text)
        except asyncio.CancelledError:
            raise
        except Exception:
            return


class VideoManager:
    """All the cameras on one aircraft."""

    def __init__(self, cameras: list[CameraSpec], publish_base: str, device_path: str):
        self._cameras = cameras
        self._base = publish_base.rstrip("/")
        self._path = device_path.strip("/")
        self._supervisors: list[EncoderSupervisor] = []

    def dest_for(self, cam: CameraSpec) -> str:
        return f"{self._base}/{self._path}/{cam.id}"

    def describe(self) -> list[dict]:
        return [c.to_dict() for c in self._cameras]

    def status(self) -> list[dict]:
        return [s.status() for s in self._supervisors]

    async def start(self) -> None:
        for cam in self._cameras:
            if not cam.enabled:
                continue
            sup = EncoderSupervisor(cam, self.dest_for(cam))
            self._supervisors.append(sup)
            await sup.start()
        if self._supervisors:
            log.info("Publishing %d camera(s) to %s", len(self._supervisors), self._base)

    async def stop(self) -> None:
        await asyncio.gather(*(s.stop() for s in self._supervisors),
                             return_exceptions=True)
        self._supervisors.clear()
