"""Exercise browser pairing and role separation on a temporary loopback server."""
import http.client
import json
from pathlib import Path
from urllib.parse import urlencode
import sys
import threading
import time
from tempfile import TemporaryDirectory
from unittest.mock import patch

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
    # Unlimited additional accounts: auto-allocate slot 4 and slot 5 with accounts/<uid>/ storage.
    created4 = admin("create", 0, uid="user4")
    assert created4["slot"] == 4 and 4 in created4["slots"] and 4 in app.EXTRA_ACCOUNTS
    assert app.EXTRA_ACCOUNTS[4].storage_name == "user4"
    assert app.EXTRA_ACCOUNTS[4].resume_cli.parent.name == "user4"
    created5 = admin("create", 0, uid="user5")
    assert created5["slot"] == 5 and 5 in created5["slots"] and 5 in app.EXTRA_ACCOUNTS
    discovered = app.discover_extra_accounts(server.device_access)
    assert discovered.get(4) == "user4" and discovered.get(5) == "user5"
    conn = http.client.HTTPConnection(*server.server_address, timeout=5)
    conn.request("GET", "/accounts/4")
    r4 = conn.getresponse(); r4.read(); conn.close()
    assert r4.status == 302 and r4.getheader("Location") == "/accounts/4/"
    conn = http.client.HTTPConnection(*server.server_address, timeout=5)
    conn.request("GET", "/accounts/4/api/status")
    r4s = conn.getresponse(); body4 = json.loads(r4s.read()); conn.close()
    assert r4s.status == 200 and body4["account"] == 4
    # Option B: admin one-click Samsung connect auto-verifies, and ticket emits inviteUrl.
    admin("connect", 4)
    for _ in range(100):
        u4 = next(u for u in admin("users")["users"] if u["slot"] == 4)
        if u4["connected"] and u4["verified"]:
            break
        time.sleep(.02)
    assert u4["connected"] and u4["verified"], u4
    with patch.object(app, "lan_base_url", return_value="http://192.168.2.164:28474"):
        ticket4 = admin("ticket", 4)
    assert ticket4["inviteUrl"] == f"http://192.168.2.164:28474/?uid=user4&code={ticket4['code']}"
    assert "toggleCode" in app.LOGIN_PAGE and "history.replaceState" in app.LOGIN_PAGE
    assert "openSamsung" in app.LOGIN_PAGE and "callbackUrl" in app.LOGIN_PAGE and "oauth_finish" in app.LOGIN_PAGE
    # Persistent login + per-user own-account save isolated from account 1.
    login4 = request("user", "", dict(action="login", uid="user4", code=ticket4["code"]))
    assert login4[0] == 200 and login4[1].startswith("ps_user=")
    cookie4 = login4[1]
    st4 = request("status", cookie4)
    assert st4[0] == 200 and st4[1].startswith("ps_user=")
    assert request("report-extra", cookie4, {"title": "user4 note"})[0] == 200
    assert request("idle-event-review", cookie4, {"eventId": "b" * 64, "decision": "confirmed"})[0] == 200
    assert app.EXTRA_ACCOUNTS[4].load_report_extra().get("title") == "user4 note"
    assert app.STATE.load_report_extra().get("title", "") != "user4 note"
    assert request("report-extra", "", {"notes": "anon"})[0] == 403
    assert request("report-extra", cookie, {"notes": "owner-lan"})[0] == 403
    assert request("user", cookie4, dict(action="logout"))[0] == 200
    assert request("status", cookie4)[0] == 401
    # Server PC visiting its own LAN address sees the localhost admin redirect notice.
    with patch.object(app, "lan_server_ip", return_value="192.168.2.164"):
        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
        conn.request("GET", "/", headers={"X-Presence-LAN": "1", "X-Presence-Client": "192.168.2.164"})
        r_srv = conn.getresponse(); body_srv = r_srv.read().decode("utf-8"); conn.close()
        assert r_srv.status == 200 and "관리자 PC는" in body_srv and "http://127.0.0.1:8765/" in body_srv
        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
        conn.request("GET", "/", headers={"X-Presence-LAN": "1", "X-Presence-Client": "192.168.2.221"})
        r_cli = conn.getresponse(); body_cli = r_cli.read().decode("utf-8"); conn.close()
        assert r_cli.status == 200 and "관리자 PC는" not in body_cli


if __name__ == "__main__":
    app.STATE = app.State(True)
    with TemporaryDirectory() as folder, app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            check(Path(folder) / "devices.sqlite3")
        finally:
            server.shutdown()
    print("Device registration tests passed")
