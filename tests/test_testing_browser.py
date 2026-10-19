"""Launcher routing checks; every subprocess launch is intercepted."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from chrome_agent import launcher, profiles, utils


class LaunchCaptured(Exception):
    pass


@pytest.fixture
def routing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CHROME_AGENT_PROFILE_ROOT", str(tmp_path / "profiles"))
    monkeypatch.setattr(launcher.sys, "platform", "darwin")
    monkeypatch.setattr(profiles, "require_gui_session", lambda: None)
    monkeypatch.setattr(launcher, "_SESSION_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setattr(launcher, "find_chrome_binary", lambda: "/fake/system-chrome")
    monkeypatch.setattr(launcher, "cleanup_sessions", lambda **kwargs: [])
    monkeypatch.setattr(launcher, "check_cdp_port", lambda **kwargs: SimpleNamespace(listening=False))
    monkeypatch.setattr(launcher, "chrome_main_pids", set)
    monkeypatch.setattr(launcher, "code_sign_clone_snapshot", set)
    browser = tmp_path / "Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
    browser.parent.mkdir(parents=True)
    browser.write_text("unused fake executable")
    browser.chmod(0o700)
    launched = []

    def capture(args, **kwargs):
        launched.append(args)
        raise LaunchCaptured

    monkeypatch.setattr(launcher.subprocess, "Popen", capture)

    def launch(**kwargs):
        asyncio.run(launcher.launch_browser(port_override=19555, headless=True,
                                           registry_path=str(tmp_path / "registry.json"), **kwargs))

    return browser, launched, launch


def test_disposable_mac_launch_uses_testing_browser(routing):
    """A normal transient launch must avoid system Chrome's hardware keys."""
    browser, launched, launch = routing
    with pytest.raises(LaunchCaptured):
        launch()
    assert launched[0][0] == str(browser)
    assert "--use-mock-keychain" in launched[0]


@pytest.mark.parametrize("kind", ["named", "directory", "passthrough", "passthrough-split"])
def test_user_profile_launch_keeps_system_browser(routing, tmp_path, kind):
    """Named and explicit profile selection must preserve existing logins."""
    _, launched, launch = routing
    kwargs = {
        "named": {"profile": "saved"},
        "directory": {"profile_dir": str(tmp_path / "saved")},
        "passthrough": {"extra_args": ["--user-data-dir=" + str(tmp_path / "saved")]},
        "passthrough-split": {"extra_args": ["--user-data-dir", str(tmp_path / "saved")]},
    }[kind]
    with pytest.raises(LaunchCaptured):
        launch(**kwargs)
    assert launched[0][0] == "/fake/system-chrome"
    assert "--use-mock-keychain" not in launched[0]


def test_missing_testing_browser_fails_before_launch(routing):
    """A missing installation must not fall back to the polluting browser."""
    browser, launched, launch = routing
    browser.unlink()
    with pytest.raises(launcher.BrowserNotFoundError, match="Chrome for Testing"):
        launch()
    assert launched == []


def test_non_mac_launch_keeps_existing_discovery(routing, monkeypatch):
    _, launched, launch = routing
    monkeypatch.setattr(launcher.sys, "platform", "linux")
    with pytest.raises(LaunchCaptured):
        launch()
    assert launched[0][0] == "/fake/system-chrome"


def test_testing_browser_is_counted_as_a_browser_main(monkeypatch):
    """Launch and cleanup attribution must recognize the new executable."""
    monkeypatch.setattr(utils, "_candidate_pids", lambda **kwargs: [7, 8])
    monkeypatch.setattr(utils, "process_argv", lambda pid: [
        "/fake/Google Chrome for Testing", *(["--type=renderer"] if pid == 8 else [])
    ])
    assert utils.chrome_main_pids() == {7}
