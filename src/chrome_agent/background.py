"""Opening tabs in a background-only browser without a site ever seeing itself hidden.

A background-only browser (``launch --background-only``) keeps every tab
visible and focused to its page through focus emulation held by the
instance's supervisor. That lands a moment after a tab is created, so a
site must be loaded only once its tab shows as visible. Any client --
the one-shot CLI or a tool with its own CDP connection -- opens tabs here.
"""

import asyncio

# How long a new tab may take to show as visible before giving up.
VISIBLE_TIMEOUT = 5.0


class QuietOpenError(RuntimeError):
    """A new tab never showed as visible, so the site was not loaded."""


async def create_target_quietly(cdp, params: dict) -> str:
    """Open ``params["url"]`` in a new background tab; return its target id.

    ``params`` are ``Target.createTarget`` parameters with ``"background":
    true``. The tab opens blank, and the URL loads only once the tab's page
    reports ``visible``; if it never does, the tab is closed without the site
    ever loading. ``cdp`` is a browser-level ``CDPClient``.
    """
    target_id = (await cdp.send(
        method="Target.createTarget", params={**params, "url": "about:blank"},
    ))["targetId"]
    session_id = (await cdp.send(
        method="Target.attachToTarget", params={"targetId": target_id, "flatten": True},
    ))["sessionId"]
    try:
        deadline = asyncio.get_running_loop().time() + VISIBLE_TIMEOUT
        while (await cdp.send(
            method="Runtime.evaluate",
            params={"expression": "document.visibilityState", "returnByValue": True},
            session_id=session_id,
        ))["result"]["value"] != "visible":
            if asyncio.get_running_loop().time() > deadline:
                await cdp.send(method="Target.closeTarget", params={"targetId": target_id})
                raise QuietOpenError(
                    "the new tab never showed as visible, so the site was not loaded and "
                    "the tab was closed; the browser's supervisor may not be running "
                    "(relaunch it with --background-only)"
                )
            await asyncio.sleep(0.05)
        await cdp.send(method="Page.navigate", params={"url": params["url"]}, session_id=session_id)
    finally:
        try:
            await cdp.send(method="Target.detachFromTarget", params={"sessionId": session_id})
        except Exception:
            pass
    return target_id
