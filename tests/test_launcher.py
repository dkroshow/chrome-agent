"""Tests for BRW-01: Browser Launch.

Tests the launch_browser(), find_chrome_binary(), and cleanup_sessions()
functions. Launches real Chrome processes for integration tests.

Iteration 2: launch_browser now returns InstanceInfo (from registry),
takes port_override instead of port, and registers instances.
"""

import asyncio
import contextlib
import json
import os
import shutil
import signal
import tempfile

import pytest

from chrome_agent.connection import check_cdp_port
from chrome_agent.launcher import (
    BrowserNotFoundError,
    _SESSION_ROOT,
    cleanup_sessions,
    find_chrome_binary,
    launch_browser,
)
from chrome_agent.registry import InstanceInfo, lookup

# Use a dedicated port to avoid conflicts with the conftest browser on 9333
LAUNCH_PORT = 9555


async def _kill_browser_on_port(port: int) -> None:
    """Kill a browser launched on a given port by checking targets."""
    status = check_cdp_port(port=port)
    if not status.listening:
        return
    import subprocess
    result = subprocess.run(
        ["lsof", "-ti", f":{port}"],
        capture_output=True, text=True,
    )
    for pid_str in result.stdout.strip().split("\n"):
        if pid_str.strip():
            try:
                os.kill(int(pid_str.strip()), signal.SIGTERM)
            except (ProcessLookupError, ValueError):
                pass
    await asyncio.sleep(0.5)


@pytest.fixture(autouse=True)
def cleanup_after_test():
    """Ensure any launched browser is cleaned up after each test."""
    yield
    import subprocess
    result = subprocess.run(
        ["lsof", "-ti", f":{LAUNCH_PORT}"],
        capture_output=True, text=True,
    )
    for pid_str in result.stdout.strip().split("\n"):
        if pid_str.strip():
            try:
                os.kill(int(pid_str.strip()), signal.SIGTERM)
            except (ProcessLookupError, ValueError):
                pass


# ---------------------------------------------------------------------------
# Binary discovery
# ---------------------------------------------------------------------------


def test_find_chrome_binary():
    """Finds a Chrome binary on this system."""
    binary = find_chrome_binary()
    assert binary is not None, "No Chrome binary found on this system"
    assert os.path.isfile(binary)
    assert os.access(binary, os.X_OK)


# ---------------------------------------------------------------------------
# Happy path -- successful launch with registry integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_successful_launch(tmp_path):
    """Launches a browser, returns InstanceInfo, and registers in the registry."""
    reg_path = str(tmp_path / "registry.json")

    result = await launch_browser(
        port_override=LAUNCH_PORT,
        headless=True,
        pin_to_desktop=False,
        working_dir="/home/user/testproject",
        registry_path=reg_path,
    )
    try:
        assert isinstance(result, InstanceInfo)
        assert result.port == LAUNCH_PORT
        assert result.pid > 0
        assert result.name == "testproject-01"
        assert result.user_data_dir.startswith(_SESSION_ROOT)

        # Verify browser is running
        status = check_cdp_port(port=LAUNCH_PORT)
        assert status.listening is True

        # Verify instance is in registry
        looked_up = lookup("testproject-01", registry_path=reg_path)
        assert looked_up.port == LAUNCH_PORT
        assert looked_up.pid == result.pid
    finally:
        os.kill(result.pid, signal.SIGTERM)
        await asyncio.sleep(0.5)


# ---------------------------------------------------------------------------
# Headless mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_headless_launch(tmp_path):
    """Headless browser is accessible via CDP."""
    reg_path = str(tmp_path / "registry.json")

    result = await launch_browser(
        port_override=LAUNCH_PORT,
        headless=True,
        pin_to_desktop=False,
        registry_path=reg_path,
    )
    try:
        status = check_cdp_port(port=LAUNCH_PORT)
        assert status.listening is True
        assert "HeadlessChrome" in (status.browser_version or "") or "Chrome" in (status.browser_version or "")
    finally:
        os.kill(result.pid, signal.SIGTERM)
        await asyncio.sleep(0.5)


# ---------------------------------------------------------------------------
# Binary not found
# ---------------------------------------------------------------------------


def test_browser_not_found(monkeypatch):
    """Raises BrowserNotFoundError when no Chrome binary exists."""
    # macOS disposable launches use the separately tested testing-app path.
    monkeypatch.setattr("chrome_agent.launcher.sys.platform", "linux")
    monkeypatch.setattr(
        "chrome_agent.launcher.find_chrome_binary",
        lambda: None,
    )

    async def do_launch():
        await launch_browser(port_override=LAUNCH_PORT)

    with pytest.raises(BrowserNotFoundError) as exc_info:
        asyncio.run(do_launch())
    assert len(exc_info.value.searched_paths) > 0


# ---------------------------------------------------------------------------
# Auto-port allocation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_port_allocation(tmp_path):
    """Launch with no port_override auto-allocates a port."""
    reg_path = str(tmp_path / "registry.json")

    result = await launch_browser(
        headless=True,
        pin_to_desktop=False,
        working_dir="/home/user/autoport",
        registry_path=reg_path,
    )
    try:
        assert result.port >= 9222
        status = check_cdp_port(port=result.port)
        assert status.listening is True
    finally:
        os.kill(result.pid, signal.SIGTERM)
        await asyncio.sleep(0.5)


# ---------------------------------------------------------------------------
# Instance naming
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_instance_naming(tmp_path):
    """Instance name derived from working_dir basename."""
    reg_path = str(tmp_path / "registry.json")

    result = await launch_browser(
        port_override=LAUNCH_PORT,
        headless=True,
        pin_to_desktop=False,
        working_dir="/home/user/aroundchicago.tech",
        registry_path=reg_path,
    )
    try:
        assert result.name == "aroundchicago.tech-01"
    finally:
        os.kill(result.pid, signal.SIGTERM)
        await asyncio.sleep(0.5)


# ---------------------------------------------------------------------------
# Session cleanup
# ---------------------------------------------------------------------------


def test_cleanup_removes_stale_dirs(tmp_path):
    """Removes session directories with no running Chrome process."""
    stale_dir = os.path.join(_SESSION_ROOT, "session-stale-test")
    os.makedirs(stale_dir, exist_ok=True)
    lock_path = os.path.join(stale_dir, "SingletonLock")
    try:
        os.symlink("hostname-999999", lock_path)
    except FileExistsError:
        os.remove(lock_path)
        os.symlink("hostname-999999", lock_path)

    reg_path = str(tmp_path / "registry.json")
    cleanup_sessions(registry_path=reg_path)
    assert not os.path.exists(stale_dir), "Stale directory should be removed"


@pytest.mark.asyncio
async def test_cleanup_preserves_active_dirs(tmp_path):
    """Preserves session directories with a running Chrome process."""
    reg_path = str(tmp_path / "registry.json")

    result = await launch_browser(
        port_override=LAUNCH_PORT,
        headless=True,
        pin_to_desktop=False,
        registry_path=reg_path,
    )
    try:
        assert os.path.isdir(result.user_data_dir)
        cleanup_sessions(registry_path=reg_path)
        assert os.path.isdir(result.user_data_dir), (
            "Active session directory should be preserved"
        )
    finally:
        os.kill(result.pid, signal.SIGTERM)
        await asyncio.sleep(0.5)


def test_background_only_refuses_headless():
    """A headless browser gets no supervisor, so it could not keep its tabs
    visible; catches a headless launch that claims to be background-only.
    """
    from chrome_agent.launcher import launch_browser

    with pytest.raises(ValueError, match="background-only"):
        asyncio.run(launch_browser(headless=True, background_only=True))


def test_background_only_launch_names_its_window(tmp_path, monkeypatch):
    """A background-only window carries its own name, which pages cannot see.
    Catches the person having no way to tell the agent's window from their
    own Chrome (the in-page border is off in this mode's typical use).
    """
    import chrome_agent.launcher as launcher_mod

    monkeypatch.setenv("CHROME_AGENT_PROFILE_ROOT", str(tmp_path / "profiles"))
    monkeypatch.setenv("CHROME_AGENT_ALLOW_NO_GUI_SESSION", "1")
    started = {}

    def record_and_stop(args, **_):
        started["args"] = args
        raise OSError("not starting a browser in this test")

    monkeypatch.setattr(launcher_mod.subprocess, "Popen", record_and_stop)
    with pytest.raises(OSError):
        asyncio.run(launch_browser(
            background_only=True, profile="quiet", registry_path=str(tmp_path / "registry.json"),
        ))
    assert "--window-name=\U0001F916 quiet (agent)" in started["args"]


def test_launched_browser_outlives_its_launchers_process_group(tmp_path):
    """Catches a browser tied to the caller's process group. A harness that
    kills a finished command's whole group (Codex does) would take the browser
    down with it, so a long-lived browser would restart, and take the front,
    on every call.
    """
    import subprocess
    import sys
    import time

    registry_path = str(tmp_path / "registry.json")
    code = (
        "import asyncio\n"
        "from chrome_agent.launcher import launch_browser\n"
        f"info = asyncio.run(launch_browser(port_override={LAUNCH_PORT}, headless=True,"
        f" pin_to_desktop=False, registry_path={registry_path!r}))\n"
        "print(info.pid, info.user_data_dir, flush=True)\n"
    )
    launcher = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                                text=True, start_new_session=True)
    pid, user_data_dir = launcher.stdout.readline().split()
    launcher.wait(timeout=60)
    try:
        # What the harness does once the command has returned.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(launcher.pid, signal.SIGKILL)
        time.sleep(1)
        assert check_cdp_port(port=LAUNCH_PORT).listening, "the browser died with its launcher's process group"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pid), signal.SIGTERM)
        time.sleep(0.5)
        shutil.rmtree(user_data_dir, ignore_errors=True)


def test_supervisor_runs_in_its_own_session(tmp_path):
    """The supervisor holds focus emulation for a background-only browser and
    retires closed instances; catches it sharing the caller's process group,
    which a harness can kill once the launch command returns.
    """
    from chrome_agent.supervisor import spawn_supervisor

    proc = spawn_supervisor(port=1, name="nobody-01", registry_path=str(tmp_path / "registry.json"),
                            draw_border=False)
    try:
        assert os.getpgid(proc.pid) != os.getpgid(0)
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_cleanup_keeps_a_fresh_untracked_session_dir(tmp_path):
    """A temp profile a concurrent launch just created, before Chrome wrote its
    SingletonLock and before registration, must survive a cleanup sweep."""
    import time as _time
    reg_path = str(tmp_path / "registry.json")
    fresh = os.path.join(_SESSION_ROOT, "session-fresh-test")
    stale = os.path.join(_SESSION_ROOT, "session-stale-test2")
    os.makedirs(fresh, exist_ok=True)
    os.makedirs(stale, exist_ok=True)
    old = _time.time() - 3600
    os.utime(stale, (old, old))
    try:
        cleanup_sessions(registry_path=reg_path)
        assert os.path.isdir(fresh)
        assert not os.path.exists(stale)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)
        shutil.rmtree(stale, ignore_errors=True)
