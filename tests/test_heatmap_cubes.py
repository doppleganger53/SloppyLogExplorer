from __future__ import annotations

from pathlib import Path
from zipfile import ZipFile

import pytest

from sloppy_log_explorer.history_sources import ScanCancelled, build_history_cubes, build_site_history
from sloppy_log_explorer.reception import build_reception_heatmap, index_log, refresh_reception_index


SITE = (40, -75)
CHANNEL = "VFR(%)"


def _flight(path: Path, headers: str, readings: list[str], date: str = "2025-01-01"):
    path.write_text(
        f"Date,Time,GPS Lat,GPS Lon,{headers}\n" + "".join(
            f"{date},10:{index // 60:02d}:{index % 60:02d},40,-75,{reading}\n"
            for index, reading in enumerate(readings)
        ),
        encoding="utf-8",
    )
    record = index_log(path, path.parent)
    assert record.status == "ok"
    return record


@pytest.mark.parametrize(("cell_size", "lower", "upper"), [(5, 2, 12), (2, 5, 30)])
def test_cubes_count_paired_rows_but_give_each_recording_equal_weight(tmp_path, cell_size, lower, upper):
    header = "VFR(%),VFR(%),GPS alt(m),Altitude(m)"
    first = _flight(tmp_path / "A.csv", header, ["70,90,10,25"] * 100)
    second = _flight(tmp_path / "B.csv", header, ["30,50,11,30", "10,30,60,40"])
    records = [second, first]
    combined = build_reception_heatmap(records, CHANNEL, SITE, cell_size, height_source="gps")
    assert combined["cubes"] == [[0, 0, lower, 60, 101, 2], [0, 0, upper, 20, 1, 1]]
    assert combined["origin"] == [-75, 40]
    assert combined["coverage"] == {
        "eligibleRecordings": 2, "eligibleReadings": 102,
        "gps": {"recordings": 2, "readings": 102},
        "altitude": {"recordings": 2, "readings": 102},
    }
    ground = build_reception_heatmap(records, CHANNEL, SITE, cell_size)["cells"]
    assert [(cell["value"], cell["sample_count"], cell["flight_count"]) for cell in ground] == [(55, 102, 2)]
    history = build_site_history(records, SITE)
    assert [record["id"] for record in history["logs"]] == [1, 0]
    history_3d = build_history_cubes(records, SITE, [0, 1], CHANNEL, cell_size, "gps")
    assert [(row["id"], row["date"], row["cubes"]) for row in history_3d["logs"]] == [
        (1, "2025-01-01", [[0, 0, lower, 80, 100]]),
        (0, "2025-01-01", [[0, 0, lower, 40, 1], [0, 0, upper, 20, 1]]),
    ]
    assert all(row["coverage"]["eligibleRecordings"] == 1 for row in history_3d["logs"])


def test_height_sources_keep_their_own_bounds_units_and_coverage(tmp_path):
    first = _flight(
        tmp_path / "A.csv", "VFR(%),GPS alt(ft),Altitude(m)",
        ["10,-10,-3", "20,0,0", "30,10,4.99", "40,20,5", "50,100,30", "60,,", "70,inf,inf", ",30,20"],
    )
    second = _flight(tmp_path / "B.csv", "VFR(%)", ["70", "80"], date="2025-01-02")
    records = [first, second]
    expected_5m = [[0, 0, 0, 20, 3, 1], [0, 0, 1, 40, 1, 1], [0, 0, 6, 50, 1, 1]]
    for source in ("gps", "altitude"):
        result = build_reception_heatmap(records, CHANNEL, SITE, height_source=source)
        assert result["cubes"] == expected_5m
        assert result["coverage"] == {
            "eligibleRecordings": 2, "eligibleReadings": 9,
            "gps": {"recordings": 1, "readings": 5},
            "altitude": {"recordings": 1, "readings": 5},
        }
    altitude = build_reception_heatmap(records, CHANNEL, SITE, 2, height_source="altitude")
    assert altitude["cubes"] == [[0, 0, 0, 15, 2, 1], [0, 0, 2, 35, 2, 1], [0, 0, 15, 50, 1, 1]]
    gps = build_reception_heatmap(records, CHANNEL, SITE, 2, height_source="gps")
    assert gps["cubes"] == [[0, 0, 0, 15, 2, 1], [0, 0, 1, 30, 1, 1], [0, 0, 3, 40, 1, 1], [0, 0, 15, 50, 1, 1]]
    history_3d = build_history_cubes(records, SITE, [1], CHANNEL, 5, "altitude")
    assert history_3d["logs"][0]["date"] == "2025-01-02"
    assert history_3d["logs"][0]["cubes"] == []
    assert history_3d["logs"][0]["coverage"]["eligibleReadings"] == 2
    assert history_3d["logs"][0]["coverage"]["altitude"]["readings"] == 0


def test_combined_cubes_use_the_same_grouped_reference_and_reject_bad_fixes(tmp_path):
    path = tmp_path / "normalization.csv"
    path.write_text(
        "Date,Time,GPS Lat,GPS Lon,VFR(%),VFR(%),Reference,Reference,GPS alt(m)\n"
        "2025-01-01,10:00:00,40,-75,20,60,10,30,10\n"
        "2025-01-01,10:00:01,40.02,-75,90,90,10,30,50\n"
        "2025-01-01,10:00:02,40,-75,20,60,10,10,10\n"
        "2025-01-01,10:00:03,40,-75,20,60,,,10\n",
        encoding="utf-8",
    )
    weighted = dict(reference_column="Reference", normalization_mode="ratio", reference_range=(20, 30))
    records = [index_log(path, tmp_path)]
    ground = build_reception_heatmap(records, CHANNEL, SITE, **weighted)
    cubes = build_reception_heatmap(records, CHANNEL, SITE, height_source="gps", **weighted)
    assert ground["cells"][0]["value"] == 2
    assert cubes["cubes"] == [[0, 0, 2, 2, 2, 1]]
    assert cubes["coverage"]["eligibleReadings"] == 2
    assert cubes["coverage"]["gps"]["readings"] == 2


def test_cube_requests_respect_the_index_fingerprints_and_cancellation(tmp_path):
    path = tmp_path / "A.csv"
    record = _flight(path, "VFR(%),GPS alt(m)", ["20,10", "30,15"])
    with path.open("a", encoding="utf-8") as telemetry:
        telemetry.write("2025-01-01,10:00:02,40,-75,40,20\n")
    history = build_history_cubes([record], SITE, [0], CHANNEL, 5, "gps")
    assert history == {"logs": [], "counts": {"changed_since_index": 1}}
    combined = build_reception_heatmap([record], CHANNEL, SITE, height_source="gps")
    assert (combined["status"], combined["error_count"], combined["cubes"]) == ("empty", 1, [])
    with pytest.raises(ValueError, match="Invalid recording ID"):
        build_history_cubes([record], SITE, [1], CHANNEL, 5, "gps")

    cancel = False

    def progress(*_):
        nonlocal cancel
        cancel = True

    updated = index_log(path, tmp_path)
    assert build_reception_heatmap(
        [updated], CHANNEL, SITE, height_source="gps", progress=progress, is_cancelled=lambda: cancel,
    ) == {"status": "cancelled"}
    with pytest.raises(ScanCancelled):
        build_history_cubes([updated], SITE, [0], CHANNEL, 5, "gps", is_cancelled=lambda: cancel)


def test_cube_requests_read_archived_gps_without_modifying_the_source(tmp_path):
    archive = tmp_path / "backup.zip"
    with ZipFile(archive, "w") as writer:
        writer.writestr(
            "Plane/flight.csv",
            "Date,Time,GPS,VFR(%),Altitude(m)\n"
            '2025-01-01,10:00:00,"40,-75,10",80,30\n'
            '2025-01-01,10:00:01,"40,-75,15",50,30\n',
        )
    original = archive.read_bytes()
    records = refresh_reception_index([], [], tmp_path).records
    assert [record.status for record in records] == ["ok"]
    combined = build_reception_heatmap(records, CHANNEL, SITE, height_source="gps")
    assert combined["cubes"] == [[0, 0, 2, 80, 1, 1], [0, 0, 3, 50, 1, 1]]
    history = build_history_cubes(records, SITE, [0], CHANNEL, 5, "altitude")
    assert history["logs"][0]["cubes"] == [[0, 0, 6, 65, 2]]
    assert archive.read_bytes() == original


@pytest.mark.parametrize(("header", "cell_size", "expected"), [
    ("GPS", 2, [[15, 40, 1], [16, 50, 1], [60, 60, 1], [65, 70, 1]]),
    ("GPS", 5, [[6, 45, 2], [24, 60, 1], [26, 70, 1]]),
    ("GPS(ft)", 2, [[15, 40, 1], [16, 50, 1], [18, 60, 1], [65, 70, 1]]),
    ("GPS(ft)", 5, [[6, 45, 2], [7, 60, 1], [26, 70, 1]]),
])
def test_inline_gps_feet_are_converted_once_in_both_heatmaps(tmp_path, header, cell_size, expected):
    path = tmp_path / "bundled.csv"
    csv = (
        f"Date,Time,{header},VFR(%)\n"
        '2025-01-01,10:00:00,"40,-75,100 ft",40\n'
        '2025-01-01,10:00:01,"110 feet,40N,75W",50\n'
        '2025-01-01,10:00:02,"40,-75,120",60\n'
        '2025-01-01,10:00:03,"40,-75,130 m",70\n'
    )
    path.write_text(csv, encoding="utf-8")
    record = index_log(path, tmp_path)
    assert record.status == "ok"

    combined = build_reception_heatmap([record], CHANNEL, SITE, cell_size, height_source="gps")
    history = build_history_cubes([record], SITE, [0], CHANNEL, cell_size, "gps")
    assert combined["cubes"] == [[0, 0, *cell, 1] for cell in expected]
    assert history["logs"][0]["cubes"] == [[0, 0, *cell] for cell in expected]
