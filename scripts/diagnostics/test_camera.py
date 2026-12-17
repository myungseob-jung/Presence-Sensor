"""Offline camera, occupancy and WebRTC regression tests."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import smartthings_sensor_dashboard as app


def rejected(fn, *args):
    try:
        fn(*args)
    except app.DashboardError:
        return
    raise AssertionError("Expected refusal")


def check(folder):
    state = app.State(True)
    state.camera_map_file = Path(folder) / "room.json"
    devices = [
        dict(deviceId=k, label=k, locationId="loc", roomId="room" if k != "C" else "other",
             components=[dict(capabilities=[dict(id="cameraEvent"), dict(id="webrtc")])])
        for k in "ABC"
    ]
    state.inventory = dict(locations=[dict(locationId="loc")],
                           rooms=[dict(roomId="room", locationId="loc")], devices=devices)
    opts = dict(locationId="loc", roomId="room", cameraDeviceId="A")
    assert state.save_camera_config(opts)["config"]["auxCameraIds"] == []
    for bad in (["A"], ["B", "B"], ["missing"], "B"):
        rejected(state.save_camera_config, dict(opts, auxCameraIds=bad))
    rejected(state.save_camera_config, dict(opts, cameraRule="invalid"))
    linked = dict(opts, auxCameraIds=["B", "C"])
    cfg = state.save_camera_config(linked)["config"]
    assert cfg["cameraRule"] == "primary"
    assert cfg["auxCameraIds"] == ["B", "C"]

    def events(*pairs):
        return [dict(time=f"2026-01-01T{hour:02}:00", capability="cameraEvent", attribute="event",
                     value="person" if active else "personDisappear") for hour, active in pairs]

    data = dict(A=events((1, 1), (3, 0), (9, 1)), B=events((2, 1), (5, 0)),
                C=events((4, 0), (5, 1), (6, 0), (8, 1)))
    args = ("loc", "room", "2026-01-01T00:00", "2026-01-01T12:00", 2000)
    def transitions(history):
        rows = state._camera_cached_context(*args, history=history)["cameraRows"]
        return [(r["dt"].hour, r["positive"]) for r in rows]

    assert transitions(data) == [(1, True), (3, False), (9, True)]
    assert transitions(dict(data, A=[])) == [(2, True), (6, False), (8, True)]
    assert transitions(dict(data, C=[])) == transitions(data)
    state.save_camera_config(dict(linked, cameraRule="all"))
    assert transitions(dict(data, C=events((2, 1), (6, 0)))) == [(2, True), (3, False)]
    assert transitions(data) == [(3, False)]
    state.save_camera_config(dict(linked, cameraRule="any"))
    assert state.get_camera_config("loc", "room")["config"]["cameraRule"] == "any"
    ctx = state._camera_cached_context(*args, history=data)
    assert [(r["dt"].hour, r["positive"]) for r in ctx["cameraRows"]] == [(1, True), (6, False), (8, True)]
    cross = state._camera_person_crosscheck("loc", "room", devices, data, ctx["reportStart"], ctx["reportEnd"], 2000)
    assert [t.hour for t in cross["exitTimes"]] == [6]
    with patch.object(state, "_analysis_history", return_value=data):
        result = state.camera_events_for_room(*args)
        assert {row["camera"] for row in result["rows"]} == set("ABC")
    data["C"] = []
    rejected(state._camera_person_crosscheck, "loc", "room", devices, data, ctx["reportStart"], ctx["reportEnd"], 2000)

    state.demo = False
    mdns_sdp = (
        "v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=recvonly\r\n"
        "a=candidate:1 1 udp 2113937151 d6708bcd-f312-4d92-b253-fa546be6e254.local 50919 typ host generation 0\r\n"
    )
    aug = state._augment_offer_lan_candidates(mdns_sdp, "192.168.2.164")
    assert "192.168.2.164 50919 typ host" in aug
    assert aug.count("192.168.2.164 50919") == 1
    assert state._augment_offer_lan_candidates(aug, "192.168.2.164") == aug
    assert state._augment_offer_lan_candidates(mdns_sdp, "8.8.8.8") == mdns_sdp
    assert state._augment_offer_lan_candidates(mdns_sdp, "127.0.0.1") == mdns_sdp
    assert state._augment_offer_lan_candidates(mdns_sdp, "not-an-ip") == mdns_sdp
    assert 'id="liveTurn"' not in app.PAGE and 'value="turn"' not in app.PAGE
    assert 'onchange="onLiveCameraChange()"' in app.PAGE and 'function onLiveCameraChange()' in app.PAGE
    assert 'id="liveRecord"' in app.PAGE and 'id="clipPlayerBox"' in app.PAGE and 'id="cameraAutoRecord"' in app.PAGE

    # Camera clip DB + report matching + retention tests
    state.camera_clip_dir = Path(folder) / "카메라 영상"
    state.camera_clip_db = state.camera_clip_dir / "camera_clips.sqlite3"
    saved_clip = state.save_camera_clip("A", "T1 카메라 #1", "person", "2026-01-01 01:00:00", b"\x1a\x45\xdf\xa3" + b"0" * 2048, 10.0, source="auto")
    assert saved_clip["id"] >= 1 and saved_clip["relPath"].startswith("2026-01-01/")
    clip_path, clip_meta = state.get_camera_clip_file(saved_clip["id"])
    assert clip_path.is_file() and clip_meta["event_type"] == "person"
    assert len(state.list_camera_clips("A")) == 1
    with patch.object(state, "_analysis_history", return_value=data):
        ev_res = state.camera_events_for_room(*args)
        matched_rows = [r for r in ev_res["rows"] if r.get("clipId") == saved_clip["id"]]
        assert len(matched_rows) == 1 and matched_rows[0]["time"] == "2026-01-01 01:00:00"
    assert state.prune_old_camera_clips(30) == 1
    assert state.list_camera_clips("A") == []

    offer = dict(action="offer", deviceId="A", sdp="v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=recvonly\r\n")
    assert state._valid_camera_offer(offer["sdp"])
    offer["sdp"] += "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=sendrecv\r\n"
    assert not state._valid_camera_offer(offer["sdp"].replace("recvonly", "sendrecv"))
    devices[0]["components"][0]["capabilities"].extend([
        dict(id="mechanicalPanTiltZoom"), dict(id="motionTracking")])
    commands = []

    def send(argv, timeout):
        commands.append(json.loads(Path(argv[-1]).read_text(encoding="utf-8")))

    with patch.object(state, "_run_cli", side_effect=send), patch.object(state, "_run_json") as status:
        rejected(state.camera_live, dict(offer, deviceId="other-account"), "owner")
        rejected(state.camera_live, dict(offer, sdp="bad"), "owner")
        token = state.camera_live(offer, "owner")["id"]
        query = dict(action="status", deviceId="A", id=token)
        rejected(state.camera_live, query, "different")
        status.side_effect = app.DashboardError("429 retry in 7000 ms")
        assert state.camera_live(query, "owner")["retryMs"] == 7800
        status.side_effect = app.DashboardError("403 forbidden")
        rejected(state.camera_live, query, "owner")
        status.side_effect = None
        status.return_value = {}
        assert state.camera_live(query, "owner")["retryMs"] > 0
        answer = dict(id="different", sdp="answer")
        status.return_value = dict(components=dict(main=dict(webrtc=dict(sdpAnswer=dict(value=answer)))))
        assert state.camera_live(query, "owner") == {}
        answer["id"] = token
        assert state.camera_live(query, "owner") == {"sdp": "answer"}
        main = status.return_value["components"]["main"]
        main["mechanicalPanTiltZoom"] = dict(
            supportedAttributes=dict(value=["pan", "tilt"]), maxPresets=dict(value=5),
            presets=dict(value=[dict(id=1, label="first")]))
        main["motionTracking"] = dict(supportedTargets=dict(value=[dict(targetType="person")]),
                                      enabledTargets=dict(value=[dict(targetType="pet")]))
        rejected(state.camera_live, dict(query, action="left"), "different")
        rejected(state.camera_live, dict(query, action="preset", preset=2), "owner")
        assert state.camera_live(dict(query, action="controls"), "owner")["motor"]
        state.camera_live(dict(query, action="left"), "owner")
        state.camera_live(dict(query, action="savePreset", label="second"), "owner")
        assert commands[-1]["arguments"] == [2, "second"]
        state.camera_live(dict(query, action="tracking", enabled=True), "owner")
        assert commands[-1]["arguments"] == [[dict(targetType="pet"), dict(targetType="person")]]
        state.camera_live(dict(query, action="end"), "owner")
        rejected(state.camera_live, query, "owner")
        assert [cmd["command"] for cmd in commands] == [
            "sdpOffer", "panRelative", "savePreset", "setTrackingTargets", "end"]


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        check(folder)
    print("Camera tests passed")
