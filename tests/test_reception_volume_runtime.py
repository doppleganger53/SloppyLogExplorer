"""Exercise reception volumes in the bundled MapLibre and Qt WebEngine runtime."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest


def test_combined_reception_volume_round_trip(tmp_path: Path) -> None:
    env = {**os.environ, "APPDATA": str(tmp_path)}
    if sys.platform == "win32" and env.get("QT_QPA_PLATFORM") == "offscreen":
        env.setdefault(
            "QTWEBENGINE_CHROMIUM_FLAGS",
            "--use-gl=angle --use-angle=d3d11-warp --ignore-gpu-blocklist --disable-gpu-compositing",
        )
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(tmp_path)],
        check=True,
        env=env,
        timeout=45,
    )


def check_combined_volume(root: Path) -> None:
    from PyQt6 import sip
    from PyQt6.QtCore import QUrl
    from PyQt6.QtGui import QColor, QImage
    from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    from PyQt6.QtWidgets import QApplication

    from sloppy_log_explorer.map_basemaps import build_basemap_config
    from sloppy_log_explorer.reception_map_renderer import build_reception_map_html
    from tools.validate_reception_map_runtime import (
        FOCUS_LATITUDE,
        FOCUS_LONGITUDE,
        _run_event_loop,
        _run_js,
        synthetic_payload,
    )

    app = QApplication(["reception-volume-runtime"])
    view = QWebEngineView()
    view.resize(900, 650)
    profile = QWebEngineProfile(app)
    page = QWebEnginePage(profile, view)
    settings = page.settings()
    settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
    view.setPage(page)
    view.show()

    def js(source: str):
        return _run_js(page, source, timeout_ms=1200)

    def wait_ready(mode: str):
        for _ in range(80):
            state = js("window.sloppyReceptionMap?.getState()")
            if state and state["ready"] and state["displayMode"] == mode:
                return state
            _run_event_loop(70)
        raise AssertionError(f"Combined heatmap did not become ready in {mode}: {state}")

    tile = QImage(256, 256, QImage.Format.Format_RGB32)
    tile.fill(QColor("#505050"))
    tile_path = root / "tile.png"
    assert tile.save(str(tile_path))
    payload = synthetic_payload()
    basemap = build_basemap_config(payload)
    basemap["sources"]["osm-raster-source"]["tiles"] = [tile_path.as_uri()]
    html = root / "combined.html"
    with patch("sloppy_log_explorer.reception_map_renderer.build_basemap_config", return_value=basemap):
        html.write_text(build_reception_map_html(payload), encoding="utf-8")
    try:
        view.setUrl(QUrl.fromLocalFile(str(html)))
        wait_ready("2d")
        origin = [FOCUS_LONGITUDE, FOCUS_LATITUDE]
        # Use a user-adjusted ground viewport, independent of the default fit.
        js(f"window.__sloppyReceptionDebugMap.jumpTo({{center:{json.dumps(origin)},zoom:17.8}}); true")
        before = wait_ready("2d")
        ground_pitch_limit = js("window.__sloppyReceptionDebugMap.getMaxPitch()")
        source_js = "window.__sloppyReceptionDebugMap.getSource('reception-cells').serialize().data"
        ground_cells = js(source_js)
        assert ground_cells["features"]
        assert before["range"] == {"minimum": 2, "maximum": 85, "auto": False, "reverse": False}
        assert before["opacity"] == 0.72
        assert before["basemap"]["selected"] == "osm"
        assert before["basemap"]["attribution"]

        data = {
            "source": "gps",
            "origin": origin,
            "cell_size_m": 5,
            "cubes": [[0, 0, 2, 60, 101, 2], [0, 0, 12, 20, 1, 1]],
        }
        assert js(f"window.sloppyReceptionMap.setVolumeData({json.dumps(data)})")
        volume = wait_ready("3d")
        assert volume["volume"]["cubeCount"] == 2 and volume["volume"]["highest"] == 65
        assert volume["renderedCellCount"] == 0
        assert volume["range"] == before["range"]
        assert volume["opacity"] == before["opacity"]
        assert volume["basemap"] == before["basemap"]

        # Move the real MapLibre camera while the 3D layer is active.
        assert js("window.__sloppyReceptionDebugMap.dragRotate.isEnabled()")
        js("window.__sloppyReceptionDebugMap.jumpTo({pitch:48,bearing:35}); true")
        _run_event_loop(200)
        inspection = js("""(() => {
            const map = window.__sloppyReceptionDebugMap;
            const layer = map.getLayer('reception-cubes').implementation;
            const matrix = layer.matrix;
            const width = layer.axes.clientWidth;
            const height = layer.axes.clientHeight;
            const pointFor = z => {
                const w = matrix[11] * z + matrix[15];
                return {x: width * (1 + (matrix[8] * z + matrix[12]) / w) / 2,
                        y: height * (1 - (matrix[9] * z + matrix[13]) / w) / 2};
            };
            const points = [pointFor(12.5), pointFor(62.5)];
            map.fire('mousemove', {point: points[0]});
            return {
                points, pick: points.map(point => layer.pick(point)),
                tooltip: layer.tooltip.textContent,
                labels: [...layer.axes.querySelectorAll('text')].map(node => node.textContent),
                source: layer.axes.getAttribute('data-height-source'),
                buffers: layer.buffers.size
            };
        })()""")
        assert inspection["pick"] == data["cubes"], inspection
        assert inspection["source"] == "GPS altitude"
        assert inspection["buffers"] == 1
        assert {"East (m)", "North (m)", "Height above surface (m, assumed)"} <= set(inspection["labels"])
        assert "Height 10 to 15 m" in inspection["tooltip"]
        assert "101 samples · 2 recordings" in inspection["tooltip"]

        image = view.grab().toImage()
        for point in inspection["points"]:
            x, y = round(point["x"] * image.devicePixelRatio()), round(point["y"] * image.devicePixelRatio())
            colors = [image.pixelColor(x + dx, y + dy).getRgb()[:3] for dx in range(-3, 4) for dy in range(-3, 4)]
            assert any(max(rgb) - min(rgb) > 28 for rgb in colors), f"No colored cube rendered at {point}"
        js("window.__sloppyReceptionDebugMap.jumpTo({pitch:95}); true")
        _run_event_loop(200)
        volume_camera = wait_ready("3d")["camera"]
        assert volume_camera["bearing"] == 35 and volume_camera["pitch"] == pytest.approx(89.9)
        assert js("""Array.from(window.__sloppyReceptionDebugMap
            .getLayer('reception-cubes').implementation.matrix).every(Number.isFinite)""")

        assert js("window.sloppyReceptionMap.setDisplayMode('2d')")
        restored = wait_ready("2d")
        assert restored["camera"]["center"] == pytest.approx(before["camera"]["center"])
        for key in ("zoom", "bearing", "pitch"):
            assert restored["camera"][key] == pytest.approx(before["camera"][key])
        for key in ("range", "opacity", "basemap", "cellCount"):
            assert restored[key] == before[key], (key, before[key], restored[key])
        assert js(source_js) == ground_cells
        assert js("window.__sloppyReceptionDebugMap.getMaxPitch()") == ground_pitch_limit
        assert not js("Boolean(window.__sloppyReceptionDebugMap.getLayer('reception-cubes'))")

        assert js(f"window.sloppyReceptionMap.setVolumeData({json.dumps(data)})")
        repeated_camera = wait_ready("3d")["camera"]
        assert repeated_camera["center"] == pytest.approx(volume_camera["center"])
        for key in ("zoom", "bearing", "pitch"):
            assert repeated_camera[key] == pytest.approx(volume_camera[key])
        js("window.sloppyReceptionMap.setColorScale({autoRange:true,reverse:true});"
           "window.sloppyReceptionMap.setOpacity(0.54); true")
        changed = wait_ready("3d")
        assert changed["range"]["auto"] and changed["range"]["reverse"]
        assert changed["opacity"] == 0.54
        assert js("window.sloppyReceptionMap.setDisplayMode('2d')")
        final = wait_ready("2d")
        assert final["range"] == changed["range"] and final["opacity"] == 0.54
    finally:
        view.close()
        sip.delete(page)
        sip.delete(view)
        sip.delete(profile)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    check_combined_volume(Path(sys.argv[1]))
