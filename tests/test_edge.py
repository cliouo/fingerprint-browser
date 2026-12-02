"""Tests for Microsoft Edge (`--engine edge`) profiles, Chromium extctx injection, and `delete --json`."""

import base64
import contextlib
import json
from types import SimpleNamespace

import pytest

from fpb import cli, doctor, extctx, launcher
from fpb.extensions import chrome_id, inspect_extension
from fpb.store import DEFAULT_EDGE_LOCALE, DEFAULT_EDGE_TIMEZONE, Profile, Store

SAMPLE_KEY_DER = b"\x30\x81\x9f\x30\x0d\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x01\x01"
SAMPLE_KEY_B64 = base64.b64encode(SAMPLE_KEY_DER).decode("ascii")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FPB_HOME", str(tmp_path / "fpbhome"))
    return tmp_path / "fpbhome"


@pytest.fixture
def chrome_ext(tmp_path):
    d = tmp_path / "chrome_ext"
    d.mkdir()
    (d / "manifest.json").write_text(json.dumps({
        "manifest_version": 3,
        "name": "Demo Edge Extension",
        "version": "1.2.3",
        "key": SAMPLE_KEY_B64,
        "options_page": "src/options/options.html",
        "browser_specific_settings": {"gecko": {"id": "demo-ext@example.com"}},
    }))
    return d


@pytest.fixture
def chromium_only_ext(tmp_path):
    d = tmp_path / "chromium_only_ext"
    d.mkdir()
    (d / "manifest.json").write_text(json.dumps({
        "manifest_version": 3,
        "name": "No Gecko Extension",
        "version": "0.1.0",
        "options_ui": {"page": "options.html"},
    }))
    return d


def run_json(capsys, *argv):
    code = cli.main(list(argv))
    cap = capsys.readouterr()
    assert cap.out.count("\n") == 1 and cap.out.endswith("\n"), cap.out
    return code, json.loads(cap.out), cap.err


def test_chrome_id_derivation(chrome_ext, chromium_only_ext):
    info = inspect_extension(str(chrome_ext))
    assert info.chrome_id is not None
    assert len(info.chrome_id) == 32
    assert set(info.chrome_id) <= set("abcdefghijklmnop")
    assert info.chrome_id == chrome_id({"key": SAMPLE_KEY_B64})
    assert inspect_extension(str(chromium_only_ext)).chrome_id is None
    assert chrome_id({"key": "not-valid-base64!!!"}) is None


def test_new_edge_profile_needs_no_camoufox_and_defaults(home, chrome_ext, chromium_only_ext, capsys, monkeypatch):
    def fail_identity(*_a, **_k):
        raise AssertionError("Edge profile creation must not touch Camoufox identity")

    monkeypatch.setattr(cli, "_identity_for_new", fail_identity)
    code, data, _ = run_json(
        capsys,
        "new", "edge-1",
        "--engine", "edge",
        "--proxy", "http://127.0.0.1:13101",
        "--bypass", "127.0.0.1,localhost",
        "--extension", str(chromium_only_ext),
        "--extension", str(chrome_ext),
        "--json",
    )
    assert code == 0, data
    view = data["profile"]
    assert view["engine"] == "edge"
    assert view["proxy"] == "http://127.0.0.1:13101"
    assert view["proxy_user"] == ""
    assert view["timezone"] == DEFAULT_EDGE_TIMEZONE
    assert view["locale"] == DEFAULT_EDGE_LOCALE
    assert view["identity_digest"] == ""
    assert len(view["extensions"]) == 2
    assert view["extensions"][1]["chrome_id"] == chrome_id({"key": SAMPLE_KEY_B64})

    # Custom timezone / locale
    code, data2, _ = run_json(
        capsys,
        "new", "edge-ny",
        "--engine", "edge",
        "--timezone", "America/New_York",
        "--locale", "en-GB",
        "--json",
    )
    assert code == 0 and data2["profile"]["timezone"] == "America/New_York" and data2["profile"]["locale"] == "en-GB"


def test_edge_rejects_proxy_auth_everywhere(home, capsys):
    secret = "TopS3cretPass"
    code, data, err = run_json(
        capsys,
        "new", "edge-auth",
        "--engine", "edge",
        "--proxy", f"http://user:{secret}@127.0.0.1:11080",
        "--json",
    )
    assert code == 1 and data["error"]["code"] == "invalid_proxy"
    assert secret not in json.dumps(data) + err
    assert not Store().exists("edge-auth")

    # Create without auth, then attempt set-proxy with auth
    code, _, _ = run_json(capsys, "new", "edge-ok", "--engine", "edge", "--proxy", "http://127.0.0.1:13101", "--json")
    assert code == 0
    code, data, err = run_json(capsys, "set-proxy", "edge-ok", f"http://user:{secret}@127.0.0.1:11080", "--json")
    assert code == 1 and data["error"]["code"] == "invalid_proxy"
    assert secret not in json.dumps(data) + err

    # Direct launch_kwargs guard (if profile.json was edited manually)
    store = Store()
    p = store.load("edge-ok")
    p.proxy = f"http://user:{secret}@127.0.0.1:11080"
    with pytest.raises(launcher.LaunchError) as exc:
        launcher.edge_launch_kwargs(store, p)
    assert exc.value.code == "invalid_proxy"


def test_edge_launch_kwargs(home, chrome_ext):
    store = Store()
    p = store.create(Profile(
        name="e1",
        created_at="",
        engine="edge",
        proxy="http://127.0.0.1:13101",
        bypass=["127.0.0.1", "localhost"],
        extensions=[str(chrome_ext.resolve())],
        timezone="America/Chicago",
        locale="en-US",
    ))
    kw = launcher.edge_launch_kwargs(store, p)
    assert kw["channel"] == "msedge"
    assert kw["headless"] is False
    assert kw["no_viewport"] is True
    assert kw["timezone_id"] == "America/Chicago"
    assert kw["locale"] == "en-US"
    assert kw["proxy"] == {"server": "http://127.0.0.1:13101", "bypass": "127.0.0.1,localhost"}
    assert kw["ignore_default_args"] == ["--disable-extensions"]
    ext_str = str(chrome_ext.resolve())
    assert kw["args"] == [f"--disable-extensions-except={ext_str}", f"--load-extension={ext_str}"]


def test_delete_json_and_confirmation(home, capsys):
    code, _, _ = run_json(capsys, "new", "ep", "--engine", "edge", "--json")
    assert code == 0

    code, data, _ = run_json(capsys, "delete", "ep", "--json")
    assert code == 1 and data["error"]["code"] == "confirmation_required"
    assert Store().exists("ep")

    code, data, _ = run_json(capsys, "delete", "ep", "--yes", "--json")
    assert code == 0 and data == {"ok": True, "name": "ep", "deleted": True}
    assert not Store().exists("ep")


def test_legacy_profile_json_defaults_to_camoufox(home):
    store = Store()
    store.ensure()
    d = store.dir("legacy")
    d.mkdir(parents=True)
    (d / "user_data").mkdir()
    (d / "profile.json").write_text(json.dumps({"name": "legacy", "created_at": "2026-01-01T00:00:00+0000"}))
    p = store.load("legacy")
    assert p.engine == "camoufox"


def test_extctx_prepare_matches_gecko_or_chrome_id(home, chrome_ext, tmp_path):
    ctx_file = tmp_path / "ctx.json"
    ctx_file.write_text(json.dumps({"v": 1, "token": "secret"}))
    p = Profile(name="e1", created_at="", engine="edge", extensions=[str(chrome_ext.resolve())])

    by_gecko = extctx.prepare(p, "demo-ext@example.com", str(ctx_file))
    expected_cid = chrome_id({"key": SAMPLE_KEY_B64})
    assert by_gecko.chrome_id == expected_cid
    assert by_gecko.extension_path == str(chrome_ext.resolve())

    by_chrome = extctx.prepare(p, expected_cid, str(ctx_file))
    assert by_chrome.gecko_id == expected_cid
    assert by_chrome.chrome_id == expected_cid


def test_inject_chromium_via_service_worker_and_prefs(tmp_path):
    class FakePage:
        def __init__(self, clear_hash=True, error=None):
            self.url = ""
            self.urls = []
            self.closed = False
            self._clear_hash = clear_hash
            self._error = error

        def goto(self, url, **kwargs):
            self.urls.append((url, kwargs))
            if self._error:
                raise self._error
            self.url = url.split("#", 1)[0] if self._clear_hash else url

        def close(self):
            self.closed = True

    class FakeContext:
        def __init__(self, page, sw_urls=()):
            self._page = page
            self.service_workers = [SimpleNamespace(url=u) for u in sw_urls]

        def new_page(self):
            return self._page

    cid = chrome_id({"key": SAMPLE_KEY_B64})
    ctx = extctx.ExtContext(
        gecko_id="demo-ext@example.com",
        options_page="src/options/options.html",
        payload="c2VjcmV0LXBheWxvYWQ",
        extension_path=str(tmp_path / "ext"),
        chrome_id=cid,
    )

    page = FakePage()
    out = extctx.inject_chromium(
        FakeContext(page, sw_urls=[f"chrome-extension://{cid}/sw.js"]),
        tmp_path,
        ctx,
        uuid_wait=0.5,
        hold=0.6,
    )
    assert out == {"gecko_id": "demo-ext@example.com", "chrome_id": cid, "injected": True, "error": ""}
    assert page.urls[0][0] == f"chrome-extension://{cid}/src/options/options.html#fpbctx={ctx.payload}"
    assert page.closed

    # Fallback: resolve via Default/Preferences by path when no chrome_id / no service worker
    ext_dir = tmp_path / "unkeyed-ext"
    ext_dir.mkdir()
    prefs_dir = tmp_path / "ud" / "Default"
    prefs_dir.mkdir(parents=True)
    prefs_cid = "a" * 32
    (prefs_dir / "Preferences").write_text(json.dumps({
        "extensions": {"settings": {prefs_cid: {"path": str(ext_dir.resolve())}}}
    }))
    ctx2 = extctx.ExtContext(
        gecko_id="unkeyed@example.com",
        options_page="options.html",
        payload="c2VjcmV0LXBheWxvYWQ",
        extension_path=str(ext_dir.resolve()),
        chrome_id=None,
    )
    page2 = FakePage()
    out2 = extctx.inject_chromium(FakeContext(page2), tmp_path / "ud", ctx2, uuid_wait=0, hold=0)
    assert out2["injected"] is True and out2["chrome_id"] == prefs_cid
    assert page2.urls[0][0].startswith(f"chrome-extension://{prefs_cid}/options.html#fpbctx=")

    # Error never leaks payload
    page3 = FakePage(error=RuntimeError(f"boom {ctx.payload}"))
    out3 = extctx.inject_chromium(
        FakeContext(page3, sw_urls=[f"chrome-extension://{cid}/sw.js"]),
        tmp_path,
        ctx,
        uuid_wait=0,
        hold=0,
        retry=10,
    )
    assert out3["injected"] is False and ctx.payload not in out3["error"] and page3.closed


def test_run_open_edge_uses_chromium_persistent_context(home, chrome_ext, tmp_path, monkeypatch):
    import playwright.sync_api

    store = Store()
    p = store.create(Profile(
        name="e-open",
        created_at="",
        engine="edge",
        proxy="http://127.0.0.1:13101",
        extensions=[str(chrome_ext.resolve())],
        timezone="America/Los_Angeles",
        locale="en-US",
    ))
    captured = {}

    class FakeBrowserCtx:
        pages = [SimpleNamespace(goto=lambda *a, **k: None)]
        service_workers = []

        def on(self, *_):
            pass

        def close(self):
            captured["closed"] = True

    class FakeChromium:
        def launch_persistent_context(self, user_data_dir, **kwargs):
            captured["user_data_dir"] = user_data_dir
            captured["kwargs"] = kwargs
            return FakeBrowserCtx()

    fake_pw = SimpleNamespace(chromium=FakeChromium())
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: contextlib.nullcontext(fake_pw))
    monkeypatch.setattr(
        extctx,
        "inject_chromium",
        lambda context, ud, ctx: {"gecko_id": ctx.gecko_id, "chrome_id": "b" * 32, "injected": True, "error": ""},
    )

    ctx_file = tmp_path / "c.json"
    ctx_file.write_text('{"v": 1}')
    ec = extctx.prepare(p, "demo-ext@example.com", str(ctx_file))
    launcher.run_open(
        store,
        p,
        ext_context=ec,
        keep_open=False,
        on_ready=lambda c: captured.__setitem__("run_when_ready", store.read_run("e-open")),
    )
    assert captured["user_data_dir"] == str(store.user_data_dir("e-open"))
    assert captured["kwargs"]["channel"] == "msedge"
    assert captured["kwargs"]["proxy"] == {"server": "http://127.0.0.1:13101"}
    assert captured["run_when_ready"]["ready"] is True
    assert captured["run_when_ready"]["ext_context"]["injected"] is True
    assert captured["closed"] is True
    assert store.read_run("e-open") is None


def test_open_edge_missing_binary_reports_browser_missing(home, capsys, monkeypatch):
    code, _, _ = run_json(capsys, "new", "e-miss", "--engine", "edge", "--json")
    assert code == 0
    monkeypatch.setattr(doctor, "find_edge", lambda: None)
    code, data, _ = run_json(capsys, "open", "e-miss", "--detach", "--json")
    assert code == 1 and data["error"]["code"] == "browser_missing"
