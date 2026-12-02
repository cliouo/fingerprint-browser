"""`fpb open --ext-context GECKO_ID=FILE`: pass an opaque context to an extension.

The context is a small JSON object (for example where a local service listens
and the credential to use there). fpb does not interpret it. Once the window
is up, fpb opens the extension's options page as

    moz-extension://<uuid>/<options page>#fpbctx=<base64url of FILE, no padding>

and closes that page a few seconds later. The options page is expected to read
the hash, erase it at once (``history.replaceState``) and keep the context in
its own storage. Whether it did is up to the extension to confirm; fpb only
reports whether the page was opened.

The context may hold a secret, so it never goes on a command line or into the
environment (``ps`` shows both): a detached run hands it to its background
process through a 0600 file in the profile directory, which that process reads
and deletes before it starts the browser. The encoded payload is redacted from
everything fpb prints.

Nothing here imports Camoufox or Playwright at module level.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from .extensions import ExtensionError, inspect_extension
from .proxy import redact
from .store import Profile, Store, _write_private

HASH_KEY = "fpbctx"
MAX_BYTES = 64 * 1024  # it ends up in a URL
# How long the extension may take to come up: a first launch writes its UUID to
# prefs.js a little later; on a later launch the UUID is known at once but the
# temporary add-on is installed again, and until then its pages fail to load
# (NS_ERROR_NOT_AVAILABLE).
UUID_WAIT = 15.0
NAV_TIMEOUT_MS = 2000
NAV_RETRY = 1.0  # seconds between navigation attempts while the extension is not up
PAGE_HOLD = 5.0  # seconds the options page stays open
HANDOFF_PREFIX = ".ext_context."


class ExtContextError(ValueError):
    code = "invalid_ext_context"


@dataclass(frozen=True)
class ExtContext:
    gecko_id: str
    options_page: str
    payload: str  # base64url of the file's bytes, no padding; treat as a secret
    extension_path: str = ""
    chrome_id: Optional[str] = None

    def secrets(self) -> List[str]:
        return [self.payload]

    def url(self, host: str, scheme: str = "moz-extension") -> str:
        return f"{scheme}://{host}/{quote(self.options_page, safe='/')}#{HASH_KEY}={self.payload}"


def parse_arg(text: str) -> Tuple[str, str]:
    """argparse type for GECKO_ID=FILE."""
    import argparse

    gecko_id, sep, path = (text or "").partition("=")
    if not sep or not gecko_id.strip() or not path.strip():
        raise argparse.ArgumentTypeError("expected GECKO_ID=FILE, e.g. example-ext@example.com=/path/ctx.json")
    return gecko_id.strip(), path.strip()


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def read_context_file(path: str) -> bytes:
    p = Path(path).expanduser()
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise ExtContextError(f"cannot read the context file {path}: {exc.strerror or type(exc).__name__}") from None
    if not data.strip():
        raise ExtContextError(f"the context file {path} is empty")
    if len(data) > MAX_BYTES:
        raise ExtContextError(f"the context file {path} is {len(data)} bytes; the limit is {MAX_BYTES}")
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        # The parser's message can quote the content; keep only the reason.
        raise ExtContextError(f"the context file {path} is not UTF-8 JSON") from None
    if not isinstance(value, dict):
        raise ExtContextError(f"the context file {path} must hold a JSON object")
    return data


def prepare(profile: Profile, ext_id: str, path: str) -> ExtContext:
    """Everything that can be checked before the browser starts."""
    data = read_context_file(path)
    loaded = []
    for ext_path in profile.extensions:
        try:
            info = inspect_extension(ext_path)
        except ExtensionError:
            continue
        matched = (info.gecko_id == ext_id) or (info.chrome_id is not None and info.chrome_id == ext_id)
        if not matched:
            for candidate in (info.gecko_id, info.chrome_id):
                if candidate and candidate not in loaded:
                    loaded.append(candidate)
            continue
        if not info.options_page:
            raise ExtContextError(
                f"extension {ext_id} has no options page (options_ui.page or options_page in its manifest)")
        return ExtContext(
            gecko_id=ext_id,
            options_page=info.options_page,
            payload=encode(data),
            extension_path=info.path,
            chrome_id=info.chrome_id,
        )
    raise ExtContextError(
        f"profile {profile.name!r} does not load an extension with id {ext_id!r} "
        f"(it loads: {', '.join(loaded) or 'none'})")


# -- handing the context to a detached run -------------------------------------


def write_handoff(store: Store, name: str, ctx: ExtContext) -> Path:
    path = store.dir(name) / f"{HANDOFF_PREFIX}{secrets.token_hex(8)}.json"
    _write_private(path, json.dumps({
        "gecko_id": ctx.gecko_id,
        "options_page": ctx.options_page,
        "payload": ctx.payload,
        "extension_path": ctx.extension_path,
        "chrome_id": ctx.chrome_id,
    }))
    return path


def take_handoff(store: Store, name: str, path: str) -> ExtContext:
    """Read and delete the hand-off file written by write_handoff."""
    p = Path(path)
    if p.parent.resolve() != store.dir(name).resolve() or not p.name.startswith(HANDOFF_PREFIX):
        raise ExtContextError("the context hand-off file must be one fpb wrote into the profile directory")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ExtContextError("the context hand-off file is missing or unreadable") from None
    finally:
        p.unlink(missing_ok=True)
    return ExtContext(
        gecko_id=data["gecko_id"],
        options_page=data["options_page"],
        payload=data["payload"],
        extension_path=str(data.get("extension_path") or ""),
        chrome_id=data.get("chrome_id"),
    )


def remove_stale_handoffs(store: Store, name: str, older_than: float = 600.0) -> None:
    """Hand-off files a crashed run left behind."""
    now = time.time()
    for p in store.dir(name).glob(f"{HANDOFF_PREFIX}*.json"):
        try:
            if now - p.stat().st_mtime > older_than:
                p.unlink()
        except OSError:
            pass


# -- in the running browser -------------------------------------------------------

_UUIDS_PREF = re.compile(r'user_pref\("extensions\.webextensions\.uuids",\s*("(?:[^"\\]|\\.)*")\);')


def extension_uuids(prefs_js: str) -> Dict[str, str]:
    """gecko id -> moz-extension host, from prefs.js (a JSON object stored as a string pref)."""
    m = _UUIDS_PREF.search(prefs_js)
    if not m:
        return {}
    try:
        value = json.loads(json.loads(m.group(1)))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def find_uuid(user_data_dir: Path, gecko_id: str, timeout: float = UUID_WAIT) -> Optional[str]:
    deadline = time.monotonic() + timeout
    while True:
        try:
            uuid = extension_uuids((Path(user_data_dir) / "prefs.js").read_text(encoding="utf-8", errors="replace")).get(gecko_id)
        except OSError:
            uuid = None
        if uuid:
            return str(uuid)
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


def inject(context: Any, user_data_dir: Path, ctx: ExtContext, *, uuid_wait: float = UUID_WAIT,
           hold: float = PAGE_HOLD, retry: float = NAV_RETRY) -> Dict[str, Any]:
    """Open the options page with the context in its hash; never raises.

    Playwright does not see a moz-extension:// page commit or load, so
    page.goto() times out although the page opens. The timeout therefore
    means "navigation issued". Any other error (the add-on not installed
    yet) is retried until `uuid_wait` seconds after the start; if it
    persists, the context was not passed.
    """
    result: Dict[str, Any] = {"gecko_id": ctx.gecko_id, "injected": False, "error": ""}
    deadline = time.monotonic() + uuid_wait
    uuid = find_uuid(user_data_dir, ctx.gecko_id, uuid_wait)
    if not uuid:
        result["error"] = f"no moz-extension UUID for {ctx.gecko_id} in prefs.js after {uuid_wait:.0f}s (extension not loaded?)"
        return result
    page = None
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        page = context.new_page()
        while True:
            try:
                page.goto(ctx.url(uuid), wait_until="commit", timeout=NAV_TIMEOUT_MS)
                break
            except PlaywrightTimeout:
                break
            except Exception:
                if time.monotonic() + retry > deadline:
                    raise
                time.sleep(retry)
        result["injected"] = True
        time.sleep(hold)
    except Exception as exc:
        result["injected"] = False
        first_line = (str(exc).strip().splitlines() or [""])[0]
        result["error"] = redact(f"{type(exc).__name__}: {first_line}", ctx.secrets())[:300]
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass
    return result


# -- Chromium / Edge runtime injection -------------------------------------------


def _chromium_sw_hosts(context: Any) -> List[str]:
    hosts: List[str] = []
    for sw in getattr(context, "service_workers", None) or []:
        url = str(getattr(sw, "url", "") or "")
        if url.startswith("chrome-extension://"):
            host = url[len("chrome-extension://"):].split("/", 1)[0]
            if host and host not in hosts:
                hosts.append(host)
    return hosts


def _chromium_prefs_ext_id(user_data_dir: Path, extension_path: str, chrome_id: Optional[str]) -> Optional[str]:
    prefs_path = Path(user_data_dir) / "Default" / "Preferences"
    try:
        prefs = json.loads(prefs_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    settings = (prefs.get("extensions") or {}).get("settings") or {}
    if not isinstance(settings, dict):
        return None
    if chrome_id and chrome_id in settings:
        return chrome_id
    if extension_path:
        want = str(Path(extension_path).resolve())
        for ext_id, meta in settings.items():
            if not isinstance(meta, dict):
                continue
            raw_path = meta.get("path")
            if raw_path:
                try:
                    if str(Path(raw_path).resolve()) == want:
                        return str(ext_id)
                except OSError:
                    if str(raw_path) == want:
                        return str(ext_id)
    return None


def find_chromium_ext_id(
    context: Any,
    user_data_dir: Path,
    ctx: ExtContext,
    timeout: float = UUID_WAIT,
) -> Optional[str]:
    """Locate the runtime `chrome-extension://<id>` host for `ctx` in a Chromium context."""
    started = time.monotonic()
    deadline = started + timeout
    while True:
        sw_hosts = _chromium_sw_hosts(context)
        if ctx.chrome_id and ctx.chrome_id in sw_hosts:
            return ctx.chrome_id
        from_prefs = _chromium_prefs_ext_id(user_data_dir, ctx.extension_path, ctx.chrome_id)
        if from_prefs:
            return from_prefs
        if not ctx.chrome_id and len(sw_hosts) == 1:
            return sw_hosts[0]
        if ctx.chrome_id and (time.monotonic() - started >= 2.0 or timeout <= 0):
            # Extensions without a service worker (or before Preferences flush) still
            # have a deterministic id when the manifest carries `key`.
            return ctx.chrome_id
        if time.monotonic() >= deadline:
            return ctx.chrome_id or (sw_hosts[0] if len(sw_hosts) == 1 else None)
        wait_fn = getattr(context, "wait_for_event", None)
        if callable(wait_fn) and not sw_hosts:
            try:
                wait_fn("serviceworker", timeout=500)
                continue
            except Exception:
                pass
        else:
            time.sleep(0.25)


def inject_chromium(
    context: Any,
    user_data_dir: Path,
    ctx: ExtContext,
    *,
    uuid_wait: float = UUID_WAIT,
    hold: float = PAGE_HOLD,
    retry: float = NAV_RETRY,
) -> Dict[str, Any]:
    """Open a Chromium/Edge extension's options page with `#fpbctx=<payload>`; never raises."""
    result: Dict[str, Any] = {"gecko_id": ctx.gecko_id, "injected": False, "error": ""}
    deadline = time.monotonic() + max(uuid_wait, 1.0)
    ext_id = find_chromium_ext_id(context, user_data_dir, ctx, timeout=uuid_wait)
    if not ext_id:
        result["error"] = f"no chrome-extension ID for {ctx.gecko_id} after {uuid_wait:.0f}s (extension not loaded?)"
        return result
    result["chrome_id"] = ext_id
    page = None
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        page = context.new_page()
        target = ctx.url(ext_id, scheme="chrome-extension")
        while True:
            try:
                page.goto(target, wait_until="load", timeout=max(NAV_TIMEOUT_MS, 10_000))
                break
            except PlaywrightTimeout:
                break
            except Exception:
                if time.monotonic() + retry > deadline:
                    raise
                time.sleep(retry)
        result["injected"] = True
        if hold > 0:
            # Give the options page time to read the hash, erase it via
            # history.replaceState, persist to storage and notify the worker.
            hold_until = time.monotonic() + hold
            cleared_at: Optional[float] = None
            while time.monotonic() < hold_until:
                try:
                    cur_url = str(getattr(page, "url", "") or "")
                    if f"#{HASH_KEY}=" not in cur_url:
                        cleared_at = cleared_at or time.monotonic()
                        if time.monotonic() - cleared_at >= 0.5:
                            break
                except Exception:
                    break
                time.sleep(0.2)
    except Exception as exc:
        result["injected"] = False
        first_line = (str(exc).strip().splitlines() or [""])[0]
        result["error"] = redact(f"{type(exc).__name__}: {first_line}", ctx.secrets())[:300]
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass
    return result
