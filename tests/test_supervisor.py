"""Tests for the per-instance supervisor.

Covers the pure functions -- per-instance color derivation and overlay-script
construction -- and, against the headless test browser, that a popup an
auto-attached page opens still loads. The rest of the live behavior (injection,
title prefixing, and deregister-on-close lifecycle) requires a real visible
window and is verified by driving a headed browser -- see
planning/03-specs/BRW-03-learnings/01-detection-audit.md and the supervisor verification.
"""

import re

import pytest

import chrome_agent.registry as registry_mod
import chrome_agent.supervisor as supervisor_mod
from chrome_agent.supervisor import (
    _PALETTE,
    _browser_gone,
    build_overlay_script,
    derive_color,
    run_supervisor,
)

_HEX = re.compile(r"^#[0-9a-f]{6}$")


def test_palette_is_distinct_valid_hex():
    """Every palette color is a valid 6-digit hex and the palette has no dupes."""
    assert len(_PALETTE) == len(set(_PALETTE)), "palette has duplicate colors"
    for color in _PALETTE:
        assert _HEX.match(color), f"not a valid hex color: {color}"


def test_derive_color_is_deterministic():
    """The same instance name always yields the same color."""
    assert derive_color("myproject-01") == derive_color("myproject-01")


def test_derive_color_comes_from_palette():
    """Derived colors are always palette members (never a deceptive near-match)."""
    for name in ("a-01", "b-02", "roark-property-management-01", "downloads-02", "x"):
        assert derive_color(name) in _PALETTE


def test_derive_color_spreads_across_palette():
    """Different names map across the palette, not all to one color."""
    colors = {derive_color(f"instance-{i:02d}") for i in range(50)}
    assert len(colors) > 1, "derive_color collapsed many names to a single color"


def test_build_overlay_script_embeds_identity():
    """The overlay script embeds the instance name, color, and host id."""
    script = build_overlay_script(name="myproj-01", color="#1976d2", host_id="_caABCDEF")
    assert "myproj-01" in script
    assert "#1976d2" in script
    assert "_caABCDEF" in script


def test_build_overlay_script_is_self_contained_iife():
    """The script is a side-effect-free IIFE (no globals) using a closed shadow DOM."""
    script = build_overlay_script(name="n-01", color="#1976d2", host_id="_caX")
    assert script.startswith("(() => {")
    assert script.rstrip().endswith("})();")
    # closed shadow DOM keeps the border markup out of the page's reach
    assert "attachShadow" in script and "closed" in script
    # idempotent title prefixing (re-applies, never double-prefixes)
    assert "indexOf(PREFIX)" in script


def test_build_overlay_script_escapes_quotes_in_name():
    """A name with quotes must not break the generated JS string literals."""
    script = build_overlay_script(name='ev"il-01', color="#1976d2", host_id="_caX")
    # json.dumps escapes the embedded quote rather than terminating the literal
    assert '"ev\\"il-01"' in script


# --- lifecycle: retire only when the browser is truly gone -------------------
#
# Regression coverage for the suspend/resume orphaning bug: a dropped CDP
# connection (severed by host suspend) must NOT retire a still-running instance.


@pytest.mark.asyncio
async def test_browser_gone_true_when_port_dead(monkeypatch):
    """A port that is not listening means the browser really closed."""
    monkeypatch.setattr(registry_mod, "_port_is_listening", lambda port: False)
    assert await _browser_gone(9222) is True


@pytest.mark.asyncio
async def test_browser_gone_false_when_port_stays_up(monkeypatch):
    """A port that stays up through the grace window means the drop was transient."""
    monkeypatch.setattr(registry_mod, "_port_is_listening", lambda port: True)
    monkeypatch.setattr(supervisor_mod, "_RETIRE_GRACE_SECONDS", 0.05)
    assert await _browser_gone(9222) is False


@pytest.mark.asyncio
async def test_supervisor_reconnects_on_transient_drop_not_retire(monkeypatch):
    """The core regression: a transient drop (browser still alive) reconnects
    and does NOT deregister; the instance is only retired once the browser is
    actually gone.

    Against the pre-fix code -- which deregistered unconditionally after the
    first dropped connection -- this fails: it would deregister after one drop
    and never reconnect.
    """
    supervise_calls = {"n": 0}

    async def fake_supervise(*, port, draw_border, source, background_only):
        # Simulate the long-lived CDP connection dropping immediately.
        supervise_calls["n"] += 1

    # First drop: browser still alive (transient -> reconnect).
    # Second drop: browser gone (-> retire and exit).
    gone_sequence = iter([False, True])

    async def fake_browser_gone(port):
        return next(gone_sequence)

    deregistered = {}

    def fake_deregister(*, instance_name, registry_path=None):
        deregistered["name"] = instance_name
        return True

    monkeypatch.setattr(supervisor_mod, "_supervise_connection", fake_supervise)
    monkeypatch.setattr(supervisor_mod, "_browser_gone", fake_browser_gone)
    monkeypatch.setattr(registry_mod, "deregister", fake_deregister)

    await run_supervisor(port=9222, name="answerai-01", draw_border=False)

    # Reconnected after the transient drop (two supervise cycles), and retired
    # only after the second drop revealed the browser was truly gone.
    assert supervise_calls["n"] == 2
    assert deregistered.get("name") == "answerai-01"


_OPENER = (
    "<!doctype html><button id='open' style='margin:40px;padding:30px'>Open</button>"
    "<script>document.querySelector('#open').onclick ="
    " () => { window.open('popup.html', 'popup', 'width=400,height=300'); window.__returned = true; };</script>"
)
_POPUP = "<!doctype html><title>Popup</title><p id='loaded'>loaded</p>"


def test_click_that_opens_a_popup_returns_and_the_popup_loads(browser_session, tmp_path):
    """While the supervisor auto-attaches to pages, a click that calls
    window.open returns and the popup loads its page.

    Catches the blank-popup failure: Chrome holds an auto-attached popup at its
    first empty document until the supervisor releases it, so the click never
    returns and the popup stays at about:blank. Border and background-only are
    both on, the full setup a popup gets.
    """
    import asyncio
    import contextlib

    from chrome_agent.cdp_client import CDPClient, get_ws_url
    from chrome_agent.supervisor import _supervise_connection

    (tmp_path / "opener.html").write_text(_OPENER)
    (tmp_path / "popup.html").write_text(_POPUP)
    port = browser_session.port
    source = build_overlay_script(name="popup-test", color=_PALETTE[0], host_id="_caPopupTest")

    async def evaluate(cdp, session, expression):
        return (await cdp.send(
            method="Runtime.evaluate",
            params={"expression": expression, "returnByValue": True},
            session_id=session,
        ))["result"].get("value")

    async def scenario():
        supervisor = asyncio.create_task(_supervise_connection(
            port=port, draw_border=True, source=source, background_only=True,
        ))
        created = []
        async with CDPClient(ws_url=get_ws_url(port=port, target_type="browser")) as cdp:
            try:
                opener = (await cdp.send(method="Target.createTarget", params={
                    "url": (tmp_path / "opener.html").as_uri(), "background": True,
                }))["targetId"]
                created.append(opener)
                session = (await cdp.send(
                    method="Target.attachToTarget", params={"targetId": opener, "flatten": True},
                ))["sessionId"]
                # The click means nothing until the supervisor has set this page
                # up: border drawn, and visible and focused (a headless
                # background tab starts hidden without focus emulation).
                for _ in range(50):
                    if await evaluate(cdp, session, "!!document.querySelector('#open')"
                                      " && !!document.getElementById('_caPopupTest')"
                                      " && document.visibilityState === 'visible' && document.hasFocus()"):
                        break
                    await asyncio.sleep(0.1)
                else:
                    raise AssertionError("the supervisor never set up the opener page")
                at = await evaluate(cdp, session, "(() => { const r = document.querySelector('#open')"
                                    ".getBoundingClientRect(); return {x: r.x + r.width / 2, y: r.y + r.height / 2}; })()")
                click = {**at, "button": "left", "clickCount": 1}
                await cdp.send(method="Input.dispatchMouseEvent",
                               params={"type": "mousePressed", **click}, session_id=session)
                release = asyncio.create_task(cdp.send(
                    method="Input.dispatchMouseEvent", params={"type": "mouseReleased", **click}, session_id=session,
                ))
                popup = None
                for _ in range(50):
                    targets = (await cdp.send(method="Target.getTargets"))["targetInfos"]
                    popup = next((t["targetId"] for t in targets if t.get("openerId") == opener), None)
                    if popup:
                        created.append(popup)
                        break
                    await asyncio.sleep(0.1)
                assert popup, "the click opened no popup"
                done, _ = await asyncio.wait({release}, timeout=3)
                assert done, "the click never returned: the popup is still held at its first document"
                await release
                popup_session = (await cdp.send(
                    method="Target.attachToTarget", params={"targetId": popup, "flatten": True},
                ))["sessionId"]
                for _ in range(50):
                    if await evaluate(cdp, popup_session, "!!document.querySelector('#loaded')"):
                        return await evaluate(cdp, session, "window.__returned === true")
                    await asyncio.sleep(0.1)
                raise AssertionError("the popup never loaded its page")
            finally:
                for target in reversed(created):
                    with contextlib.suppress(Exception):
                        await cdp.send(method="Target.closeTarget", params={"targetId": target})
                supervisor.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await supervisor

    assert asyncio.run(scenario()) is True
