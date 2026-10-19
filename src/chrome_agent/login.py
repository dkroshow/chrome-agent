"""Login checks: is this browser signed in to a site, judged by a probe.

A *probe* is a JavaScript expression supplied by the caller. It runs in a page
of the site and answers the only question that matters -- "does the site treat
this browser as signed in?" -- typically with a small authenticated read
(``fetch`` inherits the page's session). chrome-agent knows nothing about any
site; the probe carries all of that.

The probe evaluates (promises are awaited) to one of:

- ``true`` / ``"ok"``                      -> signed in
- ``false`` / ``"needs_login"``            -> a person must sign in
- ``{"status": "ok" | "needs_login" | "error", ...}``  (extra keys are kept)

Anything else, an exception, or a timeout is an error. Results map to exit
codes 0 (ok), 2 (needs_login) and 3 (error), so callers can branch without
parsing output.

Nothing here reads, stores or logs credentials or cookies. A one-time code a
person relays is typed with ordinary CDP input commands, outside this module.
"""

import asyncio
import json
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .cdp_client import CDPClient, get_ws_url
from .errors import CDPError

OK = "ok"
NEEDS_LOGIN = "needs_login"
ERROR = "error"
EXIT_CODES = {OK: 0, NEEDS_LOGIN: 2, ERROR: 3}
_CDP_TIMEOUT = 10.0  # bound on any single CDP round trip in this module


@dataclass
class LoginResult:
    status: str
    url: str = ""          # where the page ended up (login pages redirect)
    detail: dict = field(default_factory=dict)
    probe_target: str | None = None   # the tab the check opened; not part of the output

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.status]

    def to_json(self) -> str:
        return json.dumps({"status": self.status, "url": self.url, **self.detail})


def classify(value) -> tuple[str, dict]:
    """Map a probe's return value to (status, detail)."""
    if value is True or value == OK:
        return OK, {}
    if value is False or value == NEEDS_LOGIN:
        return NEEDS_LOGIN, {}
    if isinstance(value, dict) and value.get("status") in EXIT_CODES:
        detail = {k: v for k, v in value.items() if k != "status"}
        return value["status"], detail
    return ERROR, {"reason": "unrecognized probe result", "value": repr(value)[:200]}


def same_site(url_a: str, url_b: str) -> bool:
    """Whether two URLs share a host -- i.e. the login redirects have ended."""
    return urlsplit(url_a).hostname == urlsplit(url_b).hostname


class _Tab:
    """One tab this module opened: created over the browser connection, driven
    over its own page-level connection.

    Page-level, not a flattened session: on Chrome 155 ``Page.navigate`` sent
    through a flattened ``Target.attachToTarget`` session never replies, while
    the target's own DevTools endpoint answers in a second.
    """

    def __init__(self, browser: CDPClient, page: CDPClient, target_id: str, port: int):
        self.browser, self.page, self.target_id, self.port = browser, page, target_id, port

    @classmethod
    async def open(cls, browser: CDPClient, port: int, url: str, background: bool) -> "_Tab":
        # background=True never activates the tab or raises the window: a
        # check must not steal focus from whatever the machine is doing.
        # Every send here is bounded: a wedged browser never answers, and an
        # unbounded await inside a cancelled task's cleanup hangs the command.
        #
        # The target is created WITH the url. On Chrome 155 the first
        # Page.navigate on a fresh background target can go unanswered for
        # good, while a target created with its url loads at once; if it still
        # sits on about:blank, a script-initiated navigation gets it moving.
        created = await asyncio.wait_for(browser.send(
            method="Target.createTarget",
            params={"url": url, "background": background},
        ), timeout=_CDP_TIMEOUT)
        target_id = created["targetId"]
        page = CDPClient(ws_url=await _page_ws_url(port, target_id))
        await asyncio.wait_for(page.connect(), timeout=_CDP_TIMEOUT)
        tab = cls(browser, page, target_id, port)
        try:
            await asyncio.wait_for(page.send(method="Page.enable"), timeout=_CDP_TIMEOUT)
        except (CDPError, asyncio.TimeoutError, TimeoutError):
            pass
        if background:
            # A hidden tab is throttled: Chrome delays its timers by seconds,
            # and sites defer work while `document.hidden`. Focus emulation
            # makes this one tab report visible and focused. It is scoped to
            # the tab and does not raise or activate any window. Best effort,
            # short bound: the call can go unanswered on a fresh target.
            try:
                await asyncio.wait_for(page.send(
                    method="Emulation.setFocusEmulationEnabled", params={"enabled": True},
                ), timeout=1.0)
            except (CDPError, asyncio.TimeoutError, TimeoutError):
                pass
        for _ in range(20):
            state = await tab.location()
            if state and state["url"] != "about:blank":
                break
            await asyncio.sleep(0.1)
        else:
            try:
                await tab.evaluate(f"location.href = {json.dumps(url)}; 1", timeout=_CDP_TIMEOUT)
            except (CDPError, RuntimeError, asyncio.TimeoutError, TimeoutError):
                pass
        return tab

    async def evaluate(self, expression: str, timeout: float):
        result = await asyncio.wait_for(
            self.page.send(
                method="Runtime.evaluate",
                params={"expression": expression, "awaitPromise": True, "returnByValue": True},
            ),
            timeout=timeout,
        )
        if "exceptionDetails" in result:
            text = result["exceptionDetails"].get("exception", {}).get("description") \
                or result["exceptionDetails"].get("text", "probe raised")
            raise RuntimeError(text.splitlines()[0][:300])
        return result.get("result", {}).get("value")

    async def location(self) -> dict | None:
        """{ready, url} of the tab now, or None while a navigation is in flight."""
        try:
            return await self.evaluate(
                "({ready: document.readyState, url: location.href})", timeout=5,
            )
        except (CDPError, RuntimeError, asyncio.TimeoutError, TimeoutError):
            # A navigation or redirect in flight destroys the execution
            # context under the evaluation: the page is still loading.
            return None

    async def wait_settled(self, timeout: float, settle: float) -> str:
        """Wait until the tab has stayed loaded on one URL for ``settle`` seconds.

        "Loaded" alone is not enough: sites commonly finish loading and *then*
        redirect to a sign-in page from script. Returns the settled URL.
        """
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        stable_url, stable_since = None, 0.0
        while True:
            state = await self.location()
            loaded = state and state["ready"] == "complete" and state["url"] != "about:blank"
            if not loaded:
                stable_url = None
            elif state["url"] != stable_url:
                stable_url, stable_since = state["url"], loop.time()
            elif loop.time() - stable_since >= settle:
                return stable_url
            if loop.time() > deadline:
                raise TimeoutError("page did not settle")
            await asyncio.sleep(0.1)

    async def close(self) -> None:
        """Close the tab and wait until Chrome has actually retired it.

        ``Target.closeTarget`` returns before the target is gone. A caller
        that looks at the browser's tabs next must not still see this one.
        Bounded as a whole: this runs in ``finally`` blocks, including during
        cancellation, where an unbounded wait would hang the command.
        """
        async def go():
            await self.browser.send(method="Target.closeTarget", params={"targetId": self.target_id})
            for _ in range(40):
                listed = await self.browser.send(method="Target.getTargets")
                if all(t["targetId"] != self.target_id for t in listed["targetInfos"]):
                    return
                await asyncio.sleep(0.05)

        try:
            await asyncio.wait_for(self.page.close(), timeout=_CDP_TIMEOUT)
        except Exception:
            pass
        try:
            await asyncio.wait_for(go(), timeout=_CDP_TIMEOUT)
        except Exception:
            pass


async def _page_ws_url(port: int, target_id: str) -> str:
    """The DevTools websocket of one target, from the browser's /json list."""
    import json as _json
    import urllib.request

    deadline = asyncio.get_event_loop().time() + _CDP_TIMEOUT
    while True:
        try:
            targets = await asyncio.to_thread(
                lambda: _json.load(urllib.request.urlopen(f"http://localhost:{port}/json", timeout=5))
            )
        except Exception:
            targets = []
        for t in targets:
            if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                return t["webSocketDebuggerUrl"]
        if asyncio.get_event_loop().time() > deadline:
            raise TimeoutError("new tab did not appear in the browser's target list")
        await asyncio.sleep(0.1)


async def _probe_tab(
    tab: _Tab, url: str, probe: str, timeout: float, settle: float,
) -> LoginResult:
    off_site = {"reason": "redirected off site"}
    try:
        landed = await tab.wait_settled(timeout=timeout, settle=settle)
        # Off the site's host means a sign-in redirect took over. The probe is
        # written for the site's own pages, so do not run it somewhere else.
        if not same_site(landed, url):
            return LoginResult(NEEDS_LOGIN, url=landed, detail=off_site)
        try:
            outcome = classify(await tab.evaluate(probe, timeout=timeout))
        except (TimeoutError, asyncio.TimeoutError):
            raise
        except Exception as exc:
            outcome = (ERROR, {"reason": str(exc)[:300]})
        # A redirect slower than the settle window can still pull the page
        # away while the probe runs. Whatever the probe said then describes a
        # page that was on its way out: where the tab is now decides.
        after = await tab.wait_settled(timeout=timeout, settle=min(settle, 0.3))
        if not same_site(after, url):
            return LoginResult(NEEDS_LOGIN, url=after, detail=off_site)
        return LoginResult(outcome[0], url=after, detail=outcome[1])
    except (TimeoutError, asyncio.TimeoutError):
        return LoginResult(ERROR, url=url, detail={"reason": "timed out"})
    except Exception as exc:
        return LoginResult(ERROR, url=url, detail={"reason": str(exc)[:300]})


async def login_check(
    port: int, url: str, probe: str, timeout: float = 30.0, settle: float = 1.0,
) -> LoginResult:
    """Check sign-in state in a fresh background tab, then close that tab.

    Never touches a tab it did not open.
    """
    try:
        ws_url = get_ws_url(port=port, target_type="browser")
    except ConnectionError as exc:
        return LoginResult(ERROR, url=url, detail={"reason": str(exc)})
    async with CDPClient(ws_url=ws_url) as cdp:
        tab = await _Tab.open(cdp, port, url=url, background=True)
        try:
            result = await _probe_tab(tab, url=url, probe=probe, timeout=timeout, settle=settle)
        finally:
            await tab.close()
        # The tab this check opened. If the connection dropped before the
        # close took effect, the caller must not mistake it for someone's page.
        result.probe_target = tab.target_id
        return result


async def wait_for_login(
    port: int, url: str, probe: str, timeout: float = 600.0,
    poll_interval: float = 3.0, probe_timeout: float = 20.0, settle: float = 1.0,
) -> LoginResult:
    """Open the site in a visible tab and wait for a person to sign in.

    Polls only that tab, and only while it is on the site's own host: while
    the person is on an identity provider's pages nothing is evaluated or
    navigated, so the sign-in ceremony is never disturbed. The tab is left
    open on success (the person is looking at it) and on timeout.
    """
    try:
        ws_url = get_ws_url(port=port, target_type="browser")
    except ConnectionError as exc:
        return LoginResult(ERROR, url=url, detail={"reason": str(exc)})
    async with CDPClient(ws_url=ws_url) as cdp:
        tab = await _Tab.open(cdp, port, url=url, background=False)
        deadline = asyncio.get_event_loop().time() + timeout
        last = LoginResult(NEEDS_LOGIN, url=url)
        while asyncio.get_event_loop().time() < deadline:
            last = await _probe_tab(
                tab, url=url, probe=probe, timeout=probe_timeout, settle=settle,
            )
            if last.status == OK:
                return last
            await asyncio.sleep(poll_interval)
        if last.status == ERROR:
            return last
        return LoginResult(NEEDS_LOGIN, url=last.url, detail={"reason": "timed out waiting for sign-in"})
