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
    assert state.local_session.active_report is None
    assert state.archive_cursors == {first: end}
    failing.clear()
    later = end + timedelta(minutes=5)
    state._capture_raw_history(later)
    assert starts[first] == end - app.HISTORY_REFRESH_OVERLAP
    assert starts[second] == later - app.LIVE_HISTORY_RETENTION
    revision = state.archive_revision
    state._capture_raw_history(later)
    assert state.archive_revision == revision > 0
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


def check_paging_and_priority():
    state = app.State()
    state.inventory = state.demo_inventory()
    device = state.inventory["devices"][0]
    state.inventory["devices"] = [device]
    key = app.did(device)
    now = datetime.now(app.KST)
    earlier = now - timedelta(hours=1)
    good = {"deviceId": key, "time": earlier.isoformat(), "value": "present"}
    bad = {"deviceId": key, "time": "invalid"}
    pages = [{key: [bad, good]}, {key: []}]
    with patch.object(app, "MAX_DEVICE_HISTORY", 2), patch.object(
            state, "fetch_device_histories", side_effect=pages) as fetch:
        state._capture_raw_history(now)
        assert fetch.call_args.args[2] == earlier
        assert state.archive_cursors[key] == now
    with patch.object(app, "MAX_DEVICE_HISTORY", 2), patch.object(
            state, "fetch_device_histories", return_value={key: [bad, bad]}):
        state._capture_raw_history(now + timedelta(minutes=5))
        assert state.archive_cursors[key] == now
    session = app.ReportSession()
    state.lan_views["demo"] = (0, session)
    for view in (state.local_session, session):
        view.jobs["active"] = {"status": "running"}
        def finish(delay):
            assert not state.api_lock.locked()
            view.jobs["active"]["status"] = "done"
        with patch.object(state.raw_archive_scheduler_stop, "wait", side_effect=finish) as wait, \
                patch.object(app, "run_json", return_value=[]):
            state._device_history_page(device, now, 100, background=True, check_connection=lambda: None)
            wait.assert_called_once()
    state.interactive_requests = 1
    with patch.object(app.time, "monotonic", side_effect=[0, 31]):
        state._yield_to_reports(lambda: None)


def check_rate_limit():
    state = app.State()
    state.inventory = state.demo_inventory()
    device = state.inventory["devices"][0]
    state.inventory["devices"] = [device]
    device_id = app.did(device)
    end = datetime.now(app.KST).replace(second=0, microsecond=0)
    start = end - timedelta(hours=1)
    state.history_refresh_db = state.raw_csv_fallback_dir / "test.sqlite3"
    state._save_raw_history({device_id: [dict(deviceId=device_id, time=start.isoformat(),
        component="main", capability="presenceSensor", attribute="presence", value="present")]}, start, end)
    args = (device["locationId"], "__ALL__", start.isoformat()[:16], end.isoformat()[:16], 100)
    limited = app.DashboardError("status 429 Too Many Requests, retry in 60000 millis")
    with patch.object(state, "_run_json", side_effect=[limited, []]) as cli, \
            patch.object(app.time, "sleep", side_effect=AssertionError("blocking report")):
        for _ in range(2):
            report = state.build_report(*args).report
            assert "429" in report["queryDetail"] and report["warning"]
            assert report["rawEventCount"] == 1 and report["queryMode"] == "archive"
        assert cli.call_count == 1 and not state.history_cache
        assert state.history_retry_at > app.time.monotonic() + 59
        assert app.State(account=2).history_retry_at == 0
        state.history_retry_at = 0
        state.last_api_call_at = 0
        assert state._device_history_page(device, end, 300) == []

    def wait(seconds):
        assert not state.api_lock.locked()
        state.history_retry_at = 0
        state.last_api_call_at = 0

    state.last_api_call_at = 0
    with patch.object(state, "_run_json", side_effect=[limited, []]) as cli, \
            patch.object(app.time, "sleep", side_effect=wait):
        assert state._device_history_page(device, end, 300, background=True,
                                          check_connection=lambda: None) == []
        assert cli.call_count == 2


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


def check_partial_coverage():
    state = app.State()
    state.inventory = state.demo_inventory()
    device = state.inventory["devices"][0]
    state.inventory["devices"] = [device]
    key = app.did(device)
    end = datetime(2026, 12, 16, tzinfo=app.KST)
    state._live_history_cutoff = lambda: end - timedelta(days=7)
    state.attach_health_to_report = lambda *args, **kwargs: None
    rows = [dict(deviceId=key, time=(end - timedelta(days=i)).isoformat(),
                 capability="presenceSensor", attribute="presence", value="present")
            for i in range(1, 16)]
    unrelated = dict(rows[0], deviceId="other", time="2026-11-28T12:00:00+09:00")
    state._save_raw_history({key: rows, "other": [unrelated]}, end - timedelta(days=20), end)
    args = (device["locationId"], "__ALL__", "2026-11-26T00:00", "2026-12-16T00:00", 100)
    with patch.object(state, "get_history_with_incremental_cache",
                      return_value=({key: rows[:7]}, "full", "CLI")):
        snapshot = state.build_report(*args)
    report = snapshot.report
    assert report["requestedStartDate"] == args[2]
    assert report["startDate"] == "2026-12-01T00:00" and report["endDate"] == args[3]
    assert report["rawArchiveRestoredCount"] == 8 and report["rawEventCount"] == 15
    assert len(report["rawArchiveMissingDates"]) == 5
    assert len(report["daily"]) == len(report["dailyDevices"]) == 20
    assert report["coveredDateCount"] == 15
    for row in report["dailyDevices"][:5]:
        assert row["missing"] and row["counts"]["total"] == 0
    assert not any(row["missing"] for row in report["daily"][5:])
    state._put_room_report_cache(*args, snapshot)
    assert state._get_room_report_cache(*args[:2], report["startDate"], *args[3:]) is snapshot
    state.local_session.active_report = snapshot
    late = dict(rows[0], time="2026-12-02T12:00:00+09:00")
    start = end - timedelta(days=15)
    state._save_raw_history({key: [late]}, start, end)
    assert state.archive_revision > snapshot.archive_revision
    latest = state._analysis_history(*args[:2], [device], report["startDate"], args[3],
                                     start, end, args[4])
    assert len(latest[key]) == 16 and len(snapshot.history[key]) == 15
    assert state._get_room_report_cache(*args[:2], report["startDate"], *args[3:]) is None
    assert state._get_room_report_cache(*args) is None
    csv = state.export_csv().decode("utf-8-sig")
    assert "2026-12-01" in csv
    assert all(line.endswith(",0,탐지기록 없음") for line in csv.splitlines()
               if line.startswith("2026-11-28,"))
    assert csv.count("탐지기록 없음") == 5 * (len(report["roomNames"]) + 1)
    empty = state.build_report(*args[:2], "2026-11-26T00:00", "2026-11-29T00:00", 100)
    assert empty.report["coveredDateCount"] == 0
    assert len(empty.report["daily"]) == 3 and empty.report["rawEventCount"] == 0
    with patch.object(state, "get_history_with_incremental_cache",
                      return_value=({key: []}, "full", "CLI")):
        quiet = state.build_report(*args[:2], "2026-12-15T01:00", "2026-12-15T02:00", 100)
        assert quiet.report["rawEventCount"] == 0 and not quiet.report["daily"][0]["missing"]


if __name__ == "__main__":
    with TemporaryDirectory() as folder, patch.object(app, "RAW_CSV_DIR", None), \
            patch.object(app, "RAW_CSV_FALLBACK_DIR", Path(folder)), patch.object(app, "log_error"):
        check_archive()
        check_paging_and_priority()
    with TemporaryDirectory() as folder, patch.object(app, "RAW_CSV_DIR", None), \
            patch.object(app, "RAW_CSV_FALLBACK_DIR", Path(folder)):
        check_rate_limit()
    with TemporaryDirectory() as folder, patch.object(app, "RAW_CSV_DIR", None), \
            patch.object(app, "RAW_CSV_FALLBACK_DIR", Path(folder)):
        check_long_ranges()
    with TemporaryDirectory() as folder, patch.object(app, "RAW_CSV_DIR", None), \
            patch.object(app, "RAW_CSV_FALLBACK_DIR", Path(folder)):
        check_partial_coverage()
        print("Raw CSV tests passed")
