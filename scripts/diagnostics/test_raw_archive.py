"""Run with the bundled Python. Use an isolated archive and no live CLI calls."""
from datetime import datetime, timedelta
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import smartthings_sensor_dashboard as app


def check_archive():
    state = app.State()
    state.inventory = state.demo_inventory()
    devices = state.inventory["devices"][:2]
    state.inventory["devices"] = devices
    first, second = map(app.did, devices)
    end = datetime.now(app.KST).replace(second=0, microsecond=0)
    starts = {}
    failing = {second}

    def fetch(selected, start, until, **options):
        device = app.did(selected[0])
        starts[device] = start
        if device in failing:
            raise app.DashboardError("test unavailable")
        return {device: [
            dict(time=stamp.isoformat(), deviceId=device, component="main",
                 capability="presenceSensor", attribute="presence", value="present")
            for stamp in (end - timedelta(days=1), end - timedelta(minutes=1),
                          end + timedelta(minutes=2)) if start <= stamp < until
        ]}

    state.fetch_device_histories = fetch
    state._capture_raw_history(end)
    assert state.active_report is None
    assert state.archive_cursors == {first: end}
    failing.clear()
    later = end + timedelta(minutes=5)
    state._capture_raw_history(later)
    assert starts[first] == end - app.HISTORY_REFRESH_OVERLAP
    assert starts[second] == later - app.LIVE_HISTORY_RETENTION
    assert len(list(app.RAW_CSV_FALLBACK_DIR.glob("*.csv"))) >= 2
    loaded = app.State()._load_raw_history({first, second}, end - timedelta(days=2), later)
    assert [len(loaded[key]) for key in (first, second)] == [3, 3]
    with patch.object(state, "get_history_with_incremental_cache", side_effect=OSError()):
        result = state.build_report(devices[0]["locationId"], "__ALL__",
                                    (end - timedelta(days=2)).isoformat()[:16],
                                    later.isoformat()[:16], 100)
    assert result.report["warning"] and result.report["rawEventCount"] == 6
    state._clear_session()
    state._capture_raw_history(later)
    assert not state.archive_cursors


def check_long_ranges():
    state = app.State()
    state.inventory = state.demo_inventory()
    device = state.inventory["devices"][0]
    state.inventory["devices"] = [device]
    key = app.did(device)
    end = datetime(2026, 12, 16, tzinfo=app.KST)
    cutoff = end - timedelta(days=7)
    state._live_history_cutoff = lambda: cutoff
    state.attach_health_to_report = lambda *args, **kwargs: None

    def event(stamp):
        return dict(deviceId=key, time=stamp.isoformat(), component="main",
                    capability="presenceSensor", attribute="presence", value="present")

    # Fill the CLI limit completely, including exactly the cutoff.
    live = [event(cutoff + timedelta(minutes=i * 100)) for i in range(100)]
    old = [event(end - timedelta(days=i)) for i in range(8, 31)]
    state._save_raw_history({key: old + live[:1]}, end - timedelta(days=30), end)

    def report(days, until=end):
        return state.build_report(device["locationId"], "__ALL__",
                                  (end - timedelta(days=days)).isoformat()[:16],
                                  until.isoformat()[:16], 100)

    with patch.object(state, "get_history_with_incremental_cache",
                      return_value=({key: live}, "full", "CLI")) as fetch:
        for days in (10, 20, 30):
            snapshot = report(days)
            assert fetch.call_args.args[3:5] == (cutoff, end)
            assert snapshot.report["rawArchiveRestoredCount"] == days - 7
            assert snapshot.report["rawEventCount"] == 100 + days - 7
            assert not snapshot.report["rawArchiveMissingDates"]
            assert len(snapshot.raw_rows) == len(snapshot.history[key])
        before = report(30, cutoff)
        assert fetch.call_count == 3 and before.report["rawEventCount"] == 23
        assert report(31).report["rawArchiveMissingDates"] == ["2026-11-15"]


if __name__ == "__main__":
    with TemporaryDirectory() as folder, patch.object(app, "RAW_CSV_DIR", None), \
            patch.object(app, "RAW_CSV_FALLBACK_DIR", Path(folder)), patch.object(app, "log_error"):
        check_archive()
    with TemporaryDirectory() as folder, patch.object(app, "RAW_CSV_DIR", None), \
            patch.object(app, "RAW_CSV_FALLBACK_DIR", Path(folder)):
        check_long_ranges()
        print("Raw CSV tests passed")
