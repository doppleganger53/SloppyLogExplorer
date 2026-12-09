"""Exercise the shared imagery loader in Chromium with a disposable database and provider."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from collections import Counter
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch


def test_imagery_retry_and_persistent_cache(tmp_path: Path) -> None:
    # Use a fresh QApplication: the suite's offscreen widgets do not initialize
    # WebEngine and its profile must close before temporary storage is removed.
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "protocol", str(tmp_path)],
        check=True,
        timeout=90,
        env={**os.environ, "APPDATA": str(tmp_path)},
    )


def test_imagery_maplibre_cache_first_and_inplace_refresh(tmp_path: Path) -> None:
    env = {**os.environ, "APPDATA": str(tmp_path)}
    if sys.platform == "win32" and env.get("QT_QPA_PLATFORM") == "offscreen":
        # Windows CI has no hardware WebGL2. Use the D3D11 software adapter
        # for the test's real MapLibre rendering and Qt's software compositor.
        env.setdefault(
            "QTWEBENGINE_CHROMIUM_FLAGS",
            "--use-gl=angle --use-angle=d3d11-warp --ignore-gpu-blocklist --disable-gpu-compositing",
        )
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "maplibre", str(tmp_path)],
        check=True,
        timeout=120,
        env=env,
    )
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "maplibre-restart", str(tmp_path)],
        check=True,
        timeout=60,
        env=env,
    )


def _make_png(r: int, g: int, b: int, a: int = 255, size: int = 2) -> bytes:
    from PyQt6.QtCore import QByteArray, QBuffer, QIODevice
    from PyQt6.QtGui import QColor, QImage

    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(QColor(r, g, b, a))
    raw = QByteArray()
    buf = QBuffer(raw)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buf, "PNG")
    return bytes(raw)


def _make_padded_png(r: int, g: int, b: int, pad_bytes: int = 0) -> bytes:
    # Append a valid PNG tEXt-style trailing comment chunk? Simpler: trailing bytes
    # after IEND are ignored by Chromium's PNG decoder, letting us vary exact
    # encoded payload byte sizes cleanly.
    return _make_png(r, g, b, 255, 4) + (b"\x00" * pad_bytes)


def run_protocol_checks(root: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from PyQt6.QtCore import QUrl
    from PyQt6.QtWidgets import QApplication
    from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
    from sloppy_log_explorer.imagery_tiles import IMAGERY_TILE_JAVASCRIPT
    from tools.validate_gps_map_runtime import _run_event_loop, _run_js

    app = QApplication(sys.argv)
    profile = QWebEngineProfile("tile-test", app)
    profile.setPersistentStoragePath(str(root / "storage"))
    profile.setCachePath(str(root / "http-cache"))
    profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.NoCache)
    page = QWebEnginePage(profile)
    page.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)

    purple = _make_png(90, 40, 180, 120, 2)
    green = _make_png(30, 200, 60, 255, 2)
    magenta = _make_png(220, 30, 190, 255, 2)

    counts: Counter[str] = Counter()
    conditional_counts: Counter[str] = Counter()
    failing: set[str] = set()
    rate_limits = {
        "/limited-no-header": None,
        "/hidden-rate-limit": "30",
        "/limited-long-wait": "30",
        "/limited-retry": "0",
    }
    tile_config: dict[str, dict[str, object]] = {}
    gate_lock = threading.Lock()
    path_gates: dict[str, threading.Event] = {}

    class TileServer(BaseHTTPRequestHandler):
        def do_OPTIONS(self) -> None:
            path = self.path
            if path == "/cors-reject-validator":
                self.send_response_only(403)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                return
            self.send_response_only(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "If-None-Match, If-Modified-Since")
            self.end_headers()

        def do_GET(self) -> None:
            path = self.path
            with gate_lock:
                gate = path_gates.get(path)
            if gate is not None:
                gate.wait(timeout=10)

            counts[path] += 1
            if self.headers.get("If-None-Match") or self.headers.get("If-Modified-Since"):
                conditional_counts[path] += 1

            cfg = tile_config.get(path, {})
            status = int(cfg.get("status", 200))
            if path in failing or (path == "/flaky" and counts[path] == 1):
                status = 503
            if path == "/missing":
                status = 404
            if path in rate_limits and counts[path] == 1:
                status = 429

            if_none_match = self.headers.get("If-None-Match")
            expected_etag = cfg.get("etag")
            if status == 200 and expected_etag and if_none_match == expected_etag and not cfg.get("ignore_304"):
                self.send_response_only(304)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Expose-Headers", "Date, Age, ETag, Cache-Control, X-Imagery-Acquisition-Date")
                self.send_header("Date", self.date_time_string(time.time()))
                self.send_header("ETag", str(expected_etag))
                headers = cfg.get("headers304", {"Cache-Control": cfg.get("control", "max-age=0")})
                for name, value in headers.items():
                    self.send_header(name, str(value))
                self.end_headers()
                return

            invalid = (path == "/invalid" and counts[path] == 1) or bool(cfg.get("invalid"))
            body = b"{}" if invalid else bytes(cfg.get("body", purple))
            self.send_response_only(status)
            date = float(cfg.get("date", time.time()))
            hidden_timing = path.startswith("/hidden")
            age = int(cfg.get("age", 3599 if hidden_timing else 0))
            if path == "/aged":
                date -= 900
                age = 1000
            self.send_header("Date", self.date_time_string(date))
            self.send_header("Age", str(age))
            self.send_header("Access-Control-Allow-Origin", "*")
            exposed = [
                "Date",
                "Age",
                "Retry-After",
                "ETag",
                "Last-Modified",
                "Vary",
                "X-Imagery-Acquisition-Date",
                "Layer-Time-Actual",
            ]
            if not hidden_timing:
                self.send_header("Access-Control-Expose-Headers", ", ".join(exposed))
            if status == 429:
                retry_after = cfg.get("retry_after", rate_limits.get(path))
                if retry_after is not None:
                    self.send_header("Retry-After", str(retry_after))
            if expected_etag:
                self.send_header("ETag", str(expected_etag))
            if cfg.get("last_modified"):
                self.send_header("Last-Modified", str(cfg["last_modified"]))
            if cfg.get("acq_date"):
                self.send_header("X-Imagery-Acquisition-Date", str(cfg["acq_date"]))
            if cfg.get("layer_time"):
                self.send_header("Layer-Time-Actual", str(cfg["layer_time"]))
            if cfg.get("vary"):
                self.send_header("Vary", str(cfg["vary"]))
            if cfg.get("pragma"):
                self.send_header("Pragma", str(cfg["pragma"]))
            self.send_header("Content-Type", "application/json" if invalid else "image/png")
            control = str(
                cfg.get(
                    "control",
                    {
                        "/old": "max-age=0",
                        "/strict": "max-age=0, must-revalidate",
                        "/private": "no-store",
                        "/hidden-strict": "max-age=3600, must-revalidate",
                        "/hidden-stale": "max-age=3600, stale-if-error=1",
                        "/no-cache": "no-cache",
                        "/swr-zero": "max-age=0, stale-while-revalidate=0",
                        "/sie-only": "max-age=0, stale-if-error=3600",
                    }.get(path, "max-age=3600"),
                )
            )
            if control:
                self.send_header("Cache-Control", control if status == 200 else "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), TileServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    def make_doc(options_js: str = "{}") -> str:
        return (
            """<script>
            const basemapConfig = {sources: {
              "usgs-naip-raster-source": {tiles: ["https://test/naip"]},
              "nasa-gibs-raster-source": {tiles: ["https://test/gibs"]}
            }};
            const maplibregl = {addProtocol(name, handler) { window.loadTile = handler; }};
            function tileColor(result) {
              const ctx = new OffscreenCanvas(2, 2).getContext("2d");
              ctx.drawImage(result.data, 0, 0);
              result.data.close();
              return Array.from(ctx.getImageData(0, 0, 1, 1).data).join(",");
            }
            window.__sloppyImageryOptions = """
            + options_js
            + """;
        """
            + IMAGERY_TILE_JAVASCRIPT
            + """
            installImageryTileLoader();
        </script>"""
        )

    def open_map(target_page: QWebEnginePage, name: str, options_js: str = "{}") -> None:
        path = root / (name + ".html")
        path.write_text(make_doc(options_js), encoding="utf-8")
        target_page.setUrl(QUrl.fromLocalFile(str(path)))
        for _ in range(100):
            _run_event_loop(20)
            if _run_js(
                target_page,
                "typeof loadTile === 'function' && location.pathname.endsWith(" + json.dumps(name + ".html") + ")",
            ):
                return
        raise AssertionError("Imagery loader did not initialize")

    def eval_async(target_page: QWebEnginePage, expression: str):
        _run_js(
            target_page,
            "window.outcome = null; ("
            + expression
            + ").then(value => { window.outcome = value; }).catch(error => {"
            + " window.outcome = String(error); }); true;",
        )
        for _ in range(200):
            _run_event_loop(20)
            value = _run_js(target_page, "window.outcome")
            if value is not None:
                return value
        raise AssertionError("Tile operation did not settle")

    def load(target_page: QWebEnginePage, path: str, *, abort: bool = False, visible: bool = False) -> str:
        tile_path = "usgs-naip-raster-source/0/0/0/" if visible else ""
        url = json.dumps("sle-imagery://" + tile_path + base + path)
        abort_js = "setTimeout(() => ctrl.abort(), 100);" if abort else ""
        return eval_async(
            target_page,
            f"""
          (async () => {{
            const ctrl = new AbortController();
            {abort_js}
            try {{
              const result = await loadTile({{url:{url}}}, ctrl);
              window.loadedTileExpires = result.expires;
              return tileColor(result);
            }} catch (error) {{
              return error.name === "AbortError" ? "aborted" : "failed";
            }}
          }})()
        """,
        )

    def wait_idle(target_page: QWebEnginePage) -> None:
        assert eval_async(target_page, "(async () => { await window.__sloppyImageryLoader.whenIdle(); return true; })()") is True

    def track_visible_tile(target_page: QWebEnginePage, path: str) -> None:
        url = json.dumps("sle-imagery://usgs-naip-raster-source/0/0/0/" + base + path)
        _run_js(
            target_page,
            f"""window.map = {{refreshTiles() {{
              window.refreshedColor = loadTile({{url: {url}}}, new AbortController())
                .then(result => {{
                  window.refreshedTileExpires = result.expires;
                  return tileColor(result);
                }}, error => String(error));
            }}}}; true;""",
        )

    def refreshed_color(target_page: QWebEnginePage):
        return eval_async(
            target_page,
            "(async () => { while (!window.refreshedColor) await new Promise(r => setTimeout(r, 20)); "
            "return window.refreshedColor; })()",
        )

    def modify_cached_tile(path: str, update: str) -> None:
        assert eval_async(
            page,
            f"""new Promise(resolve => {{
              const open = indexedDB.open("sloppy-imagery-v1", 3);
              open.onsuccess = () => {{
                const db = open.result;
                const tx = db.transaction("tiles", "readwrite");
                const store = tx.objectStore("tiles");
                const read = store.get({json.dumps(base + path)});
                read.onsuccess = () => {{
                  const tile = read.result;
                  if (!tile) {{ resolve(false); return; }}
                  {update}
                  store.put(tile);
                }};
                tx.oncomplete = () => {{ db.close(); resolve(true); }};
              }};
            }})""",
        ) is True

    page2 = QWebEnginePage(profile)
    page2.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
    page_no_db = None

    try:
        open_map(page, "flight", "{recheckIntervalMs: 60000}")
        # Seed v1 database first to verify v1 -> v3 still clears broken v1 entries.
        assert (
            eval_async(
                page,
                """new Promise(resolve => {
                  const open = indexedDB.open("sloppy-imagery-v1", 1);
                  open.onupgradeneeded = () => {
                    const store = open.result.createObjectStore("tiles", {keyPath: "url"});
                    store.createIndex("saved", "saved");
                    store.put({url: "https://example.org/legacy", saved: 1, freshUntil: Date.now() + 3600000});
                  };
                  open.onsuccess = () => { open.result.close(); resolve(true); };
                })""",
            )
            is True
        )

        color = load(page, "/flaky")
        assert color.endswith(",120") and counts["/flaky"] == 2
        assert load(page, "/invalid") == color and counts["/invalid"] == 2
        for path in ("/limited-no-header", "/hidden-rate-limit", "/limited-long-wait"):
            assert load(page, path) == "failed" and counts[path] == 1
        assert load(page, "/limited-retry") == color and counts["/limited-retry"] == 2
        for path in (
            "/old",
            "/strict",
            "/private",
            "/aged",
            "/hidden",
            "/hidden-strict",
            "/hidden-stale",
            "/no-cache",
            "/swr-zero",
            "/sie-only",
        ):
            assert load(page, path) == color

        # Also test Vary: * and Pragma: no-cache policies.
        tile_config["/vary-star"] = {"vary": "*", "control": "max-age=3600"}
        tile_config["/pragma-nocache"] = {"pragma": "no-cache", "control": ""}
        assert load(page, "/vary-star") == color
        assert load(page, "/pragma-nocache") == color

        wait_idle(page)
        freshness = eval_async(
            page,
            """new Promise(resolve => {
              const open = indexedDB.open("sloppy-imagery-v1");
              open.onsuccess = () => {
                const records = open.result.transaction("tiles").objectStore("tiles").getAll();
                records.onsuccess = () => resolve(Object.fromEntries(records.result.map(
                  tile => [new URL(tile.url).pathname, tile.freshUntil ? (tile.freshUntil - tile.saved) / 1000 : 0]
                )));
              };
            })""",
        )
        assert 2597 < freshness["/aged"] <= 2600
        assert freshness["/hidden"] == 0
        assert "/legacy" not in freshness
        assert "/private" not in freshness
        assert "/vary-star" not in freshness

        # Reopen in second view with provider failing:
        # - Fresh hit (/aged) -> zero validation requests
        # - Stale cache-first hit within recheckIntervalMs (/old, /hidden) -> immediate display, zero requests
        # - Strict / prohibited stale policies -> foreground fetch -> fails when provider is failing
        open_map(page, "heat", "{recheckIntervalMs: 60000}")
        failing.update(
            (
                "/flaky",
                "/old",
                "/private",
                "/strict",
                "/abort",
                "/hidden",
                "/hidden-strict",
                "/hidden-stale",
                "/no-cache",
                "/swr-zero",
                "/pragma-nocache",
            )
        )
        assert load(page, "/flaky") == color and counts["/flaky"] == 2
        assert load(page, "/aged") == color and counts["/aged"] == 1
        assert load(page, "/old") == color and counts["/old"] == 1
        assert load(page, "/hidden") == color and counts["/hidden"] == 1
        # /sie-only has stale-if-error=3600 without stale-while-revalidate: must try
        # validation before normal display, and on 503 failure falls back to cached!
        failing.add("/sie-only")
        assert load(page, "/sie-only") == color and counts["/sie-only"] == 2
        for path in ("/private", "/strict", "/hidden-strict", "/hidden-stale", "/no-cache", "/swr-zero", "/pragma-nocache"):
            assert load(page, path) == "failed" and counts[path] == 4
        assert load(page, "/missing") == "failed" and counts["/missing"] == 1
        assert load(page, "/abort", abort=True) == "aborted" and counts["/abort"] == 1

        # Background revalidation when due (recheckIntervalMs: 0):
        # 1) Concurrent requests across two views -> single validation in flight
        failing.clear()
        tile_config["/dedup"] = {"body": green, "control": "max-age=0", "etag": '"v1"'}
        open_map(page, "dedup-a", "{recheckIntervalMs: 0}")
        open_map(page2, "dedup-b", "{recheckIntervalMs: 0}")
        green_color = load(page, "/dedup")
        assert green_color == "30,200,60,255"
        wait_idle(page)
        assert counts["/dedup"] == 1

        gate = threading.Event()
        with gate_lock:
            path_gates["/dedup"] = gate
        tile_config["/dedup"] = {"body": magenta, "control": "max-age=0", "etag": '"v2"'}
        # Both views load due tile cache-first -> both get green immediately,
        # and only ONE background validation runs across both pages!
        assert load(page, "/dedup") == green_color
        assert load(page2, "/dedup") == green_color
        _run_event_loop(60)
        gate.set()
        wait_idle(page)
        wait_idle(page2)
        with gate_lock:
            path_gates.pop("/dedup", None)
        assert counts["/dedup"] == 2
        assert load(page, "/dedup") == "220,30,190,255"

        # 2) 304 Not Modified and CORS preflight validator fallback
        tile_config["/cond-304"] = {"body": green, "control": "max-age=0", "etag": '"e1"'}
        assert load(page, "/cond-304") == green_color
        wait_idle(page)
        assert load(page, "/cond-304") == green_color
        wait_idle(page)
        assert counts["/cond-304"] == 2 and conditional_counts["/cond-304"] == 1

        tile_config["/cors-reject-validator"] = {"body": green, "control": "max-age=0", "etag": '"e-cors"'}
        assert load(page, "/cors-reject-validator") == green_color
        wait_idle(page)
        tile_config["/cors-reject-validator"] = {"body": magenta, "control": "max-age=0", "etag": '"e-cors-2"'}
        assert load(page, "/cors-reject-validator") == green_color
        wait_idle(page)
        # Should have fallen back cleanly to simple GET after preflight rejection
        assert counts["/cors-reject-validator"] == 2
        assert load(page, "/cors-reject-validator") == "220,30,190,255"

        # 3) Capture date comparison independent of HTTP Date / Last-Modified
        tile_config["/capdate"] = {
            "body": green,
            "control": "max-age=0",
            "acq_date": "2025-05-01",
            "date": time.time(),
            "last_modified": "Thu, 01 May 2025 00:00:00 GMT",
        }
        assert load(page, "/capdate") == green_color
        wait_idle(page)
        # Identical undated bytes keep the known acquisition date for later comparisons.
        tile_config["/capdate"] = {"body": green, "control": "max-age=0"}
        assert load(page, "/capdate") == green_color
        wait_idle(page)
        # Older acquisition date with NEWER HTTP Date/Last-Modified must be rejected!
        tile_config["/capdate"] = {
            "body": magenta,
            "control": "max-age=0",
            "acq_date": "2024-02-01",
            "date": time.time() + 1000,
            "last_modified": "Sat, 01 Aug 2026 00:00:00 GMT",
        }
        assert load(page, "/capdate") == green_color
        wait_idle(page)
        assert load(page, "/capdate") == green_color  # Kept newer 2025-05-01 capture
        wait_idle(page)

        # Newer acquisition date (via Layer-Time-Actual) replaces cached tile
        tile_config["/capdate"] = {
            "body": magenta,
            "control": "max-age=0",
            "layer_time": "2026-01-15",
            "date": time.time() - 5000,
        }
        assert load(page, "/capdate") == green_color
        wait_idle(page)
        assert load(page, "/capdate") == "220,30,190,255"
        wait_idle(page)

        # Missing capture dates on changed response -> accepted
        tile_config["/capdate"] = {"body": green, "control": "max-age=0"}
        assert load(page, "/capdate") == "220,30,190,255"
        wait_idle(page)
        assert load(page, "/capdate") == green_color

        # 4) Background failures (503, 429, invalid JSON) leave cached tile intact
        tile_config["/bg-err"] = {"body": green, "control": "max-age=0"}
        assert load(page, "/bg-err") == green_color
        wait_idle(page)
        for idx, bad_cfg in enumerate((
            {"status": 503},
            {"status": 429, "retry_after": "20"},
            {"status": 200, "invalid": True, "control": "max-age=0"},
        )):
            tile_config["/bg-err"] = bad_cfg
            # Clear backoff by opening fresh page instance for each failure mode check
            open_map(page, f"bg-err-page-{idx}", "{recheckIntervalMs: 0}")
            assert load(page, "/bg-err") == green_color
            wait_idle(page)
            assert load(page, "/bg-err") == green_color

        # 5) Legacy v2 -> v3 upgrade preserves eligible entries and treats expired
        # legacy entries conservatively until refreshed
        assert (
            eval_async(
                page,
                f"""new Promise(resolve => {{
                  const req = indexedDB.open("legacy-v2-db", 2);
                  req.onupgradeneeded = () => {{
                    const s = req.result.createObjectStore("tiles", {{keyPath: "url"}});
                    s.createIndex("saved", "saved");
                  }};
                  req.onsuccess = () => {{
                    const db = req.result;
                    const tx = db.transaction("tiles", "readwrite");
                    const s = tx.objectStore("tiles");
                    const now = Date.now();
                    const blob = new Blob([new Uint8Array({list(green)})], {{type: "image/png"}});
                    s.put({{url: {json.dumps(base + "/leg-stale-ok")}, blob, saved: now - 10000, freshUntil: 0, staleUntil: now + 60000}});
                    s.put({{url: {json.dumps(base + "/leg-expired")}, blob, saved: now - 900000000, freshUntil: 0, staleUntil: now - 1000}});
                    tx.oncomplete = () => {{ db.close(); resolve(true); }};
                  }};
                }})""",
            )
            is True
        )
        open_map(page, "legacy-v2", "{dbName: 'legacy-v2-db', recheckIntervalMs: 60000}")
        failing.add("/leg-stale-ok")
        failing.add("/leg-expired")
        assert load(page, "/leg-stale-ok") == green_color
        assert load(page, "/leg-expired") == "failed"
        failing.clear()

        # 1b) no-cache with ETag + 304 Not Modified succeeds in foreground
        open_map(page, "foreground-validation", "{recheckIntervalMs: 60000}")
        tile_config["/tile-expiry"] = {"body": green, "control": "max-age=3600"}
        assert load(page, "/tile-expiry") == green_color
        wait_idle(page)
        assert _run_js(page, "Date.parse(window.loadedTileExpires) > Date.now() + 3_500_000") is True
        modify_cached_tile("/tile-expiry", "tile.freshUntil = Date.now() - 1000;")
        assert load(page, "/tile-expiry") == green_color
        assert _run_js(page, "Date.parse(window.loadedTileExpires) - Date.now()") in range(50_000, 60_001)
        assert counts["/tile-expiry"] == 1

        tile_config["/nocache-304"] = {"body": green, "control": "no-cache", "etag": '"nc-1"'}
        assert load(page, "/nocache-304") == green_color
        wait_idle(page)
        assert load(page, "/nocache-304") == green_color
        assert _run_js(page, "Date.parse(window.loadedTileExpires)") == 0
        assert counts["/nocache-304"] == 2 and conditional_counts["/nocache-304"] == 1
        failing.add("/nocache-304")
        assert load(page, "/nocache-304") == "failed"
        failing.clear()

        # A partial 304 cannot remove stored restrictions, even for an old row
        # that predates storage of the raw policy headers.
        for path, old_row in (("/partial-304", False), ("/partial-304-old-row", True)):
            tile_config[path] = {"body": green, "control": "no-cache, must-revalidate", "etag": '"partial"'}
            assert load(page, path) == green_color
            wait_idle(page)
            if old_row:
                modify_cached_tile(path, "delete tile.policyHeaders;")
            tile_config[path]["headers304"] = {"Expires": formatdate(time.time() + 3600, usegmt=True)}
            assert load(page, path) == green_color
            wait_idle(page)
            assert _run_js(page, "Date.parse(window.loadedTileExpires)") == 0
            tile_config[path] = {"body": magenta, "control": "max-age=3600", "etag": '"partial-new"'}
            assert load(page, path) == "220,30,190,255"
            assert counts[path] == 3

        # An intact validator can still point at a locally corrupt cached body.
        tile_config["/corrupt-304"] = {
            "body": green, "control": "no-cache", "etag": '"corrupt"', "acq_date": "2025-05-01"
        }
        assert load(page, "/corrupt-304") == green_color
        wait_idle(page)
        corrupt_blob = 'tile.blob = new Blob([new Uint8Array(tile.size)], {type: "image/png"});'
        modify_cached_tile("/corrupt-304", corrupt_blob)
        assert load(page, "/corrupt-304") == green_color
        assert counts["/corrupt-304"] == 3 and conditional_counts["/corrupt-304"] == 1
        wait_idle(page)
        modify_cached_tile("/corrupt-304", corrupt_blob)
        # A corrupt newer entry cannot replace a usable downloaded bitmap.
        tile_config["/corrupt-304"] = {
            "body": magenta, "control": "no-cache", "etag": '"older"', "acq_date": "2024-05-01"
        }
        assert load(page, "/corrupt-304") == "220,30,190,255"

        # 6) Byte budget, mixed sizes, LRU access, replacement, removal, and multi-doc writes
        small_a = _make_padded_png(10, 20, 30, 1000)
        small_b = _make_padded_png(40, 50, 60, 1000)
        small_c = _make_padded_png(70, 80, 90, 1000)
        large_d = _make_padded_png(100, 110, 120, 1800)
        budget = len(small_a) + len(small_b) + len(small_c) + 100
        assert len(small_a) + len(large_d) <= budget
        assert len(small_a) + len(small_b) + len(large_d) > budget
        opts = json.dumps({"dbName": "budget-db", "maxCacheBytes": budget, "recheckIntervalMs": 60000})
        open_map(page, "budget-a", opts)
        open_map(page2, "budget-b", opts)
        tile_config["/sz-a"] = {"body": small_a, "control": "max-age=0"}
        tile_config["/sz-b"] = {"body": small_b, "control": "max-age=0"}
        tile_config["/sz-c"] = {"body": small_c, "control": "max-age=0"}
        tile_config["/sz-d"] = {"body": large_d, "control": "max-age=0"}

        assert load(page, "/sz-a") == "10,20,30,255"
        assert load(page, "/sz-b") == "40,50,60,255"
        assert load(page2, "/sz-c") == "70,80,90,255"
        wait_idle(page)
        wait_idle(page2)
        # Touch /sz-a so /sz-b and /sz-c become the two oldest LRU entries
        assert load(page, "/sz-a") == "10,20,30,255"
        wait_idle(page)
        # Insert /sz-d from page2: must evict BOTH /sz-b and /sz-c, keeping /sz-a and /sz-d!
        assert load(page2, "/sz-d") == "100,110,120,255"
        wait_idle(page2)
        stats = eval_async(page, "window.__sloppyImageryLoader.stats()")
        assert stats["totalBytes"] <= budget and stats["entryCount"] == 2
        keys = eval_async(
            page,
            """new Promise(resolve => {
              const r = indexedDB.open("budget-db");
              r.onsuccess = () => {
                const k = r.result.transaction("tiles").objectStore("tiles").getAllKeys();
                k.onsuccess = () => resolve(k.result.map(u => new URL(u).pathname).sort());
              };
            })""",
        )
        assert keys == ["/sz-a", "/sz-d"]

        # Replacement via due revalidation updates byte accounting accurately
        open_map(page, "budget-replace", json.dumps({"dbName": "budget-db", "maxCacheBytes": budget, "recheckIntervalMs": 0}))
        replaced_a = _make_padded_png(15, 25, 35, 600)
        tile_config["/sz-a"] = {"body": replaced_a, "control": "max-age=0"}
        assert load(page, "/sz-a") == "10,20,30,255"
        wait_idle(page)
        assert load(page, "/sz-a") == "15,25,35,255"
        wait_idle(page)
        rep_stats = eval_async(page, "window.__sloppyImageryLoader.stats()")
        assert rep_stats["totalBytes"] == len(replaced_a) + len(large_d)

        # Removal (404) frees bytes accurately
        tile_config["/sz-a"] = {"status": 404}
        open_map(page, "budget-remove", json.dumps({"dbName": "budget-db", "maxCacheBytes": budget, "recheckIntervalMs": 0}))
        assert load(page, "/sz-a") == "15,25,35,255"
        wait_idle(page)
        rem_stats = eval_async(page, "window.__sloppyImageryLoader.stats()")
        assert rem_stats["totalBytes"] == len(large_d) and rem_stats["entryCount"] == 1

        # Concurrent writes from both pages stay within budget
        for i in range(4):
            tile_config[f"/mix-{i}"] = {"body": _make_padded_png(i, 10, 20, 900 + i * 100), "control": "max-age=3600"}
        assert load(page, "/mix-0") == "0,10,20,255"
        assert load(page2, "/mix-1") == "1,10,20,255"
        assert load(page, "/mix-2") == "2,10,20,255"
        assert load(page2, "/mix-3") == "3,10,20,255"
        wait_idle(page)
        wait_idle(page2)
        stats2 = eval_async(page, "window.__sloppyImageryLoader.stats()")
        assert stats2["totalBytes"] <= budget

        # 6b) Aborted zoom decode preserves cached entry in IndexedDB
        tile_config["/abort-cached"] = {"body": green, "control": "max-age=3600"}
        open_map(page, "abort-cached", "{recheckIntervalMs: 60000}")
        assert load(page, "/abort-cached") == green_color
        wait_idle(page)
        failing.add("/abort-cached")
        aborted_outcome = eval_async(
            page,
            f"""(async () => {{
              const ctrl = new AbortController();
              const orig = window.createImageBitmap;
              window.createImageBitmap = async (...args) => {{
                const bmp = await orig.apply(window, args);
                ctrl.abort();
                return bmp;
              }};
              try {{
                await loadTile({{url: {json.dumps("sle-imagery://" + base + "/abort-cached")}}}, ctrl);
                return "unexpected";
              }} catch (error) {{
                return error.name === "AbortError" ? "aborted" : "other:" + error.name;
              }} finally {{
                window.createImageBitmap = orig;
              }}
            }})()""",
        )
        assert aborted_outcome == "aborted"
        wait_idle(page)
        assert load(page, "/abort-cached") == green_color
        failing.clear()

        # 6c) Keep the request pending until Chromium's actual timeout fires.
        # A timed server response can race the timer on a busy CI runner.
        open_map(page, "timeout-once", "{fetchTimeoutMs: 150}")
        slow_tile_url = json.dumps("sle-imagery://" + base + "/slow-timeout")
        timeout_outcome = eval_async(
            page,
            f"""(async () => {{
              const originalFetch = window.fetch;
              let attempts = 0;
              window.fetch = (_url, {{signal}}) => {{
                attempts += 1;
                return new Promise((_, reject) => {{
                  if (signal.aborted) reject(signal.reason);
                  else signal.addEventListener("abort", () => reject(signal.reason), {{once: true}});
                }});
              }};
              try {{
                const result = await loadTile({{url: {slow_tile_url}}}, new AbortController());
                result.data.close();
                return {{error: null, attempts}};
              }} catch (error) {{
                return {{error: error.name, attempts}};
              }} finally {{
                window.fetch = originalFetch;
              }}
            }})()""",
        )
        assert timeout_outcome == {"error": "TimeoutError", "attempts": 1}

        # 7) Unavailable storage (indexedDB throws) still loads tiles from network
        page_no_db = QWebEnginePage(profile)
        page_no_db.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        no_db_html = make_doc().replace(
            "<script>",
            """<script>Object.defineProperty(window, "indexedDB", {
              get() { throw new DOMException("blocked", "SecurityError"); }
            });""",
            1,
        )
        no_db_path = root / "no-db.html"
        no_db_path.write_text(no_db_html, encoding="utf-8")
        page_no_db.setUrl(QUrl.fromLocalFile(str(no_db_path)))
        for _ in range(100):
            _run_event_loop(20)
            if _run_js(page_no_db, "typeof loadTile === 'function'"):
                break
        assert load(page_no_db, "/sz-d") == "100,110,120,255"

        for path, control in (
            ("/write-failure", "max-age=0"),
            ("/no-store-update", "no-store"),
            ("/no-cache-update", "no-cache"),
            ("/stale-update", "max-age=0, stale-while-revalidate=10"),
        ):
            open_map(page, f"update-origin-{path[1:]}", "{recheckIntervalMs: 0}")
            open_map(page2, f"update-peer-{path[1:]}", "{recheckIntervalMs: 60000}")
            track_visible_tile(page, path)
            track_visible_tile(page2, path)
            tile_config[path] = {"body": green, "control": "max-age=0"}
            assert load(page2, path, visible=True) == green_color
            wait_idle(page2)

            if path == "/write-failure":
                # A duplicate-key put fails asynchronously and rolls back the replacement.
                _run_js(
                    page,
                    f"""const put = IDBObjectStore.prototype.put;
                    IDBObjectStore.prototype.put = function (record) {{
                      if (this.name === "tiles" && record.url === {json.dumps(base + path)}) {{
                        return this.add(record);
                      }}
                      return put.call(this, record);
                    }}; true;""",
                )

            tile_config[path] = {"body": magenta, "control": control}
            assert load(page, path, visible=True) == green_color
            wait_idle(page)
            assert refreshed_color(page) == "220,30,190,255"
            if path == "/write-failure":
                assert _run_js(page2, "window.refreshedColor === undefined") is True
                assert load(page2, path, visible=True) == green_color
                continue
            assert refreshed_color(page2) == "220,30,190,255"
            if path == "/stale-update":
                for target in (page, page2):
                    deadline = _run_js(target, "Date.parse(window.refreshedTileExpires) - Date.now()")
                    assert 0 < deadline <= 10_000
                assert counts[path] == 2
            else:
                assert counts[path] == 3
    finally:
        server.shutdown()
        server.server_close()
        from PyQt6 import sip

        for p in (page, page2, page_no_db):
            if p is not None:
                sip.delete(p)
        sip.delete(profile)


def run_maplibre_checks(root: Path, *, restart_only: bool = False) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from PyQt6.QtCore import QUrl
    from PyQt6.QtWidgets import QApplication
    from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    from sloppy_log_explorer.gps_map_renderer import build_gps_map_html
    from sloppy_log_explorer.map_basemaps import build_basemap_config
    from sloppy_log_explorer.reception_history_renderer import build_reception_history_html
    from sloppy_log_explorer.reception_map_renderer import build_reception_map_html
    from tools.validate_gps_map_runtime import _run_event_loop, _run_js

    app = QApplication(sys.argv)

    green = _make_png(20, 210, 40, 255, 256)
    magenta = _make_png(220, 30, 190, 255, 256)
    blue = _make_png(30, 90, 230, 255, 256)
    transparent = _make_png(0, 0, 0, 0, 256)

    state = {
        "naip_body": green,
        "naip_etag": '"naip-v1"',
        "naip_acq": "2024-06-01",
        "naip_status": 200,
        "naip_control": "max-age=0",
        "naip_zoom_bodies": {},
        "naip_delay": 0.0,
        "gibs_body": blue,
        "osm_body": _make_png(200, 200, 200, 255, 256),
        "gate": None,  # threading.Event | None
        "counts": Counter(),
        "tile_overrides": {},
    }
    state_lock = threading.Lock()

    class MapServer(BaseHTTPRequestHandler):
        def do_OPTIONS(self) -> None:
            self.send_response_only(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "If-None-Match, If-Modified-Since")
            self.end_headers()

        def do_GET(self) -> None:
            path = self.path
            with state_lock:
                gate = state["gate"] if path.startswith("/naip/") else None
                delay = float(state["naip_delay"]) if path.startswith("/naip/") else 0.0
            if gate is not None:
                gate.wait(timeout=15)
            if delay > 0:
                time.sleep(delay)

            with state_lock:
                state["counts"][path] += 1
                override = dict(state["tile_overrides"].get(path, {}))
                if path.startswith("/naip/"):
                    parts = path.split("/")
                    zoom_num = int(parts[2]) if len(parts) > 3 and parts[2].isdigit() else None
                    zoom_body = state["naip_zoom_bodies"].get(zoom_num) if zoom_num is not None else None
                    status = int(override.get("status", state["naip_status"]))
                    body = bytes(override.get("body", zoom_body if zoom_body is not None else state["naip_body"]))
                    etag = override.get("etag", state["naip_etag"])
                    acq = override.get("acq", state["naip_acq"])
                    control = str(override.get("control", state["naip_control"]))
                elif path.startswith("/gibs/"):
                    status = 200
                    body = bytes(state["gibs_body"])
                    etag = '"gibs-v1"'
                    acq = None
                    control = "max-age=3600"
                else:
                    status = 200
                    body = bytes(state["osm_body"])
                    etag = '"osm-v1"'
                    acq = None
                    control = "max-age=3600"

            self.send_response_only(status)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Date, Age, ETag, X-Imagery-Acquisition-Date")
            self.send_header("Date", self.date_time_string(time.time()))
            self.send_header("Age", "0")
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", control if status == 200 else "no-store")
            if etag and status == 200:
                self.send_header("ETag", str(etag))
            if acq and status == 200:
                self.send_header("X-Imagery-Acquisition-Date", str(acq))
            self.end_headers()
            if status == 200:
                self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            pass

    class _ReusableHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True

    port_file = root / "server_port.txt"
    requested_port = int(port_file.read_text(encoding="utf-8")) if restart_only else 0
    server = _ReusableHTTPServer(("127.0.0.1", requested_port), MapServer)
    if not restart_only:
        port_file.write_text(str(server.server_port), encoding="utf-8")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    naip_maxzoom = {"value": 19}

    def make_basemap_cfg(payload=None):
        cfg = build_basemap_config(payload)
        cfg["naipBounds"] = [-180, -85, 180, 85]
        cfg["sources"]["usgs-naip-raster-source"]["tiles"] = [f"{base}/naip/{{z}}/{{x}}/{{y}}.png"]
        cfg["sources"]["usgs-naip-raster-source"]["maxzoom"] = naip_maxzoom["value"]
        cfg["sources"]["nasa-gibs-raster-source"]["tiles"] = [f"{base}/gibs/{{z}}/{{x}}/{{y}}.png"]
        cfg["sources"]["osm-raster-source"]["tiles"] = [f"{base}/osm/{{z}}/{{x}}/{{y}}.png"]
        return cfg

    def inject_options(html_doc: str, recheck_ms: int = 0) -> str:
        snippet = f"<script>window.__sloppyImageryOptions = {{recheckIntervalMs: {recheck_ms}}};</script>"
        return html_doc.replace("<head>", "<head>" + snippet, 1)

    def create_profile(name: str) -> QWebEngineProfile:
        p = QWebEngineProfile(name, app)
        p.setPersistentStoragePath(str(root / "shared-storage"))
        p.setCachePath(str(root / "shared-http-cache"))
        p.setHttpCacheType(QWebEngineProfile.HttpCacheType.DiskHttpCache)
        return p

    js_errors: list[str] = []

    def wait_settled(pg: QWebEnginePage, map_var: str = "__sloppyDebugMap") -> None:
        settled = 0
        for _ in range(150):
            _run_event_loop(200)
            ok = _run_js(
                pg,
                f"Boolean(window.{map_var} && !window.{map_var}.isMoving() && window.{map_var}.areTilesLoaded())",
            )
            settled = settled + 1 if ok else 0
            if settled >= 3:
                return
        raise AssertionError(f"Map {map_var} did not settle")

    def open_view(profile: QWebEngineProfile, name: str, html_doc: str, ready_expr: str):
        v = QWebEngineView()
        pg = QWebEnginePage(profile, v)
        pg.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
        pg.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)

        def on_console(lvl, msg, line, src):
            if int(lvl) >= 2:
                js_errors.append(f"{name}:{line}: {msg}")

        pg.javaScriptConsoleMessage = on_console
        v.setPage(pg)
        v.resize(520, 420)
        v.show()
        out = root / f"{name}.html"
        out.write_text(html_doc, encoding="utf-8")
        pg.setUrl(QUrl.fromLocalFile(str(out)))
        for _ in range(150):
            _run_event_loop(40)
            if _run_js(pg, ready_expr):
                return v, pg
        raise AssertionError(f"View {name} did not become ready")

    def sample_patch_rgb(v: QWebEngineView, pg: QWebEnginePage) -> tuple[int, int, int]:
        rect = _run_js(
            pg,
            """(() => {
              const tiles = document.getElementById("tiles");
              const el = (tiles && !tiles.hidden) ? tiles : document.getElementById("map");
              if (!el) return null;
              const r = el.getBoundingClientRect();
              return {left: r.left, top: r.top, width: r.width, height: r.height};
            })()""",
        )
        img = v.grab().toImage()
        if rect and rect["width"] > 10 and rect["height"] > 10:
            x = int(rect["left"] + rect["width"] * 0.72)
            y = int(rect["top"] + rect["height"] * 0.68)
        else:
            x, y = img.width() // 2, img.height() // 2
        c = img.pixelColor(x, y)
        return c.red(), c.green(), c.blue()

    def is_green(rgb: tuple[int, int, int]) -> bool:
        r, g, b = rgb
        return g > r + 60 and g > b + 60

    def is_magenta(rgb: tuple[int, int, int]) -> bool:
        r, g, b = rgb
        return r > g + 60 and b > g + 60

    def is_blue(rgb: tuple[int, int, int]) -> bool:
        r, g, b = rgb
        return b > r + 60 and b > g + 60

    def wait_pixel(v: QWebEngineView, pg: QWebEnginePage, pred, desc: str) -> tuple[int, int, int]:
        last = (0, 0, 0)
        for _ in range(120):
            _run_event_loop(50)
            last = sample_patch_rgb(v, pg)
            if pred(last):
                return last
        raise AssertionError(f"Expected {desc}, got RGB {last}")

    def wait_loader_idle(pg: QWebEnginePage) -> None:
        _run_js(
            pg,
            "window.__idleDone = false; window.__sloppyImageryLoader.whenIdle().then(() => window.__idleDone = true); true;",
        )
        # Software-rendered MapLibre and the background tile queue share the
        # renderer on Windows CI. Allow up to one default fetch timeout to settle.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            _run_event_loop(75)
            if _run_js(pg, "window.__idleDone"):
                return
        outstanding = _run_js(pg, "window.__sloppyImageryLoader.inFlightCount()")
        raise AssertionError(
            f"Loader did not reach idle in {pg.url().fileName()}: "
            f"{outstanding} queued or active revalidations, JS errors: {js_errors}"
        )

    def close_view(v: QWebEngineView, pg: QWebEnginePage) -> None:
        from PyQt6 import sip

        v.close()
        sip.delete(pg)
        sip.delete(v)

    def check_flight_altitude_exaggeration(pg: QWebEnginePage) -> None:
        _run_js(pg, """
            window.sloppyGpsMap.setCursor({
                index: 1, row: 2, elapsedSeconds: 0.75, playing: true, speed: 2,
                values: [{label: 'Altitude(m)', value: 30}]
            });
            window.originalElevationLayer = window.__sloppyDebugMap.getLayer('flight-elevation-layer');
            true;
        """)
        _run_event_loop(100)
        sample_script = """(() => {
            const map = window.__sloppyDebugMap;
            const layer = map.getLayer('flight-elevation-layer');
            const {ribbonPositionBuffer} = layer.implementation;
            const gl = map.painter.context.gl;
            const previous = gl.getParameter(gl.ARRAY_BUFFER_BINDING);
            const vertices = new Float32Array(18);
            gl.bindBuffer(gl.ARRAY_BUFFER, ribbonPositionBuffer);
            gl.getBufferSubData(gl.ARRAY_BUFFER, 0, vertices);
            gl.bindBuffer(gl.ARRAY_BUFFER, previous);
            const MercatorCoordinate = window.maplibregl.MercatorCoordinate;
            const toMeters = (lat, z) => {
                const ground = MercatorCoordinate.fromLngLat([0, lat]);
                return Math.round(z / ground.meterInMercatorCoordinateUnits());
            };
            const {cursor, playback} = window.sloppyGpsMap.getState();
            return {
                heights: [toMeters(39.75, vertices[2]), toMeters(39.7505, vertices[8])],
                checked: document.getElementById('exaggerateAltitude').checked,
                sameLayer: layer === window.originalElevationLayer,
                camera: [...map.getCenter().toArray(), map.getZoom(), map.getPitch(), map.getBearing()],
                cursor, playback,
                readout: document.querySelector('#currentPointReadout .readoutValue').textContent
            };
        })()"""
        initial = _run_js(pg, sample_script)
        assert initial["heights"] == [12, 112] and initial["checked"]
        assert initial["cursor"]["elapsedSeconds"] == 0.75
        assert initial["playback"]["playing"] and initial["readout"] == "30"
        for heights, checked in [([12, 32], False), ([12, 112], True)]:
            _run_js(pg, "document.getElementById('exaggerateAltitude').click(); true;")
            for _ in range(30):
                _run_event_loop(40)
                sample = _run_js(pg, sample_script)
                if sample["heights"] == heights:
                    break
            assert sample == {**initial, "heights": heights, "checked": checked}
        assert _run_js(pg, """(() => {
            const map = window.__sloppyDebugMap;
            const api = window.sloppyGpsMap;
            const camera = {center:map.getCenter(), zoom:map.getZoom(),
                pitch:map.getPitch(), bearing:map.getBearing()};
            const gesturePitch = map.jumpTo({pitch:95}).getPitch();
            api.setCameraMode('ground', {animate:false, fit:false});
            const groundPitch = map.getPitch();
            api.setCameraMode('orbit', {animate:false, fit:false});
            map.jumpTo(camera);
            return Math.abs(gesturePitch - 89.9) < 1e-6
                && Math.abs(groundPitch - 89.9) < 1e-6 && map.dragRotate.isEnabled();
        })()""")

    p0 = {"lat": 39.75, "lon": -75.25, "alt": 10, "elapsedSeconds": 0, "row": 1}
    p1 = {"lat": 39.7505, "lon": -75.2495, "alt": 30, "elapsedSeconds": 1, "row": 2}
    gps_payload = {
        "status": "ok",
        "basemap": "imagery",
        "points": [p0, p1],
        "segments": [{"left": p0, "right": p1, "color": "#ff8800"}],
        "altitudeStats": {"baseMeters": 10, "minimum": 10, "maximum": 30},
        "timeline": {"enabled": True, "endElapsedSeconds": 1, "durationSeconds": 1},
    }
    heatmap_payload = {
        "status": "ok",
        "basemap": "imagery",
        "cells": [
            {
                "latitude": 39.75,
                "longitude": -75.25,
                "value": 95,
                "sampleCount": 10,
                "flightCount": 1,
                "cell_polygon": [
                    [-75.2501, 39.7499],
                    [-75.2499, 39.7499],
                    [-75.2499, 39.7501],
                    [-75.2501, 39.7501],
                    [-75.2501, 39.7499],
                ],
            }
        ],
        "viewport_focus": {"latitude": 39.75, "longitude": -75.25},
    }
    history_payload = {
        "logs": [
            {
                "date": "2025-05-01",
                "model": "Glider",
                "grids": {"5": {"VFR(%)": [[0, 0, 95, 10]]}},
            }
        ],
        "center": [39.75, -75.25],
        "basemap": "offline",
    }

    profile1 = create_profile("p1")
    views: list[tuple[QWebEngineView, QWebEnginePage]] = []
    try:
        with (
            patch("sloppy_log_explorer.gps_map_renderer.build_basemap_config", side_effect=make_basemap_cfg),
            patch("sloppy_log_explorer.reception_map_renderer.build_basemap_config", side_effect=make_basemap_cfg),
            patch("sloppy_log_explorer.reception_history_renderer.build_basemap_config", side_effect=make_basemap_cfg),
        ):
            if restart_only:
                naip_maxzoom["value"] = 12
                restart_gate = threading.Event()
                with state_lock:
                    state["counts"].clear()
                    state["naip_body"] = magenta
                    state["gate"] = restart_gate
                v_rs, pg_rs = open_view(
                    profile1,
                    "gps-restart",
                    inject_options(build_gps_map_html(gps_payload), recheck_ms=60000),
                    "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready' && window.__sloppyDebugMap?.areTilesLoaded())",
                )
                views.append((v_rs, pg_rs))
                assert not restart_gate.is_set()
                wait_pixel(v_rs, pg_rs, is_green, "cache-first green after app restart")

                # Check OpenStreetMap stays on normal HTTP path (no sle-imagery:// prefix)
                osm_tiles = _run_js(pg_rs, "window.__sloppyDebugMap.getStyle().sources['osm-raster-source'].tiles")
                assert osm_tiles == [f"{base}/osm/{{z}}/{{x}}/{{y}}.png"]

                # Unseen location inside NAIP bounds uses normal foreground load path (waits on gate)
                _run_js(pg_rs, "window.__sloppyDebugMap.jumpTo({center: [-95, 35], zoom: 12}); true;")
                _run_event_loop(100)
                assert _run_js(pg_rs, "window.__sloppyDebugMap.areTilesLoaded()") is False
                restart_gate.set()
                for _ in range(100):
                    _run_event_loop(40)
                    if _run_js(pg_rs, "window.__sloppyDebugMap.areTilesLoaded()"):
                        break
                assert _run_js(pg_rs, "window.__sloppyDebugMap.areTilesLoaded()") is True
                close_view(v_rs, pg_rs)
                views.clear()
                assert not js_errors, f"Unexpected JS errors: {js_errors}"
                return
            # 1) Seed Flight Map with green NAIP (max-age=0 -> immediately stale-reusable)
            v1, pg1 = open_view(
                profile1,
                "gps-seed",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=60000),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready' && window.__sloppyDebugMap?.areTilesLoaded())",
            )
            views.append((v1, pg1))
            wait_settled(pg1)
            check_flight_altitude_exaggeration(pg1)
            wait_pixel(v1, pg1, is_green, "initial green NAIP tile")
            wait_loader_idle(pg1)
            seeded_naip_paths = [p for p in state["counts"] if p.startswith("/naip/")]
            assert len(seeded_naip_paths) > 0
            close_view(v1, pg1)
            views.clear()

            # 2a) Unchanged 304 response keeps pixels alone and never calls refreshTiles
            unch_gate = threading.Event()
            with state_lock:
                state["counts"].clear()
                state["gate"] = unch_gate
            v_unch, pg_unch = open_view(
                profile1,
                "gps-unchanged",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=0),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready' && window.__sloppyDebugMap?.areTilesLoaded())",
            )
            views.append((v_unch, pg_unch))
            wait_settled(pg_unch)
            _run_js(
                pg_unch,
                """
                window.__refreshCalls = 0;
                const origRefresh = window.__sloppyDebugMap.refreshTiles.bind(window.__sloppyDebugMap);
                window.__sloppyDebugMap.refreshTiles = (...args) => {
                  window.__refreshCalls += 1;
                  return origRefresh(...args);
                };
                true;
                """,
            )
            unch_gate.set()
            wait_loader_idle(pg_unch)
            wait_pixel(v_unch, pg_unch, is_green, "unchanged 304 preserves green")
            assert _run_js(pg_unch, "window.__refreshCalls") == 0
            assert sum(v for k, v in state["counts"].items() if k.startswith("/naip/")) >= 1
            close_view(v_unch, pg_unch)
            views.clear()

            # 2b) Reopen Flight Map with delayed magenta provider -> green paints BEFORE gate releases,
            #     then magenta updates in place without moving camera or refreshing in a loop!
            gate = threading.Event()
            with state_lock:
                state["counts"].clear()
                state["naip_body"] = magenta
                state["naip_etag"] = '"naip-v2"'
                state["naip_acq"] = "2025-07-01"
                state["gate"] = gate

            v2, pg2 = open_view(
                profile1,
                "gps-revisit",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=0),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready' && window.__sloppyDebugMap?.areTilesLoaded())",
            )
            views.append((v2, pg2))
            wait_settled(pg2)
            # Gate is still closed! Cache-first must already paint green.
            assert not gate.is_set()
            wait_pixel(v2, pg2, is_green, "cache-first green paint while provider is delayed")
            before_state = _run_js(pg2, "window.sloppyGpsMap.getState()")
            before_center = _run_js(pg2, "window.__sloppyDebugMap.getCenter().toArray()")

            # Release gate -> background validation delivers magenta -> in-place tile refresh!
            gate.set()
            wait_loader_idle(pg2)
            wait_pixel(v2, pg2, is_magenta, "in-place update to magenta")
            _run_event_loop(150)
            after_state = _run_js(pg2, "window.sloppyGpsMap.getState()")
            after_center = _run_js(pg2, "window.__sloppyDebugMap.getCenter().toArray()")
            assert before_state["camera"] == after_state["camera"]
            assert before_center == after_center
            assert before_state["basemap"] == after_state["basemap"]
            assert before_state["layers"] == after_state["layers"]
            assert after_state["webglPathReady"] is True
            # Verify no refresh loop (each visible NAIP tile revalidated at most once)
            naip_counts = {k: v for k, v in state["counts"].items() if k.startswith("/naip/")}
            assert naip_counts and max(naip_counts.values()) == 1

            # 3) Overzoom (zoom 21 > maxzoom 19) -> cache-first + in-place update works!
            close_view(v2, pg2)
            views.clear()

            # Re-seed green at overzoom first cleanly, then test overzoom cache-first -> magenta
            with state_lock:
                state["naip_body"] = green
                state["naip_etag"] = '"naip-oz-1"'
                state["naip_acq"] = "2025-09-01"
                state["gate"] = None
            v_oz1, pg_oz1 = open_view(
                profile1,
                "gps-oz-seed",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=60000),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready')",
            )
            views.append((v_oz1, pg_oz1))
            _run_js(pg_oz1, "window.__sloppyDebugMap.jumpTo({center: [-75.25, 39.75], zoom: 21}); true;")
            wait_settled(pg_oz1)
            wait_pixel(v_oz1, pg_oz1, is_green, "seeded overzoom green")
            wait_loader_idle(pg_oz1)
            close_view(v_oz1, pg_oz1)
            views.clear()

            oz_gate = threading.Event()
            with state_lock:
                state["naip_body"] = magenta
                state["naip_etag"] = '"naip-oz-2"'
                state["naip_acq"] = "2025-10-01"
                state["gate"] = oz_gate
            v_oz2, pg_oz2 = open_view(
                profile1,
                "gps-oz-revisit",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=0),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready')",
            )
            views.append((v_oz2, pg_oz2))
            _run_js(pg_oz2, "window.__sloppyDebugMap.jumpTo({center: [-75.25, 39.75], zoom: 21}); true;")
            for _ in range(80):
                _run_event_loop(40)
                if _run_js(pg_oz2, "window.__sloppyDebugMap.areTilesLoaded()"):
                    break
            assert not oz_gate.is_set()
            wait_pixel(v_oz2, pg_oz2, is_green, "overzoom cache-first green before gate")
            oz_gate.set()
            wait_loader_idle(pg_oz2)
            wait_pixel(v_oz2, pg_oz2, is_magenta, "overzoom in-place update to magenta")

            # 4) Guard when user switches basemap, pans away, or closes view during delayed validation
            pan_gate = threading.Event()
            with state_lock:
                state["naip_body"] = green
                state["naip_etag"] = '"naip-pan"'
                state["naip_acq"] = "2025-11-01"
                state["gate"] = pan_gate
            _run_js(pg_oz2, "window.sloppyGpsMap.setBasemap('osm'); true;")
            _run_event_loop(80)
            pan_gate.set()
            wait_loader_idle(pg_oz2)
            assert _run_js(pg_oz2, "window.sloppyGpsMap.getState().basemap.selected") == "osm"
            close_view(v_oz2, pg_oz2)
            views.clear()

            # Pan away while delayed validation is in flight -> no error and no stale refresh
            away_gate = threading.Event()
            with state_lock:
                state["naip_body"] = green
                state["naip_etag"] = '"naip-away"'
                state["naip_acq"] = "2025-11-05"
                state["gate"] = away_gate
            v_away, pg_away = open_view(
                profile1,
                "gps-pan-away",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=0),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready' && window.__sloppyDebugMap?.areTilesLoaded())",
            )
            views.append((v_away, pg_away))
            _run_js(pg_away, "window.__sloppyDebugMap.jumpTo({center: [12, 12], zoom: 14}); true;")
            _run_event_loop(80)
            away_gate.set()
            wait_loader_idle(pg_away)
            # Close view while another validation is gated
            close_gate = threading.Event()
            with state_lock:
                state["naip_body"] = magenta
                state["naip_etag"] = '"naip-close"'
                state["naip_acq"] = "2025-11-10"
                state["gate"] = close_gate
            _run_js(pg_away, "window.__sloppyDebugMap.jumpTo({center: [-75.25, 39.75], zoom: 16}); true;")
            _run_event_loop(80)
            close_view(v_away, pg_away)
            views.clear()
            close_gate.set()
            _run_event_loop(80)

            # 5) Confirmed coverage loss reveals GIBS blue fallback underneath:
            #    (a) Transparent NAIP response, and (b) Authoritative 404 removal
            with state_lock:
                state["naip_body"] = magenta
                state["naip_etag"] = '"naip-loss-0"'
                state["naip_acq"] = "2025-11-15"
                state["naip_status"] = 200
                state["gate"] = None
            v_cov1, pg_cov1 = open_view(
                profile1,
                "gps-cov-seed",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=0),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready' && window.__sloppyDebugMap?.areTilesLoaded())",
            )
            views.append((v_cov1, pg_cov1))
            wait_settled(pg_cov1)
            wait_loader_idle(pg_cov1)
            wait_pixel(v_cov1, pg_cov1, is_magenta, "seeded magenta before transparent coverage loss")
            close_view(v_cov1, pg_cov1)
            views.clear()

            with state_lock:
                state["naip_body"] = transparent
                state["naip_etag"] = '"naip-loss-1"'
                state["naip_acq"] = "2025-12-01"
            v_cov2, pg_cov2 = open_view(
                profile1,
                "gps-cov-transparent",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=0),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready' && window.__sloppyDebugMap?.areTilesLoaded())",
            )
            views.append((v_cov2, pg_cov2))
            wait_loader_idle(pg_cov2)
            wait_pixel(v_cov2, pg_cov2, is_blue, "GIBS blue fallback after transparent NAIP update")
            close_view(v_cov2, pg_cov2)
            views.clear()

            # Now seed magenta again, then return 404 on background revalidation -> reveals GIBS blue
            # while keeping NAIP enabled for adjacent tiles!
            with state_lock:
                state["naip_body"] = magenta
                state["naip_etag"] = '"naip-404-0"'
                state["naip_acq"] = "2025-12-05"
                state["naip_status"] = 200
            v_404a, pg_404a = open_view(
                profile1,
                "gps-404-seed",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=0),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready' && window.__sloppyDebugMap?.areTilesLoaded())",
            )
            views.append((v_404a, pg_404a))
            wait_settled(pg_404a)
            wait_loader_idle(pg_404a)
            wait_pixel(v_404a, pg_404a, is_magenta, "seeded magenta before 404 removal")
            close_view(v_404a, pg_404a)
            views.clear()

            with state_lock:
                state["naip_status"] = 404
            v_404b, pg_404b = open_view(
                profile1,
                "gps-404-reval",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=0),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready')",
            )
            views.append((v_404b, pg_404b))
            wait_loader_idle(pg_404b)
            wait_pixel(v_404b, pg_404b, is_blue, "GIBS blue fallback after 404 NAIP removal")
            assert _run_js(pg_404b, "window.sloppyGpsMap.getState().basemap.provider") == "naip"
            close_view(v_404b, pg_404b)
            views.clear()

            # 6) Seed green at shared maxzoom=12, then check Combined heatmap, Reception history
            #    (Offline & Imagery), and app restart (brand-new QWebEngineProfile on same storage)!
            naip_maxzoom["value"] = 12
            with state_lock:
                state["naip_status"] = 200
                state["naip_body"] = green
                state["naip_etag"] = '"naip-shared-1"'
                state["naip_acq"] = "2026-01-01"
                state["gate"] = None
            v_sh, pg_sh = open_view(
                profile1,
                "gps-shared-seed",
                inject_options(build_gps_map_html(gps_payload), recheck_ms=0),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready' && window.__sloppyDebugMap?.areTilesLoaded())",
            )
            views.append((v_sh, pg_sh))
            wait_settled(pg_sh)
            wait_loader_idle(pg_sh)
            wait_pixel(v_sh, pg_sh, is_green, "seeded green for cross-view sharing")
            close_view(v_sh, pg_sh)
            views.clear()

            # Combined heatmap with delayed provider -> paints green immediately!
            hm_gate = threading.Event()
            with state_lock:
                state["naip_body"] = magenta
                state["naip_etag"] = '"naip-shared-2"'
                state["naip_acq"] = "2026-02-01"
                state["gate"] = hm_gate
            v_hm, pg_hm = open_view(
                profile1,
                "combined-heatmap",
                inject_options(build_reception_map_html(heatmap_payload), recheck_ms=60000),
                "Boolean(window.sloppyReceptionMap?.getState()?.ready && window.__sloppyReceptionDebugMap?.areTilesLoaded())",
            )
            views.append((v_hm, pg_hm))
            assert not hm_gate.is_set()
            wait_pixel(v_hm, pg_hm, is_green, "Combined heatmap cache-first green")
            hm_gate.set()
            close_view(v_hm, pg_hm)
            views.clear()

            # Reception history: Offline grid makes ZERO tile requests; Imagery reuses shared cache
            hist_gate = threading.Event()
            with state_lock:
                state["counts"].clear()
                state["gate"] = hist_gate
            v_hist, pg_hist = open_view(
                profile1,
                "reception-history",
                inject_options(build_reception_history_html(history_payload), recheck_ms=60000),
                "Boolean(window.sloppyReceptionMap?.getState()?.ready)",
            )
            views.append((v_hist, pg_hist))
            _run_event_loop(150)
            assert sum(state["counts"].values()) == 0, f"Offline grid requested tiles: {state['counts']}"

            _run_js(pg_hist, "window.sloppyReceptionMap.setBasemap('imagery'); true;")
            for _ in range(100):
                _run_event_loop(40)
                if _run_js(pg_hist, "Boolean(window.__sloppyReceptionDebugMap?.areTilesLoaded())"):
                    break
            assert not hist_gate.is_set()
            wait_pixel(v_hist, pg_hist, is_green, "Reception history cache-first green")

            # Switch back to Offline grid and verify zero further requests after gate opens
            _run_js(pg_hist, "window.sloppyReceptionMap.setBasemap('offline'); true;")
            _run_event_loop(50)
            with state_lock:
                before_offline_counts = sum(state["counts"].values())
            hist_gate.set()
            _run_event_loop(100)
            assert sum(state["counts"].values()) == before_offline_counts
            close_view(v_hist, pg_hist)
            views.clear()

            # 7) HeatMap & Flight Map become ready immediately even while uncached NAIP hangs!
            hang_gate = threading.Event()
            naip_maxzoom["value"] = 19
            hang_heatmap = {
                **heatmap_payload,
                "cells": [
                    {
                        **heatmap_payload["cells"][0],
                        "latitude": 38.5,
                        "longitude": -77.5,
                        "cell_polygon": [
                            [-77.5001, 38.4999],
                            [-77.4999, 38.4999],
                            [-77.4999, 38.5001],
                            [-77.5001, 38.5001],
                            [-77.5001, 38.4999],
                        ],
                    }
                ],
                "viewport_focus": {"latitude": 38.5, "longitude": -77.5},
            }
            hp0 = {"lat": 38.5, "lon": -77.5, "alt": 10, "elapsedSeconds": 0, "row": 1}
            hp1 = {"lat": 38.5005, "lon": -77.4995, "alt": 25, "elapsedSeconds": 1, "row": 2}
            hang_gps = {
                "status": "ok",
                "basemap": "imagery",
                "points": [hp0, hp1],
                "segments": [{"left": hp0, "right": hp1, "color": "#ff8800"}],
            }
            with state_lock:
                state["gate"] = hang_gate
            v_hang_hm, pg_hang_hm = open_view(
                profile1,
                "hm-hang-test",
                inject_options(build_reception_map_html(hang_heatmap), recheck_ms=60000),
                "Boolean(window.sloppyReceptionMap?.getState()?.ready === true)",
            )
            views.append((v_hang_hm, pg_hang_hm))
            assert not hang_gate.is_set()
            assert _run_js(pg_hang_hm, "document.getElementById('status').hidden") is True
            close_view(v_hang_hm, pg_hang_hm)
            views.clear()

            v_hang_gps, pg_hang_gps = open_view(
                profile1,
                "gps-hang-test",
                inject_options(build_gps_map_html(hang_gps), recheck_ms=60000),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready' && window.sloppyGpsMap?.getState()?.webglPathReady)",
            )
            views.append((v_hang_gps, pg_hang_gps))
            assert not hang_gate.is_set()
            close_view(v_hang_gps, pg_hang_gps)
            views.clear()
            hang_gate.set()

            # 8) Zoom-level transitions & out-of-view revalidation cancellation on Flight Map
            cyan = _make_png(20, 180, 220, 255, 256)
            zp0 = {"lat": 37.25, "lon": -78.25, "alt": 10, "elapsedSeconds": 0, "row": 1}
            zp1 = {"lat": 37.2505, "lon": -78.2495, "alt": 25, "elapsedSeconds": 1, "row": 2}
            zoom_gps = {
                "status": "ok",
                "basemap": "imagery",
                "points": [zp0, zp1],
                "segments": [{"left": zp0, "right": zp1, "color": "#ff8800"}],
            }
            with state_lock:
                state["gate"] = None
                state["naip_zoom_bodies"] = {16: green, 17: cyan, 18: blue, 19: magenta}
                state["naip_control"] = "max-age=0"
            v_z1, pg_z1 = open_view(
                profile1,
                "gps-zoom-seed",
                inject_options(build_gps_map_html(zoom_gps), recheck_ms=60000),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready')",
            )
            views.append((v_z1, pg_z1))
            for z in (15, 16, 17):
                _run_js(pg_z1, f"window.__sloppyDebugMap.jumpTo({{center: [-78.25, 37.25], zoom: {z}, pitch: 0}}); true;")
                wait_settled(pg_z1)
            wait_loader_idle(pg_z1)
            close_view(v_z1, pg_z1)
            views.clear()

            with state_lock:
                state["naip_delay"] = 0.4
                state["naip_zoom_bodies"] = {16: green, 17: cyan, 18: blue, 19: magenta}
            v_z2, pg_z2 = open_view(
                profile1,
                "gps-zoom-revisit",
                inject_options(build_gps_map_html(zoom_gps), recheck_ms=0),
                "Boolean(window.sloppyGpsMap?.getState()?.state === 'ready')",
            )
            views.append((v_z2, pg_z2))
            for z, pred, label in (
                (15, is_green, "map zoom 15 (tile z16) green"),
                (16, lambda rgb: rgb[1] > rgb[0] + 60 and rgb[2] > rgb[0] + 60, "map zoom 16 (tile z17) cyan"),
                (17, is_blue, "map zoom 17 (tile z18) blue"),
                (18, is_magenta, "map zoom 18 (tile z19) magenta"),
                (15, is_green, "zoom back to 15 (tile z16) green"),
            ):
                _run_js(pg_z2, f"window.__sloppyDebugMap.jumpTo({{center: [-78.25, 37.25], zoom: {z}, pitch: 0}}); true;")
                wait_settled(pg_z2)
                wait_pixel(v_z2, pg_z2, pred, label)
            wait_loader_idle(pg_z2)
            assert _run_js(pg_z2, "window.__sloppyImageryLoader.inFlightCount()") == 0
            close_view(v_z2, pg_z2)
            views.clear()
            with state_lock:
                state["naip_delay"] = 0.0
                state["naip_zoom_bodies"] = {}

            assert not js_errors, f"Unexpected JS errors: {js_errors}"
    finally:
        with state_lock:
            if state["gate"] is not None:
                state["gate"].set()
        server.shutdown()
        server.server_close()
        from PyQt6 import sip

        for v, pg in views:
            try:
                v.close()
                sip.delete(pg)
                sip.delete(v)
            except Exception:
                pass
        _run_event_loop(50)
        if profile1 is not None:
            sip.delete(profile1)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 2 else "protocol"
    target = Path(sys.argv[2] if len(sys.argv) > 2 else sys.argv[1])
    if mode == "maplibre":
        run_maplibre_checks(target)
    elif mode == "maplibre-restart":
        run_maplibre_checks(target, restart_only=True)
    else:
        run_protocol_checks(target)
