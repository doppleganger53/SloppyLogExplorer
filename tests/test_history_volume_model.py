import json
from pathlib import Path

from PyQt6.QtQml import QJSEngine
from PyQt6.QtWidgets import QApplication


def test_volume_uses_the_same_dates_and_flight_weighting_as_ground_history():
    app = QApplication.instance() or QApplication([])
    engine = QJSEngine()
    model = Path(__file__).resolve().parents[1] / "sloppy_log_explorer/assets/history-model.js"
    result = engine.evaluate(model.read_text(encoding="utf-8") + """
        const signal = "VFR(%)";
        const logs = [];
        const volumes = [];
        function record(date, ground, cubes) {
          const id = logs.length;
          const grid = {[signal]: ground};
          logs.push({id, date, model:"Wing", grids:{"5":grid,"2":grid}});
          volumes.push({id, cubes, coverage:{
            gps:{recordings:Number(Boolean(cubes.length)),readings:cubes.reduce((n,row) => n + row[4],0)},
            altitude:{recordings:0,readings:0},
          }});
        }
        record("2025-01-01", [[0,0,80,100]], [[0,0,2,80,100]]);
        record("2025-01-01", [[0,0,30,2]], [[0,0,2,40,1],[0,0,12,20,1]]);
        record("2025-01-31", [[0,0,20,1]], [[0,0,2,20,1]]);
        record("2025-03-01", [[0,0,72,1]], []);
        const model = new ReceptionHistoryModel({logs});
        const options = {channel:signal, history:false, halfLife:30, cellSize:5};
        const ground = model.prepare(options);
        const volume = model.prepareVolume(options,ground,volumes);
        const month = Object.assign({},options,{granularity:"month"});
        const monthlyGround = model.prepare(month);
        const monthlyVolume = model.prepareVolume(month,monthlyGround,volumes);
        const cumulative = Object.assign({},options,{history:true});
        const carry = model.prepareVolume(cumulative,model.prepare(cumulative),volumes);
        const cumulativeTwo = model.prepareVolume(cumulative,model.prepare(cumulative),volumes.slice(0,1).concat(volumes[2]));
        const cube = (frame,key) => {
          const cell = frame.get(key);
          return cell && [cell.value,cell.samples,cell.logs,cell.lastSeen,cell.carried];
        };
        JSON.stringify({
          periods:ground.periods,
          firstGround:cube(ground.frameAt(0),"0,0"),
          lower:cube(volume.frameAt(0),"0,0,2"),
          upper:cube(volume.frameAt(0),"0,0,12"),
          monthly:[monthlyGround.periods,cube(monthlyVolume.frameAt(0),"0,0,2")],
          covered:volume.coverageAt(0),
          empty:[volume.frameAt(2).size,volume.coverageAt(2)],
          revisited:cube(carry.frameAt(1),"0,0,2"),
          notRevisited:cube(carry.frameAt(1),"0,0,12"),
          carriedCoverage:carry.coverageAt(2),
          halfLife:cube(cumulativeTwo.frameAt(1),"0,0,2"),
        });
    """)
    assert app is not None
    assert not result.isError(), (result.toString(), result.property("lineNumber").toInt())
    outcome = json.loads(result.toString())
    assert outcome["periods"] == ["2025-01-01", "2025-01-31", "2025-03-01"]
    assert outcome["firstGround"] == [55, 102, 2, "2025-01-01", False]
    assert outcome["lower"] == [60, 101, 2, "2025-01-01", False]
    assert outcome["upper"] == [20, 1, 1, "2025-01-01", False]
    assert outcome["monthly"] == [["2025-01", "2025-03"], [40, 102, 3, "2025-01-31", False]]
    assert outcome["covered"] == {
        "eligibleRecordings": 2, "eligibleReadings": 102,
        "gps": {"recordings": 2, "readings": 102},
        "altitude": {"recordings": 0, "readings": 0},
    }
    assert outcome["empty"] == [0, {
        "eligibleRecordings": 1, "eligibleReadings": 1,
        "gps": {"recordings": 0, "readings": 0},
        "altitude": {"recordings": 0, "readings": 0},
    }]
    assert outcome["revisited"] == [40, 102, 3, "2025-01-31", False]
    assert outcome["notRevisited"] == [20, 1, 1, "2025-01-01", True]
    assert outcome["carriedCoverage"] == {
        "eligibleRecordings": 4, "eligibleReadings": 104,
        "gps": {"recordings": 3, "readings": 103},
        "altitude": {"recordings": 0, "readings": 0},
    }
    assert outcome["halfLife"] == [40, 101, 2, "2025-01-31", False]
