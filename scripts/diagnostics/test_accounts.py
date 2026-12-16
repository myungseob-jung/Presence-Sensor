"""Exercise account routing and automatic collection without Samsung credentials."""
import http.client
import json
import os
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import smartthings_sensor_dashboard as app


def check_storage(slot, root):
    with patch.object(slot, "_report_for_export"), \
            patch.object(slot, "_presence_timeline_lanes", return_value=([], None)), \
            patch.object(slot, "_select_live_timeline_lanes", return_value=[{"deviceId": "sensor"}]):
        if not slot.raw_csv_root.exists():
            try:
                slot.start_timeline_recording("job", "sensor")
            except app.DashboardError:
                assert not slot.raw_csv_root.exists()
            else:
                raise AssertionError("Missing archive root was created")
            slot.raw_csv_root.mkdir()
        assert not slot.raw_csv_dir.exists()
        result = slot.start_timeline_recording("job", "sensor")
        assert (slot.raw_csv_dir / app.TIMELINE_CSV_FOLDER / result["filename"]).is_file()

    # Give every writer a fresh, absent parent independently of login.
    for attr in ("history_refresh_db", "idle_review_db", "report_extra_file", "camera_map_file"):
        setattr(slot, attr, root / attr / str(slot.account) / getattr(slot, attr).name)
    now = app.datetime.now(app.KST)
    slot._remember_history_cache(slot.history_cache, ("room", 100), now, now, {})
    slot.save_idle_event_review({"eventId": "a" * 64, "decision": "confirmed"})
    slot.save_report_extra({})
    with patch.object(slot, "_select_devices", return_value=([], None, None)), \
            patch.object(slot, "get_camera_config"):
        slot.save_camera_config({"locationId": "loc", "roomId": "room"})
    assert all(path.is_file() for path in (slot.history_refresh_db, slot.idle_review_db,
                                           slot.report_extra_file, slot.camera_map_file))


def check(root):
    app.BASE_DIR = root
    app.RAW_CSV_DIR = root / "network"
    app.RESUME_CLI = root / ".resume-smartthings"
    app.HISTORY_REFRESH_DB = root / "history.sqlite3"
    app.STATE = first = app.State()
    app.EXTRA_ACCOUNTS = {2: app.State(account=2), 3: app.State(account=3)}
    second, third = app.EXTRA_ACCOUNTS.values()
    for slot in (second, third):
        check_storage(slot, root)
    slots = (first, second, third)
    for key in ("resume_cli", "history_refresh_db", "idle_review_db", "raw_csv_dir",
                "raw_csv_fallback_dir", "report_dir", "camera_map_file", "report_extra_file"):
        assert len({getattr(slot, key) for slot in slots}) == 3
    assert first.raw_csv_dir == app.RAW_CSV_DIR
    assert app.cli_environment(1) is None
    with patch.dict(os.environ, LOCALAPPDATA=str(root)), patch.object(app.subprocess, "run") as run:
        run.return_value.returncode = 0
        for slot in slots:
            slot.cli = "mock-cli"
            slot._run_cli(["locations", "-j"], 1)
        a, b, c = run.call_args_list
        assert a.kwargs["env"] is None and "--profile" not in a.args[0]
        assert b.args[0][-2:] == ["--profile", "presence2"]
        assert c.args[0][-2:] == ["--profile", "presence3"]
        assert b.kwargs["env"]["APPDATA"] != c.kwargs["env"]["APPDATA"]

    def inventory(cli, args, timeout, *, account):
        if account == 3:
            raise app.DashboardError("expired")
        return []

    events = [threading.Event() for slot in slots]
    with patch.object(app, "run_json", inventory), patch.object(app, "run_cli", return_value="ok"), \
            patch.object(app, "log_error", side_effect=lambda *args: events[2].set()):
        for slot, event in zip(slots, events):
            slot.resume_cli.parent.mkdir(parents=True, exist_ok=True)
            slot.resume_cli.touch()
            slot._capture_raw_history = event.set
            slot.start_raw_archive_scheduler()
        assert all(event.wait(3) for event in events)
        assert first.inventory is not None and second.inventory is not None and third.inventory is None
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def request(path, lan=False, method="GET"):
            client = http.client.HTTPConnection(*server.server_address, timeout=3)
            client.request(method, path, headers={"X-Presence-LAN": "1"} if lan else {})
            r = client.getresponse()
            body = r.read().decode()
            client.close()
            return r.status, r.getheader("Location") if r.status == 302 else body

        try:
            for n in (2, 3):
                assert request(f"/accounts/{n}?view=1") == (302, f"/accounts/{n}/?view=1")
                assert request(f"/accounts/{n}", True)[0] == 404
            assert request("/accounts/4")[0] == 404
            assert json.loads(request("/api/status")[1])["account"] == 1
            assert json.loads(request("/accounts/2/api/status")[1])["account"] == 2
            assert "/accounts/2/api/export.csv" in request("/accounts/2/")[1]
            assert "/accounts/2/" not in request("/", True)[1]
            assert request("/accounts/2/api/inventory/current", True)[0] == 404
            assert request("/accounts/3/api/report-extra", True, "POST")[0] == 403
            assert request("/accounts/4/api/status")[0] == 404
            assert request("/accounts/2/api/logout")[0] == 200
            assert second.inventory is None and not second.resume_cli.exists()
            assert first.inventory is not None and first.resume_cli.exists()
        finally:
            server.shutdown()
            server.server_close()
            for slot in slots:
                slot.raw_archive_scheduler_stop.set()
                slot.archive_wake.set()


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        check(Path(folder))
    print("Account isolation tests passed")
