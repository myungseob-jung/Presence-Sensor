"""Exercise dashboard LAN routing and independent report jobs with demo data."""
import http.client
import json
from pathlib import Path
import sys
import threading
import time
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import smartthings_sensor_dashboard as app


def request(path, cookie="", method="GET"):
    client = http.client.HTTPConnection(*server.server_address, timeout=10)
    client.request(method, path, headers={"X-Presence-LAN": "1", "Cookie": cookie})
    response = client.getresponse()
    data = response.read()
    client.close()
    return response.status, response.getheader("Set-Cookie", "").split(";")[0], data


if __name__ == "__main__":
    app.STATE = app.State(True)
    with app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        code, first, body = request("/")
        assert code == 200 and first and b"const lanView=true" in body
        second = request("/")[1]
        assert second and first != second
        assert request("/api/logout", first)[0] == 403
        assert request("/api/connect?auth=fresh", first)[0] == 403
        assert request("/api/camera-config", first, "POST")[0] == 403
        assert request("/api/report/start", first)[0] == 400
        assert app.STATE.inventory is None
        rooms = app.STATE.load_inventory()["rooms"]
        jobs = []
        for cookie, room in zip((first, second), rooms):
            query = urlencode(dict(location=room["locationId"], room=room["roomId"], limit=100))
            result = request("/api/report/start?" + query, cookie)
            jobs.append("/api/report/job?id=" + json.loads(result[2])["jobId"])
        assert request(jobs[0], second)[0] == 400
        for cookie, path in zip((first, second), jobs):
            for _ in range(100):
                job = json.loads(request(path, cookie)[2])
                if job["status"] not in ("running", "queued"):
                    break
                time.sleep(.1)
            assert job["status"] == "done" and not job["superseded"], job.get("error")
        assert not app.STATE.jobs
        app.STATE._clear_session()
        assert not app.STATE.lan_views
        server.shutdown()
        print("LAN demo tests passed")
