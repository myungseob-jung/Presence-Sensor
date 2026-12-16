"""Exercise dashboard LAN routing and independent report jobs with demo data."""
import http.client
import json
from pathlib import Path
import sys
import threading
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import smartthings_sensor_dashboard as app


def request(path, cookie="", method="GET"):
    client = http.client.HTTPConnection(*server.server_address, timeout=10)
    client.request(method, path, headers={"X-Presence-LAN": "1", "Cookie": "ps_device="+token+"; "+cookie})
    response = client.getresponse()
    data = response.read()
    client.close()
    view = next((v.split(";")[0] for k,v in response.getheaders()
                 if k == "Set-Cookie" and v.startswith("ps_view=")), "")
    return response.status, view, data


if __name__ == "__main__":
    app.STATE = app.State(True)
    with TemporaryDirectory() as folder, app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server:
        server.device_access = manager = app.DeviceAccess(Path(folder) / "test.db")
        code, token = manager.pair("")
        manager.manage(dict(action="approve", code=code, name="demo"))
        rooms = app.STATE.load_inventory()["rooms"]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        code, first, body = request("/")
        assert code == 200 and not first and b"const lanView=true" in body
        for _ in range(33):
            assert request("/favicon.ico")[0] == 204
            assert request("/unknown")[0] == 404
        assert not app.STATE.lan_views
        assert request("/api/logout", first)[0] == 403
        assert request("/api/connect?auth=fresh", first)[0] == 403
        assert request("/api/camera-config", first, "POST")[0] == 403
        assert request("/api/report/start", first)[0] == 400
        latest = "/api/report/server-latest"
        code, cookie, body = request(latest)
        assert code == 200 and not cookie and json.loads(body)["result"] is None
        for route in ("report/start", "report.html", "idle-analysis", "idle-overview",
                      "camera-events", "idle-schedule-analysis", "idle-camera-auto-analysis",
                      "idle-previous-history"):
            assert request("/api/" + route + "?limit=invalid")[0] == 400
        assert not app.STATE.lan_views
        jobs = []
        cookies = []
        for cookie, room in zip(("invalid[=x", ""), rooms):
            query = urlencode(dict(location=room["locationId"], room=room["roomId"], limit=100,
                                   start="2026-12-01T00:00", end="2026-12-01T12:00"))
            result = request("/api/report/start?" + query, cookie)
            assert result[0] == 200 and result[1], result
            cookies.append(result[1])
            jobs.append("/api/report/job?id=" + json.loads(result[2])["jobId"])
        first, second = cookies
        assert first != second
        assert request(jobs[0], second)[0] == 400
        for cookie, path in zip((first, second), jobs):
            for _ in range(100):
                job = json.loads(request(path, cookie)[2])
                if job["status"] not in ("running", "queued"):
                    break
                time.sleep(.1)
            assert job["status"] == "done" and not job["superseded"], job.get("error")
        assert not app.STATE.local_session.jobs
        assert len(app.STATE.lan_views) == 2
        export = "/api/export.csv?jobId=" + jobs[0].split("=")[1]
        before = request(export, first)
        assert before[0] == 200 and request(export, second)[0] == 400
        app.STATE.archive_revision += 1
        app.STATE.room_report_cache.clear()
        assert request(export, first) == before
        # A completed local report remains readable when a subsequent job is running.
        local = app.STATE.local_session
        room = rooms[1]
        snapshot = app.STATE.build_report(room["locationId"], room["roomId"],
                                          "2026-12-01T00:00", "2026-12-01T12:00", 100)
        snapshot.report["requestedStartDate"] = "2026-11-30T00:00"
        original = json.dumps(snapshot.report)
        local.active_report = snapshot
        local.jobs["pending"] = {"status": "running"}
        assert not request("/")[1] and len(app.STATE.lan_views) == 2
        code, viewer, data = request(latest)
        assert code == 200 and viewer
        shared = json.loads(data)
        assert shared["result"] == snapshot.report
        job_id = shared["jobId"]
        assert json.loads(request(latest, viewer)[2])["jobId"] == job_id
        assert len(app.STATE.lan_views) == 3
        view = app.STATE.lan_views[viewer.split("=")[1]][1]
        assert view.jobs[job_id]["result"] is not snapshot.report
        assert view.active_report is snapshot
        for api in ("raw", "presence-timeline", "export.csv", "export_raw.csv"):
            path = f"/api/{api}?jobId={job_id}"
            assert request(path, viewer)[0] == 200, api
            assert request(path, first)[0] == 400
        assert request("/api/report/start?" + query, viewer)[0] == 200
        assert json.dumps(snapshot.report) == original and local.active_report is snapshot
        assert list(local.jobs) == ["pending"] and local.running()
        assert request(export, first) == before
        for i in range(29):
            app.STATE.lan_views[str(i)] = time.monotonic(), app.ReportSession()
        assert request(latest)[0] == 400 and request(latest, viewer)[0] == 200
        assert request("/api/report/start?" + query)[0] == 400
        app.STATE.lan_views["0"] = time.monotonic() - 2000, app.ReportSession()
        assert request("/api/report/start?" + query)[0] == 200
        app.STATE._clear_session()
        assert request(latest, viewer)[0] == 401
        assert request(f"/api/export.csv?jobId={job_id}", viewer)[0] == 401
        assert not app.STATE.lan_views
        server.shutdown()
        print("LAN demo tests passed")
