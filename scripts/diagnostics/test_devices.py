"""Exercise browser pairing and role separation on a temporary loopback server."""
import http.client
import json
from pathlib import Path
from urllib.parse import urlencode
import sys
import threading
import time
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import smartthings_sensor_dashboard as app


def request(path, cookie="", data=None, lan=True, address="", origin=None):
    conn = http.client.HTTPConnection(*server.server_address, timeout=5)
    headers = {"Cookie": cookie, "Content-Type": "application/json"}
    if lan:
        headers.update({"X-Presence-LAN": "1", "X-Presence-Client": address})
    if path == "user":
        headers["X-Presence-Action"] = "user"
    if data:
        headers["Origin"] = origin or f"http://127.0.0.1:{server.server_port}"
    conn.request("POST" if data else "GET", "/api/" + path,
                 json.dumps(data) if data else None, headers)
    response = conn.getresponse()
    payload = json.loads(response.read())
    conn.close()
    return response.status, response.getheader("Set-Cookie", "").split(";")[0], payload


def check(db):
    server.device_access = app.DeviceAccess(db)
    ip = "192.168.100.20"
    app.STATE.load_inventory()
    for endpoint in ("status","inventory/current","report/server-latest","report/start","report.html",
                     "camera-config","raw","export.csv","export_raw.csv","presence-timeline"):
        assert request(endpoint,address=ip)[0] == 401
    code, token = server.device_access.pair("")
    server.device_access.manage(dict(action="approve", code=code,name="PC"))
    cookie = "ps_device="+token
    assert request("status",cookie,address=ip)[2]["deviceName"] == "PC"
    assert request("status",address=ip)[0] == 401
    assert request("status",cookie,address="192.168.100.30")[2]["deviceRole"] == "owner"
    assert request("connect", cookie)[0] == 403
    path = "device/manage"
    _, other, response = request("device/pair")
    code = response["code"]
    assert request("device/pair", other)[2]["code"] == code
    approval = {"action": "approve", "code": code, "name": "phone"}
    assert request(path, cookie, approval)[0] == 403
    assert request(path, data=approval, lan=False, origin="http://example.org")[0] == 403
    result = request(path, data=approval, lan=False)[2]["devices"]
    assert len(result) == 2 and "digest" not in result[0]
    assert request(path, data=approval, lan=False)[0] == 400
    server.device_access = app.DeviceAccess(db)
    assert request("status", other)[2]["deviceName"] == "phone"
    assert request(path, data={"action": "revoke", "id": result[0]["id"]}, lan=False)[0] == 200
    assert request("status", other)[0] == 401
    assert request("status", cookie)[2]["deviceRole"] == "owner"
    assert not app.STATE.lan_views

    def admin(action, slot=2, **options):
        response = request(path, data=dict(action=action,slot=slot,**options),lan=False)
        assert response[0] == 200, response
        return response[2]

    app.EXTRA_ACCOUNTS = {n:app.State(True,n) for n in (2,3)}
    users = []
    for slot in (2,3):
        uid = "user"+str(slot)
        admin("create",slot,uid=uid)
        ticket = admin("ticket",slot)["code"]
        body = dict(action="login",uid=uid,code=ticket)
        status, auth, _ = request("user",data=body)
        assert status == 200 and auth.startswith("ps_user=")
        assert request("user",data=body)[0] == 400
        for _ in range(50):
            if app.EXTRA_ACCOUNTS[slot].inventory:
                break
            time.sleep(.02)
        assert request("inventory/current",auth)[0] == 401
        app.EXTRA_ACCOUNTS[slot].inventory["locations"][0]["name"] = uid
        admin("verify",slot)
        assert request("inventory/current",auth)[2]["locations"][0]["name"] == uid
        assert request("report/server-latest",auth)[2]["result"] is None
        assert request("logout",auth)[0] == 403
        users.append(auth)
    first, second = users
    device = app.STATE.inventory["devices"][0]
    key = app.did(device)
    app.STATE.raw_csv_dir = None
    app.STATE.raw_csv_fallback_dir = db.parent / "csv"
    begin = app.datetime(2026,12,1,tzinfo=app.KST)
    app.STATE._save_raw_history({key:[dict(deviceId=key,time=begin.isoformat(),component="main",
        capability="presenceSensor",attribute="presence",value="present")]},begin,begin+app.timedelta(hours=1))
    admin("share",sensors=[key])
    assert request("inventory/current",second)[2]["locations"][0]["name"] == "user3"
    def shared(api, cookie):
        conn=http.client.HTTPConnection(*server.server_address,timeout=5)
        conn.request("GET","/shared/api/"+api,headers={"Cookie":cookie,"X-Presence-LAN":"1"})
        r=conn.getresponse()
        body=r.read()
        conn.close()
        return r.status,r.getheader("Set-Cookie","").split(";")[0],body
    assert shared("inventory/current",second)[0]==403
    catalog=json.loads(shared("inventory/current",first)[2])
    assert [app.did(d) for d in catalog["devices"]]==[key]
    assert shared("report-extra",first)[0]==403
    query=urlencode(dict(location=device["locationId"],room=device["roomId"],
                         start="2026-12-01T00:00",end="2026-12-01T01:00"))
    status,view,result=shared("report/start?"+query,first)
    assert status==200, result
    job=json.loads(result)["jobId"]
    auth=first+"; "+view
    for _ in range(100):
        item=json.loads(shared("report/job?id="+job,auth)[2])
        if item.get("status") not in ("queued","running"):
            break
        time.sleep(.02)
    assert item.get("status")=="done",item
    assert item["result"]["rawEventCount"]==1 and len(item["result"]["devices"])==1
    assert shared("export.csv?jobId="+job,auth)[0]==200
    assert request("raw?jobId="+job,auth)[0]==400
    admin("share",sensors=[])
    assert shared("export.csv?jobId="+job,auth)[0]==403
    assert request("user",first,dict(action="logout"))[0]==200
    assert request("status",first)[0]==401
    assert app.EXTRA_ACCOUNTS[2].inventory and app.STATE.inventory
    assert request("status",second)[0]==200
    admin("disable",3)
    assert request("status",second)[0]==401
    assert any(row["event"]=="로그아웃" for row in admin("users")["logs"])


if __name__ == "__main__":
    app.STATE = app.State(True)
    with TemporaryDirectory() as folder, app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            check(Path(folder) / "devices.sqlite3")
        finally:
            server.shutdown()
    print("Device registration tests passed")
