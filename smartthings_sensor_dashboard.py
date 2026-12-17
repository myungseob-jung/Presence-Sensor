#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
import hashlib
import html
import ipaddress
import csv
import io
import json
import os
import re
import secrets
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.cookies import CookieError, SimpleCookie
import traceback
import uuid
import webbrowser
from bisect import bisect_left, bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse, quote
from zoneinfo import ZoneInfo

import holidays

APP_TITLE = "SmartThings 재실 센서 모니터"
APP_VERSION = "0.1.62"
SERVER_PORT = 8765
CAMERA_CLIP_DIR_NAME = "카메라 영상"
CAMERA_CLIP_DEFAULT_DURATION = 10
CAMERA_CLIP_MAX_BYTES = 16 * 1024 * 1024
DEFAULT_LIMIT = 2000
KST = ZoneInfo("Asia/Seoul")
LIVE_HISTORY_RETENTION = timedelta(days=7)
TIMELINE_LIVE_MAX_DEVICES = 8
TIMELINE_LIVE_MAX_GAP = timedelta(minutes=15)
TIMELINE_STATUS_INTERVAL_SECONDS = 1
TIMELINE_CSV_FOLDER = "재실 타임라인"
TIMELINE_CSV_FIELDS = (
    "event_time", "collected_at", "device_id", "device", "component", "capability",
    "attribute", "value", "source", "initial", "raw_json",
)
MAX_DEVICE_HISTORY = 5000
SAFE_CLI_PAGE_LIMIT = 1500
BASE_DIR = Path(__file__).resolve().parent
ERROR_LOG = BASE_DIR / "dashboard_error.log"
REPORT_DIR = BASE_DIR / "reports"
REPORT_EXTRA_FILE = BASE_DIR / "report_extra.json"
CAMERA_MAP_FILE = BASE_DIR / "camera_room_map.json"
IDLE_REVIEW_DB = BASE_DIR / "idle_event_reviews.sqlite3"
HISTORY_REFRESH_DB = BASE_DIR / "history_refresh_cache.sqlite3"
HISTORY_REFRESH_OVERLAP = timedelta(minutes=2)
RAW_ARCHIVE_CONFIG_FILE = BASE_DIR / "raw_archive_config.json"
RESUME_CLI = BASE_DIR / ".resume-smartthings"
RAW_CSV_FALLBACK_DIR = BASE_DIR / "Raw CSV"
RAW_CSV_DIR: Path | None = None
RAW_ARCHIVE_CACHE_BYTES = 32 * 1024 * 1024
APP_SOURCE_HASH = ""
RAW_CSV_FIELDS = (
    "time",
    "deviceId",
    "deviceName",
    "component",
    "capability",
    "attribute",
    "value",
    "unit",
    "epoch",
    "hash",
    "event_identity",
    "raw_json",
)
LEGACY_RAW_CSV_FIELDS = (
    "event_date",
    "event_time",
    "device_id",
    "device_name",
    "component",
    "capability",
    "attribute",
    "value",
    "event_identity",
    "raw_json",
)
IDLE_REVIEW_SCHEMA = """
CREATE TABLE IF NOT EXISTS idle_event_reviews (
    event_id TEXT PRIMARY KEY,
    decision TEXT NOT NULL CHECK (decision IN ('confirmed', 'excluded'))
)
"""
IDLE_REVIEW_NOTES_SCHEMA = """
CREATE TABLE IF NOT EXISTS idle_event_review_notes (
    event_id TEXT PRIMARY KEY,
    firmware_version TEXT NOT NULL,
    remark TEXT NOT NULL
)
"""
IDLE_REVIEW_NOTE_LIMITS = {"firmwareVersion": 100, "remark": 500}
DEFAULT_CAMERA_TOLERANCE_SECONDS = 120
MAX_CAMERA_TOLERANCE_SECONDS = 600
CAMERA_ENTRY_TOLERANCE_FIELDS = ("entryBeforeSeconds", "entryAfterSeconds")
CAMERA_EXIT_TOLERANCE_FIELDS = ("exitBeforeSeconds", "exitAfterSeconds")
CAMERA_TOLERANCE_FIELDS = CAMERA_ENTRY_TOLERANCE_FIELDS + CAMERA_EXIT_TOLERANCE_FIELDS
CAMERA_RULES = {
    "primary": "기준 카메라 우선",
    "any": "하나라도 사람 감지 시 재실",
    "all": "전체 카메라 일치 시 재실",
}
CAMERA_CAPS = {"cameraevent", "imagecapture", "videocapture", "videocapture2", "videostream", "webrtc"}
CAMERA_PRESENT_RULES = {
    "entry_window": ("정탐", "카메라 입실 허용 시간 이내"),
    "exit_window": ("정탐", "카메라 퇴실 전환 허용 시간 이내"),
    "confirmed_occupancy": ("정탐", "허용 시간 이후, 카메라 재실 구간 확인"),
    "after_exit": ("오탐", "카메라 퇴실 허용 시간 이후, 다음 입실 허용 시간 밖"),
    "unconfirmed_exit": ("확인 필요", "허용 시간 이후, 카메라 퇴실 기록 없음"),
    "outside_camera_window": ("오탐", "카메라 재실 구간 및 입·퇴실 허용 시간 밖"),
}
IDLE_CONFIRMED_REASON = "사용자 확정: 설정된 무인시간 중 재실 감지"
REPORT_EXTRA_MAX_IMAGES = 8
REPORT_EXTRA_MAX_DATAURL_CHARS = 12_000_000
ROOM_REPORT_CACHE_SIZE = 16


class DashboardError(RuntimeError):
    pass


class HistoryRateLimited(DashboardError):
    """A history request cannot run yet. Reports can use the CSV archive."""


class ArchiveCaptureDeferred(Exception):
    pass


def idle_judgment_reason(reason: str | None, review_decision: str) -> str:
    if reason and reason.strip():
        return reason
    if review_decision == "confirmed":
        return IDLE_CONFIRMED_REASON
    return ""


def log_error(prefix: str, exc: BaseException) -> None:
    try:
        with ERROR_LOG.open("a", encoding="utf-8") as f:
            f.write("\n" + "=" * 80 + "\n")
            f.write(datetime.now().isoformat() + " " + prefix + "\n")
            f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except Exception:
        pass


def _load_raw_archive_directory() -> Path | None:
    try:
        config = json.loads(RAW_ARCHIVE_CONFIG_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as e:
        log_error("read Raw CSV configuration", e)
        raise RuntimeError(
            f"Raw CSV 설정 파일을 읽을 수 없습니다: {RAW_ARCHIVE_CONFIG_FILE}"
        ) from e

    if not isinstance(config, dict):
        raise RuntimeError("Raw CSV 설정 파일은 JSON 객체여야 합니다.")

    network_path = config.get("networkPath", "")
    if not isinstance(network_path, str):
        raise RuntimeError("Raw CSV 설정의 networkPath는 문자열이어야 합니다.")
    network_path = network_path.strip()
    if not network_path:
        return None

    directory = Path(network_path)
    if not directory.is_absolute():
        raise RuntimeError("Raw CSV networkPath에는 절대 경로를 입력하세요.")
    return directory


RAW_CSV_DIR = _load_raw_archive_directory()
try:
    _raw_config_bytes = RAW_ARCHIVE_CONFIG_FILE.read_bytes()
except FileNotFoundError:
    _raw_config_bytes = b""
except OSError as e:
    log_error("hash Raw CSV configuration", e)
    raise RuntimeError("Raw CSV 설정 파일을 확인할 수 없습니다.") from e
APP_SOURCE_HASH = hashlib.sha256(
    Path(__file__).read_bytes() + b"\0" + _raw_config_bytes
).hexdigest()


def items(obj: Any) -> list[dict[str, Any]]:
    if isinstance(obj, list):
        return [x for x in obj if isinstance(x, dict)]
    if isinstance(obj, dict):
        for k in ("items", "results", "data"):
            if isinstance(obj.get(k), list):
                return [x for x in obj[k] if isinstance(x, dict)]
        if obj:
            return [obj]
    return []


def parse_json_loose(text: str) -> Any:
    text = (text or "").strip()
    if not text:
        return []
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    candidates = []
    if "[" in text and "]" in text:
        candidates.append(text[text.find("["):text.rfind("]") + 1])
    if "{" in text and "}" in text:
        candidates.append(text[text.find("{"):text.rfind("}") + 1])

    for c in candidates:
        try:
            return json.loads(c)
        except json.JSONDecodeError:
            pass
    raise DashboardError("SmartThings CLI JSON 출력 해석 실패\n" + text[-1600:])


def find_cli() -> str | None:
    candidates = [
        os.environ.get("SMARTTHINGS_CLI", ""),
        str(BASE_DIR / "smartthings.exe"),
        str(BASE_DIR / "smartthings"),
        shutil.which("smartthings.exe") or "",
        shutil.which("smartthings") or "",
    ]
    seen = set()
    for c in candidates:
        if not c or c in seen:
            continue
        seen.add(c)
        p = Path(c)
        if p.exists() and p.is_file():
            try:
                if p.stat().st_size == 0:
                    continue
            except OSError:
                pass
            return str(p)
    return None


def cli_environment(account: int):
    if account == 1:
        return None
    # Keep OAuth caches out of the project, including when it lives on a share.
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local") / "PresenceSensor"
    install = hashlib.sha256(str(BASE_DIR).casefold().encode()).hexdigest()[:16]
    home = root / install / f"account-{account}"
    home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("SMARTTHINGS_", "ST_TOKEN"))}
    env.update(USERPROFILE=str(home), HOME=str(home), APPDATA=str(home / "Roaming"),
               LOCALAPPDATA=str(home / "Local"), XDG_CONFIG_HOME=str(home / "config"),
               XDG_DATA_HOME=str(home / "data"), XDG_CACHE_HOME=str(home / "cache"))
    return env


def run_cli(cli: str, args: list[str], timeout: int = 600, *, account: int = 1) -> str:
    try:
        p = subprocess.run(
            [cli] + args + (["--profile", f"presence{account}"] if account != 1 and args != ["--version"] else []),
            env=cli_environment(account),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(BASE_DIR),
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
    except subprocess.TimeoutExpired as e:
        raise DashboardError(
            "SmartThings CLI 응답 시간이 초과되었습니다. "
            "Samsung 계정 로그인 창이 열려 있다면 로그인을 완료한 뒤 다시 시도하세요."
        ) from e
    except OSError as e:
        raise DashboardError(f"SmartThings CLI 실행 실패: {e}") from e

    if p.returncode != 0:
        msg = (p.stderr or p.stdout or "SmartThings CLI 오류").strip()
        raise DashboardError(msg[-2000:])
    return p.stdout


def run_json(cli: str, args: list[str], timeout: int = 600, *, account: int = 1) -> Any:
    return parse_json_loose(run_cli(cli, args, timeout, account=account))


def did(d: dict[str, Any]) -> str:
    return str(d.get("deviceId") or d.get("id") or "")


def label(d: dict[str, Any]) -> str:
    return str(d.get("label") or d.get("name") or did(d) or "(이름 없음)")


def rid(r: dict[str, Any]) -> str:
    return str(r.get("roomId") or r.get("id") or "")


def rname(r: dict[str, Any]) -> str:
    return str(r.get("name") or r.get("label") or "")


def lid(x: dict[str, Any]) -> str:
    return str(x.get("locationId") or x.get("id") or "")


def parse_dt(raw: Any) -> datetime | None:
    return evt_time({"time": raw}) if raw else None


def evt_time(e: dict[str, Any]) -> datetime | None:
    raw = e.get("time") or e.get("timestamp") or e.get("eventTime") or e.get("date")
    if raw is not None:
        try:
            if isinstance(raw, (int, float)):
                v = float(raw)
                if v > 10_000_000_000:
                    v /= 1000.0
                return datetime.fromtimestamp(v, timezone.utc).astimezone(KST)
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=KST)
            return dt.astimezone(KST)
        except Exception:
            pass

    ep = e.get("epoch")
    if isinstance(ep, (int, float)):
        v = float(ep)
        if v > 10_000_000_000:
            v /= 1000.0
        return datetime.fromtimestamp(v, timezone.utc).astimezone(KST)
    return None


def event_key(e: dict[str, Any], *, is_camera: bool = False) -> str | None:
    cap = str(e.get("capability") or e.get("capabilityId") or "")
    attr = str(e.get("attribute") or e.get("attributeName") or "")

    if cap == "illuminanceMeasurement" and (not attr or attr == "illuminance"):
        return "illuminance"
    if cap == "temperatureMeasurement" and (not attr or attr == "temperature"):
        return "temperature"
    if cap == "relativeHumidityMeasurement" and (not attr or attr == "humidity"):
        return "humidity"

    val = str(e.get("value") or "").strip().strip('"').lower()
    if cap.strip().lower() == "cameraevent" and attr.strip().lower() == "event":
        if val == "person":
            return "presence_present"
        if val == "persondisappear":
            return "presence_not_present"

    if is_camera:
        return None

    if cap == "presenceSensor" and (not attr or attr == "presence"):
        if val == "present":
            return "presence_present"
        if val in ("not present", "not_present", "notpresent"):
            return "presence_not_present"

    # Standalone motion sensors report their occupancy through motion events.
    if cap == "motionSensor" and (not attr or attr == "motion"):
        if val == "active":
            return "presence_present"
        if val == "inactive":
            return "presence_not_present"

    return None


COUNT_KEYS = (
    "illuminance",
    "temperature",
    "humidity",
    "presence_present",
    "presence_not_present",
    "presence_total",
    "total",
)

RELEVANT_CAPS = {
    "illuminanceMeasurement",
    "temperatureMeasurement",
    "relativeHumidityMeasurement",
    "presenceSensor",
}


@dataclass(frozen=True)
class ReportSnapshot:
    report: dict[str, Any]
    raw_rows: list[dict[str, Any]]
    history: dict[str, list[dict[str, Any]]]
    archive_revision: int = 0


@dataclass
class TimelineRecording:
    path: Path
    started_at: datetime
    job_id: str
    device_ids: tuple[str, ...]
    seen: set[tuple[str, str, datetime, str]] = field(default_factory=set)
    sampled_devices: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    error: str = ""


@dataclass(frozen=True)
class RawArchiveDay:
    signature: tuple[int, int, int, int]
    events: dict[str, dict[str, Any]]
    legacy: bool


@dataclass(frozen=True)
class IdleEventReview:
    decision: str
    firmware_version: str
    remark: str


@dataclass(frozen=True)
class IdleAnalysisOptions:
    mode: str
    start: str = ""
    end: str = ""
    daily_start: str = "19:00"
    daily_end: str = "07:00"
    day: str = ""
    apply_weekends: bool = False
    apply_holidays: bool = False


@dataclass(frozen=True)
class AutomaticEntryWindow:
    preceding_exit: datetime
    entry: datetime
    earliest: datetime
    latest: datetime
    scope_end: datetime


@dataclass
class ReportSession:
    principal: str = ""
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_report: ReportSnapshot | None = None
    report_generation: int = 0
    timeline_recordings: dict[str, TimelineRecording] = field(default_factory=dict)

    def running(self) -> bool:
        return any(job["status"] in ("queued", "running") and not job.get("superseded")
                   for job in self.jobs.values())

    def make_job_slot(self) -> str:
        for old_id in list(self.jobs)[:-9]:
            if self.jobs[old_id]["status"] not in ("queued", "running"):
                del self.jobs[old_id]
        return uuid.uuid4().hex[:12]

    def share_completed(self, snapshot: ReportSnapshot) -> dict[str, Any]:
        # The caller holds the State lock. Only the read-only snapshot is shared.
        existing = next((key for key, job in self.jobs.items()
                         if job.get("serverCopy") and job.get("_snapshot") is snapshot), None)
        if existing:
            job_id = existing
            self.jobs[job_id] = self.jobs.pop(job_id)
        else:
            job_id = self.make_job_slot()
            result = dict(snapshot.report)
            count = len(result["devices"])
            self.jobs[job_id] = {
                "status": "done", "done": count, "total": count, "message": "서버 화면 복원",
                "result": result, "_snapshot": snapshot, "serverCopy": True,
                "error": None, "superseded": False,
            }
        self.active_report = snapshot
        return {"jobId": job_id, "result": self.jobs[job_id]["result"]}


class State:
    shared_only = False
    def _run_cli(self, args: list[str], timeout: int) -> str:
        return run_cli(self.cli, args, timeout, account=self.account)

    def _run_json(self, args: list[str], timeout: int) -> Any:
        return run_json(self.cli, args, timeout, account=self.account)

    def _configure_storage(self, storage_name: str = "") -> None:
        clean = storage_name.strip()
        if (self.account != 1 and clean and ".." not in clean and clean not in (".", "..")
                and re.fullmatch(r"[가-힣A-Za-z0-9_.-]{2,32}", clean)):
            self.storage_name = clean
        else:
            self.storage_name = str(self.account)
        folder = Path("accounts") / self.storage_name

        def local(path: Path) -> Path:
            return path if self.account == 1 else BASE_DIR / folder / path.name

        self.raw_csv_root = RAW_CSV_DIR
        self.raw_csv_dir = RAW_CSV_DIR
        if self.account != 1 and RAW_CSV_DIR:
            self.raw_csv_dir = RAW_CSV_DIR / folder
        self.raw_csv_fallback_dir = local(RAW_CSV_FALLBACK_DIR)
        self.resume_cli = local(RESUME_CLI)
        self.history_refresh_db = local(HISTORY_REFRESH_DB)
        self.idle_review_db = local(IDLE_REVIEW_DB)
        self.report_dir = local(REPORT_DIR)
        self.report_extra_file = local(REPORT_EXTRA_FILE)
        self.camera_map_file = local(CAMERA_MAP_FILE)
        self.camera_clip_dir = self.raw_csv_fallback_dir / CAMERA_CLIP_DIR_NAME
        self.camera_clip_db = self.camera_clip_dir / "camera_clips.sqlite3"

    def set_storage_name(self, storage_name: str) -> None:
        if self.account == 1:
            return
        with self.lock:
            self._configure_storage(storage_name)

    def __init__(self, demo: bool = False, account: int = 1, storage_name: str = ""):
        if type(account) is not int or account < 1:
            raise ValueError("Invalid account slot")
        self.account = account
        self._configure_storage(storage_name)
        self.demo = demo
        self.cli = None if demo else find_cli()
        self.version = "DEMO" if demo else ""
        self.inventory: dict[str, Any] | None = None
        self.local_session = ReportSession()
        self.history_cache: dict[tuple, dict[str, Any]] = {}
        self.comparison_history_cache: dict[tuple, dict[str, Any]] = {}
        self.camera_backfill_cache: dict[tuple[str, datetime], tuple[datetime, list[dict[str, Any]]]] = {}
        self.camera_backfill_lock = threading.Lock()
        self.camera_preparations: dict[tuple[str, datetime, datetime], dict[str, str]] = {}
        self.timeline_status_lock = threading.Lock()
        self.timeline_status_cache: dict[tuple[str, ...], tuple[float, int, list[dict[str, Any]]]] = {}
        self.lan_views: dict[str, tuple[float, ReportSession]] = {}
        self.interactive_requests = 0
        self.room_report_cache: dict[tuple, ReportSnapshot] = {}
        self.device_caps_cache: dict[str, set[str]] = {}
        # Device Health cache. Report event count와 현재 연결상태는 별도 관리.
        self.device_health_cache: dict[str, dict[str, Any]] = {}
        self.api_lock = threading.Lock()
        self.last_api_call_at = 0.0
        self.history_retry_at = 0.0
        self.raw_archive_lock = threading.RLock()
        self.raw_archive_day_cache: dict[Path, RawArchiveDay] = {}
        self.raw_archive_scheduler_stop = threading.Event()
        self.raw_archive_scheduler_started = False
        self.archive_cursors: dict[str, datetime] = {}
        self.archive_revision = 0
        self.archive_status = "CLI 연결 대기"
        self.archive_wake = threading.Event()
        self.login_lock = threading.Lock()
        self.raw_archive_pending_sync_dates: set[date] = set()
        self.raw_archive_last_storage = ""
        self.lock = threading.RLock()
        self.live_connections = {}
        self.clip_db_lock = threading.RLock()
        self.clip_record_lock = threading.Lock()
        self.clip_recorder_tokens: dict[str, dict[str, Any]] = {}
        self.clip_attempted_events: set[tuple[str, str]] = set()
        self.clip_watcher_started = False

    def status(self) -> dict[str, Any]:
        if self.demo:
            return {
                "appVersion": APP_VERSION,
                "demo": True,
                "cliFound": True,
                "cliPath": "DEMO",
                "cliVersion": "DEMO",
                "inventoryLoaded": self.inventory is not None,
                "rawCsvNetworkConfigured": False,
                "rawCsvConfigPath": str(RAW_ARCHIVE_CONFIG_FILE),
                "rawCsvLastStorage": "",
                "rawCsvPendingSyncDates": [],
            }

        if self.cli and not self.version:
            try:
                self.version = self._run_cli(["--version"], 30).strip()
            except Exception:
                self.version = "확인 실패"

        size = None
        if self.cli:
            try:
                size = Path(self.cli).stat().st_size
            except Exception:
                pass

        with self.lock:
            pending_sync_dates = sorted(
                event_date.isoformat()
                for event_date in self.raw_archive_pending_sync_dates
            )
            last_storage = self.raw_archive_last_storage

        return {
            "appVersion": APP_VERSION,
            "demo": False,
            "cliFound": bool(self.cli),
            "cliPath": self.cli or "",
            "cliVersion": self.version,
            "cliSize": size,
            "inventoryLoaded": self.inventory is not None,
            "rawCsvNetworkConfigured": self.raw_csv_dir is not None,
            "rawCsvPath": str(self.raw_csv_dir or self.raw_csv_fallback_dir),
            "rawCsvConfigPath": str(RAW_ARCHIVE_CONFIG_FILE),
            "rawCsvFallbackPath": str(self.raw_csv_fallback_dir),
            "rawCsvLastStorage": last_storage,
            "archiveStatus": self.archive_status,
            "rawCsvPendingSyncDates": pending_sync_dates,
        }

    def demo_inventory(self) -> dict[str, Any]:
        demo = {
            "데모 홈": {
                "거실": ["거실 FP300", "Smart Plug 거실"],
                "안방": ["안방 센서"],
            },
            "데모 사무실": {
                "사무실": ["기준 센서", "재실 센서 A", "재실 센서 B", "재실 센서 C",
                         "재실 센서 D", "재실 센서 E", "재실 센서 F", "재실 센서 G",
                         "재실 센서 H", "재실 센서 I"],
                "회의실": ["회의실 Presence"],
            },
            "데모 시험실": {
                "시험실": ["시험 센서 1", "시험 센서 2", "시험 센서 3"],
            },
            "데모 공용 공간": {
                "공용 공간": ["Smart Plug 조명", "Presence A", "Presence B"],
            },
            "Office": {
                "Office": ["Office FP300"],
            },
        }
        locations = []
        rooms = []
        devices = []
        n = 0
        for li, (loc_name, room_map) in enumerate(demo.items(), start=1):
            loc_id = f"demo-location-{li:02d}"
            locations.append({"locationId": loc_id, "name": loc_name})
            for ri, (room_name, device_names) in enumerate(room_map.items(), start=1):
                room_id = f"{loc_id}-room-{ri:02d}"
                rooms.append({
                    "roomId": room_id,
                    "name": room_name,
                    "locationId": loc_id,
                    "locationName": loc_name,
                })
                for nm in device_names:
                    n += 1
                    devices.append({
                        "deviceId": f"demo-device-{n:03d}",
                        "label": nm,
                        "roomId": room_id,
                        "roomName": room_name,
                        "locationId": loc_id,
                        "locationName": loc_name,
                        "type": "MATTER",
                    })

        for loc in locations:
            loc["roomCount"] = sum(1 for r in rooms if r["locationId"] == loc["locationId"])
            loc["deviceCount"] = sum(1 for d in devices if d["locationId"] == loc["locationId"])
        for room in rooms:
            room["deviceCount"] = sum(1 for d in devices if d["roomId"] == room["roomId"])

        return {"locations": locations, "rooms": rooms, "devices": devices}

    def logout(self) -> dict[str, Any]:
        """SmartThings CLI session logout + dashboard session/cache reset."""
        if not self.login_lock.acquire(blocking=False):
            raise DashboardError("SmartThings 연결이 진행 중입니다.")
        try:
            return self._logout()
        finally:
            self.login_lock.release()

    def _logout(self) -> dict[str, Any]:
        cli_message = "로그아웃 완료"
        cli_ok = True

        if not self.demo and self.cli:
            try:
                out = self._run_cli(["logout"], 60).strip()
                if out:
                    cli_message = out
            except Exception as e:
                # CLI가 이미 로그아웃 상태여도 Dashboard local state는 반드시 초기화한다.
                log_error("explicit logout", e)
                cli_ok = False
                cli_message = f"CLI 로그아웃 응답: {e}"

        self._clear_session(clear_saved_history=True)

        return {
            "ok": cli_ok,
            "message": cli_message,
            "appVersion": APP_VERSION,
        }

    def _clear_session(self, *, clear_saved_history: bool = False) -> None:
        with self.lock:
            if clear_saved_history and not self.demo:
                try:
                    self.resume_cli.unlink(missing_ok=True)
                except OSError as exc:
                    log_error("remove CLI resume flag", exc)
            self.inventory = None
            self.live_connections.clear()
            self.archive_cursors.clear()
            self.archive_status = "CLI 연결 대기"
            for _, view in self.lan_views.values():
                view.report_generation += 1
            self.lan_views.clear()
            self.local_session.report_generation += 1
            self.local_session = ReportSession()
            # In-flight lookups hold the old history caches after the session ends.
            self.history_cache = {}
            self.comparison_history_cache = {}
            self.camera_backfill_cache = {}
            self.camera_preparations = {}
            self.timeline_status_cache = {}
            self.room_report_cache.clear()
            self.device_caps_cache.clear()
            self.device_health_cache.clear()
            if clear_saved_history and not self.demo and self.history_refresh_db.exists():
                try:
                    with closing(sqlite3.connect(self.history_refresh_db, timeout=0.25)) as db, db:
                        db.execute("DELETE FROM history_cache")
                except (OSError, sqlite3.Error) as e:
                    log_error("clear saved SmartThings history cache", e)

    def load_inventory(self, force_login: bool = False) -> dict[str, Any]:
        if not self.login_lock.acquire(blocking=False):
            raise DashboardError("서버 PC에서 SmartThings 연결이 진행 중입니다.")
        try:
            return self._load_inventory(force_login)
        finally:
            self.login_lock.release()

    def _load_inventory(self, force_login: bool) -> dict[str, Any]:
        if self.demo:
            inv = self.demo_inventory()
            with self.lock:
                self.inventory = inv
            return inv

        if not self.cli:
            raise DashboardError(
                "SmartThings CLI를 찾지 못했습니다. smartthings.exe를 대시보드 폴더에 두거나 PATH에 추가하세요."
            )

        self.resume_cli.parent.mkdir(parents=True, exist_ok=True)
        if force_login:
            try:
                self._run_cli(["logout"], 60)
            except Exception as e:
                raise DashboardError("이전 CLI 세션을 종료하지 못했습니다. 연결을 다시 시도하세요.") from e
            self._clear_session(clear_saved_history=True)

        locations_raw = items(self._run_json(["locations", "-j"], 300))
        devices_raw = items(self._run_json(["devices", "-j"], 300))

        location_name = {lid(x): str(x.get("name") or "(이름 없는 장소)") for x in locations_raw}

        rooms: list[dict[str, Any]] = []
        for loc in locations_raw:
            locid = lid(loc)
            if not locid:
                continue
            room_items = items(
                self._run_json(["locations:rooms", "-l", locid, "-j"], 180)
            )
            for room in room_items:
                rr = dict(room)
                rr.setdefault("locationId", locid)
                rr["locationName"] = location_name.get(locid, "")
                rooms.append(rr)

        room_by_id = {rid(r): r for r in rooms if rid(r)}
        selected = []
        for d in devices_raw:
            room_id = str(d.get("roomId") or "")
            if str(d.get("type") or "").upper() == "HUB":
                continue
            rr = room_by_id.get(room_id, {})
            device_location = str(d.get("locationId") or rr.get("locationId") or "")
            if not rr and (device_location not in location_name or not self._is_camera_device(d, [])):
                continue
            dd = dict(d)
            dd["roomName"] = rname(rr)
            dd["locationId"] = device_location
            dd["locationName"] = location_name.get(dd["locationId"], "")
            selected.append(dd)

        locations_out = []
        for loc in locations_raw:
            locid = lid(loc)
            if not locid:
                continue
            locations_out.append({
                "locationId": locid,
                "name": str(loc.get("name") or "(이름 없는 장소)"),
                "roomCount": sum(1 for r in rooms if str(r.get("locationId") or "") == locid),
                "deviceCount": sum(1 for d in selected if str(d.get("locationId") or "") == locid),
            })

        rooms_out = []
        for r in rooms:
            room_id = rid(r)
            if not room_id or not rname(r):
                continue
            rooms_out.append({
                "roomId": room_id,
                "name": rname(r),
                "locationId": str(r.get("locationId") or ""),
                "locationName": str(r.get("locationName") or ""),
                "deviceCount": sum(1 for d in selected if str(d.get("roomId") or "") == room_id),
            })

        locations_out.sort(key=lambda x: x["name"].lower())
        rooms_out.sort(key=lambda x: (x["locationName"].lower(), x["name"].lower()))
        selected.sort(key=lambda x: (
            x.get("locationName", "").lower(),
            x.get("roomName", "").lower(),
            label(x).lower(),
        ))

        inv = {"locations": locations_out, "rooms": rooms_out, "devices": selected}
        with self.lock:
            if self.inventory is not None and inv != self.inventory:
                self._clear_session()
            self.inventory = inv
            self.archive_status = "자동 수집 준비"
            try:
                self.resume_cli.touch()
            except OSError as exc:
                log_error("save CLI resume flag", exc)
            self.archive_wake.set()
        return inv

    def _extract_capabilities(self, obj: dict[str, Any]) -> set[str]:
        caps: set[str] = set()
        components = obj.get("components")
        if isinstance(components, list):
            for comp in components:
                if not isinstance(comp, dict):
                    continue
                for cap in comp.get("capabilities") or []:
                    if isinstance(cap, dict):
                        cid = cap.get("id") or cap.get("capabilityId")
                    else:
                        cid = cap
                    if cid:
                        caps.add(str(cid))
        return caps

    def sensor_capabilities(self, d: dict[str, Any]) -> set[str] | None:
        device_id = did(d)
        if not device_id:
            return None

        caps = self._extract_capabilities(d)
        if caps:
            return caps & RELEVANT_CAPS

        if device_id in self.device_caps_cache:
            return self.device_caps_cache[device_id]

        if self.demo:
            result = set() if "Smart Plug" in label(d) else {"presenceSensor", "illuminanceMeasurement"}
            self.device_caps_cache[device_id] = result
            return result

        try:
            detail_obj = self._run_json(["devices", device_id, "-j"], 120)
            detail_list = items(detail_obj)
            detail = detail_list[0] if detail_list else (detail_obj if isinstance(detail_obj, dict) else {})
            caps = self._extract_capabilities(detail)
            result = caps & RELEVANT_CAPS
            self.device_caps_cache[device_id] = result
            return result
        except Exception as e:
            log_error(f"capability check {label(d)}", e)
            return None

    def demo_history(self, d: dict[str, Any], start: datetime, end: datetime) -> list[dict[str, Any]]:
        seed = sum(ord(c) for c in label(d))
        evs = []
        h = 0
        t = start
        while t < end:
            base = t + timedelta(minutes=(seed + h * 11) % 45)
            evs.append({
                "time": base.astimezone(timezone.utc).isoformat(),
                "capability": "temperatureMeasurement",
                "attribute": "temperature",
                "value": 24 + ((seed + h) % 70) / 10,
            })
            if h % 2 == 0:
                evs.append({
                    "time": (base + timedelta(minutes=2)).astimezone(timezone.utc).isoformat(),
                    "capability": "relativeHumidityMeasurement",
                    "attribute": "humidity",
                    "value": 40 + ((seed + h) % 15),
                })
            for k in range(2 + ((seed + h) % 5)):
                tt = base + timedelta(minutes=5 + k * 6)
                if tt < end:
                    evs.append({
                        "time": tt.astimezone(timezone.utc).isoformat(),
                        "capability": "illuminanceMeasurement",
                        "attribute": "illuminance",
                        "value": (seed + h * 27 + k * 41) % 700,
                    })
            if h % 3 == 0:
                evs.append({
                    "time": (base + timedelta(minutes=9)).astimezone(timezone.utc).isoformat(),
                    "capability": "presenceSensor",
                    "attribute": "presence",
                    "value": "present",
                })
                evs.append({
                    "time": (base + timedelta(minutes=39)).astimezone(timezone.utc).isoformat(),
                    "capability": "presenceSensor",
                    "attribute": "presence",
                    "value": "not present",
                })
            h += 1
            t += timedelta(hours=1)

        for e in evs:
            e.setdefault("deviceId", did(d))
            e.setdefault("deviceName", label(d))
            e.setdefault("component", "main")
        return evs

    def fetch_device_histories_range(
        self,
        devices: list[dict[str, Any]],
        start: datetime,
        end: datetime,
        per_device_limit: int = MAX_DEVICE_HISTORY,
        progress_cb=None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Page backwards from end and keep only events where start <= time < end."""
        if end <= start:
            return {did(device): [] for device in devices}

        # With -A, CLI 2.1.2 can return just the first 100 earlier events in a busy range.
        # Use the before-only paginator so a short after-page cannot hide recent events.
        # Read one page first. Many sensors reach the requested start in that page.
        return self.fetch_device_histories(
            devices, start, end, per_device_limit, progress_cb, first_page_limit=300,
        )

    def _history_range_view(
        self,
        data: dict[str, list[dict[str, Any]]],
        start: datetime,
        end: datetime,
        per_device_limit: int,
    ) -> dict[str, list[dict[str, Any]]]:
        filtered = self._filter_history_to_range(data, start, end)
        return {
            device_id: self._trim_device_events(evs, per_device_limit)
            for device_id, evs in filtered.items()
        }

    def _device_history_page(
        self,
        device: dict[str, Any],
        before: datetime,
        limit: int,
        max_retries: int = 8,
        *,
        timeout: int = 240,
        background: bool = False,
        check_connection=None,
    ) -> list[dict[str, Any]]:
        """
        Fast history page.

        Important:
        - Do NOT pass -A/after to SmartThings CLI.
          The CLI source checks history.items[0].epoch only when params.after is set;
          omitting -A avoids the observed empty-page epoch bug path.
        - limit stays <= 1500 (= 300 x 5 API requests), so the CLI does not show
          the >6 requests warning prompt.
        """
        if self.demo:
            raise RuntimeError("_device_history_page is not used in demo mode")

        device_id = did(device)
        limit = max(1, min(int(limit), 1500))

        attempt = 0
        while attempt < max_retries:
            # Background retries must never own api_lock while waiting. Interactive
            # reports use the archive immediately instead of joining the retry queue.
            if background:
                while (remaining := self.history_retry_at - time.monotonic()) > 0:
                    check_connection()
                    time.sleep(min(1.0, remaining))
                self._yield_to_reports(check_connection)
            with self.api_lock:
                if self.history_retry_at > time.monotonic():
                    if background:
                        continue
                    raise HistoryRateLimited("SmartThings 이력 요청 제한(429)")
                attempt += 1
                if check_connection:
                    check_connection()
                # Only pace CLI invocations lightly. Each CLI call already performs
                # several API page requests internally.
                elapsed = time.time() - self.last_api_call_at
                min_interval = 0.15
                if elapsed < min_interval:
                    time.sleep(min_interval - elapsed)

                try:
                    obj = self._run_json(
                        [
                            "devices:history",
                            device_id,
                            "-B", before.isoformat(),
                            "-L", str(limit),
                            "-j",
                        ],
                        timeout,
                    )
                    self.last_api_call_at = time.time()
                    evs = items(obj)

                    for e in evs:
                        e.setdefault("deviceId", device_id)
                        e.setdefault("deviceName", label(device))
                    return evs

                except DashboardError as e:
                    self.last_api_call_at = time.time()
                    text = str(e)

                    is_429 = (
                        "TooManyRequest" in text
                        or "Too Many Requests" in text
                        or re.search(r"\b429\b", text)
                    )
                    epoch_bug = (
                        "Cannot read properties of undefined" in text
                        and "epoch" in text
                    ) or "reading 'epoch'" in text

                    if epoch_bug:
                        # With no -A this should normally not happen.
                        # Retry once with a single API page (300) as a conservative fallback.
                        if limit > 300:
                            limit = 300
                            continue
                        raise

                    if not is_429:
                        raise

                    m = re.search(r"retry in\s+(\d+)\s*(?:millis|ms)", text, re.I)
                    wait_s = (max(1.0, int(m.group(1)) / 1000.0 + 0.8)
                              if m else min(60.0, 5.0 * attempt))
                    self.history_retry_at = time.monotonic() + wait_s
                    if not background or attempt >= max_retries:
                        raise HistoryRateLimited("SmartThings 이력 요청 제한(429)") from e

        return []

    @staticmethod
    def _event_identity(e: dict[str, Any]) -> tuple:
        return (
            str(e.get("deviceId") or ""),
            e.get("epoch"),
            e.get("hash"),
            str(e.get("time") or e.get("timestamp") or ""),
            str(e.get("capability") or e.get("capabilityId") or ""),
            str(e.get("attribute") or e.get("attributeName") or ""),
            json.dumps(e.get("value"), ensure_ascii=False, sort_keys=True, default=str),
        )

    def _trim_device_events(
        self,
        events: list[dict[str, Any]],
        limit: int,
    ) -> list[dict[str, Any]]:
        unique = {}
        for e in events:
            unique[self._event_identity(e)] = e

        def sort_key(e: dict[str, Any]) -> float:
            dt = evt_time(e)
            return dt.timestamp() if dt else 0.0

        return sorted(unique.values(), key=sort_key, reverse=True)[:limit]

    def _choose_fast_batch(self, device_count: int) -> int:
        """
        Keep the first pass under ~40 underlying API requests.
        SmartThings history endpoint returns max 300 items/request.

        Examples:
          1~8 devices  -> 1500 (5 API requests/CLI call)
          9~10        -> 1200 (4)
          11~13       ->  900 (3)
          14~20       ->  600 (2)
          >20         ->  300 (1)
        """
        n = max(1, int(device_count))
        requests_per_device = max(1, min(5, 40 // n))
        return requests_per_device * 300

    def fetch_device_histories(
        self,
        devices: list[dict[str, Any]],
        start: datetime,
        end: datetime,
        per_device_limit: int = MAX_DEVICE_HISTORY,
        progress_cb=None,
        *,
        first_page_limit: int = SAFE_CLI_PAGE_LIMIT,
        page_options: dict[str, Any] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Device당 최대 5000건을 지원하는 fast mode.

        Real CLI:
        - One CLI invocation retrieves up to dynamic batch (300~1500).
        - Only -B(before) is passed; -A(after) is intentionally omitted.
        - Python filters events to start <= time < end.
        - If one page is full and still hasn't reached start, cursor moves backward
          and another batch is fetched.
        """
        per_device_limit = max(100, min(int(per_device_limit), MAX_DEVICE_HISTORY))

        # Demo is generated directly and does not need CLI-style paging.
        if self.demo:
            result = {}
            for idx, d in enumerate(devices, start=1):
                if progress_cb:
                    progress_cb(
                        idx - 1, len(devices),
                        f"{label(d)} Demo History 조회 중 ({idx}/{len(devices)})",
                    )
                result[did(d)] = self._trim_device_events(
                    self.demo_history(d, start, end),
                    per_device_limit,
                )
            if progress_cb:
                progress_cb(len(devices), len(devices), "Device History 조회 완료")
            return result

        batch_limit = self._choose_fast_batch(len(devices))
        result: dict[str, list[dict[str, Any]]] = {did(d): [] for d in devices}

        total_devices = len(devices)

        for index, d in enumerate(devices, start=1):
            device_id = did(d)
            collected: list[dict[str, Any]] = []
            cursor = end
            page_no = 0

            while len(collected) < per_device_limit:
                page_no += 1
                remaining = per_device_limit - len(collected)
                page_limit = first_page_limit if page_no == 1 else batch_limit
                request_limit = min(batch_limit, remaining, page_limit)

                if progress_cb:
                    progress_cb(
                        index - 1,
                        total_devices,
                        f"{label(d)} 조회 중 ({index}/{total_devices}) · "
                        f"{len(collected)}/{per_device_limit}건 · "
                        f"배치 {request_limit}",
                    )

                page = self._device_history_page(
                    d,
                    cursor,
                    request_limit,
                    **(page_options or {}),
                )

                if not page:
                    break

                valid_times = []
                in_range = []

                for e in page:
                    dt = evt_time(e)
                    if dt is None:
                        continue
                    valid_times.append(dt)
                    if start <= dt < end:
                        in_range.append(e)

                collected.extend(in_range)
                collected = self._trim_device_events(collected, per_device_limit)

                if not valid_times:
                    break

                oldest = min(valid_times)

                # Reached requested start boundary.
                if oldest <= start:
                    break

                # Short page = no more history available.
                if len(page) < request_limit:
                    break

                # Move cursor strictly older to prevent inclusive-boundary duplicates.
                cursor = oldest - timedelta(milliseconds=1)

            result[device_id] = self._trim_device_events(
                collected,
                per_device_limit,
            )

        if progress_cb:
            total_events = sum(len(v) for v in result.values())
            progress_cb(
                total_devices,
                total_devices,
                f"Device History 조회 완료 · {total_events}건 · Fast batch {batch_limit}",
            )

        return result

    def _select_devices(
        self,
        location_id: str,
        room_id: str,
    ) -> tuple[list[dict[str, Any]], list[str], str]:
        if self.inventory is None:
            raise DashboardError("먼저 SmartThings에 연결하세요.")

        inv = self.inventory or {"locations": [], "rooms": [], "devices": []}
        locations = inv.get("locations", [])
        rooms = inv.get("rooms", [])
        devices = inv.get("devices", [])

        loc = next((x for x in locations if str(x.get("locationId") or "") == location_id), None)
        if not loc:
            raise DashboardError("선택한 장소(Location)를 찾지 못했습니다. SmartThings 연결/새로고침을 다시 실행하세요.")

        location_name = str(loc.get("name") or "")
        location_rooms = [r for r in rooms if str(r.get("locationId") or "") == location_id]

        if room_id == "__ALL__" or not room_id:
            selected_rooms = location_rooms
            room_ids = {str(r.get("roomId") or "") for r in selected_rooms}
            selected_devices = [
                d for d in devices
                if str(d.get("locationId") or "") == location_id
                and str(d.get("roomId") or "") in room_ids
            ]
        else:
            room = next((
                r for r in location_rooms
                if str(r.get("roomId") or "") == room_id
            ), None)
            if not room:
                raise DashboardError("선택한 Room을 찾지 못했습니다.")
            selected_rooms = [room]
            selected_devices = [
                d for d in devices
                if str(d.get("locationId") or "") == location_id
                and str(d.get("roomId") or "") == room_id
            ]

        room_names = [str(r.get("name") or "") for r in selected_rooms]
        return selected_devices, room_names, location_name

    def _merge_history_data(
        self,
        base: dict[str, list[dict[str, Any]]],
        extra: dict[str, list[dict[str, Any]]],
    ) -> dict[str, list[dict[str, Any]]]:
        merged: dict[str, list[dict[str, Any]]] = {}
        for device_id in set(base) | set(extra):
            unique = {}
            for e in base.get(device_id, []) + extra.get(device_id, []):
                unique[self._event_identity(e)] = e
            merged[device_id] = list(unique.values())
        return merged

    def _raw_event_identity(self, event: dict[str, Any]) -> str:
        identity = json.dumps(
            self._event_identity(event),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    @staticmethod
    def _raw_archive_signature(st: os.stat_result) -> tuple[int, int, int, int]:
        return st.st_ctime_ns, st.st_ino, st.st_mtime_ns, st.st_size

    def _read_raw_archive_day(self, path: Path) -> RawArchiveDay:
        events = {}
        try:
            signature = self._raw_archive_signature(path.stat())
            cached = self.raw_archive_day_cache.pop(path, None)
            if cached is not None and cached.signature == signature:
                self.raw_archive_day_cache[path] = cached
                return cached
            with path.open("r", encoding="utf-8-sig", newline="") as source:
                opened_signature = self._raw_archive_signature(os.fstat(source.fileno()))
                reader = csv.DictReader(source)
                fieldnames = tuple(reader.fieldnames or ())
                if fieldnames not in (RAW_CSV_FIELDS, LEGACY_RAW_CSV_FIELDS):
                    raise DashboardError(
                        f"Raw CSV 열 형식이 올바르지 않습니다: {path.name}"
                    )
                legacy_format = fieldnames == LEGACY_RAW_CSV_FIELDS
                for row in reader:
                    raw_json = row.get("raw_json")
                    identity = row.get("event_identity")
                    if not raw_json or not identity:
                        raise DashboardError(
                            f"Raw CSV 이벤트 행이 비어 있습니다: {path.name}"
                        )
                    event = json.loads(raw_json)
                    if not isinstance(event, dict):
                        raise DashboardError(
                            f"Raw CSV 이벤트 형식이 올바르지 않습니다: {path.name}"
                        )
                    event.setdefault(
                        "deviceId",
                        row.get("device_id" if legacy_format else "deviceId") or "",
                    )
                    event_time = evt_time(event)
                    if event_time is None or event_time.date().isoformat() != path.stem:
                        raise DashboardError(
                            f"Raw CSV 날짜와 이벤트 시각이 일치하지 않습니다: {path.name}"
                        )
                    if (
                        not legacy_format
                        and row.get("time") != event_time.strftime("%Y-%m-%d %H:%M:%S")
                    ):
                        raise DashboardError(
                            f"Raw CSV 표시 시각이 원본 이벤트와 일치하지 않습니다: {path.name}"
                        )
                    if self._raw_event_identity(event) != identity:
                        raise DashboardError(
                            f"Raw CSV 이벤트 식별값이 올바르지 않습니다: {path.name}"
                        )
                    events[identity] = event
            day = RawArchiveDay(signature, events, legacy_format)
            # Windows can report a different creation time for a path and its open handle.
            if (
                opened_signature[1:] == signature[1:]
                and signature == self._raw_archive_signature(path.stat())
                and signature[-1] <= RAW_ARCHIVE_CACHE_BYTES
            ):
                self.raw_archive_day_cache[path] = day
                while (
                    len(self.raw_archive_day_cache) > ROOM_REPORT_CACHE_SIZE
                    or sum(item.signature[-1] for item in self.raw_archive_day_cache.values()) > RAW_ARCHIVE_CACHE_BYTES
                ):
                    del self.raw_archive_day_cache[next(iter(self.raw_archive_day_cache))]
        except DashboardError:
            raise
        except (OSError, UnicodeError, csv.Error, json.JSONDecodeError) as e:
            log_error("read raw history archive", e)
            raise DashboardError(
                f"Raw CSV 파일을 읽을 수 없습니다: {path.name}"
            ) from e
        return day

    def _raw_archive_directories(self) -> list[Path]:
        directories = []
        for directory in (self.raw_csv_dir, self.raw_csv_fallback_dir):
            if directory is not None and directory not in directories:
                directories.append(directory)
        return directories

    def _write_raw_archive_day(
        self,
        event_date: date,
        events: dict[str, dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        directories = self._raw_archive_directories()
        primary_directory = directories[0]
        filename = f"{event_date.isoformat()}.csv"
        stored_days = {}
        merged = {}
        for directory in directories:
            path = directory / filename
            try:
                if path.exists():
                    day = self._read_raw_archive_day(path)
                    stored_days[directory] = day
                    merged.update(day.events)
            except DashboardError as e:
                if (
                    directory == primary_directory
                    and len(directories) > 1
                    and isinstance(e.__cause__, OSError)
                ):
                    log_error("read primary Raw CSV archive; trying local fallback", e)
                    continue
                raise
            except OSError as e:
                if directory == primary_directory and len(directories) > 1:
                    log_error("check primary Raw CSV archive; trying local fallback", e)
                    continue
                raise DashboardError(
                    f"Raw CSV 파일을 확인할 수 없습니다: {path.name}"
                ) from e

        merged.update(events)
        last_error = None
        for index, directory in enumerate(directories):
            try:
                stored = stored_days.get(directory)
                if stored is None or stored.legacy or stored.events != merged:
                    self._write_raw_archive_day_file(directory / filename, event_date, merged)
                    with self.lock:
                        self.archive_revision += 1
                with self.lock:
                    if self.raw_csv_dir is None:
                        self.raw_archive_last_storage = "local"
                    elif directory == self.raw_csv_dir:
                        self.raw_archive_pending_sync_dates.discard(event_date)
                        self.raw_archive_last_storage = (
                            "fallback"
                            if self.raw_archive_pending_sync_dates
                            else "network"
                        )
                    else:
                        self.raw_archive_pending_sync_dates.add(event_date)
                        self.raw_archive_last_storage = "fallback"
                return merged
            except DashboardError as e:
                if index == 0 and len(directories) > 1 and isinstance(e.__cause__, OSError):
                    last_error = e
                    log_error("write primary Raw CSV archive; using local fallback", e)
                    continue
                raise

        if last_error is not None:
            raise last_error
        return merged

    def _write_raw_archive_day_file(
        self,
        path: Path,
        event_date: date,
        events: dict[str, dict[str, Any]],
    ) -> None:
        temp_path = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8-sig",
                newline="",
                dir=path.parent,
                prefix=f".{event_date.isoformat()}-",
                suffix=".tmp",
                delete=False,
            ) as output:
                temp_path = Path(output.name)
                writer = csv.DictWriter(output, fieldnames=RAW_CSV_FIELDS)
                writer.writeheader()
                for identity, event in sorted(
                    events.items(),
                    key=lambda item: (
                        str(evt_time(item[1]) or ""),
                        did(item[1]),
                        item[0],
                    ),
                    reverse=True,
                ):
                    event_time = evt_time(event)
                    value = event.get("value")
                    value_text = (
                        json.dumps(value, ensure_ascii=False, sort_keys=True)
                        if isinstance(value, (dict, list))
                        else "" if value is None else str(value)
                    )
                    writer.writerow({
                        "time": event_time.strftime("%Y-%m-%d %H:%M:%S") if event_time else "",
                        "deviceId": did(event),
                        "deviceName": str(event.get("deviceName") or ""),
                        "component": str(event.get("component") or event.get("componentId") or "main"),
                        "capability": str(event.get("capability") or event.get("capabilityId") or ""),
                        "attribute": str(event.get("attribute") or event.get("attributeName") or ""),
                        "value": value_text,
                        "unit": str(event.get("unit") or ""),
                        "epoch": "" if event.get("epoch") is None else event.get("epoch"),
                        "hash": str(event.get("hash") or ""),
                        "event_identity": identity,
                        "raw_json": json.dumps(
                            event,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            default=str,
                        ),
                    })
            os.replace(temp_path, path)
            self.raw_archive_day_cache.pop(path, None)
            temp_path = None
        except (OSError, csv.Error) as e:
            log_error("write raw history archive", e)
            raise DashboardError(
                f"Raw CSV 파일을 저장할 수 없습니다: {path.name}"
            ) from e
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError as e:
                    log_error("remove temporary raw history archive", e)

    def _save_raw_history(
        self,
        data: dict[str, list[dict[str, Any]]],
        start: datetime,
        end: datetime,
    ) -> dict[date, dict[str, dict[str, Any]]]:
        daily_events: dict[date, dict[str, dict[str, Any]]] = defaultdict(dict)
        for device_id, device_events in data.items():
            for raw_event in device_events:
                event = dict(raw_event)
                event.setdefault("deviceId", device_id)
                event_time = evt_time(event)
                if event_time is None or not start <= event_time < end:
                    continue
                identity = self._raw_event_identity(event)
                daily_events[event_time.date()][identity] = event

        archived_days = {}
        for event_date, events in daily_events.items():
            archived_days[event_date] = self._write_raw_archive_day(event_date, events)
        return archived_days

    def _load_raw_history(
        self,
        device_ids: set[str],
        start: datetime,
        end: datetime,
        *,
        cached_days: dict[date, dict[str, dict[str, Any]]] | None = None,
        missing_days: set[date] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        archived = {device_id: [] for device_id in device_ids}
        current_date = start.date()
        last_date = (end - timedelta(microseconds=1)).date()
        directories = self._raw_archive_directories()
        primary_directory = directories[0]
        cached_days = cached_days or {}
        while current_date <= last_date:
            if current_date in cached_days:
                day_events = cached_days[current_date]
            else:
                day_events = {}
                for directory in directories:
                    path = directory / f"{current_date.isoformat()}.csv"
                    try:
                        if path.exists():
                            day_events.update(self._read_raw_archive_day(path).events)
                    except DashboardError as e:
                        if (
                            directory == primary_directory
                            and len(directories) > 1
                            and isinstance(e.__cause__, OSError)
                        ):
                            log_error("read primary Raw CSV archive; trying local fallback", e)
                            continue
                        raise
                    except OSError as e:
                        if directory == primary_directory and len(directories) > 1:
                            log_error("check primary Raw CSV archive; trying local fallback", e)
                            continue
                        raise DashboardError(
                            f"Raw CSV 파일을 확인할 수 없습니다: {path.name}"
                        ) from e

            has_selected_events = False
            for event in day_events.values():
                device_id = did(event)
                if device_id not in archived:
                    continue
                event_time = evt_time(event)
                if event_time is not None and start <= event_time < end:
                    archived[device_id].append(event)
                    has_selected_events = True
            if not has_selected_events and missing_days is not None:
                missing_days.add(current_date)
            current_date += timedelta(days=1)
        return archived

    def _archive_and_merge_history(
        self,
        data: dict[str, list[dict[str, Any]]],
        start: datetime,
        end: datetime,
        per_device_limit: int,
        missing_days: set[date] | None = None,
    ) -> tuple[dict[str, list[dict[str, Any]]], int]:
        with self.raw_archive_lock:
            current = self._history_range_view(data, start, end, per_device_limit)
            cached_days = self._save_raw_history(current, start, end)
            archived = self._load_raw_history(
                set(current),
                start,
                end,
                cached_days=cached_days,
                missing_days=missing_days,
            )
            # The limit controls CLI work only. Never evict older CSV events
            # when the live window already fills the per-device allowance.
            merged = {}
            for device_id, rows in archived.items():
                combined = rows + current[device_id]
                merged[device_id] = self._trim_device_events(combined, len(combined))
        current_identities = {
            device_id: {
                self._event_identity(event)
                for event in events
            }
            for device_id, events in current.items()
        }
        restored = sum(
            1
            for device_id, events in merged.items()
            for event in events
            if self._event_identity(event) not in current_identities.get(device_id, set())
        )
        return merged, restored

    def _yield_to_reports(self, check_session) -> None:
        # Wait between pages, never while holding api_lock. Allow one page
        # after a bounded wait even if interactive work is continuous.
        deadline = time.monotonic() + 30
        while True:
            check_session()
            with self.lock:
                busy = (self.interactive_requests or self.local_session.running()
                        or any(session.running() for _, session in self.lan_views.values()))
            if not busy or time.monotonic() >= deadline:
                return
            self.raw_archive_scheduler_stop.wait(0.2)

    def _capture_raw_history(self, now: datetime | None = None) -> None:
        end = now or datetime.now(KST)
        with self.lock:
            inventory = self.inventory
            if self.demo or not inventory:
                return
            devices = {did(d): d for d in inventory["devices"] if did(d)}
            cursors = self.archive_cursors.copy()
            self.archive_status = f"자동 수집 중 · {len(devices)}대"

        def check_session() -> None:
            if self.inventory is not inventory or self.raw_archive_scheduler_stop.is_set():
                raise ArchiveCaptureDeferred

        # Keep a separate watermark for each device. A failed fetch or disk write
        # must not advance it. Re-read an overlap for delayed SmartThings events.
        earliest = end - LIVE_HISTORY_RETENTION
        collected = {}
        failures = 0
        for device_id, device in devices.items():
            check_session()
            start = max(earliest, cursors.get(device_id, earliest) - HISTORY_REFRESH_OVERLAP)
            if start >= end:
                start = earliest
            try:
                cursor = end
                events = []
                while cursor > start:
                    check_session()
                    batch = self.fetch_device_histories(
                        [device], start, cursor, per_device_limit=MAX_DEVICE_HISTORY,
                        first_page_limit=300, page_options={"check_connection": check_session, "background": True},
                    )[device_id]
                    events.extend(batch)
                    if len(batch) < MAX_DEVICE_HISTORY:
                        break
                    # Continue beyond the interactive report's size limit.
                    oldest = min((dt for event in batch if (dt := evt_time(event)) is not None), default=None)
                    if oldest is None or oldest >= cursor:
                        raise DashboardError("Raw CSV 이력 조회 시각이 갱신되지 않았습니다.")
                    cursor = oldest
                collected[device_id] = events
            except ArchiveCaptureDeferred:
                raise
            except Exception as exc:
                failures += 1
                log_error("automatic raw history device", exc)

        with self.raw_archive_lock:
            check_session()
            self._save_raw_history(collected, earliest, end)
        with self.lock:
            check_session()
            self.archive_cursors.update(dict.fromkeys(collected, end))
            self.archive_status = (
                f"자동 수집 {end:%m-%d %H:%M} · {len(collected)}/{len(devices)}대"
                + (f" · {failures}대 재시도 예정" if failures else "")
            )

    def start_raw_archive_scheduler(self, delay: float = 0) -> None:
        if self.demo:
            return
        with self.lock:
            if self.raw_archive_scheduler_started:
                return
            self.raw_archive_scheduler_started = True

        def run() -> None:
            if delay and self.raw_archive_scheduler_stop.wait(delay):
                return
            if self.cli and self.resume_cli.is_file() and self.inventory is None and not self.login_lock.locked():
                try:
                    self.load_inventory()
                except Exception as exc:
                    log_error("resume SmartThings CLI", exc)
                    if not self.inventory:
                        self.archive_status = "CLI 자동 연결 실패 · 서버 PC에서 연결하세요"
            while not self.raw_archive_scheduler_stop.is_set():
                self.archive_wake.wait(300)
                self.archive_wake.clear()
                if self.raw_archive_scheduler_stop.is_set():
                    break
                try:
                    self._capture_raw_history()
                except ArchiveCaptureDeferred:
                    continue
                except Exception as exc:
                    log_error("automatic raw history", exc)
                    self.archive_status = "자동 수집 실패 · 5분 후 재시도"

        threading.Thread(target=run, name=f"raw-history-archive-{self.account}", daemon=True).start()
        self.start_camera_clip_watcher()

    def _filter_history_to_range(
        self,
        data: dict[str, list[dict[str, Any]]],
        start: datetime,
        end: datetime,
    ) -> dict[str, list[dict[str, Any]]]:
        filtered: dict[str, list[dict[str, Any]]] = {}
        for device_id, evs in data.items():
            keep = []
            for e in evs:
                dt = evt_time(e)
                if dt is not None and start <= dt < end:
                    keep.append(e)
            filtered[device_id] = keep
        return filtered

    @staticmethod
    def _live_history_cutoff() -> datetime:
        return datetime.now(KST).replace(second=0, microsecond=0) - LIVE_HISTORY_RETENTION

    def _load_saved_history_cache(self, key: tuple) -> dict[str, Any] | None:
        if not self.history_refresh_db.is_file():
            return None
        try:
            with closing(sqlite3.connect(self.history_refresh_db, timeout=0.25)) as db:
                row = db.execute(
                    "SELECT start_time, end_time, events, saved_at FROM history_cache WHERE scope = ?",
                    (json.dumps(key, separators=(",", ":")),),
                ).fetchone()
            if row:
                return {"start": datetime.fromisoformat(row[0]), "end": datetime.fromisoformat(row[1]),
                        "data": json.loads(row[2]), "saved_at": datetime.fromtimestamp(row[3], KST)}
        except (OSError, ValueError, sqlite3.Error) as e:
            log_error("load saved SmartThings history cache", e)
        return None

    def _remember_history_cache(
        self, cache: dict, key: tuple, start: datetime, end: datetime,
        data: dict[str, list[dict[str, Any]]],
    ) -> None:
        with self.lock:
            cache[key] = {"start": start, "end": end, "data": data}
            if self.demo or cache is not self.history_cache:
                return
            rows = self._history_range_view(data, start, end, key[-1])
            try:
                self.history_refresh_db.parent.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(self.history_refresh_db, timeout=0.25)) as db, db:
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS history_cache ("
                        "scope TEXT PRIMARY KEY, start_time TEXT, end_time TEXT, events TEXT, saved_at REAL)"
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO history_cache VALUES (?, ?, ?, ?, ?)",
                        (json.dumps(key, separators=(",", ":")), start.isoformat(), end.isoformat(),
                         json.dumps(rows, ensure_ascii=False, separators=(",", ":")), time.time()),
                    )
                    db.execute(
                        "DELETE FROM history_cache WHERE scope IN (SELECT scope FROM history_cache "
                        "ORDER BY saved_at DESC, rowid DESC LIMIT -1 OFFSET ?)", (ROOM_REPORT_CACHE_SIZE,),
                    )
            except (OSError, ValueError, sqlite3.Error) as e:
                log_error("save SmartThings history cache", e)

    def get_history_with_incremental_cache(
        self,
        location_id: str,
        room_id: str,
        devices: list[dict[str, Any]],
        start: datetime,
        end: datetime,
        per_device_limit: int,
        progress_cb=None,
        *,
        comparison: bool = False,
    ) -> tuple[dict[str, list[dict[str, Any]]], str, str]:
        """조회 범위 차이만 SmartThings에서 추가 조회하는 rolling cache.

        동작:
        - 동일 범위 / 캐시 내부 축소: API 호출 없이 재집계
        - 종료시간 증가: cached_end -> new_end 만 조회
        - 시작시간 과거 확장: new_start -> cached_start 만 조회
        - 양쪽 확장: 부족한 좌/우 구간만 조회
        - 시작시간 미래 이동: API 호출 없이 재집계
        - 종료시간 과거 이동 + 상한 도달 캐시: 정확도 확보를 위해 요청 범위만 exact 조회
        - 캐시와 완전히 떨어진 범위: 요청 범위만 exact 조회
        """
        per_device_limit = max(100, min(int(per_device_limit), MAX_DEVICE_HISTORY))
        device_ids = tuple(sorted(did(d) for d in devices))

        # start를 key에서 제외하여 시작/종료 변경에도 같은 Room cache를 재사용한다.
        key = (location_id, room_id, device_ids, per_device_limit)

        with self.lock:
            cache = self.comparison_history_cache if comparison else self.history_cache
            cached = cache.get(key)
            if cached is None and not comparison and not self.demo:
                cached = self._load_saved_history_cache(key)
                if cached is not None and end >= cached["end"]:
                    settled_at = cached["saved_at"] - HISTORY_REFRESH_OVERLAP
                    cached["end"] = max(cached["start"], min(cached["end"], settled_at))

        if not cached or "start" not in cached or "end" not in cached:
            data = self.fetch_device_histories_range(
                devices,
                start,
                end,
                per_device_limit=per_device_limit,
                progress_cb=progress_cb,
            )
            self._remember_history_cache(cache, key, start, end, data)
            return (
                self._history_range_view(data, start, end, per_device_limit),
                "full",
                f"{start.strftime('%m/%d %H:%M')} → {end.strftime('%m/%d %H:%M')}",
            )

        cached_start: datetime = cached["start"]
        cached_end: datetime = cached["end"]
        cached_data: dict[str, list[dict[str, Any]]] = cached["data"]

        # 캐시와 요청범위가 완전히 분리되어 있으면 요청범위만 exact 조회.
        if end <= cached_start or start >= cached_end:
            if progress_cb:
                progress_cb(
                    0, 1,
                    f"비연속 범위 조회 · {start.strftime('%m/%d %H:%M')} → {end.strftime('%m/%d %H:%M')}",
                )
            data = self.fetch_device_histories_range(
                devices,
                start,
                end,
                per_device_limit=per_device_limit,
                progress_cb=progress_cb,
            )
            self._remember_history_cache(cache, key, start, end, data)
            return (
                self._history_range_view(data, start, end, per_device_limit),
                "range",
                f"요청범위만 조회 · {start.strftime('%m/%d %H:%M')} → {end.strftime('%m/%d %H:%M')}",
            )

        # 종료시간을 과거로 당기면, 최신 N건 캐시가 상한에 도달한 Device는
        # 요청 종료 이후 Event 때문에 요청범위의 과거 Event가 잘렸을 가능성이 있다.
        if end < cached_end:
            cache_hit_limit = any(
                len(self._filter_history_to_range(
                    {device_id: evs}, cached_start, cached_end
                ).get(device_id, [])) >= per_device_limit
                for device_id, evs in cached_data.items()
            )

            if cache_hit_limit:
                if progress_cb:
                    progress_cb(
                        0, 1,
                        f"종료시간 과거 이동 · 요청범위 exact 조회 "
                        f"{start.strftime('%m/%d %H:%M')} → {end.strftime('%m/%d %H:%M')}",
                    )
                data = self.fetch_device_histories_range(
                    devices,
                    start,
                    end,
                    per_device_limit=per_device_limit,
                    progress_cb=progress_cb,
                )
                self._remember_history_cache(cache, key, start, end, data)
                return (
                    self._history_range_view(data, start, end, per_device_limit),
                    "range",
                    "종료시간 과거 이동 · 정확도 확보 요청범위 조회",
                )

        merged = cached_data
        new_cache_start = cached_start
        new_cache_end = cached_end
        details = []

        # 1) 종료시간이 뒤로 늘어난 경우: 오른쪽 부족 구간만 조회.
        if end > cached_end:
            if progress_cb:
                progress_cb(
                    0, 1,
                    f"오른쪽 증분 · {cached_end.strftime('%m/%d %H:%M')} → {end.strftime('%m/%d %H:%M')}",
                )
            right = self.fetch_device_histories_range(
                devices,
                cached_end,
                end,
                per_device_limit=per_device_limit,
                progress_cb=progress_cb,
            )
            merged = self._merge_history_data(merged, right)
            new_cache_end = end
            details.append(
                f"{cached_end.strftime('%m/%d %H:%M')}→{end.strftime('%m/%d %H:%M')}"
            )

        # 2) 시작시간이 과거로 늘어난 경우:
        # 현재 확보 Event가 이미 Device 상한이면 더 오래된 Event는 Report 최신 N건에
        # 들어올 수 없으므로 해당 Device는 왼쪽 조회를 생략한다.
        if start < cached_start:
            current_view = self._history_range_view(
                merged,
                cached_start,
                new_cache_end,
                per_device_limit,
            )
            need_left = [
                d for d in devices
                if len(current_view.get(did(d), [])) < per_device_limit
            ]

            if need_left:
                if progress_cb:
                    progress_cb(
                        0, 1,
                        f"왼쪽 증분 · {start.strftime('%m/%d %H:%M')} → {cached_start.strftime('%m/%d %H:%M')}",
                    )
                left = self.fetch_device_histories_range(
                    need_left,
                    start,
                    cached_start,
                    per_device_limit=per_device_limit,
                    progress_cb=progress_cb,
                )
                merged = self._merge_history_data(merged, left)
                details.append(
                    f"{start.strftime('%m/%d %H:%M')}→{cached_start.strftime('%m/%d %H:%M')}"
                )
            else:
                details.append("시작 확장 구간 조회 생략(이미 Device 상한 확보)")

            new_cache_start = start

        # 요청 범위가 기존 캐시 내부이고 추가 조회가 없었던 경우.
        if not details:
            with self.lock:
                cache[key] = cached
            if progress_cb:
                progress_cb(1, 1, "기존 History cache에서 재집계")
            return (
                self._history_range_view(
                    merged, start, end, per_device_limit
                ),
                "cache",
                "요청범위가 기존 cache 내부 · API 호출 없음",
            )

        self._remember_history_cache(cache, key, min(new_cache_start, start), max(new_cache_end, end), merged)
        return (
            self._history_range_view(
                merged, start, end, per_device_limit
            ),
            "incremental",
            "추가구간만 조회 · " + " / ".join(details),
        )

    def get_device_health_batch(
        self,
        devices: list[dict[str, Any]],
        force: bool = False,
        max_age_seconds: int = 60,
    ) -> dict[str, dict[str, Any]]:
        """SmartThings devices:health로 현재 연결상태를 조회한다.

        ONLINE / UNHEALTHY / OFFLINE을 그대로 사용하며,
        조회 불가/미지원은 UNKNOWN으로 표시한다.
        """
        now = time.time()
        result: dict[str, dict[str, Any]] = {}
        need: list[dict[str, Any]] = []

        with self.lock:
            for d in devices:
                device_id = did(d)
                cached = self.device_health_cache.get(device_id)
                if (
                    not force
                    and cached
                    and now - float(cached.get("_checkedEpoch", 0) or 0) <= max_age_seconds
                ):
                    result[device_id] = dict(cached)
                else:
                    need.append(d)

        if not need:
            return result

        if self.demo:
            checked = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
            for d in need:
                result[did(d)] = {
                    "state": "ONLINE",
                    "lastUpdatedDate": "",
                    "checkedAt": checked,
                    "_checkedEpoch": now,
                    "error": "",
                }
        else:
            def fetch_one(d: dict[str, Any]) -> tuple[str, dict[str, Any]]:
                device_id = did(d)
                checked_at = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
                try:
                    obj = self._run_json(["devices:health", device_id, "-j"], 60)
                    if isinstance(obj, list):
                        obj = obj[0] if obj and isinstance(obj[0], dict) else {}
                    if not isinstance(obj, dict):
                        obj = {}

                    state = str(
                        obj.get("state")
                        or obj.get("status")
                        or obj.get("health")
                        or "UNKNOWN"
                    ).strip().upper()
                    if state not in ("ONLINE", "UNHEALTHY", "OFFLINE"):
                        state = "UNKNOWN"

                    return device_id, {
                        "state": state,
                        "lastUpdatedDate": str(
                            obj.get("lastUpdatedDate")
                            or obj.get("lastUpdated")
                            or ""
                        ),
                        "checkedAt": checked_at,
                        "_checkedEpoch": time.time(),
                        "error": "",
                    }
                except Exception as e:
                    # Health 오류는 기존 Report 조회를 막지 않는다.
                    return device_id, {
                        "state": "UNKNOWN",
                        "lastUpdatedDate": "",
                        "checkedAt": checked_at,
                        "_checkedEpoch": time.time(),
                        "error": str(e)[-400:],
                    }

            # Device별 독립 조회. 작은 worker pool로 UI 지연을 최소화.
            workers = min(4, max(1, len(need)))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(fetch_one, d) for d in need]
                for fut in as_completed(futs):
                    device_id, health = fut.result()
                    result[device_id] = health

        with self.lock:
            for device_id, health in result.items():
                self.device_health_cache[device_id] = dict(health)

        return result

    def attach_health_to_report(
        self,
        report: dict[str, Any],
        force: bool = False,
    ) -> dict[str, Any]:
        """Report에 현재 Health만 추가한다. 기존 Count는 변경하지 않는다."""
        if not self.inventory:
            return report

        report_ids = {
            str(x.get("deviceId") or "")
            for x in report.get("devices", [])
            if str(x.get("deviceId") or "")
        }
        inv_devices = [
            d for d in self.inventory.get("devices", [])
            if did(d) in report_ids
        ]

        health_map = self.get_device_health_batch(
            inv_devices,
            force=force,
            max_age_seconds=60,
        )

        offline_count = 0
        unhealthy_count = 0
        known_count = 0

        for row in report.get("devices", []):
            device_id = str(row.get("deviceId") or "")
            h = health_map.get(device_id, {})
            state = str(h.get("state") or "UNKNOWN").upper()
            row["healthState"] = state
            row["healthLastUpdated"] = str(h.get("lastUpdatedDate") or "")
            row["healthCheckedAt"] = str(h.get("checkedAt") or "")
            row["offline"] = state == "OFFLINE"

            if state == "OFFLINE":
                offline_count += 1
                known_count += 1
            elif state == "UNHEALTHY":
                unhealthy_count += 1
                known_count += 1
            elif state == "ONLINE":
                known_count += 1

        report["offlineDeviceCount"] = offline_count
        report["unhealthyDeviceCount"] = unhealthy_count
        report["healthKnownDeviceCount"] = known_count
        report["healthDeviceCount"] = len(report.get("devices", []))
        report["healthCheckedAt"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")

        # 현재 Device Health 상태별로 조회기간 Report 합계를 분리한다.
        # 전체 Total 값은 변경하지 않는다.
        health_report_counts = {
            "ONLINE": 0,
            "OFFLINE": 0,
            "UNHEALTHY": 0,
            "UNKNOWN": 0,
        }
        for row in report.get("devices", []):
            state = str(row.get("healthState") or "UNKNOWN").upper()
            if state not in health_report_counts:
                state = "UNKNOWN"
            health_report_counts[state] += int(
                (row.get("counts") or {}).get("total", 0) or 0
            )

        report["healthReportCounts"] = health_report_counts
        report["onlineReportCount"] = int(health_report_counts["ONLINE"])
        report["offlineReportCount"] = int(health_report_counts["OFFLINE"])
        report["otherHealthReportCount"] = int(
            health_report_counts["UNHEALTHY"] + health_report_counts["UNKNOWN"]
        )

        # 각 센싱 Report 항목도 현재 Device Health 기준으로 Online / Offline 분리.
        # 기존 조도/온도/습도/재실/Total 집계값 자체는 변경하지 않는다.
        metric_health_counts = {}
        for metric in (
            "illuminance",
            "temperature",
            "humidity",
            "presence_present",
            "presence_not_present",
            "presence_total",
            "total",
        ):
            metric_health_counts[metric] = {
                "ONLINE": 0,
                "OFFLINE": 0,
                "UNHEALTHY": 0,
                "UNKNOWN": 0,
            }

        for row in report.get("devices", []):
            state = str(row.get("healthState") or "UNKNOWN").upper()
            if state not in ("ONLINE", "OFFLINE", "UNHEALTHY", "UNKNOWN"):
                state = "UNKNOWN"
            counts = row.get("counts") or {}
            for metric in metric_health_counts:
                metric_health_counts[metric][state] += int(
                    counts.get(metric, 0) or 0
                )

        report["metricHealthCounts"] = metric_health_counts

        for room in report.get("rooms", []):
            room_name = str(room.get("room") or "")
            room_devices = [
                d for d in report.get("devices", [])
                if str(d.get("room") or "") == room_name
            ]
            room["offlineDeviceCount"] = sum(
                1 for d in room_devices if d.get("healthState") == "OFFLINE"
            )
            room["unhealthyDeviceCount"] = sum(
                1 for d in room_devices if d.get("healthState") == "UNHEALTHY"
            )

        return report

    def build_report(
        self,
        location_id: str,
        room_id: str,
        start_s: str,
        end_s: str,
        limit: int,
        progress_cb=None,
        *,
        comparison: bool = False,
    ) -> ReportSnapshot:
        devices, room_names, location_name = self._select_devices(location_id, room_id)
        if not devices:
            raise DashboardError("선택한 장소/Room에 장치가 없습니다.")

        try:
            if "T" in start_s:
                start = datetime.strptime(start_s, "%Y-%m-%dT%H:%M").replace(tzinfo=KST)
            else:
                start = datetime.strptime(start_s, "%Y-%m-%d").replace(tzinfo=KST)

            if "T" in end_s:
                end = datetime.strptime(end_s, "%Y-%m-%dT%H:%M").replace(tzinfo=KST)
            else:
                end = datetime.strptime(end_s, "%Y-%m-%d").replace(tzinfo=KST) + timedelta(days=1)
        except ValueError as e:
            raise DashboardError("날짜/시간 형식 오류") from e

        if end <= start:
            raise DashboardError("종료 시각은 시작 시각보다 이후여야 합니다.")
        if (end - start) > timedelta(days=31):
            raise DashboardError("한 번에 최대 31일까지 조회할 수 있습니다.")

        # 사용자 기준 Device당 최대 5000건.
        # 내부 CLI 호출만 -L 100으로 안전하게 분할한다.
        limit = max(100, min(int(limit), MAX_DEVICE_HISTORY))
        errors: list[str] = []

        if progress_cb:
            progress_cb(0, 1, "Device History 조회범위 확인 중")

        warning = ""
        missing_days = set()
        live_start = end if self.shared_only else (start if self.demo else max(start, self._live_history_cutoff()))
        if live_start >= end:
            data = {did(device): [] for device in devices}
            query_mode = "archive"
            query_detail = "공유 센서 · 보관 Raw CSV 조회" if self.shared_only else "최근 7일보다 오래된 범위 · 보관 Raw CSV 조회"
        else:
            try:
                data, query_mode, query_detail = self.get_history_with_incremental_cache(
                    location_id,
                    room_id,
                    devices,
                    live_start,
                    end,
                    limit,
                    progress_cb=progress_cb,
                    comparison=comparison,
                )
            except Exception as e:
                if isinstance(e, DashboardError) and str(e) == "SUPERSEDED":
                    raise
                limited = isinstance(e, HistoryRateLimited)
                if not limited:
                    log_error("get_history_with_incremental_cache", e)
                if self.demo:
                    raise
                with self.raw_archive_lock:
                    data = self._load_raw_history({did(d) for d in devices}, start, end,
                                                  missing_days=missing_days)
                query_mode = "archive"
                if limited:
                    query_detail = "SmartThings 요청 제한(429) · 보관 Raw CSV 조회"
                    warning = "저장된 이력만 표시합니다. 최신 기록이 누락될 수 있으니 잠시 후 다시 조회하세요."
                else:
                    query_detail = "CLI 조회 실패 · 보관 Raw CSV 조회"
                    warning = "CLI 조회 실패로 Raw CSV만 표시합니다. 일부 기록이 누락될 수 있습니다."
            if live_start > start:
                query_detail += " · 최근 7일 이전은 Raw CSV 조회"

        raw_archive_restored_count = 0
        revision = self.archive_revision
        cli_counts = {} if warning else {key: len(rows) for key, rows in data.items()}
        if warning:
            data = {key: self._trim_device_events(rows, len(rows)) for key, rows in data.items()}
            raw_archive_restored_count = sum(map(len, data.values()))
        elif not self.demo:
            try:
                with self.raw_archive_lock:
                    data, raw_archive_restored_count = self._archive_and_merge_history(
                        data, start, end, limit, missing_days=missing_days
                    )
                    revision = self.archive_revision
            except (DashboardError, OSError) as e:
                log_error("raw history archive", e)
                warning = "Raw CSV 보관·복원에 실패해 보관 이력을 포함하지 못했습니다."
        if raw_archive_restored_count or (live_start > start and not warning):
            query_detail += f" · Raw CSV 복원 {raw_archive_restored_count}건"
        # A successful CLI query covers its window even on quiet days. Older
        # dates need evidence from the selected devices, not just a CSV file.
        requested_start, requested_end = start_s, end_s
        archive_end = end if query_mode == "archive" else live_start
        archive_failed = bool(warning and query_mode != "archive")
        requested_dates = []
        covered_dates = []
        gaps = []
        day = start.date()
        while day <= (end - timedelta(microseconds=1)).date():
            requested_dates.append(day)
            next_day = datetime.combine(day + timedelta(days=1), datetime.min.time(), KST)
            has_live_window = max(start, archive_end) < min(next_day, end)
            if has_live_window or (not archive_failed and day not in missing_days):
                covered_dates.append(day)
            else:
                gaps.append(day.isoformat())
            day += timedelta(days=1)
        if gaps:
            warning = (warning + " · " if warning else "") + "0건 · 탐지기록 없음 (" + ", ".join(gaps) + ")"
        if covered_dates:
            first, last = covered_dates[0], covered_dates[-1]
            effective_start = max(start, datetime.combine(first, datetime.min.time(), KST))
            if effective_start < archive_end < end and first == archive_end.date():
                if not any((dt := evt_time(e)) is not None and dt < archive_end
                           for rows in data.values() for e in rows):
                    effective_start = archive_end
            effective_end = min(end, datetime.combine(last + timedelta(days=1), datetime.min.time(), KST))
            if effective_start != start or effective_end != end:
                start_s = effective_start.strftime("%Y-%m-%dT%H:%M")
                end_s = effective_end.strftime("%Y-%m-%dT%H:%M")
                query_detail += f" · 실제 집계 {start_s} ~ {end_s}"

        camera_ids = {
            did(d) for d in devices
            if self._is_camera_device(d, data.get(did(d), []))
        }
        raw_rows = []
        if not comparison:
            device_meta = {
                did(d): {
                    "label": label(d),
                    "room": str(d.get("roomName") or ""),
                }
                for d in devices
            }

            selected_raw_source = (
                (device_id, event)
                for device_id in device_meta
                for event in data.get(device_id, [])
            )
            for device_id, e in selected_raw_source:
                meta = device_meta[device_id]
                dt = evt_time(e)
                value = e.get("value")
                key = event_key(e, is_camera=device_id in camera_ids)

                if isinstance(value, (dict, list)):
                    value_text = json.dumps(value, ensure_ascii=False, sort_keys=True)
                elif value is None:
                    value_text = ""
                else:
                    value_text = str(value)

                raw_rows.append({
                    "time": dt.strftime("%Y-%m-%d %H:%M:%S") if dt else str(e.get("time") or ""),
                    "_sort": dt.timestamp() if dt else 0,
                    "room": meta.get("room", ""),
                    "deviceId": device_id,
                    "device": meta.get("label", str(e.get("deviceName") or device_id)),
                    "component": str(e.get("component") or e.get("componentId") or "main"),
                    "capability": str(e.get("capability") or e.get("capabilityId") or ""),
                    "attribute": str(e.get("attribute") or e.get("attributeName") or ""),
                    "value": value_text,
                    "unit": str(e.get("unit") or ""),
                    "eventKey": key,
                    "aggregate": bool(key),
                })

            # CMD 출력처럼 최신 → 과거
            raw_rows.sort(
                key=lambda x: (x["_sort"], x["device"], x["capability"], x["attribute"]),
                reverse=True,
            )
            for row in raw_rows:
                row.pop("_sort", None)

        if progress_cb:
            total_raw = sum(len(v) for v in data.values())
            progress_cb(1, 1, f"Device History {total_raw}건 분류/집계 중")

        roomtot = defaultdict(lambda: defaultdict(int))
        daily = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
        daily_device = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
        out = []

        for d in devices:
            device_id = did(d)
            evs = data.get(device_id, [])
            room = str(d.get("roomName") or "")
            c = defaultdict(int)
            is_camera = device_id in camera_ids

            for e in evs:
                k = event_key(e, is_camera=is_camera)
                if not k:
                    continue

                c[k] += 1
                c["total"] += 1
                roomtot[room][k] += 1
                roomtot[room]["total"] += 1

                if k.startswith("presence_"):
                    c["presence_total"] += 1
                    roomtot[room]["presence_total"] += 1

                dt = evt_time(e)
                if dt:
                    ds = dt.strftime("%Y-%m-%d")
                    daily[ds][room][k] += 1
                    daily[ds][room]["total"] += 1

                    daily_device[ds][did(d)][k] += 1
                    daily_device[ds][did(d)]["total"] += 1

                    if k.startswith("presence_"):
                        daily[ds][room]["presence_total"] += 1
                        daily_device[ds][did(d)]["presence_total"] += 1

            for k in COUNT_KEYS:
                c[k] += 0

            out.append({
                "deviceId": did(d),
                "label": label(d),
                "location": location_name,
                "room": room,
                "eventFetched": len(evs),
                "cliEventCount": cli_counts.get(device_id, 0),
                "truncated": cli_counts.get(device_id, 0) >= limit,
                "counts": dict(c),
            })

        rooms = []
        for room in room_names:
            for k in COUNT_KEYS:
                roomtot[room][k] += 0
            rooms.append({
                "room": room,
                "deviceCount": sum(1 for x in out if x["room"] == room),
                "counts": dict(roomtot[room]),
            })

        dayrows = []
        for day in requested_dates:
            ds = day.isoformat()
            rr = {}
            for room in room_names:
                for k in COUNT_KEYS:
                    daily[ds][room][k] += 0
                rr[room] = dict(daily[ds][room])
            dayrows.append({"date": ds, "rooms": rr, "missing": ds in gaps})

        device_lookup = {
            did(d): {
                "deviceId": did(d),
                "label": label(d),
                "room": str(d.get("roomName") or ""),
            }
            for d in devices
        }

        device_dayrows = []
        for day in dayrows:
            ds = day["date"]
            for device_id, info in device_lookup.items():
                c = daily_device[ds][device_id]
                for kk in COUNT_KEYS:
                    c[kk] += 0
                device_dayrows.append({
                    "date": ds,
                    "missing": day["missing"],
                    "deviceId": device_id,
                    "label": info["label"],
                    "room": info["room"],
                    "counts": dict(c),
                })

        out.sort(key=lambda x: (x["room"], x["label"].lower()))
        device_dayrows.sort(key=lambda x: (x["date"], x["room"], x["label"].lower()))

        report = {
            "appVersion": APP_VERSION,
            "selectedLocationId": location_id,
            "selectedLocation": location_name,
            "selectedRoomId": room_id,
            "requestedStartDate": requested_start,
            "requestedEndDate": requested_end,
            "roomNames": room_names,
            "startDate": start_s,
            "endDate": end_s,
            "limitPerDevice": limit,
            "rooms": rooms,
            "devices": out,
            "daily": dayrows,
            "dailyDevices": device_dayrows,
            "rawEventCount": len(raw_rows),
            "queryMode": query_mode,
            "queryDetail": query_detail,
            "rawArchiveRestoredCount": raw_archive_restored_count,
            "rawArchiveMissingDates": gaps,
            "coveredDateCount": len(covered_dates),
            "errors": errors,
            "generatedAt": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
            "warning": warning,
        }
        # Comparison uses event counts. Health comes from the current report.
        if not comparison and query_mode != "archive":
            self.attach_health_to_report(report, force=False)
        return ReportSnapshot(report, raw_rows, data, revision)

    @staticmethod
    def _room_report_cache_key(
        location_id: str,
        room_id: str,
        start_s: str,
        end_s: str,
        limit: int,
    ) -> tuple:
        limit = max(100, min(int(limit), MAX_DEVICE_HISTORY))
        return (location_id, room_id, start_s, end_s, limit)

    def _get_room_report_cache(
        self,
        location_id: str,
        room_id: str,
        start_s: str,
        end_s: str,
        limit: int,
    ) -> ReportSnapshot | None:
        key = self._room_report_cache_key(
            location_id, room_id, start_s, end_s, limit
        )
        with self.lock:
            snapshot = self.room_report_cache.pop(key, None)
            if snapshot is not None and snapshot.archive_revision != self.archive_revision:
                snapshot = None
            if snapshot is not None:
                self.room_report_cache[key] = snapshot
            else:
                # Analysis and export use the effective range from the report.
                for other, candidate in reversed(self.room_report_cache.items()):
                    if (candidate.archive_revision == self.archive_revision
                            and other[:2] == key[:2] and other[-1] == key[-1]
                            and candidate.report["startDate"] == start_s
                            and candidate.report["endDate"] == end_s):
                        return candidate
            return snapshot

    def _put_room_report_cache(
        self,
        location_id: str,
        room_id: str,
        start_s: str,
        end_s: str,
        limit: int,
        snapshot: ReportSnapshot,
    ) -> None:
        key = self._room_report_cache_key(
            location_id, room_id, start_s, end_s, limit
        )
        with self.lock:
            self.room_report_cache[key] = snapshot
            if len(self.room_report_cache) > ROOM_REPORT_CACHE_SIZE:
                del self.room_report_cache[next(iter(self.room_report_cache))]

    def _analysis_history(
        self,
        location_id: str,
        room_id: str,
        devices: list[dict[str, Any]],
        start_s: str,
        end_s: str,
        start: datetime,
        end: datetime,
        limit: int,
    ) -> dict[str, list[dict[str, Any]]]:
        with self.lock:
            snapshot = self._get_room_report_cache(location_id, room_id, start_s, end_s, limit)
            if snapshot is not None:
                return snapshot.history
        # A CLI-only history cache cannot represent newly archived dates.
        with self.raw_archive_lock:
            data = self._load_raw_history({did(d) for d in devices}, start, end)
        if not any(data.values()):
            raise DashboardError("최신 조회 이력이 없습니다. 리포트를 다시 조회하세요.")
        return {key: self._trim_device_events(rows, len(rows)) for key, rows in data.items()}

    def _prepare_report_camera(self, snapshot: ReportSnapshot, job: dict[str, Any]) -> None:
        """Schedule camera history recovery with self.lock held."""
        report = snapshot.report
        cfg = self._camera_room_config(report["selectedLocationId"], report["selectedRoomId"])
        camera_id = str(cfg.get("cameraDeviceId") or "")
        events = snapshot.history.get(camera_id, []) if camera_id else []
        limit = report["limitPerDevice"]
        if len(events) < limit:
            return
        camera = next((d for d in (self.inventory or {}).get("devices", []) if did(d) == camera_id), None)
        if camera is None:
            return
        start_text = report["startDate"]
        start = self._parse_idle_datetime(f"{start_text}T00:00" if len(start_text) == 10 else start_text)
        oldest = min((dt for event in events if (dt := evt_time(event)) is not None), default=start)
        if oldest <= start:
            return
        cache = self.camera_backfill_cache
        covered_end, _ = cache.get((camera_id, start), (start, []))
        if covered_end >= oldest:
            return

        key = (camera_id, start, oldest)
        pending = self.camera_preparations
        if key in pending:
            job["_cameraPreparation"] = pending[key]
            return
        preparation = pending[key] = job["_cameraPreparation"] = {"status": "loading"}

        def prepare() -> None:
            status = "done"
            try:
                self._camera_analysis_events(camera, events, start, limit, expected_cache=cache)
            except Exception as e:
                log_error("prepare report camera history", e)
                status = "failed"
            finally:
                with self.lock:
                    preparation["status"] = status
                    pending.pop(key, None)

        threading.Thread(target=prepare, daemon=True).start()

    def start_report_job(
        self,
        location_id: str,
        room_id: str,
        start_s: str,
        end_s: str,
        limit: int,
        *, session: ReportSession | None = None,
    ) -> str:
        session = session or self.local_session
        with self.lock:
            job_id = session.make_job_slot()
            cached = self._get_room_report_cache(location_id, room_id, start_s, end_s, limit)
            session.report_generation += 1
            generation = session.report_generation

            for old_job in session.jobs.values():
                if old_job.get("status") in ("queued", "running"):
                    old_job["superseded"] = True
                    old_job["message"] = "새 Room 선택으로 이전 조회 중단"

            if (cached is not None and cached.archive_revision == self.archive_revision
                    and not cached.report.get("warning")):
                session.active_report = cached
                result = dict(cached.report)
                result["queryMode"] = "cache"
                result["queryDetail"] = "동일 Room/조회범위 결과 캐시 즉시 재사용"
                session.jobs[job_id] = {
                    "status": "done",
                    "done": len(result["devices"]),
                    "total": len(result["devices"]),
                    "message": "Room 캐시 즉시 표시",
                    "result": result,
                    "_snapshot": cached,
                    "error": None,
                    "generation": generation,
                    "superseded": False,
                }
                self._prepare_report_camera(cached, session.jobs[job_id])
                return job_id

            session.jobs[job_id] = {
                "status": "queued",
                "done": 0,
                "total": 0,
                "message": "조회 준비 중",
                "result": None,
                "error": None,
                "generation": generation,
                "superseded": False,
            }

        def ensure_current() -> None:
            with self.lock:
                if generation != session.report_generation:
                    raise DashboardError("SUPERSEDED")

        def progress(done: int, total: int, message: str) -> None:
            with self.lock:
                ensure_current()
                session.jobs[job_id].update({
                    "status": "running",
                    "done": done,
                    "total": total,
                    "message": message,
                })

        def worker() -> None:
            try:
                ensure_current()
                progress(0, 0, "센서 목록 확인 중")

                snapshot = self.build_report(
                    location_id,
                    room_id,
                    start_s,
                    end_s,
                    limit,
                    progress_cb=progress,
                )

                with self.lock:
                    ensure_current()
                    self._put_room_report_cache(location_id, room_id, start_s, end_s, limit, snapshot)
                    session.active_report = snapshot
                    result = snapshot.report
                    session.jobs[job_id].update({
                        "status": "done",
                        "done": len(result["devices"]),
                        "total": len(result["devices"]),
                        "message": "완료",
                        "result": result,
                        "_snapshot": snapshot,
                    })
                    self._prepare_report_camera(snapshot, session.jobs[job_id])

            except Exception as e:
                if str(e) == "SUPERSEDED":
                    with self.lock:
                        job = session.jobs.get(job_id)
                        if job:
                            job.update({
                                "status": "superseded",
                                "message": "새 Room 조회로 전환됨",
                                "error": None,
                            })
                    return

                log_error("report job", e)
                with self.lock:
                    job = session.jobs.get(job_id)
                    if job:
                        job.update({
                            "status": "error",
                            "message": "오류",
                            "error": str(e),
                        })

        threading.Thread(target=worker, daemon=True).start()
        return job_id

    @staticmethod
    def _parse_idle_datetime(value: str) -> datetime:
        try:
            fmt = "%Y-%m-%dT%H:%M" if "T" in value else "%Y-%m-%d %H:%M:%S"
            return datetime.strptime(value, fmt).replace(tzinfo=KST)
        except ValueError as e:
            raise DashboardError("무인시간 날짜/시간 형식을 확인하세요.") from e

    def _load_idle_event_reviews(self) -> dict[str, IdleEventReview]:
        if not self.idle_review_db.exists():
            return {}
        try:
            with closing(sqlite3.connect(self.idle_review_db)) as db:
                db.execute(IDLE_REVIEW_SCHEMA)
                db.execute(IDLE_REVIEW_NOTES_SCHEMA)
                rows = db.execute("""
                    WITH event_ids AS (
                        SELECT event_id FROM idle_event_reviews
                        UNION
                        SELECT event_id FROM idle_event_review_notes
                    )
                    SELECT event_ids.event_id, COALESCE(review.decision, 'auto'),
                           COALESCE(notes.firmware_version, ''), COALESCE(notes.remark, '')
                    FROM event_ids
                    LEFT JOIN idle_event_reviews AS review USING (event_id)
                    LEFT JOIN idle_event_review_notes AS notes USING (event_id)
                """)
                return {
                    event_id: IdleEventReview(decision, firmware_version, remark)
                    for event_id, decision, firmware_version, remark in rows
                }
        except sqlite3.Error as e:
            raise DashboardError("저장된 오탐 판정을 읽을 수 없습니다.") from e

    def save_idle_event_review(self, data: dict[str, Any]) -> dict[str, str]:
        if not isinstance(data, dict):
            raise DashboardError("오탐 판정의 저장 형식이 올바르지 않습니다.")
        event_id = data.get("eventId")
        decision = data.get("decision")
        if not isinstance(event_id, str) or not re.fullmatch(r"[0-9a-f]{64}", event_id):
            raise DashboardError("오탐 판정을 저장할 이벤트를 확인하세요.")
        if decision not in ("confirmed", "excluded", "auto"):
            raise DashboardError("오탐 확정, 오탐 제외 또는 자동 판정을 선택하세요.")
        notes = {}
        for field, limit in IDLE_REVIEW_NOTE_LIMITS.items():
            if field not in data:
                continue
            value = data[field]
            if not isinstance(value, str) or len(value) > limit:
                label = "펌웨어 버전" if field == "firmwareVersion" else "Remark"
                raise DashboardError(f"{label}은 최대 {limit}자까지 입력할 수 있습니다.")
            notes[field] = value.strip()
        try:
            self.idle_review_db.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.idle_review_db)) as db, db:
                db.execute(IDLE_REVIEW_SCHEMA)
                db.execute(IDLE_REVIEW_NOTES_SCHEMA)
                if decision == "auto":
                    db.execute("DELETE FROM idle_event_reviews WHERE event_id = ?", (event_id,))
                else:
                    db.execute(
                        "INSERT INTO idle_event_reviews (event_id, decision) VALUES (?, ?) "
                        "ON CONFLICT(event_id) DO UPDATE SET decision = excluded.decision",
                        (event_id, decision),
                    )
                if notes:
                    previous = db.execute(
                        "SELECT firmware_version, remark FROM idle_event_review_notes WHERE event_id = ?",
                        (event_id,),
                    ).fetchone() or ("", "")
                    firmware_version = notes.get("firmwareVersion", previous[0])
                    remark = notes.get("remark", previous[1])
                    if firmware_version or remark:
                        db.execute(
                            "INSERT INTO idle_event_review_notes (event_id, firmware_version, remark) VALUES (?, ?, ?) "
                            "ON CONFLICT(event_id) DO UPDATE SET firmware_version = excluded.firmware_version, "
                            "remark = excluded.remark",
                            (event_id, firmware_version, remark),
                        )
                    else:
                        db.execute("DELETE FROM idle_event_review_notes WHERE event_id = ?", (event_id,))
        except (OSError, sqlite3.Error) as e:
            raise DashboardError("오탐 판정을 PC에 저장할 수 없습니다.") from e
        return {"eventId": event_id, "decision": decision}

    @staticmethod
    def _idle_totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
        keys = (
            "presentEvents", "truePresentEvents", "pendingPresentEvents", "notPresentEvents",
            "trueNotPresentEvents", "missedPresentEvents", "entryChecks", "episodes", "excludedPresentEvents",
        )
        totals = {key: sum(row[key] for row in rows) for key in keys}
        false = totals["presentEvents"]
        true = totals["truePresentEvents"]
        pending = totals["pendingPresentEvents"]
        denom = false + totals["notPresentEvents"]
        if false:
            verdict = "오탐"
        elif totals["missedPresentEvents"]:
            verdict = "미탐"
        elif pending:
            verdict = "확인 필요"
        else:
            verdict = "정탐" if true or totals["trueNotPresentEvents"] else "정상"
        return {
            **totals,
            "falsePresentEvents": false,
            "sensorPresentEvents": false + true + pending + totals["excludedPresentEvents"],
            "falseRatePct": round(false / denom * 100, 2) if denom else 0.0,
            "verdict": verdict,
        }

    @staticmethod
    def _idle_entry_checks(
        windows: list[dict[str, Any]],
        entries: list[datetime],
        report_start: datetime,
        report_end: datetime,
        tolerances: dict[str, int],
    ) -> dict[str, list[tuple[datetime, datetime, datetime]]]:
        before = timedelta(seconds=tolerances["entryBeforeSeconds"])
        after = timedelta(seconds=tolerances["entryAfterSeconds"])
        checks = {}
        assigned = set()
        for window in windows:
            selected = []
            first = bisect_left(entries, window["start"])
            # The automatic or manual idle interval can end at the entry itself.
            last = bisect_right(entries, window["end"])
            for entry in entries[first:last]:
                start, end = entry - before, entry + after
                if entry not in assigned and report_start <= start and end < report_end:
                    selected.append((entry, start, end))
                    assigned.add(entry)
            checks[window["date"]] = selected
        return checks

    @staticmethod
    def _camera_exit_rule(tolerances: dict[str, int]) -> str:
        return (
            f"카메라 퇴실 전 {tolerances['exitBeforeSeconds']}초"
            f"~후 {tolerances['exitAfterSeconds']}초는 퇴실 전환 허용"
        )

    def _is_camera_device(self, device: dict[str, Any], events: list[dict[str, Any]]) -> bool:
        return bool(
            CAMERA_CAPS.intersection(cap.lower() for cap in self._extract_capabilities(device))
            or any(
                str(event.get("capability") or event.get("capabilityId") or "").lower() in CAMERA_CAPS
                for event in events
            )
        )

    def _camera_record_mode(
        self, device: dict[str, Any], events: list[dict[str, Any]], config: dict[str, Any]
    ) -> str:
        mode = str(config.get("eventMode") or "auto").strip().lower()
        return "person" if mode == "auto" and self._is_camera_device(device, events) else mode

    def _idle_device_states(
        self,
        devices: list[dict[str, Any]],
        report_args: tuple[str, str, str, str, int],
    ) -> dict[str, str]:
        # Use the same device status as the displayed report when available.
        snapshot = self._get_room_report_cache(*report_args)
        states = {
            row["deviceId"]: row["healthState"]
            for row in (snapshot.report["devices"] if snapshot else [])
            if row.get("healthState")
        }
        missing = [device for device in devices if did(device) not in states]
        if missing:
            states.update({
                device_id: row["state"]
                for device_id, row in self.get_device_health_batch(missing).items()
            })
        return states

    def _summarize_idle_windows(
        self,
        devices: list[dict[str, Any]],
        data: dict[str, list[dict[str, Any]]],
        windows: list[dict[str, Any]],
        match_person=None,
        *,
        device_states: dict[str, str],
        entry_checks: dict[str, list[tuple[datetime, datetime, datetime]]] | None = None,
        automatic_entries: dict[str, AutomaticEntryWindow] | None = None,
        camera_entries: list[datetime] | None = None,
        camera_exits: dict[str, list[datetime]] | None = None,
        exit_tolerances: dict[str, int] | None = None,
        limit: int = DEFAULT_LIMIT,
        reference_camera_id: str = "",
    ) -> dict[str, Any]:
        """Count each window once and derive the cumulative view from the same device counts."""
        daily = [{
            **{k: v for k, v in window.items() if k not in ("rawStart", "rawEnd")},
            "start": window["start"].strftime("%Y-%m-%d %H:%M:%S"),
            "end": window["end"].strftime("%Y-%m-%d %H:%M:%S"),
            "devices": [],
        } for window in windows]
        device_results = []
        false_events = []
        excluded_events = []
        true_events = []
        pending_events = []
        missed_events = []
        reviews = self._load_idle_event_reviews()
        online_ids = set()
        presence_detections_by_date: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        entry_checks = entry_checks or {}
        automatic_entries = automatic_entries or {}
        camera_entries = camera_entries or []
        camera_exits = camera_exits or {}
        exit_tolerances = exit_tolerances or {}
        exit_before = timedelta(seconds=exit_tolerances.get("exitBeforeSeconds", 0))
        exit_after = timedelta(seconds=exit_tolerances.get("exitAfterSeconds", 0))
        has_entry_checks = any(entry_checks.values())

        for device in devices:
            device_id = did(device)
            state = device_states.get(device_id, "UNKNOWN")
            if state == "OFFLINE":
                continue
            history = data.get(device_id, [])
            if device_id == reference_camera_id or self._is_camera_device(device, history):
                continue
            info = {"deviceId": device_id, "device": label(device), "room": str(device.get("roomName") or "")}
            presence_events = []
            for event in history:
                kind = event_key(event)
                if kind not in ("presence_present", "presence_not_present"):
                    continue
                dt = evt_time(event)
                if dt is not None:
                    present = kind == "presence_present"
                    presence_events.append((dt, present, event))
                    presence_detections_by_date[dt.date().isoformat()][device_id] += 1
            if not presence_events and not {"presenceSensor", "motionSensor"}.intersection(self._extract_capabilities(device)):
                continue
            if state == "ONLINE":
                online_ids.add(device_id)
            presence_events.sort(key=lambda event: event[0])
            times = [event[0] for event in presence_events]
            present_times = [dt for dt, present, _ in presence_events if present] if has_entry_checks else []
            not_present_times = [dt for dt, present, _ in presence_events if not present]
            matched_not_present = set()
            oldest_retained = None
            if has_entry_checks and len(history) >= limit:
                oldest_retained = min((dt for event in history if (dt := evt_time(event)) is not None), default=None)

            device_days = []
            for window, day in zip(windows, daily):
                entry_window = automatic_entries.get(day["date"])
                exit_times = camera_exits.get(day["date"], [])
                idle_end = window["end"]
                # Full-day schedules include midnight. Camera and manual windows keep
                # the departure boundary outside their false-alarm interval.
                if window.get("scheduleType") in ("weekend", "holiday", "weekend-holiday"):
                    start = bisect_left(times, window["start"])
                else:
                    start = bisect_right(times, window["start"])
                end = bisect_left(times, idle_end)
                if entry_window is not None and idle_end == entry_window.earliest:
                    # The confirmed idle interval ends at the start of entry tolerance.
                    # Match the transition separately without extending the idle duration.
                    if entry_window.latest < entry_window.scope_end:
                        end = bisect_right(times, entry_window.latest)
                    else:
                        end = bisect_left(times, entry_window.scope_end)
                false_count = true_count = pending_count = not_present_count = episode_count = 0
                excluded_count = 0
                first_false = last_false = ""
                episode_start = None
                max_episode = 0.0

                for dt, present, event in presence_events[start:end]:
                    if not present and dt >= idle_end:
                        continue
                    if present:
                        if entry_window is not None and entry_window.earliest <= dt <= entry_window.latest:
                            camera_reason, camera_time = "entry_window", entry_window.entry
                        else:
                            camera_reason, camera_time = match_person(dt) if match_person else ("", None)
                        verdict, reason = CAMERA_PRESENT_RULES.get(camera_reason, ("오탐", ""))
                        if verdict == "오탐" and exit_times:
                            first = bisect_left(exit_times, dt - exit_after)
                            last = bisect_right(exit_times, dt + exit_before)
                            if first < last:
                                camera_reason = "exit_window"
                                camera_time = min(exit_times[first:last], key=lambda exit_at: abs(dt - exit_at))
                                verdict, reason = CAMERA_PRESENT_RULES[camera_reason]
                        if verdict == "오탐" and entry_window is not None:
                            camera_reason, camera_time = "after_exit", entry_window.preceding_exit
                            verdict, reason = CAMERA_PRESENT_RULES[camera_reason]
                        elif verdict == "오탐" and window.get("cameraOpenEnded") and exit_times:
                            camera_reason, camera_time = "after_exit", exit_times[-1]
                            verdict, reason = CAMERA_PRESENT_RULES[camera_reason]
                        time_text = dt.strftime("%Y-%m-%d %H:%M:%S")
                        value = event.get("value")
                        if isinstance(value, (dict, list)):
                            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
                        row = {
                            **info,
                            "time": time_text,
                            "_sort": dt.timestamp(),
                            "scheduleDate": day["date"],
                            "scheduleStart": day["start"],
                            "scheduleEnd": day["end"],
                            "capability": str(event.get("capability") or event.get("capabilityId") or ""),
                            "attribute": str(event.get("attribute") or event.get("attributeName") or ""),
                            "value": "" if value is None else str(value),
                            "cameraTime": camera_time.strftime("%Y-%m-%d %H:%M:%S") if camera_time else "",
                            "cameraDeltaSeconds": round(abs((dt - camera_time).total_seconds()), 1) if camera_time else None,
                            "cameraReason": camera_reason,
                            "judgmentReason": reason,
                            "verdict": verdict,
                        }
                        if verdict == "확인 필요":
                            pending_count += 1
                            pending_events.append(row)
                            continue
                        if verdict == "오탐":
                            identity = (
                                device_id, dt.isoformat(timespec="microseconds"),
                                str(event.get("component") or event.get("componentId") or "main"),
                                str(event.get("eventId") or event.get("hash") or ""),
                                row["capability"], row["attribute"], row["value"],
                            )
                            review_id = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()
                            review = reviews.get(review_id)
                            decision = review.decision if review else "auto"
                            row.update(
                                reviewId=review_id, reviewDecision=decision,
                                firmwareVersion=review.firmware_version if review else "",
                                remark=review.remark if review else "",
                            )
                            row["judgmentReason"] = idle_judgment_reason(
                                row["judgmentReason"], decision
                            )
                            exit_index = bisect_right(not_present_times, dt)
                            if exit_index < len(not_present_times):
                                sensor_exit = not_present_times[exit_index]
                                row["nextSensorExitTime"] = sensor_exit.strftime("%Y-%m-%d %H:%M:%S")
                                row["secondsToSensorExit"] = round((sensor_exit - dt).total_seconds(), 1)
                            if entry_window is not None:
                                next_entry = entry_window.entry
                            else:
                                index = bisect_right(camera_entries, dt)
                                next_entry = camera_entries[index] if index < len(camera_entries) else None
                            if next_entry is not None and next_entry > dt:
                                row["nextCameraEntryTime"] = next_entry.strftime("%Y-%m-%d %H:%M:%S")
                                row["secondsBeforeCameraEntry"] = round((next_entry - dt).total_seconds(), 1)
                            if decision == "excluded":
                                row["verdict"] = "오탐 제외"
                                excluded_events.append(row)
                                excluded_count += 1
                                continue
                            false_count += 1
                            first_false = first_false or time_text
                            last_false = time_text
                            false_events.append(row)
                            if episode_start is None:
                                episode_start = dt
                                episode_count += 1
                            continue
                        true_count += 1
                        true_events.append(row)
                    else:
                        not_present_count += 1

                    if episode_start is not None:
                        max_episode = max(max_episode, (min(dt, idle_end) - episode_start).total_seconds())
                        episode_start = None

                if episode_start is not None:
                    max_episode = max(max_episode, (idle_end - episode_start).total_seconds())

                # Match observed departures in the report even when they precede the idle interval.
                # Keep each sensor event in one day if adjacent camera windows overlap.
                previous_match_count = len(matched_not_present)
                for exit_at in exit_times:
                    first = bisect_left(not_present_times, exit_at - exit_before)
                    last = bisect_right(not_present_times, exit_at + exit_after)
                    matched_not_present.update(range(first, last))
                true_not_present_count = len(matched_not_present) - previous_match_count

                missed_count = checked_count = 0
                if has_entry_checks:
                    for entry, start_at, end_at in entry_checks.get(day["date"], []):
                        match_index = bisect_left(present_times, start_at)
                        if match_index < len(present_times) and present_times[match_index] <= end_at:
                            checked_count += 1
                            continue
                        # With a full device buffer, older records may have been cut off.
                        if len(history) >= limit and (oldest_retained is None or start_at <= oldest_retained):
                            continue
                        checked_count += 1
                        missed_count += 1
                        entry_text = entry.strftime("%Y-%m-%d %H:%M:%S")
                        missed_events.append({
                            **info,
                            "time": entry_text,
                            "_sort": entry.timestamp(),
                            "scheduleDate": day["date"],
                            "capability": "",
                            "attribute": "",
                            "value": "",
                            "cameraTime": entry_text,
                            "judgmentReason": f"{start_at:%m/%d %H:%M:%S} ~ {end_at:%m/%d %H:%M:%S} 재실 감지 없음",
                            "verdict": "미탐",
                        })

                counts = self._idle_totals([{
                    "presentEvents": false_count,
                    "excludedPresentEvents": excluded_count,
                    "truePresentEvents": true_count,
                    "pendingPresentEvents": pending_count,
                    "notPresentEvents": not_present_count,
                    "trueNotPresentEvents": true_not_present_count,
                    "missedPresentEvents": missed_count,
                    "entryChecks": checked_count,
                    "episodes": episode_count,
                }])
                row = {
                    **info, **counts,
                    "falseWindows": int(false_count > 0),
                    "firstFalse": first_false,
                    "lastFalse": last_false,
                    "maxEpisodeSeconds": round(max_episode, 1),
                }
                day["devices"].append(row)
                device_days.append(row)

            device_results.append({
                **info, **self._idle_totals(device_days),
                "falseWindows": sum(row["falseWindows"] for row in device_days),
                "firstFalse": min((row["firstFalse"] for row in device_days if row["firstFalse"]), default=""),
                "lastFalse": max((row["lastFalse"] for row in device_days), default=""),
                "maxEpisodeSeconds": max((row["maxEpisodeSeconds"] for row in device_days), default=0.0),
            })

        def device_order(row):
            return (
                -row["presentEvents"], -row["missedPresentEvents"], -row["pendingPresentEvents"],
                -int(bool(row["truePresentEvents"] or row["trueNotPresentEvents"])), row["device"].lower(),
            )

        device_results.sort(key=device_order)

        def summarize_online(rows: list[dict[str, Any]]) -> dict[str, Any]:
            selected = [row for row in rows if row["deviceId"] in online_ids]
            return {
                **self._idle_totals(selected),
                "deviceCount": len(selected),
                "falseDeviceCount": sum(row["presentEvents"] > 0 for row in selected),
            }

        for day in daily:
            day["devices"].sort(key=device_order)
            day.update(self._idle_totals(day["devices"]))
            day["falseDevices"] = sum(row["presentEvents"] > 0 for row in day["devices"])
            online_day = summarize_online(day["devices"])
            online_day["falseWindowCount"] = int(online_day["presentEvents"] > 0)
            day["onlineSensorSummary"] = online_day

        for events in (false_events, excluded_events, true_events, pending_events, missed_events):
            events.sort(key=lambda row: row["_sort"], reverse=True)
            for row in events:
                del row["_sort"]

        totals = self._idle_totals(device_results)
        online_summary = summarize_online(device_results)
        online_summary["falseWindowCount"] = sum(day["onlineSensorSummary"]["falseWindowCount"] for day in daily)
        total_seconds = sum(day["seconds"] for day in daily)
        total_hours = total_seconds / 3600
        false_windows = sum(day["presentEvents"] > 0 for day in daily)
        return {
            **totals,
            "windowCount": len(daily),
            "falseWindowCount": false_windows,
            "falseWindowRatePct": round(false_windows / len(daily) * 100, 2) if daily else 0.0,
            "idleSeconds": total_seconds,
            "idleHours": round(total_hours, 2),
            "episodePerHour": round(totals["episodes"] / total_hours, 4) if total_hours else 0.0,
            "deviceCount": len(device_results),
            "falseDeviceCount": sum(row["presentEvents"] > 0 for row in device_results),
            "referenceCameraExcluded": bool(reference_camera_id),
            "onlineSensorSummary": online_summary,
            "onlineSensorIds": sorted(online_ids),
            "daily": daily,
            "presenceDetectionsByDate": {
                event_date: dict(device_counts)
                for event_date, device_counts in presence_detections_by_date.items()
            },
            "devices": device_results,
            "falseEvents": false_events,
            "excludedEvents": excluded_events,
            "trueEvents": true_events,
            "pendingEvents": pending_events,
            "missedEvents": missed_events,
            "falseRateRule": "오탐 Present / (오탐 Present + Not Present) × 100",
        }

    def _analyze_configured_idle(
        self,
        location_id: str,
        room_id: str,
        report_start_s: str,
        report_end_s: str,
        limit: int,
        windows: list[dict[str, Any]],
        history: dict[str, list[dict[str, Any]]] | None,
        device_states: dict[str, str] | None,
    ) -> dict[str, Any]:
        devices, _, _ = self._select_devices(location_id, room_id)
        if not devices:
            raise DashboardError("선택한 Room에 Device가 없습니다.")
        report_start = self._parse_idle_datetime(report_start_s)
        report_end = self._parse_idle_datetime(report_end_s)
        limit = max(100, min(int(limit), MAX_DEVICE_HISTORY))
        if history is None:
            history = self._analysis_history(
                location_id, room_id, devices, report_start_s, report_end_s, report_start, report_end, limit
            )

        camera = self._camera_person_crosscheck(location_id, room_id, devices, history, report_start, report_end, limit)
        camera_id = camera["cameraId"]
        if device_states is None:
            device_states = self._idle_device_states(
                devices, (location_id, room_id, report_start_s, report_end_s, limit)
            )
        entry_tolerances = exit_tolerances = entry_checks = camera_exits = None
        if camera["enabled"]:
            entry_tolerances = {field: camera[field] for field in CAMERA_ENTRY_TOLERANCE_FIELDS}
            exit_tolerances = {field: camera[field] for field in CAMERA_EXIT_TOLERANCE_FIELDS}
            entry_checks = self._idle_entry_checks(
                windows, camera["entryTimes"], report_start, report_end, entry_tolerances
            )
            exit_times = camera["exitTimes"]
            exit_after = timedelta(seconds=exit_tolerances["exitAfterSeconds"])
            camera_exits = {
                window["date"]: exit_times[
                    bisect_left(exit_times, window["start"] - exit_after):
                    bisect_left(exit_times, window["end"])
                ]
                for window in windows
            }
        result = self._summarize_idle_windows(
            devices, history, windows, camera.get("match"),
            device_states=device_states, entry_checks=entry_checks, limit=limit,
            camera_entries=camera["personTimes"], camera_exits=camera_exits, exit_tolerances=exit_tolerances,
            reference_camera_id=camera_id,
        )
        return {
            **result,
            "locationId": location_id,
            "roomId": room_id,
            "reportStart": report_start_s,
            "reportEnd": report_end_s,
            "cameraEntryCheck": entry_tolerances,
            "cameraExitCheck": exit_tolerances,
            "cameraVerification": {
                "enabled": camera["enabled"],
                "cameraDeviceId": camera_id,
                "cameraLabel": camera["cameraLabel"],
                "toleranceSeconds": camera["toleranceSeconds"],
                **{field: camera[field] for field in CAMERA_TOLERANCE_FIELDS},
                "personEventCount": camera.get("personEventCount", 0),
            },
            "rule": (
                f"카메라 재실 구간 또는 입실 감지 전 {camera['entryBeforeSeconds']}초"
                f"~후 {camera['entryAfterSeconds']}초 이내는 정탐 · {self._camera_exit_rule(exit_tolerances)}"
                " · 퇴실 기록이 없는 지연 감지는 확인 필요"
                if camera["enabled"]
                else "지정한 무인구간 내 재실 감지 기준"
            ),
        }

    def analyze_idle_false_alarms(
        self,
        location_id: str,
        room_id: str,
        report_start_s: str,
        report_end_s: str,
        limit: int,
        idle_start_s: str,
        idle_end_s: str,
        *,
        history: dict[str, list[dict[str, Any]]] | None = None,
        device_states: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not self.inventory:
            raise DashboardError("먼저 SmartThings에 연결하세요.")
        report_start = self._parse_idle_datetime(report_start_s)
        report_end = self._parse_idle_datetime(report_end_s)
        idle_start = self._parse_idle_datetime(idle_start_s)
        idle_end = self._parse_idle_datetime(idle_end_s)
        if report_end <= report_start:
            raise DashboardError("리포트 종료시각이 올바르지 않습니다.")
        if idle_end <= idle_start:
            raise DashboardError("최초 입실 시각은 마지막 퇴실 시각보다 이후여야 합니다.")
        if idle_start < report_start or idle_end > report_end:
            raise DashboardError("무인시간은 현재 조회된 리포트 시작/종료 범위 안에 있어야 합니다.")
        windows = [{
            "date": idle_start.date().isoformat(),
            "start": idle_start,
            "end": idle_end,
            "seconds": int((idle_end - idle_start).total_seconds()),
        }]
        result = self._analyze_configured_idle(
            location_id, room_id, report_start_s, report_end_s, limit, windows, history, device_states
        )
        return {**result, "idleStart": idle_start_s, "idleEnd": idle_end_s}

    @staticmethod
    def _idle_schedule_windows(
        report_start: datetime,
        report_end: datetime,
        start_hm: str,
        end_hm: str,
        apply_start_date_s: str = "",
        apply_end_date_s: str = "",
        schedule_bounds: tuple[datetime, datetime] | None = None,
        apply_weekends: bool = False,
        apply_holidays: bool = False,
    ) -> list[dict[str, Any]]:
        """조회기간에 걸치는 일별 무인시간대를 생성한다.

        예: 19:00 -> 07:00
        - 11/13 19:00 ~ 11/14 07:00
        - 11/14 19:00 ~ 11/15 07:00
        ...
        조회 시작/종료에 걸치는 첫/마지막 구간은 실제 조회범위로 자동 clip 한다.
        """
        try:
            start_t = datetime.strptime(start_hm, "%H:%M").time()
            end_t = datetime.strptime(end_hm, "%H:%M").time()
        except ValueError as e:
            raise DashboardError("무인시간대는 HH:MM 형식이어야 합니다.") from e

        if report_end <= report_start:
            raise DashboardError("리포트 종료시각이 올바르지 않습니다.")

        windows: list[dict[str, Any]] = []

        # 날짜가 명시되면 해당 기준일 범위만 반복 적용한다.
        # 날짜가 없으면 이전 버전과 동일하게 전체 조회기간을 기준으로 동작한다.
        clip_start, clip_end = report_start, report_end
        if schedule_bounds is not None:
            clip_start, clip_end = schedule_bounds
            if not report_start <= clip_start < clip_end <= report_end:
                raise DashboardError("무인 시작/종료 일시는 현재 리포트 조회 범위 안에 있어야 합니다.")
            day, last_day = clip_start.date(), clip_end.date()
        elif apply_start_date_s or apply_end_date_s:
            try:
                apply_start_date = datetime.strptime(
                    apply_start_date_s or report_start.strftime("%Y-%m-%d"),
                    "%Y-%m-%d",
                ).date()
                apply_end_date = datetime.strptime(
                    apply_end_date_s or report_end.strftime("%Y-%m-%d"),
                    "%Y-%m-%d",
                ).date()
            except ValueError as e:
                raise DashboardError("일괄 분석 적용 날짜 형식이 올바르지 않습니다.") from e

            if apply_end_date < apply_start_date:
                raise DashboardError("적용 종료 날짜는 적용 시작 날짜보다 같거나 이후여야 합니다.")
            if apply_start_date < report_start.date() or apply_end_date > report_end.date():
                raise DashboardError("일괄 분석 적용 날짜는 현재 리포트 조회 날짜 범위 안에 있어야 합니다.")

            day = apply_start_date
            last_day = apply_end_date
        else:
            # Backward compatibility: previous whole-report behavior.
            day = report_start.date() - timedelta(days=1)
            last_day = report_end.date()

        public_holidays: set[date] = set()
        if apply_holidays:
            public_holidays = set(holidays.country_holidays(
                "KR",
                years=range(day.year, last_day.year + 1),
                observed=True,
            ))

        while day <= last_day:
            is_weekend = apply_weekends and day.weekday() >= 5
            is_holiday = apply_holidays and day in public_holidays
            if is_weekend or is_holiday:
                raw_start = datetime.combine(day, datetime_time.min).replace(tzinfo=KST)
                raw_end = datetime.combine(day + timedelta(days=1), datetime_time.min).replace(tzinfo=KST)
                schedule_type = "weekend-holiday" if is_weekend and is_holiday else (
                    "weekend" if is_weekend else "holiday"
                )
            else:
                raw_start = datetime.combine(day, start_t).replace(tzinfo=KST)
                if end_t > start_t:
                    raw_end = datetime.combine(day, end_t).replace(tzinfo=KST)
                else:
                    raw_end = datetime.combine(day + timedelta(days=1), end_t).replace(tzinfo=KST)

                next_day = day + timedelta(days=1)
                next_is_special = (
                    (apply_weekends and next_day.weekday() >= 5)
                    or (apply_holidays and next_day in public_holidays)
                )
                if next_is_special:
                    next_midnight = datetime.combine(next_day, datetime_time.min).replace(tzinfo=KST)
                    raw_end = min(raw_end, next_midnight)
                schedule_type = "daily"

            clipped_start = max(raw_start, clip_start)
            clipped_end = min(raw_end, clip_end)

            if clipped_end > clipped_start:
                windows.append({
                    "date": day.isoformat(),
                    "scheduleType": schedule_type,
                    "start": clipped_start,
                    "end": clipped_end,
                    "rawStart": clipped_start if schedule_bounds is not None else raw_start,
                    "rawEnd": clipped_end if schedule_bounds is not None else raw_end,
                    "seconds": int((clipped_end - clipped_start).total_seconds()),
                })

            day += timedelta(days=1)

        windows.sort(key=lambda x: x["start"])
        return windows

    def analyze_idle_schedule(
        self,
        location_id: str,
        room_id: str,
        report_start_s: str,
        report_end_s: str,
        limit: int,
        schedule_start_hm: str,
        schedule_end_hm: str,
        apply_start_date_s: str = "",
        apply_end_date_s: str = "",
        schedule_bounds: tuple[datetime, datetime] | None = None,
        *,
        apply_weekends: bool = False,
        apply_holidays: bool = False,
        history: dict[str, list[dict[str, Any]]] | None = None,
        device_states: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not self.inventory:
            raise DashboardError("먼저 SmartThings에 연결하세요.")
        if self._idle_effective_mode(location_id, room_id, "schedule") == "camera":
            return self.analyze_idle_camera_auto(
                location_id, room_id, report_start_s, report_end_s, limit,
                schedule_start_hm, schedule_end_hm, apply_start_date_s, apply_end_date_s,
                schedule_bounds, history=history, device_states=device_states,
            )
        report_start = self._parse_idle_datetime(report_start_s)
        report_end = self._parse_idle_datetime(report_end_s)
        windows = self._idle_schedule_windows(
            report_start, report_end, schedule_start_hm, schedule_end_hm,
            apply_start_date_s, apply_end_date_s, schedule_bounds,
            apply_weekends, apply_holidays,
        )
        if not windows:
            raise DashboardError("현재 조회기간에 적용 가능한 무인시간대가 없습니다.")
        result = self._analyze_configured_idle(
            location_id, room_id, report_start_s, report_end_s, limit, windows, history, device_states
        )
        return {
            **result,
            "scheduleStart": schedule_start_hm,
            "scheduleEnd": schedule_end_hm,
            "scheduleDateStart": apply_start_date_s or report_start.date().isoformat(),
            "scheduleDateEnd": apply_end_date_s or report_end.date().isoformat(),
            "overnight": schedule_end_hm <= schedule_start_hm,
            "applyWeekends": apply_weekends,
            "applyHolidays": apply_holidays,
        }

    @staticmethod
    def _idle_camera_day_windows(
        report_start: datetime,
        report_end: datetime,
        apply_start_date_s: str = "",
        apply_end_date_s: str = "",
        schedule_bounds: tuple[datetime, datetime] | None = None,
    ) -> list[dict[str, Any]]:
        return State._idle_schedule_windows(
            report_start,
            report_end,
            "00:00",
            "00:00",
            apply_start_date_s or report_start.date().isoformat(),
            apply_end_date_s or report_end.date().isoformat(),
            schedule_bounds,
        )

    def analyze_idle_camera_auto(
        self,
        location_id: str,
        room_id: str,
        report_start_s: str,
        report_end_s: str,
        limit: int,
        schedule_start_hm: str,
        schedule_end_hm: str,
        apply_start_date_s: str = "",
        apply_end_date_s: str = "",
        schedule_bounds: tuple[datetime, datetime] | None = None,
        *,
        history: dict[str, list[dict[str, Any]]] | None = None,
        device_states: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Room별 SmartThings 카메라 기준으로 날짜별 실제 무인시간을 자동 산출한다.

        1순위(실제 확인된 IP Camera Event)
        - cameraEvent/event/personDisappear = 마지막 실제 퇴실
        - 이후 cameraEvent/event/person      = 다음 최초 실제 입실
        - 조회 종료까지 입실이 없고 최소 무활동 시간을 충족하면 진행 중 무인 구간으로 처리

        2순위/검증
        - motionSensor/motion/inactive = 퇴실 보조 검증
        - motionSensor/motion/active   = 입실 보조 검증

        카메라가 연동된 경우 사용자 설정 일일 시간은 무시하고,
        날짜별로 가장 긴 유효 퇴실→입실 구간을 선택한다.
        """
        if self._idle_effective_mode(location_id, room_id, "camera") == "schedule":
            return self.analyze_idle_schedule(
                location_id, room_id, report_start_s, report_end_s, limit,
                schedule_start_hm, schedule_end_hm, apply_start_date_s, apply_end_date_s,
                schedule_bounds, history=history, device_states=device_states,
            )
        ctx = self._camera_cached_context(
            location_id, room_id, report_start_s, report_end_s, limit, history=history
        )
        report_start = ctx["reportStart"]
        report_end = ctx["reportEnd"]
        config = ctx["config"]
        tolerances = self._camera_tolerances(config)
        entry_tolerances = {field: tolerances[field] for field in CAMERA_ENTRY_TOLERANCE_FIELDS}
        exit_tolerances = {field: tolerances[field] for field in CAMERA_EXIT_TOLERANCE_FIELDS}
        before = timedelta(seconds=entry_tolerances["entryBeforeSeconds"])
        after = timedelta(seconds=entry_tolerances["entryAfterSeconds"])
        exit_after = timedelta(seconds=exit_tolerances["exitAfterSeconds"])
        min_gap_min = max(30, min(int(config.get("minGapMinutes") or 120), 720))
        margin_min = max(60, min(int(config.get("searchMarginMinutes") or 360), 720))

        nominal = self._idle_camera_day_windows(
            report_start,
            report_end,
            apply_start_date_s,
            apply_end_date_s,
            schedule_bounds,
        )
        if not nominal:
            raise DashboardError("현재 조회기간에 적용 가능한 분석 날짜가 없습니다.")
        analysis_start = nominal[0]["start"]
        analysis_end = nominal[-1]["end"]

        camera_rows = sorted(ctx["cameraRows"], key=lambda x: x["dt"])
        exits = [x for x in camera_rows if not x["positive"]]
        entries = [x for x in camera_rows if x["positive"]]
        if not exits:
            raise DashboardError(
                f"카메라 {ctx['cameraLabel']}의 {ctx['family']} Event에 "
                "퇴실 전환이 존재하지 않습니다. "
                "cameraEvent person/personDisappear 또는 motion active/inactive 기록을 확인하세요."
            )

        # Consecutive exit records before the same entry describe one interval.
        # Keep the last exit so the period total cannot count it twice.
        entry_times = [entry["dt"] for entry in entries]
        exit_times = [exit_event["dt"] for exit_event in exits]
        pairs_by_entry = {}
        for exit_event in exits:
            index = bisect_right(entry_times, exit_event["dt"])
            if index < len(entries):
                pairs_by_entry[index] = exit_event
        pairs = []
        for index, exit_event in pairs_by_entry.items():
            entry = entries[index]
            confirmed_start = exit_event["dt"] + exit_after
            confirmed_end = entry["dt"] - before
            seconds = (confirmed_end - confirmed_start).total_seconds()
            if seconds >= min_gap_min * 60:
                pairs.append((exit_event, entry, seconds))

        latest_exit = exits[-1]
        if bisect_right(entry_times, latest_exit["dt"]) == len(entries):
            confirmed_start = latest_exit["dt"] + exit_after
            open_seconds = (analysis_end - confirmed_start).total_seconds()
            if open_seconds >= min_gap_min * 60:
                pairs.append((latest_exit, None, open_seconds))

        resolved = []
        automatic_entries = {}
        camera_exits = {}
        unresolved = []
        used_pairs = set()
        open_interval_resolved = False
        margin = timedelta(minutes=margin_min)

        motion_rows = [
            x for x in ctx.get("cameraAllRows", [])
            if x.get("family") == "motion"
        ]

        def event_value(row: dict[str, Any]) -> str:
            e = row.get("event", {})
            v = e.get("value")
            if isinstance(v, (dict, list)):
                return json.dumps(v, ensure_ascii=False, sort_keys=True)
            return "" if v is None else str(v)

        def motion_near(dt: datetime, positive: bool, seconds: int = 300) -> bool:
            return any(
                bool(x["positive"]) == positive
                and abs((x["dt"] - dt).total_seconds()) <= seconds
                for x in motion_rows
            )

        for w in nominal:
            if open_interval_resolved:
                continue
            raw_start = w["rawStart"]
            raw_end = w["rawEnd"]
            search_start = max(report_start, raw_start - margin)
            search_end = min(report_end, raw_end + margin)
            best = None
            best_score = None

            for exit_ev, entry_ev, gap_sec in pairs:
                edt = exit_ev["dt"]
                idt = entry_ev["dt"] if entry_ev is not None else analysis_end
                if edt.date().isoformat() != w["date"]:
                    continue
                if (edt, idt) in used_pairs:
                    continue
                if idt <= search_start or edt >= search_end:
                    continue
                confirmed_start = edt + exit_after
                confirmed_end = entry_ev["dt"] - before if entry_ev is not None else analysis_end
                covered_start = max(confirmed_start, analysis_start)
                covered_end = min(confirmed_end, analysis_end)
                covered_seconds = (covered_end - covered_start).total_seconds()
                if covered_seconds <= 0:
                    continue
                # Choose the longest valid absence beginning on this calendar date.
                score = (covered_seconds, gap_sec)
                if best_score is None or score > best_score:
                    best_score = score
                    best = (exit_ev, entry_ev, gap_sec)

            if best is None:
                unresolved.append({
                    "date": w["date"],
                    "reason": f"{min_gap_min}분 이상 퇴실→입실 Camera Event 구간을 찾지 못함",
                })
                continue

            exit_ev, entry_ev, gap_sec = best
            idle_end_candidate = (
                entry_ev["dt"] - before if entry_ev is not None else analysis_end
            )
            used_pairs.add((
                exit_ev["dt"],
                entry_ev["dt"] if entry_ev is not None else analysis_end,
            ))

            idle_start = max(exit_ev["dt"] + exit_after, analysis_start)
            idle_end = min(idle_end_candidate, analysis_end)
            if idle_end <= idle_start:
                unresolved.append({"date": w["date"], "reason": "카메라 무인구간이 조회범위 밖임"})
                continue

            exit_motion = motion_near(exit_ev["dt"], False)
            entry_motion = entry_ev is not None and motion_near(entry_ev["dt"], True)
            if ctx["family"] == "person":
                if exit_motion and entry_motion:
                    confidence = "HIGH"
                elif exit_motion or entry_motion:
                    confidence = "NORMAL"
                else:
                    confidence = "PERSON"
            elif ctx["family"] == "motion":
                confidence = "MOTION"
            else:
                confidence = "NORMAL"

            resolved.append({
                "date": w["date"],
                "start": idle_start,
                "end": idle_end,
                "rawStart": idle_start,
                "rawEnd": idle_end,
                "seconds": int((idle_end - idle_start).total_seconds()),
                "cameraLastDetection": exit_ev["dt"].strftime("%Y-%m-%d %H:%M:%S"),
                "cameraFirstDetection": (
                    entry_ev["dt"].strftime("%Y-%m-%d %H:%M:%S") if entry_ev is not None else ""
                ),
                "cameraOpenEnded": entry_ev is None,
                "cameraExitEvent": event_value(exit_ev),
                "cameraEntryEvent": event_value(entry_ev) if entry_ev is not None else "",
                "motionExitVerified": exit_motion,
                "motionEntryVerified": entry_motion,
                "cameraConfidence": confidence,
                "cameraGapSeconds": int(gap_sec),
            })
            if idle_start <= exit_ev["dt"] + exit_after:
                camera_exits[w["date"]] = [exit_ev["dt"]]
            if entry_ev is not None:
                next_exit = bisect_right(exit_times, entry_ev["dt"])
                scope_end = min(analysis_end, exit_times[next_exit]) if next_exit < len(exit_times) else analysis_end
                automatic_entries[w["date"]] = AutomaticEntryWindow(
                    preceding_exit=exit_ev["dt"],
                    entry=entry_ev["dt"],
                    earliest=entry_ev["dt"] - before,
                    latest=entry_ev["dt"] + after,
                    scope_end=scope_end,
                )
            else:
                open_interval_resolved = True

        if not resolved:
            raise DashboardError(
                "카메라 Event에서 자동 적용 가능한 퇴실→입실 무인시간을 찾지 못했습니다. "
                "cameraEvent person/personDisappear 기록과 최소 무활동 시간을 확인하세요."
            )
        resolved.sort(key=lambda x: x["start"])

        devices = ctx["devices"]
        if device_states is None:
            device_states = self._idle_device_states(
                devices, (location_id, room_id, report_start_s, report_end_s, ctx["limit"])
            )
        family_labels = {"person": "Person/Human", "presence": "Presence/Occupancy", "motion": "Motion"}
        entry_checks = {}
        for day, window in automatic_entries.items():
            latest = window.latest
            if window.scope_end < analysis_end:
                latest = min(latest, window.scope_end - timedelta.resolution)
            if analysis_start <= window.earliest <= window.entry <= latest < analysis_end:
                entry_checks[day] = [(window.entry, window.earliest, latest)]
        result = self._summarize_idle_windows(
            devices, ctx["data"], resolved,
            device_states=device_states, entry_checks=entry_checks, limit=ctx["limit"],
            automatic_entries=automatic_entries, camera_exits=camera_exits, exit_tolerances=exit_tolerances,
            reference_camera_id=ctx["cameraId"],
        )
        return {
            **result,
            "locationId": location_id,
            "roomId": room_id,
            "reportStart": report_start_s,
            "reportEnd": report_end_s,
            "scheduleStart": "",
            "scheduleEnd": "",
            "mode": "cameraAuto",
            "dailyTimesApplied": False,
            "cameraEntryCheck": entry_tolerances,
            "cameraExitCheck": exit_tolerances,
            "camera": {
                "deviceId": ctx["cameraId"],
                "label": ctx["cameraLabel"],
                "family": ctx["family"],
                "familyLabel": family_labels.get(ctx["family"], ctx["family"]),
                "minGapMinutes": min_gap_min,
                "searchMarginMinutes": margin_min,
            },
            "unresolvedCount": len(unresolved),
            "unresolved": unresolved,
            "rule": (
                f"카메라 퇴실 후 {exit_tolerances['exitAfterSeconds']}초부터 "
                f"입실 전 {entry_tolerances['entryBeforeSeconds']}초까지 재실 감지 기준 · "
                f"입실 전 {entry_tolerances['entryBeforeSeconds']}초~후 {entry_tolerances['entryAfterSeconds']}초는 정탐"
                f" · {self._camera_exit_rule(exit_tolerances)}"
            ),
        }

    def _idle_effective_mode(self, location_id: str, room_id: str, requested_mode: str) -> str:
        if requested_mode not in ("schedule", "camera"):
            return requested_mode
        config = self._camera_room_config(location_id, room_id)
        return "camera" if str(config.get("cameraDeviceId") or "") else "schedule"

    def analyze_idle_overview(
        self,
        location_id: str,
        room_id: str,
        report_start_s: str,
        report_end_s: str,
        limit: int,
        options: IdleAnalysisOptions,
        *,
        history: dict[str, list[dict[str, Any]]] | None = None,
        device_states: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        report_args = (location_id, room_id, report_start_s, report_end_s, limit)
        mode = self._idle_effective_mode(location_id, room_id, options.mode)
        if mode == "manual":
            if not options.start or not options.end:
                raise DashboardError("마지막 실제 퇴실과 최초 실제 입실 시각을 입력하세요.")
            start, end = options.start, options.end
            result = self.analyze_idle_false_alarms(
                *report_args, start, end, history=history, device_states=device_states
            )
        elif mode in ("schedule", "camera"):
            if bool(options.start) != bool(options.end):
                raise DashboardError("분석 기간의 시작과 종료를 모두 입력하세요.")
            start = options.start or report_start_s
            end = options.end or report_end_s
            analyze = self.analyze_idle_camera_auto if mode == "camera" else self.analyze_idle_schedule
            schedule_args = (
                (*report_args, "", "")
                if mode == "camera"
                else (*report_args, options.daily_start, options.daily_end)
            )
            apply_weekends = options.apply_weekends
            apply_holidays = options.apply_holidays
            if len(start) == len(end) == 10:
                # Date selections include both starting dates of the recurring windows.
                schedule_options = (
                    {"apply_weekends": apply_weekends, "apply_holidays": apply_holidays}
                    if mode == "schedule" and options.mode == "schedule" else {}
                )
                result = analyze(
                    *schedule_args, start, end, **schedule_options,
                    history=history, device_states=device_states,
                )
            else:
                bounds = (self._parse_idle_datetime(start), self._parse_idle_datetime(end))
                schedule_options = (
                    {"apply_weekends": apply_weekends, "apply_holidays": apply_holidays}
                    if mode == "schedule" and options.mode == "schedule" else {}
                )
                result = analyze(
                    *schedule_args, schedule_bounds=bounds, **schedule_options,
                    history=history, device_states=device_states,
                )
        else:
            raise DashboardError("무인시간 분석 방식을 확인하세요.")

        scope = "직접 지정" if options.mode == "manual" else "기간 누적"
        result.update(idleStart=start, idleEnd=end, scope=scope)
        review_events = result["falseEvents"] + result["excludedEvents"]
        for event, detail in zip(review_events, self._idle_false_event_details(result, review_events)):
            event.update(detail)
        if options.day:
            day = next((row for row in result["daily"] if row["date"] == options.day), None)
            if day is None:
                raise DashboardError("선택한 기준일에 집계된 무인구간이 없습니다.")
            false_window = bool(day["presentEvents"])
            return {
                **result, **day,
                "scope": "일별 (Day)",
                "idleStart": day["start"], "idleEnd": day["end"],
                "idleSeconds": day["seconds"],
                "idleHours": round(day["seconds"] / 3600, 2),
                "episodePerHour": round(day["episodes"] * 3600 / day["seconds"], 4) if day["seconds"] else 0.0,
                "windowCount": 1,
                "falseWindowCount": int(false_window),
                "falseWindowRatePct": 100.0 if false_window else 0.0,
                "falseDeviceCount": day["falseDevices"],
                "falseEvents": [row for row in result["falseEvents"] if row["scheduleDate"] == options.day],
                "excludedEvents": [row for row in result["excludedEvents"] if row["scheduleDate"] == options.day],
                "trueEvents": [row for row in result["trueEvents"] if row["scheduleDate"] == options.day],
                "pendingEvents": [row for row in result["pendingEvents"] if row["scheduleDate"] == options.day],
                "missedEvents": [row for row in result["missedEvents"] if row["scheduleDate"] == options.day],
                "daily": [day], "unresolved": [], "unresolvedCount": 0,
            }
        return result

    def _previous_report_snapshot(
        self, location_id: str, room_id: str, start: datetime, end: datetime, limit: int
    ) -> tuple[str, str, ReportSnapshot]:
        duration = end - start
        if not timedelta(0) < duration <= timedelta(days=31):
            raise DashboardError("리포트 조회기간은 0일 초과 31일 이하여야 합니다.")
        previous_start = (start - duration).strftime("%Y-%m-%dT%H:%M")
        previous_end = start.strftime("%Y-%m-%dT%H:%M")
        args = (location_id, room_id, previous_start, previous_end, limit)
        snapshot = self._get_room_report_cache(*args)
        if snapshot is None:
            snapshot = self.build_report(*args, comparison=True)
        return previous_start, previous_end, snapshot

    @staticmethod
    def _idle_false_event_details(
        result: dict[str, Any], events: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        def duration(seconds: float) -> str:
            minutes, remaining = divmod(seconds, 60)
            hours, minutes = divmod(int(minutes), 60)
            parts = []
            if hours:
                parts.append(f"{hours}시간")
            if minutes:
                parts.append(f"{minutes}분")
            if remaining or not parts:
                parts.append(f"{remaining:g}초")
            return " ".join(parts)

        entry_check = result.get("cameraEntryCheck")
        exit_check = result.get("cameraExitCheck")
        camera_based = bool(entry_check or exit_check)
        entry_matches = {}
        for event in result["trueEvents"]:
            if event["cameraReason"] == "entry_window":
                key = (event["deviceId"], event["cameraTime"])
                best = entry_matches.get(key)
                if best is None or event["cameraDeltaSeconds"] < best["cameraDeltaSeconds"]:
                    entry_matches[key] = event

        details = []
        for row in events:
            reason = (
                "카메라 기록으로 판단한 무인시간에 센서가 재실을 감지했습니다."
                if camera_based else "설정한 무인시간에 센서가 재실을 감지했습니다."
            )
            evidence = []
            next_entry = row.get("nextCameraEntryTime")
            if next_entry and entry_check:
                lead = row["secondsBeforeCameraEntry"]
                before = entry_check["entryBeforeSeconds"]
                evidence.append(f"카메라 입실 리포트 {next_entry}")
                if lead > before:
                    reason = (
                        f"센서 재실 리포트가 카메라 입실보다 {duration(lead)} 빨랐습니다. "
                        f"입실 전 허용 오차는 {duration(before)}입니다. "
                        f"허용 범위를 {duration(lead - before)} 초과해 자동 판정에서 오탐으로 표시됐습니다."
                    )
                    match_start = State._parse_idle_datetime(next_entry) - timedelta(seconds=before)
                    evidence.append(
                        f"입실 전 가장 이른 매칭 시각 {match_start:%Y-%m-%d %H:%M:%S} "
                        f"(허용 오차 {duration(before)})"
                    )
                match = entry_matches.get((row["deviceId"], next_entry))
                if match is not None:
                    difference = match["cameraDeltaSeconds"]
                    if difference:
                        direction = "빠름" if match["time"] < next_entry else "늦음"
                        timing = f"카메라보다 {duration(difference)} {direction}"
                    else:
                        timing = "카메라와 같은 시각"
                    evidence.append(
                        f"같은 입실에 매칭된 센서 정탐 {match['time']} ({timing})"
                    )
            if row["cameraReason"] == "after_exit" and exit_check:
                evidence.append(
                    f"직전 카메라 퇴실 리포트 {row['cameraTime']}"
                    f" · 퇴실 후 허용 오차 {duration(exit_check['exitAfterSeconds'])}"
                )
                if not next_entry:
                    reason = "카메라 퇴실 후 허용 시간이 지나 센서가 재실을 감지했습니다."
            if not evidence:
                evidence.append(f"적용 무인시간 {row['scheduleStart']} ~ {row['scheduleEnd']}")
            if sensor_exit := row.get("nextSensorExitTime"):
                evidence.append(
                    f"다음 센서 퇴실 리포트 {sensor_exit}"
                    f" · 이 재실 리포트 이후 {duration(row['secondsToSensorExit'])}"
                )
            else:
                evidence.append("조회된 이력에서 다음 센서 퇴실 리포트를 찾지 못했습니다.")
            details.append({
                "time": row["time"],
                "reason": reason,
                "evidence": evidence,
                "cameraBased": camera_based,
                "reviewId": row["reviewId"],
                "reviewDecision": row["reviewDecision"],
                "firmwareVersion": row["firmwareVersion"],
                "remark": row["remark"],
            })
        return details

    def analyze_previous_idle_history(
        self,
        location_id: str,
        room_id: str,
        report_start: str,
        report_end: str,
        limit: int,
        options: IdleAnalysisOptions,
    ) -> dict[str, Any]:
        start = self._parse_idle_datetime(report_start)
        end = self._parse_idle_datetime(report_end)
        mode = self._idle_effective_mode(location_id, room_id, options.mode)
        manual_start = manual_end = ""
        if mode == "manual":
            idle_start = self._parse_idle_datetime(options.start)
            idle_end = self._parse_idle_datetime(options.end)
            if not start <= idle_start < idle_end <= end:
                raise DashboardError("직접 입력한 무인시간이 조회기간 안에 있어야 합니다.")
            duration = end - start
            manual_start = (idle_start - duration).strftime("%Y-%m-%d %H:%M:%S")
            manual_end = (idle_end - duration).strftime("%Y-%m-%d %H:%M:%S")
        elif mode not in ("schedule", "camera"):
            raise DashboardError("무인시간 분석 방식을 확인하세요.")

        devices, _, _ = self._select_devices(location_id, room_id)
        device_states = self._idle_device_states(
            devices, (location_id, room_id, report_start, report_end, limit)
        )
        previous_start, previous_end, snapshot = self._previous_report_snapshot(
            location_id, room_id, start, end, limit
        )
        period = {"start": previous_start, "end": previous_end, "manualStart": manual_start, "manualEnd": manual_end}
        config = self._camera_room_config(location_id, room_id)
        reference_id = str(config.get("cameraDeviceId") or "")
        reference = self._room_reference_camera(location_id, devices, reference_id)
        history = snapshot.history
        previous_camera_events = history.get(reference_id, [])
        if reference is not None:
            previous_from = self._parse_idle_datetime(previous_start)
            previous_to = self._parse_idle_datetime(previous_end)
            previous_camera_events = self._reference_camera_history(reference, history, previous_from, previous_to, limit)
            previous_camera_events = self._camera_analysis_events(
                reference, previous_camera_events, previous_from, limit
            )
            history = {**history, reference_id: previous_camera_events}
        requires_person = mode != "camera" or (
            reference is not None and self._camera_record_mode(reference, previous_camera_events, config) == "person"
        )
        can_fallback = config.get("auxCameraIds") and config.get("cameraRule", "primary") == "primary"
        if reference is not None and not can_fallback and (
            not previous_camera_events or (
                requires_person and not any(self._camera_event_class(event, strict_person=True) for event in previous_camera_events)
            )
        ):
            return {
                **period,
                "unavailableReason": f"{label(reference)}의 해당 기간 기록 없음",
                "devices": [],
            }
        comparison_args = (location_id, room_id, previous_start, previous_end, limit)
        if mode == "manual":
            result = self.analyze_idle_false_alarms(
                *comparison_args, manual_start, manual_end, history=history, device_states=device_states
            )
        else:
            analyze = self.analyze_idle_camera_auto if mode == "camera" else self.analyze_idle_schedule
            daily_times = ("", "") if mode == "camera" else (options.daily_start, options.daily_end)
            result = analyze(
                *comparison_args, *daily_times,
                **(
                    {"apply_weekends": options.apply_weekends, "apply_holidays": options.apply_holidays}
                    if mode == "schedule" and options.mode == "schedule" else {}
                ),
                history=history, device_states=device_states,
            )
        report_devices = {row["deviceId"]: row for row in snapshot.report["devices"]}
        events_by_device = defaultdict(list)
        excluded_by_device = defaultdict(list)
        review_events = result["falseEvents"] + result["excludedEvents"]
        for row, detail in zip(review_events, self._idle_false_event_details(result, review_events)):
            target = excluded_by_device if row["reviewDecision"] == "excluded" else events_by_device
            target[row["deviceId"]].append(detail)
        devices = []
        for row in result["devices"]:
            device_id = row["deviceId"]
            report_device = report_devices.get(device_id, {})
            events = events_by_device[device_id]
            devices.append({
                "deviceId": device_id,
                "count": row["presentEvents"],
                "pendingCount": row["pendingPresentEvents"],
                "times": [event["time"] for event in events],
                "events": events,
                "excludedEvents": excluded_by_device[device_id],
                "hasPresenceHistory": bool(report_device.get("counts", {}).get("presence_total")),
                "truncated": bool(report_device.get("truncated")),
            })
        return {
            **period,
            "unresolvedCount": result.get("unresolvedCount", 0),
            "devices": devices,
        }

    def job_status(self, job_id: str, *, preparation_only: bool = False,
                   session: ReportSession | None = None) -> dict[str, Any]:
        with self.lock:
            job = (session or self.local_session).jobs.get(job_id)
            if not job:
                raise DashboardError("조회 작업을 찾지 못했습니다.")
            preparation = job.get("_cameraPreparation", {}).get("status", "")
            if preparation_only:
                return {"cameraPreparation": preparation}
            result = dict(job)
            snapshot = result.pop("_snapshot", None)
            result.pop("_cameraPreparation", None)
            if result["status"] == "done":
                result["snapshotAvailable"] = snapshot is not None
                result["cameraPreparation"] = preparation
            return result

    def _report_for_export(self, job_id: str, session: ReportSession | None = None) -> ReportSnapshot:
        session = session or self.local_session
        with self.lock:
            snapshot = session.jobs.get(job_id, {}).get("_snapshot") if job_id else session.active_report
        if snapshot is None:
            raise DashboardError("리포트 조회 결과를 찾을 수 없습니다. 리포트를 다시 조회하세요.")
        return snapshot

    def start_timeline_recording(
        self, job_id: str, device_id: str, device_ids: list[str] | None = None,
    ) -> dict[str, str]:
        if self.demo or not job_id:
            raise DashboardError("실시간 측정 전에 Room 리포트를 조회하세요.")
        snapshot = self._report_for_export(job_id)
        lanes, _ = self._presence_timeline_lanes(snapshot)
        selected = self._select_live_timeline_lanes(lanes, device_id, device_ids)
        scope = tuple(sorted(lane["deviceId"] for lane in selected))
        if self.raw_csv_dir is None:
            raise DashboardError("Raw CSV 네트워크 경로를 설정한 뒤 측정을 시작하세요.")

        recording_id = uuid.uuid4().hex
        started_at = datetime.now(KST)
        directory = self.raw_csv_dir / TIMELINE_CSV_FOLDER
        path = directory / f"{started_at:%Y-%m-%d_%H%M%S}_{recording_id[:12]}.csv"
        try:
            if not self.raw_csv_root or not self.raw_csv_root.is_dir():
                raise DashboardError("Raw CSV 네트워크 기본 폴더에 연결할 수 없습니다.")
            # Create only descendants, even if the share disappears after is_dir().
            parent = self.raw_csv_root
            for part in directory.relative_to(parent).parts:
                parent = parent / part
                parent.mkdir(exist_ok=True)
            with path.open("x", encoding="utf-8-sig", newline="") as output:
                csv.writer(output).writerow(TIMELINE_CSV_FIELDS)
        except OSError as e:
            log_error("create network timeline CSV", e)
            raise DashboardError("네트워크 Raw CSV 폴더에 측정 파일을 만들 수 없습니다.") from e

        with self.lock:
            self.local_session.timeline_recordings[recording_id] = TimelineRecording(path, started_at, job_id, scope)
            if len(self.local_session.timeline_recordings) > ROOM_REPORT_CACHE_SIZE:
                del self.local_session.timeline_recordings[next(iter(self.local_session.timeline_recordings))]
        return {"recordingId": recording_id, "filename": path.name}

    def _append_timeline_recording(
        self, recording: TimelineRecording, source: str, collected_at: datetime,
        events: list[tuple[dict[str, Any], datetime, dict[str, Any]]],
    ) -> str:
        with recording.lock:
            if recording.error:
                return recording.error
            rows = []
            keys = set()
            sampled = set()
            for lane, at, event in events:
                device_id = lane["deviceId"]
                value = str(event.get("value", ""))
                key = (source, device_id, at, value)
                initial = source == "status" and at < recording.started_at
                if initial and (device_id in recording.sampled_devices or device_id in sampled):
                    continue
                if (at < recording.started_at and not initial) or key in recording.seen or key in keys:
                    continue
                keys.add(key)
                sampled.add(device_id)
                rows.append((
                    at.isoformat(timespec="milliseconds"), collected_at.isoformat(timespec="milliseconds"),
                    device_id, lane["label"], event.get("component") or event.get("componentId") or "main",
                    lane["source"], event.get("attribute") or event.get("attributeName") or "",
                    value, source, int(initial), json.dumps(event, ensure_ascii=False, default=str),
                ))
            if not rows:
                return ""
            try:
                with recording.path.open("a", encoding="utf-8", newline="") as output:
                    csv.writer(output).writerows(rows)
            except OSError as e:
                log_error("append network timeline CSV", e)
                recording.error = "네트워크 CSV 저장에 실패해 측정을 중지했습니다. 저장된 파일을 확인하세요."
                return recording.error
            recording.seen.update(keys)
            if source == "status":
                recording.sampled_devices.update(sampled)
            return ""

    def _presence_timeline_lanes(
        self, snapshot: ReportSnapshot,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        report = snapshot.report
        devices, _, _ = self._select_devices(report["selectedLocationId"], report["selectedRoomId"])
        by_id = {did(device): device for device in devices}
        location_id = report["selectedLocationId"]
        config = self._camera_room_config(location_id, report["selectedRoomId"])
        reference_id = str(config.get("cameraDeviceId") or "")
        rows = report["devices"]
        auxiliary = config.get("auxCameraIds", [])
        external = set()
        for key in [reference_id, *auxiliary]:
            camera = self._room_reference_camera(location_id, devices, key)
            if camera and key not in by_id:
                external.add(key)
                by_id[key] = camera
                rows = [*rows, {"deviceId": key, "label": label(camera)}]
        lanes = []
        for row in rows:
            key = row["deviceId"]
            device = by_id.get(key)
            if device is None:
                continue
            history = snapshot.history.get(key, [])
            caps = self._extract_capabilities(device) | {
                str(event.get("capability") or event.get("capabilityId") or "") for event in history
            }
            camera = key == reference_id or self._is_camera_device(device, history)
            source = next((cap for cap in (
                ("cameraEvent",) if camera else ("presenceSensor", "motionSensor")
            ) if cap in caps), "")
            if source:
                lanes.append({
                    "deviceId": key, "label": row["label"], "source": source,
                    "reference": key == reference_id, "truncated": bool(row.get("truncated")),
                    "room": str(device.get("roomName") or ""),
                    "otherRoom": key in external,
                    "cameraRule": config.get("cameraRule", "primary"),
                    "auxiliary": key in auxiliary, "auxCount": len(auxiliary),
                })
        lanes.sort(key=lambda lane: (not lane["reference"], lane["label"].casefold()))
        return lanes, by_id

    @staticmethod
    def _select_live_timeline_lanes(
        lanes: list[dict[str, Any]], device_id: str, device_ids: list[str] | None,
    ) -> list[dict[str, Any]]:
        requested = set(device_ids) if device_ids is not None else ({device_id} if device_id else None)
        if requested is not None:
            if requested - {lane["deviceId"] for lane in lanes}:
                raise DashboardError("선택한 Room의 타임라인 장치를 찾을 수 없습니다.")
            lanes = [lane for lane in lanes if lane["deviceId"] in requested
                     or (device_ids is None and (lane["reference"] or lane.get("auxiliary")))]
        if not 0 < len(lanes) <= TIMELINE_LIVE_MAX_DEVICES:
            raise DashboardError(f"실시간 측정은 장치 1~{TIMELINE_LIVE_MAX_DEVICES}대를 선택하세요.")
        return lanes

    def presence_timeline(
        self, job_id: str, after_ms: int | None = None, device_id: str = "", *,
        session: ReportSession | None = None,
        status: bool = False, check_connection=None, recording_id: str = "", device_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        session = session or self.local_session
        snapshot = self._report_for_export(job_id, session)
        report = snapshot.report
        lanes, by_id = self._presence_timeline_lanes(snapshot)
        start_text = report["startDate"]
        start = self._parse_idle_datetime(start_text + "T00:00" if len(start_text) == 10 else start_text)
        end_text = report["endDate"]
        end = (self._parse_idle_datetime(end_text + "T00:00") + timedelta(days=1)
               if len(end_text) == 10 else self._parse_idle_datetime(end_text))
        now = datetime.now(KST)
        end = min(end, now) if not self.demo else end

        data = snapshot.history
        camera_warning = ""
        recording = None
        if after_ms is not None or status:
            if self.demo:
                raise DashboardError("데모에서는 조회기간의 타임라인을 확인할 수 있습니다.")
            lanes = self._select_live_timeline_lanes(lanes, device_id, device_ids)
            if recording_id:
                scope = tuple(sorted(lane["deviceId"] for lane in lanes))
                with self.lock:
                    recording = session.timeline_recordings.get(recording_id)
                    if recording and (recording.job_id, recording.device_ids) == (job_id, scope):
                        session.timeline_recordings[recording_id] = session.timeline_recordings.pop(recording_id)
                    else:
                        return {"recordingError": "측정 기록을 찾을 수 없습니다. 측정을 다시 시작하세요."}
        if status:
            return self._presence_timeline_status(lanes, check_connection, recording)
        if after_ms is not None:
            if not int((now - TIMELINE_LIVE_MAX_GAP).timestamp() * 1000) <= after_ms <= int(now.timestamp() * 1000):
                raise DashboardError("최근 15분 이내까지 리포트를 조회한 뒤 추적을 시작하세요.")
            anchor = datetime.fromtimestamp(after_ms / 1000, KST)
            start = max(start, anchor - timedelta(minutes=2))
            end = now
            limit = 500
            data = self.fetch_device_histories(
                [by_id[lane["deviceId"]] for lane in lanes], start, end, limit,
                progress_cb=(lambda *_: check_connection()) if check_connection else None,
                first_page_limit=300,
                page_options={"max_retries": 1, "timeout": 20, "check_connection": check_connection},
            )
            if any(len(events) >= limit for events in data.values()):
                raise DashboardError("실시간 구간의 이벤트가 조회 상한에 도달했습니다. 리포트를 다시 조회하세요.")
        else:
            for external in lanes:
                if not external.get("otherRoom") or external["deviceId"] in data or end <= start:
                    continue
                camera_id = external["deviceId"]
                limit = int(report.get("limitPerDevice") or DEFAULT_LIMIT)
                try:
                    camera = by_id[camera_id]
                    if session.jobs.get(job_id, {}).get("serverCopy"):
                        with self.raw_archive_lock:
                            events = self._load_raw_history({camera_id}, start, end)[camera_id]
                        data = {**data, camera_id: events}
                        camera_warning = "다른 Room의 기준 카메라는 보관된 이력만 표시합니다."
                    else:
                        events = self._reference_camera_history(camera, data, start, end, limit)
                        data = {**data, camera_id: self._camera_analysis_events(camera, events, start, limit)}
                except (DashboardError, OSError) as e:
                    log_error("timeline external reference camera", e)
                    camera_warning = f"{external['label']} 카메라 기록 조회 실패 · 다시 조회하세요."

        captured = []
        for lane in lanes:
            points = set()
            for event in data.get(lane["deviceId"], []):
                cap = str(event.get("capability") or event.get("capabilityId") or "")
                component = str(event.get("component") or event.get("componentId") or "main")
                if cap != lane["source"] or component != "main":
                    continue
                key = event_key(event, is_camera=cap == "cameraEvent")
                timestamp = evt_time(event)
                if key in ("presence_present", "presence_not_present") and timestamp and start <= timestamp < end:
                    points.add((int(timestamp.timestamp() * 1000), int(key == "presence_present")))
                    if recording:
                        captured.append((lane, timestamp, event))
            lane["points"] = sorted(points)

        result = {
            "start": int(start.timestamp() * 1000), "end": int(end.timestamp() * 1000),
            "lanes": lanes, "maxLiveDevices": TIMELINE_LIVE_MAX_DEVICES,
            "statusPollMs": TIMELINE_STATUS_INTERVAL_SECONDS * 1000,
            "liveFrom": int((now - TIMELINE_LIVE_MAX_GAP).timestamp() * 1000),
            "demo": self.demo,
            "cameraWarning": camera_warning,
        }
        if recording:
            result["recordingError"] = self._append_timeline_recording(
                recording, "history", datetime.now(KST), captured,
            )
        return result

    def _presence_timeline_status(
        self, lanes: list[dict[str, Any]], check_connection=None, recording: TimelineRecording | None = None,
    ) -> dict[str, Any]:
        key = tuple(sorted(lane["deviceId"] for lane in lanes))
        cache = self.timeline_status_cache
        with self.timeline_status_lock:
            if check_connection:
                check_connection()
            cached = cache.get(key)
            if cached and time.monotonic() - cached[0] < TIMELINE_STATUS_INTERVAL_SECONDS:
                _, sampled_at, devices = cached
            else:
                args = ["devices", "-s", "-H", "-j"]
                for device_id in key:
                    args.extend(["-d", device_id])
                devices = items(self._run_json(args, 20))
                sampled_at = int(datetime.now(KST).timestamp() * 1000)
                cache.pop(key, None)
                cache[key] = (time.monotonic(), sampled_at, devices)
                if len(cache) > ROOM_REPORT_CACHE_SIZE:
                    del cache[next(iter(cache))]
            if cache is not self.timeline_status_cache:
                raise DashboardError("SmartThings 연결이 변경되었습니다. 리포트를 다시 조회하세요.")

        by_id = {did(device): device for device in devices}
        result = []
        captured = []
        for lane in lanes:
            device = by_id.get(lane["deviceId"], {})
            cap = lane["source"]
            attr = {"cameraEvent": "event", "presenceSensor": "presence", "motionSensor": "motion"}[cap]
            main = next((item for item in device.get("components") or [] if item.get("id") == "main"), {})
            capability = next((item for item in main.get("capabilities") or [] if item.get("id") == cap), {})
            reading = (capability.get("status") or {}).get(attr) or {}
            event = {"capability": cap, "attribute": attr, **reading}
            state = event_key(event, is_camera=cap == "cameraEvent")
            at = evt_time(event)
            health = device.get("healthState") or {}
            health_at = evt_time({"time": health.get("lastUpdatedDate")})
            if recording and at and state and int(at.timestamp() * 1000) <= sampled_at:
                captured.append((lane, at, {**event, "healthState": health}))
            result.append({
                "deviceId": lane["deviceId"],
                "health": str(health.get("state") or "UNKNOWN").upper(),
                "healthAt": int(health_at.timestamp() * 1000) if health_at else None,
                "point": [int(at.timestamp() * 1000), int(state == "presence_present")]
                if at and state else None,
            })
        response = {"at": sampled_at, "lanes": result}
        if recording:
            response["recordingError"] = self._append_timeline_recording(
                recording, "status", datetime.fromtimestamp(sampled_at / 1000, KST), captured,
            )
        return response

    def raw_rows_for_device(
        self,
        device_id: str = "",
        mode: str = "all",
        modes: list[str] | None = None,
        *,
        job_id: str = "", session: ReportSession | None = None,
    ) -> list[dict[str, Any]]:
        """현재 조회 결과의 Raw Event를 Device/항목별로 서버에서 직접 필터링."""
        rows = self._report_for_export(job_id, session).raw_rows
        if device_id and device_id != "__ALL__":
            rows = [x for x in rows if str(x.get("deviceId") or "") == device_id]

        selected = [x for x in (modes or []) if x]
        if not selected:
            selected = [mode or "all"]
        if "all" in selected:
            return [dict(x) for x in rows]

        presence_modes = {"presence_present": "presence", "presence_not_present": "absence"}
        selected_set = set(selected)
        result = []
        for row in rows:
            key = row.get("eventKey") or "other"
            mode_key = presence_modes.get(key, key)
            if mode_key in selected_set or ("aggregate" in selected_set and row.get("aggregate")):
                result.append(dict(row))
        return result

    @staticmethod
    def _reduction_pct(previous: int | float, current: int | float) -> float | None:
        previous = float(previous or 0)
        current = float(current or 0)
        if previous == 0:
            if current == 0:
                return 0.0
            return None
        return round((previous - current) / previous * 100.0, 1)

    @staticmethod
    def _sum_report_counts(report: dict[str, Any]) -> dict[str, int]:
        keys = [
            "illuminance",
            "temperature",
            "humidity",
            "presence_present",
            "presence_not_present",
            "presence_total",
            "total",
        ]
        out = {k: 0 for k in keys}
        for d in report.get("devices", []):
            c = d.get("counts", {})
            for k in keys:
                out[k] += int(c.get(k, 0) or 0)
        return out

    def _report_payload(
        self,
        location_id: str,
        room_id: str,
        start_s: str,
        end_s: str,
        limit: int,
        idle_start_s: str,
        idle_end_s: str,
        *,
        idle_options: IdleAnalysisOptions | None = None,
    ) -> dict[str, Any]:
        """내부 보고용 PPT 데이터 구성.

        비교 기준:
        - 현재 조회기간과 길이가 같은 직전 동일기간

        오탐 분석:
        - 마지막 실제 퇴실 ~ 최초 실제 입실 무인시간
        - 기기별 재실 이벤트를 오탐 후보로 집계
        """
        def parse_local(value: str) -> datetime:
            try:
                return datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=KST)
            except ValueError as e:
                raise DashboardError("HTML 리포트 날짜/시간 형식 오류") from e

        start_dt = parse_local(start_s)
        end_dt = parse_local(end_s)
        if end_dt <= start_dt:
            raise DashboardError("종료 일시는 시작 일시보다 이후여야 합니다.")

        if idle_options is None and (not idle_start_s or not idle_end_s):
            raise DashboardError(
                "Report HTML에는 오탐 분석이 필수입니다. "
                "마지막 실제 퇴실 / 최초 실제 입실 시간을 먼저 입력하세요."
            )

        snapshot = self._get_room_report_cache(location_id, room_id, start_s, end_s, limit)
        if snapshot is None:
            snapshot = self.build_report(location_id, room_id, start_s, end_s, limit)
        start_s, end_s = snapshot.report["startDate"], snapshot.report["endDate"]
        start_dt, end_dt = parse_local(start_s), parse_local(end_s)
        current = {
            **snapshot.report,
            "devices": [dict(row) for row in snapshot.report["devices"]],
            "rooms": [dict(row) for row in snapshot.report["rooms"]],
        }

        # Report HTML 발행 시점의 Health는 최신 상태로 강제 갱신.
        # 기존 Report Count 값은 변경하지 않는다.
        self.attach_health_to_report(current, force=True)

        report_args = (location_id, room_id, start_s, end_s, limit)
        device_states = {row["deviceId"]: row["healthState"] for row in current["devices"]}
        if idle_options is None:
            idle = self.analyze_idle_false_alarms(
                *report_args, idle_start_s, idle_end_s, history=snapshot.history, device_states=device_states
            )
        else:
            idle = self.analyze_idle_overview(
                *report_args, idle_options, history=snapshot.history, device_states=device_states
            )
        prev_start_s, prev_end_s, previous_snapshot = self._previous_report_snapshot(
            location_id, room_id, start_dt, end_dt, limit
        )
        previous = previous_snapshot.report

        cur_sum = self._sum_report_counts(current)
        prev_sum = self._sum_report_counts(previous)

        # Report HTML 전체 Report 감소율 Rating:
        # 현재 Health가 ONLINE인 Device만 고정 대상으로 삼아
        # 동일 Device의 현재기간 vs 직전 동일기간 Total을 비교한다.
        current_online_ids = {
            str(d.get("deviceId") or "")
            for d in current.get("devices", [])
            if str(d.get("healthState") or "").upper() == "ONLINE"
        }
        previous_by_id_for_rating = {
            str(d.get("deviceId") or ""): d
            for d in previous.get("devices", [])
        }

        online_rating_current_total = 0
        online_rating_previous_total = 0
        for d in current.get("devices", []):
            device_id = str(d.get("deviceId") or "")
            if device_id not in current_online_ids:
                continue
            online_rating_current_total += int(
                (d.get("counts") or {}).get("total", 0) or 0
            )
            online_rating_previous_total += int(
                (
                    previous_by_id_for_rating
                    .get(device_id, {})
                    .get("counts", {})
                    .get("total", 0)
                ) or 0
            )

        online_rating_reduction_pct = self._reduction_pct(
            online_rating_previous_total,
            online_rating_current_total,
        )

        capability_rows = []
        cap_defs = [
            ("Total Report", "total"),
            ("조도", "illuminance"),
            ("온도", "temperature"),
            ("습도", "humidity"),
            ("Present", "presence_present"),
            ("Not Present", "presence_not_present"),
        ]
        metric_health = current.get("metricHealthCounts", {})
        for label_text, key in cap_defs:
            cur = cur_sum[key]
            prev = prev_sum[key]
            hs = metric_health.get(key, {})
            is_total_row = key == "total"
            capability_rows.append({
                "item": label_text,
                "current": cur,
                "previous": (
                    online_rating_previous_total
                    if is_total_row else prev
                ),
                "previousAll": prev,
                "delta": (
                    online_rating_current_total - online_rating_previous_total
                    if is_total_row else cur - prev
                ),
                "reductionPct": (
                    online_rating_reduction_pct
                    if is_total_row else self._reduction_pct(prev, cur)
                ),
                "online": int(hs.get("ONLINE", 0) or 0),
                "offline": int(hs.get("OFFLINE", 0) or 0),
                "other": int(hs.get("UNHEALTHY", 0) or 0) + int(hs.get("UNKNOWN", 0) or 0),
            })

        prev_by_id = {
            str(d.get("deviceId") or ""): d
            for d in previous.get("devices", [])
        }
        false_by_id = {
            str(d.get("deviceId") or ""): d
            for d in idle.get("devices", [])
        }

        device_rows = []
        for d in current.get("devices", []):
            did_ = str(d.get("deviceId") or "")
            cur_c = d.get("counts", {})
            pd = prev_by_id.get(did_, {})
            prev_c = pd.get("counts", {})
            fd = false_by_id.get(did_, {})

            cur_total = int(cur_c.get("total", 0) or 0)
            prev_total = int(prev_c.get("total", 0) or 0)

            device_rows.append({
                "deviceId": did_,
                "room": d.get("room", ""),
                "device": d.get("label", ""),
                "currentTotal": cur_total,
                "previousTotal": prev_total,
                "reductionPct": self._reduction_pct(prev_total, cur_total),
                "illuminance": int(cur_c.get("illuminance", 0) or 0),
                "temperature": int(cur_c.get("temperature", 0) or 0),
                "humidity": int(cur_c.get("humidity", 0) or 0),
                "present": int(cur_c.get("presence_present", 0) or 0),
                "notPresent": int(cur_c.get("presence_not_present", 0) or 0),
                "falsePresent": int(fd.get("presentEvents", 0) or 0),
                "falseEpisodes": int(fd.get("episodes", 0) or 0),
                "falseVerdict": fd.get("verdict", "정상"),
                "healthState": str(d.get("healthState") or "UNKNOWN"),
                "healthLastUpdated": str(d.get("healthLastUpdated") or ""),
                "offline": bool(d.get("offline", False)),
            })

        # Most reduced / increased device, for summary.
        valid_reduction = [
            x for x in device_rows
            if isinstance(x.get("reductionPct"), (int, float))
        ]
        most_reduced = (
            max(valid_reduction, key=lambda x: x["reductionPct"])
            if valid_reduction else None
        )
        most_increased = (
            min(valid_reduction, key=lambda x: x["reductionPct"])
            if valid_reduction else None
        )

        false_present = int(idle.get("presentEvents", 0) or 0)
        present_total = sum(
            int(d.get("counts", {}).get("presence_present", 0) or 0)
            for d in current["devices"] if d["deviceId"] in false_by_id
        )
        false_share = (
            round(false_present / present_total * 100.0, 1)
            if present_total > 0 else 0.0
        )

        payload = {
            "meta": {
                "title": APP_TITLE,
                "subtitle": "오탐 / Report Count 내부 분석",
                "generatedAt": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
                "generatedDate": datetime.now(KST).strftime("%Y-%m-%d"),
                "location": current.get("selectedLocation", ""),
                "room": (
                    current.get("devices", [{}])[0].get("room", "")
                    if current.get("devices") else ""
                ),
                "deviceCount": len(current.get("devices", [])),
                "currentStart": start_s,
                "currentEnd": end_s,
                "previousStart": prev_start_s,
                "previousEnd": prev_end_s,
                "comparisonRule": "직전 동일기간 비교",
                "limitPerDevice": int(limit),
                "archiveWarnings": [
                    f"{period} · {report['warning']}"
                    for period, report in (("현재 기간", current), ("직전 동일기간", previous))
                    if report.get("warning")
                ],
            },
            "summary": {
                "currentTotal": int(cur_sum["total"]),
                "previousTotal": int(prev_sum["total"]),
                "reductionPct": online_rating_reduction_pct,
                "ratingOnlineCurrentTotal": int(online_rating_current_total),
                "ratingOnlinePreviousTotal": int(online_rating_previous_total),
                "falsePresent": false_present,
                "falseEpisodes": int(idle.get("episodes", 0) or 0),
                "falseDevices": int(idle.get("falseDeviceCount", 0) or 0),
                "deviceCount": int(idle.get("deviceCount", 0) or 0),
                "falseSharePct": false_share,
                "offlineDevices": int(current.get("offlineDeviceCount", 0) or 0),
                "unhealthyDevices": int(current.get("unhealthyDeviceCount", 0) or 0),
                "healthDeviceCount": len(current.get("devices", [])),
                "healthCheckedAt": str(current.get("healthCheckedAt") or ""),
                "onlineReportCount": int(current.get("onlineReportCount", 0) or 0),
                "offlineReportCount": int(current.get("offlineReportCount", 0) or 0),
                "otherHealthReportCount": int(current.get("otherHealthReportCount", 0) or 0),
                "metricHealthCounts": current.get("metricHealthCounts", {}),
                "mostReduced": most_reduced,
                "mostIncreased": most_increased,
            },
            "capabilities": capability_rows,
            "devices": device_rows,
            "idle": idle,
        }
        return payload

    @staticmethod
    def _html_escape(value: Any) -> str:
        return html.escape("" if value is None else str(value), quote=True)

    @staticmethod
    def _html_pct(value: Any) -> str:
        if value is None:
            return "N/A"
        try:
            return f"{float(value):.1f}%"
        except Exception:
            return "N/A"

    @staticmethod
    def _html_duration(seconds: Any) -> str:
        try:
            sec = max(0, int(round(float(seconds or 0))))
        except Exception:
            sec = 0
        if sec <= 0:
            return "-"
        days, rem = divmod(sec, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, seconds = divmod(rem, 60)
        if days:
            return f"{days}일 {hours}시간 {minutes}분"
        if hours:
            return f"{hours}시간 {minutes}분"
        if minutes:
            return f"{minutes}분 {seconds}초"
        return f"{seconds}초"

    @staticmethod
    def _sanitize_report_extra_html(value: str) -> str:
        """Local report editor HTML sanitizer.

        표/문단/inline style/SVG 등 보고서 작성에 필요한 markup은 유지하고,
        실행 가능한 script/event handler만 제거한다.
        """
        s = str(value or "")
        s = re.sub(r"(?is)<script\b[^>]*>.*?</script\s*>", "", s)
        s = re.sub(r"(?is)<iframe\b[^>]*>.*?</iframe\s*>", "", s)
        s = re.sub(r"(?is)<object\b[^>]*>.*?</object\s*>", "", s)
        s = re.sub(
            r"""(?is)\s+on[a-z0-9_-]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""",
            "",
            s,
        )
        s = re.sub(r"(?i)javascript\s*:", "", s)
        return s

    def load_report_extra(self) -> dict[str, Any]:
        default = {
            "enabled": False,
            "title": "추가 자료",
            "html": "",
            "images": [],
            "updatedAt": "",
        }
        try:
            if not self.report_extra_file.exists():
                return default
            obj = json.loads(self.report_extra_file.read_text(encoding="utf-8"))
            if not isinstance(obj, dict):
                return default
        except Exception:
            return default

        out = dict(default)
        out["enabled"] = bool(obj.get("enabled", False))
        out["title"] = str(obj.get("title") or "추가 자료")[:200]
        out["html"] = self._sanitize_report_extra_html(
            str(obj.get("html") or "")
        )[:500_000]
        out["updatedAt"] = str(obj.get("updatedAt") or "")

        images = []
        for x in obj.get("images", []) if isinstance(obj.get("images"), list) else []:
            if not isinstance(x, dict):
                continue
            data_url = str(x.get("dataUrl") or "")
            if (
                not re.match(
                    r"^data:image/(?:png|jpeg|jpg|webp|gif);base64,",
                    data_url,
                    re.I,
                )
                or len(data_url) > REPORT_EXTRA_MAX_DATAURL_CHARS
            ):
                continue
            images.append({
                "name": str(x.get("name") or "image")[:200],
                "caption": str(x.get("caption") or "")[:500],
                "dataUrl": data_url,
            })
            if len(images) >= REPORT_EXTRA_MAX_IMAGES:
                break
        out["images"] = images
        return out

    def save_report_extra(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise DashboardError("추가자료 저장 형식이 올바르지 않습니다.")

        clean = {
            "enabled": bool(data.get("enabled", False)),
            "title": str(data.get("title") or "추가 자료")[:200],
            "html": self._sanitize_report_extra_html(
                str(data.get("html") or "")
            )[:500_000],
            "images": [],
            "updatedAt": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
        }

        images = data.get("images", [])
        if not isinstance(images, list):
            images = []
        for x in images[:REPORT_EXTRA_MAX_IMAGES]:
            if not isinstance(x, dict):
                continue
            data_url = str(x.get("dataUrl") or "")
            if not re.match(
                r"^data:image/(?:png|jpeg|jpg|webp|gif);base64,",
                data_url,
                re.I,
            ):
                continue
            if len(data_url) > REPORT_EXTRA_MAX_DATAURL_CHARS:
                raise DashboardError(
                    "추가자료 이미지가 너무 큽니다. 이미지 1장당 약 8MB 이하로 사용하세요."
                )
            clean["images"].append({
                "name": str(x.get("name") or "image")[:200],
                "caption": str(x.get("caption") or "")[:500],
                "dataUrl": data_url,
            })

        self.report_extra_file.parent.mkdir(parents=True, exist_ok=True)
        self.report_extra_file.write_text(
            json.dumps(clean, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return clean

    @staticmethod
    def _camera_map_key(location_id: str, room_id: str) -> str:
        return f"{location_id}|{room_id}"

    def load_camera_map(self) -> dict[str, Any]:
        default = {"version": 1, "rooms": {}}
        try:
            if not self.camera_map_file.exists():
                return default
            obj = json.loads(self.camera_map_file.read_text(encoding="utf-8"))
            if not isinstance(obj, dict):
                return default
            rooms = obj.get("rooms")
            if not isinstance(rooms, dict):
                rooms = {}
            return {"version": 1, "rooms": rooms}
        except Exception:
            return default

    def _camera_room_config(self, location_id: str, room_id: str) -> dict[str, Any]:
        with self.lock:
            saved = self.load_camera_map()["rooms"].get(self._camera_map_key(location_id, room_id))
        return saved if isinstance(saved, dict) else {}

    @staticmethod
    def _camera_tolerances(config: dict[str, Any]) -> dict[str, int]:
        tolerances = {}
        for field in CAMERA_TOLERANCE_FIELDS:
            seconds = config.get(field)
            tolerances[field] = (
                seconds if type(seconds) is int and 0 <= seconds <= MAX_CAMERA_TOLERANCE_SECONDS
                else DEFAULT_CAMERA_TOLERANCE_SECONDS
            )
        return tolerances

    def _camera_candidates(
        self, location_id: str, room_devices: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        local_ids = {did(device) for device in room_devices}
        return room_devices + [
            device for device in (self.inventory or {}).get("devices", [])
            if device.get("locationId") == location_id and did(device) not in local_ids
            and self._is_camera_device(device, [])
        ]

    def _room_reference_camera(
        self, location_id: str, room_devices: list[dict[str, Any]], camera_id: str,
    ) -> dict[str, Any] | None:
        if not camera_id:
            return None
        return next((device for device in self._camera_candidates(location_id, room_devices)
                     if did(device) == camera_id), None)

    def _send_video_command(self, device_id, command, args, capability="webrtc"):
        payload = {"component": "main", "capability": capability, "command": command, "arguments": args}
        try:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "command.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                self._run_cli(["devices:commands", device_id, "-i", str(path)], 15)
        except (OSError, DashboardError):
            raise DashboardError("SmartThings 영상 명령 실패 · CLI 권한과 카메라 연결을 확인하세요.") from None

    def _camera_controls(self, key, action, data, caps):
        ptz = "mechanicalPanTiltZoom"
        tracking = "motionTracking"
        moves = {"left": ("panRelative", [-10]), "right": ("panRelative", [10]),
                 "up": ("tiltRelative", [10]), "down": ("tiltRelative", [-10]),
                 "home": ("setPanTiltZoom", [0, 0])}
        if action in moves and ptz in caps:
            command, args = moves[action]
            self._send_video_command(key, command, args, ptz)
            return {"ok": True}
        try:
            main = self._run_json(["devices:status", key, "-j"], 10)["components"]["main"]
        except (KeyError, TypeError, DashboardError):
            raise DashboardError("카메라 제어 상태를 확인하지 못했습니다.") from None
        motor = main.get(ptz) or {}
        targets = main.get(tracking) or {}

        def value(group, field):
            return (group.get(field) or {}).get("value")

        presets = value(motor, "presets")
        maximum = value(motor, "maxPresets")
        motor_enabled = ptz in caps and {"pan", "tilt"}.issubset(value(motor, "supportedAttributes") or [])
        preset_enabled = motor_enabled and isinstance(presets, list) and type(maximum) is int
        preset_names = {p["id"]: p["label"] for p in presets} if preset_enabled else {}
        free = next((i for i in range(1, min(maximum, 100)+1) if i not in preset_names), None) if preset_enabled else None
        enabled = value(targets, "enabledTargets")
        supported = value(targets, "supportedTargets") or []
        can_track = (tracking in caps and isinstance(enabled, list)
                     and any(t.get("targetType") == "person" for t in supported))
        if action == "controls":
            return {"motor": motor_enabled, "canAdd": free is not None and len(preset_names) < maximum,
                    "presets": [{"id": i, "label": name} for i, name in preset_names.items()],
                    "tracking": any(t.get("targetType") == "person" for t in enabled) if can_track else None}
        if action == "tracking" and can_track and type(data.get("enabled")) is bool:
            selected = [t for t in enabled if t.get("targetType") != "person"]
            if data["enabled"]:
                selected.append({"targetType": "person"})
            self._send_video_command(key, "setTrackingTargets", [selected], tracking)
        elif action == "preset" and type(data.get("preset")) is int and data["preset"] in preset_names:
            self._send_video_command(key, "moveToPreset", [data["preset"]], ptz)
        elif action == "savePreset" and free is not None and len(preset_names) < maximum:
            name = str(data.get("label") or "").strip()
            if not 1 <= len(name) <= 24 or name in preset_names.values():
                raise DashboardError("중복되지 않는 프리셋 이름을 1~24자로 입력하세요.")
            self._send_video_command(key, "savePreset", [free, name], ptz)
        else:
            raise DashboardError("지원되지 않는 조작이거나 저장 가능한 위치가 없습니다.")
        return {"ok": True}

    @staticmethod
    def _valid_camera_offer(sdp):
        # T1 answers with sendonly video and sendrecv audio. The player attaches no local track.
        if not isinstance(sdp, str) or not sdp.startswith("v=0"):
            return False
        sections = re.split(r"(?m)^m=", sdp)[1:]
        if [section.split(" ", 1)[0] for section in sections] not in (["video"], ["video", "audio"]):
            return False
        for section in sections:
            directions = [line for line in section.splitlines()
                          if line in ("a=sendonly", "a=recvonly", "a=sendrecv", "a=inactive")]
            if directions != ["a=recvonly"] and not (section.startswith("audio ") and directions == ["a=sendrecv"]):
                return False
        return True

    @staticmethod
    def _detect_local_private_ipv4() -> str:
        ip = lan_server_ip()
        if ip:
            try:
                addr = ipaddress.ip_address(ip)
                if isinstance(addr, ipaddress.IPv4Address) and addr.is_private and not addr.is_loopback and not addr.is_link_local:
                    return str(addr)
            except ValueError:
                pass
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.255.255.255", 1))
                ip = s.getsockname()[0]
                addr = ipaddress.ip_address(ip)
                if isinstance(addr, ipaddress.IPv4Address) and addr.is_private and not addr.is_loopback and not addr.is_link_local:
                    return str(addr)
        except OSError:
            pass
        return ""

    @staticmethod
    def _augment_offer_lan_candidates(sdp: str, host_ip: str) -> str:
        if not sdp or not host_ip:
            return sdp
        try:
            addr = ipaddress.ip_address(str(host_ip).strip())
            if not (isinstance(addr, ipaddress.IPv4Address) and addr.is_private and not addr.is_loopback and not addr.is_link_local):
                return sdp
            ip_str = str(addr)
        except ValueError:
            return sdp
        sep = "\r\n" if "\r\n" in sdp else "\n"
        lines = sdp.split(sep)
        existing = set()
        for line in lines:
            m = re.match(r"^a=candidate:\S+\s+\d+\s+(udp|tcp)\s+\d+\s+(\S+)\s+(\d+)\s+typ\s+host\b", line, re.IGNORECASE)
            if m:
                existing.add((m.group(1).lower(), m.group(2).lower(), m.group(3)))
        out = []
        changed = False
        mdns_re = re.compile(r"^(a=candidate:\S+\s+\d+\s+(udp|tcp)\s+\d+\s+)([0-9a-f-]+\.local)(\s+(\d+)\s+typ\s+host\b.*)$", re.IGNORECASE)
        for line in lines:
            out.append(line)
            m = mdns_re.match(line)
            if m:
                proto, port = m.group(2).lower(), m.group(5)
                key = (proto, ip_str, port)
                if key not in existing:
                    existing.add(key)
                    out.append(f"{m.group(1)}{ip_str}{m.group(4)}")
                    changed = True
        return sep.join(out) if changed else sdp

    def camera_live(self, data, owner, client_ip=""):
        action = data.get("action")
        key = data.get("deviceId")
        device = next((d for d in (self.inventory or {}).get("devices", []) if did(d) == key), None)
        if self.shared_only or not device or self.demo or "webrtc" not in self._extract_capabilities(device):
            raise DashboardError("본인 계정에 연결된 WebRTC 카메라를 선택하세요.")
        if action == "offer":
            sdp = data.get("sdp")
            if not self._valid_camera_offer(sdp):
                raise DashboardError("영상 수신 요청을 확인하세요.")
            host_ip = str(client_ip or "").strip() or (self._detect_local_private_ipv4() if owner == "local" else "")
            sdp = self._augment_offer_lan_candidates(sdp, host_ip)
            token = secrets.token_hex(16)
            with self.lock:
                now = time.monotonic()
                for old, value in list(self.live_connections.items()):
                    if value[2] < now:
                        self.live_connections.pop(old)
                if len(self.live_connections) >= 8:
                    raise DashboardError("재생 중인 영상을 먼저 종료하세요.")
                self.live_connections[token] = (owner, key, now + 3600)
            try:
                self._send_video_command(key, "sdpOffer", [token, sdp])
            except DashboardError:
                with self.lock:
                    self.live_connections.pop(token, None)
                raise
            return {"id": token}
        token = str(data.get("id") or "")
        with self.lock:
            entry = self.live_connections.get(token)
            if not entry or entry[:2] != (owner, key) or entry[2] < time.monotonic():
                raise DashboardError("영상 세션이 만료되었습니다. 다시 재생하세요.")
            if action == "end":
                self.live_connections.pop(token)
        if action == "end":
            self._send_video_command(key, "end", [token])
            return {"ok": True}
        if action != "status":
            if action not in ("controls", "left", "right", "up", "down", "home", "tracking", "preset", "savePreset"):
                raise DashboardError("잘못된 영상 요청입니다.")
            return self._camera_controls(key, action, data, self._extract_capabilities(device))
        try:
            state = self._run_json(["devices:status", key, "-j"], 10)["components"]["main"]["webrtc"]
            if not isinstance(state, dict):
                raise TypeError()
        except (KeyError, TypeError):
            return {"retryMs": 2200, "reason": "카메라 WebRTC 상태 누락"}
        except DashboardError as exc:
            # CLI exceptions may include private SDP and ICE details. Only return fixed messages.
            error = str(exc).lower()
            if re.search(r"\b(401|403)\b|unauthorized|forbidden", error):
                raise DashboardError("카메라 조회 권한 또는 SmartThings 로그인을 확인하세요.") from None
            if "429" in error or "too many requests" in error or "rate limit" in error:
                delay = re.search(r"retry in\s+(\d+)\s*(?:millis|ms)", error)
                return {"retryMs": max(5000, int(delay[1])+800) if delay else 6000,
                        "reason": "SmartThings 조회 제한(429)"}
            if "시간이 초과" in error or "timeout" in error:
                return {"retryMs": 2000, "reason": "카메라 상태 조회 시간 초과"}
            return {"retryMs": 2500, "reason": "SmartThings 상태 조회 실패"}
        result = {}
        for field in ("sdpAnswer", "deviceIce"):
            item = state.get(field)
            value = item.get("value") if isinstance(item, dict) else None
            if isinstance(value, dict) and value.get("id") == token:
                if field == "sdpAnswer":
                    result["sdp"] = value.get("sdp")
                else:
                    result["ice"] = value.get("ice") or {k: value.get(k) for k in ("candidate", "sdpMid", "sdpMLineIndex")}
        return result

    def _init_clip_db(self, db: sqlite3.Connection) -> None:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            """CREATE TABLE IF NOT EXISTS clips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                camera_label TEXT NOT NULL,
                event_type TEXT NOT NULL,
                event_time TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                duration_sec REAL NOT NULL,
                file_size INTEGER NOT NULL,
                source TEXT NOT NULL DEFAULT 'auto'
            )"""
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_clips_dev_time ON clips(device_id, event_time)")

    def _safe_clip_filename(self, event_dt: datetime, camera_label: str, event_type: str) -> str:
        tag = {"person": "입실", "personDisappear": "퇴실", "manual": "수동"}.get(event_type, "감지")
        safe_cam = re.sub(r'[\\/:*?"<>|\s]+', "_", str(camera_label or "camera")).strip("_")[:40] or "camera"
        return f"{event_dt:%H%M%S}_{safe_cam}_{tag}.webm"

    def save_camera_clip(
        self,
        device_id: str,
        camera_label: str,
        event_type: str,
        event_time_s: str,
        payload: bytes,
        duration_sec: float = CAMERA_CLIP_DEFAULT_DURATION,
        source: str = "auto",
    ) -> dict[str, Any]:
        if not payload or len(payload) > CAMERA_CLIP_MAX_BYTES:
            raise DashboardError("저장할 영상 크기가 올바르지 않습니다.")
        now = datetime.now(KST)
        ev_dt = parse_dt(event_time_s) or now
        ev_str = ev_dt.strftime("%Y-%m-%d %H:%M:%S")
        day_dir = self.camera_clip_dir / ev_dt.strftime("%Y-%m-%d")
        fname = self._safe_clip_filename(ev_dt, camera_label, event_type)
        target = day_dir / fname
        suffix = 1
        with self.clip_db_lock:
            day_dir.mkdir(parents=True, exist_ok=True)
            while target.exists():
                stem = Path(fname).stem
                target = day_dir / f"{stem}_{suffix}.webm"
                suffix += 1
            target.write_bytes(payload)
            rel_path = target.relative_to(self.camera_clip_dir).as_posix()
            rec_str = now.strftime("%Y-%m-%d %H:%M:%S")
            dur = max(1.0, min(float(duration_sec or CAMERA_CLIP_DEFAULT_DURATION), 60.0))
            with closing(sqlite3.connect(self.camera_clip_db)) as db:
                self._init_clip_db(db)
                cur = db.execute(
                    """INSERT INTO clips(device_id, camera_label, event_type, event_time, recorded_at, rel_path, duration_sec, file_size, source)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (device_id, str(camera_label or ""), str(event_type or "manual"), ev_str, rec_str, rel_path, dur, len(payload), source),
                )
                db.commit()
                clip_id = int(cur.lastrowid)
        return {
            "id": clip_id,
            "deviceId": device_id,
            "cameraLabel": camera_label,
            "eventType": event_type,
            "eventTime": ev_str,
            "recordedAt": rec_str,
            "relPath": rel_path,
            "durationSec": round(dur, 1),
            "fileSize": len(payload),
            "source": source,
        }

    def get_camera_clip_file(self, clip_id: int) -> tuple[Path, dict[str, Any]]:
        if not self.camera_clip_db.is_file():
            raise DashboardError("저장된 카메라 영상이 없습니다.")
        with self.clip_db_lock, closing(sqlite3.connect(self.camera_clip_db)) as db:
            db.row_factory = sqlite3.Row
            self._init_clip_db(db)
            row = db.execute("SELECT * FROM clips WHERE id = ?", (int(clip_id),)).fetchone()
        if not row:
            raise DashboardError("해당 카메라 영상을 찾지 못했습니다.")
        base = self.camera_clip_dir.resolve()
        path = (base / str(row["rel_path"])).resolve()
        try:
            path.relative_to(base)
        except ValueError:
            raise DashboardError("잘못된 영상 경로입니다.") from None
        if not path.is_file():
            raise DashboardError("영상 파일이 삭제되었거나 존재하지 않습니다.")
        return path, dict(row)

    def list_camera_clips(self, device_id: str = "", limit: int = 100) -> list[dict[str, Any]]:
        if not self.camera_clip_db.is_file():
            return []
        lim = max(1, min(int(limit or 100), 500))
        with self.clip_db_lock, closing(sqlite3.connect(self.camera_clip_db)) as db:
            db.row_factory = sqlite3.Row
            self._init_clip_db(db)
            if device_id:
                rows = db.execute(
                    "SELECT * FROM clips WHERE device_id = ? ORDER BY event_time DESC, id DESC LIMIT ?",
                    (device_id, lim),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM clips ORDER BY event_time DESC, id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "deviceId": r["device_id"],
                "cameraLabel": r["camera_label"],
                "eventType": r["event_type"],
                "eventTime": r["event_time"],
                "recordedAt": r["recorded_at"],
                "relPath": r["rel_path"],
                "durationSec": round(float(r["duration_sec"]), 1),
                "fileSize": int(r["file_size"]),
                "source": r["source"],
            }
            for r in rows
        ]

    def prune_old_camera_clips(self, retention_days: int) -> int:
        if retention_days <= 0 or not self.camera_clip_db.is_file():
            return 0
        cutoff = (datetime.now(KST) - timedelta(days=int(retention_days))).strftime("%Y-%m-%d %H:%M:%S")
        removed = 0
        base = self.camera_clip_dir.resolve()
        with self.clip_db_lock, closing(sqlite3.connect(self.camera_clip_db)) as db:
            db.row_factory = sqlite3.Row
            self._init_clip_db(db)
            old_rows = db.execute("SELECT id, rel_path FROM clips WHERE event_time < ?", (cutoff,)).fetchall()
            for r in old_rows:
                try:
                    fp = (base / str(r["rel_path"])).resolve()
                    fp.relative_to(base)
                    if fp.is_file():
                        fp.unlink()
                except Exception:
                    pass
                db.execute("DELETE FROM clips WHERE id = ?", (int(r["id"]),))
                removed += 1
            if removed:
                db.commit()
        return removed

    def _has_clip_for_event(self, device_id: str, event_time_s: str) -> bool:
        if not self.camera_clip_db.is_file():
            return False
        with self.clip_db_lock, closing(sqlite3.connect(self.camera_clip_db)) as db:
            self._init_clip_db(db)
            row = db.execute(
                "SELECT 1 FROM clips WHERE device_id = ? AND event_time = ? LIMIT 1",
                (device_id, event_time_s),
            ).fetchone()
            return row is not None

    def _attach_camera_clips(self, rows: list[dict[str, Any]]) -> None:
        if not rows or not self.camera_clip_db.is_file():
            return
        cam_ids = sorted({str(r.get("cameraId") or "") for r in rows if r.get("cameraId")})
        if not cam_ids:
            return
        times = [parse_dt(r.get("time")) for r in rows]
        valid_times = [t for t in times if t is not None]
        if not valid_times:
            return
        min_s = (min(valid_times) - timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
        max_s = (max(valid_times) + timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
        placeholders = ",".join("?" for _ in cam_ids)
        with self.clip_db_lock, closing(sqlite3.connect(self.camera_clip_db)) as db:
            db.row_factory = sqlite3.Row
            self._init_clip_db(db)
            clips = [
                dict(r) for r in db.execute(
                    f"SELECT id, device_id, event_type, event_time, duration_sec, source FROM clips "
                    f"WHERE device_id IN ({placeholders}) AND event_time BETWEEN ? AND ?",
                    (*cam_ids, min_s, max_s),
                ).fetchall()
            ]
        if not clips:
            return
        exact: dict[tuple[str, str], dict[str, Any]] = {}
        by_dev: dict[str, list[tuple[datetime, dict[str, Any]]]] = defaultdict(list)
        for c in clips:
            exact[(c["device_id"], c["event_time"])] = c
            cdt = parse_dt(c["event_time"])
            if cdt is not None:
                by_dev[c["device_id"]].append((cdt, c))
        for r, rdt in zip(rows, times):
            cid = str(r.get("cameraId") or "")
            if not cid:
                continue
            matched = exact.get((cid, str(r.get("time") or "")))
            if matched is None and rdt is not None and cid in by_dev:
                best = None
                best_diff = 46.0
                for cdt, c in by_dev[cid]:
                    diff = abs((cdt - rdt).total_seconds())
                    if diff < best_diff:
                        best_diff = diff
                        best = c
                matched = best
            if matched:
                r["clipId"] = int(matched["id"])
                r["clipDuration"] = round(float(matched["duration_sec"]), 1)
                r["clipSource"] = str(matched["source"])

    @staticmethod
    def _find_headless_browser() -> str:
        candidates = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
        for path in candidates:
            if os.path.isfile(path):
                return path
        return shutil.which("msedge") or shutil.which("chrome") or ""

    def _record_webrtc_clip(
        self,
        device_id: str,
        camera_label: str,
        event_type: str,
        event_time_s: str,
        duration_sec: int = CAMERA_CLIP_DEFAULT_DURATION,
    ) -> dict[str, Any] | None:
        browser = self._find_headless_browser()
        if not browser:
            return None
        if not self.clip_record_lock.acquire(blocking=False):
            return None
        token = secrets.token_hex(16)
        done = threading.Event()
        entry = {
            "deviceId": device_id,
            "cameraLabel": camera_label,
            "eventType": event_type,
            "eventTime": event_time_s,
            "durationSec": max(3, min(int(duration_sec or CAMERA_CLIP_DEFAULT_DURATION), 30)),
            "expires": time.monotonic() + 45.0,
            "done": done,
            "result": None,
            "error": "",
        }
        with self.lock:
            self.clip_recorder_tokens[token] = entry
        prefix = "" if self.account == 1 else f"/accounts/{self.account}"
        url = f"http://127.0.0.1:{SERVER_PORT}{prefix}/camera-recorder?token={token}"
        proc = None
        try:
            with tempfile.TemporaryDirectory(prefix="ps_clip_rec_") as tmp:
                proc = subprocess.Popen(
                    [
                        browser,
                        "--headless=new",
                        "--disable-gpu",
                        "--autoplay-policy=no-user-gesture-required",
                        "--no-first-run",
                        "--no-default-browser-check",
                        f"--user-data-dir={tmp}",
                        url,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                done.wait(timeout=entry["durationSec"] + 25)
                return entry.get("result")
        except Exception as exc:
            log_error("camera clip record", exc)
            return None
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            with self.lock:
                self.clip_recorder_tokens.pop(token, None)
            self.clip_record_lock.release()

    def _auto_record_targets(self) -> tuple[list[dict[str, Any]], int]:
        with self.lock:
            inventory = self.inventory
        if self.demo or not inventory:
            return [], 90
        cfg_all = self.load_camera_map()
        rooms = cfg_all.get("rooms", {})
        target_ids: set[str] = set()
        retention_days = 90
        for room_cfg in rooms.values():
            if not isinstance(room_cfg, dict):
                continue
            if room_cfg.get("autoRecordClips", True) is False:
                continue
            cid = str(room_cfg.get("cameraDeviceId") or "")
            if cid:
                target_ids.add(cid)
            for aux_id in room_cfg.get("auxCameraIds") or []:
                if isinstance(aux_id, str) and aux_id:
                    target_ids.add(aux_id)
            try:
                retention_days = int(room_cfg.get("clipRetentionDays", retention_days))
            except Exception:
                pass
        if not target_ids:
            return [], retention_days
        cams = [
            d for d in inventory.get("devices", [])
            if did(d) in target_ids and "webrtc" in self._extract_capabilities(d)
        ]
        return cams, retention_days

    def start_camera_clip_watcher(self) -> None:
        if self.demo or self.shared_only:
            return
        with self.lock:
            if self.clip_watcher_started:
                return
            self.clip_watcher_started = True

        def watch() -> None:
            last_prune = 0.0
            backoff_until = 0.0
            while not self.raw_archive_scheduler_stop.is_set():
                if self.raw_archive_scheduler_stop.wait(20):
                    break
                now_mono = time.monotonic()
                if now_mono < backoff_until or now_mono < self.history_retry_at:
                    continue
                cams, retention_days = self._auto_record_targets()
                if not cams:
                    continue
                if now_mono - last_prune >= 3600:
                    last_prune = now_mono
                    try:
                        self.prune_old_camera_clips(retention_days)
                    except Exception as exc:
                        log_error("prune camera clips", exc)
                for cam in cams:
                    if self.raw_archive_scheduler_stop.is_set():
                        break
                    cam_id = did(cam)
                    with self.lock:
                        live_busy = any(v[1] == cam_id and v[2] > time.monotonic() for v in self.live_connections.values())
                    if live_busy:
                        continue
                    try:
                        status = self._run_json(["devices:status", cam_id, "-j"], 10)
                    except DashboardError as exc:
                        if "429" in str(exc) or "rate limit" in str(exc).lower():
                            backoff_until = time.monotonic() + 60
                            break
                        continue
                    except Exception:
                        continue
                    ev = (((status or {}).get("components") or {}).get("main") or {}).get("cameraEvent") or {}
                    ev_obj = ev.get("event") if isinstance(ev, dict) else None
                    if not isinstance(ev_obj, dict):
                        continue
                    ev_val = str(ev_obj.get("value") or "")
                    ev_ts = parse_dt(ev_obj.get("timestamp"))
                    if ev_val not in ("person", "personDisappear") or ev_ts is None:
                        continue
                    age = (datetime.now(KST) - ev_ts).total_seconds()
                    if not (-5 <= age <= 120):
                        continue
                    ev_str = ev_ts.strftime("%Y-%m-%d %H:%M:%S")
                    ev_key = (cam_id, ev_str)
                    if ev_key in self.clip_attempted_events or self._has_clip_for_event(cam_id, ev_str):
                        self.clip_attempted_events.add(ev_key)
                        continue
                    self.clip_attempted_events.add(ev_key)
                    if len(self.clip_attempted_events) > 1000:
                        self.clip_attempted_events.clear()
                    self._record_webrtc_clip(cam_id, label(cam), ev_val, ev_str, CAMERA_CLIP_DEFAULT_DURATION)

        threading.Thread(target=watch, name=f"camera-clip-watcher-{self.account}", daemon=True).start()

    def get_camera_config(self, location_id: str, room_id: str) -> dict[str, Any]:
        if not self.inventory:
            raise DashboardError("먼저 SmartThings에 연결하세요.")
        devices, room_names, location_name = self._select_devices(location_id, room_id)
        if room_id in ("", "__ALL__"):
            raise DashboardError("카메라 연동은 개별 Room을 선택한 상태에서 설정하세요.")

        saved = self._camera_room_config(location_id, room_id)

        device_rows = []
        room_name = room_names[0] if room_names else ""
        for d in self._camera_candidates(location_id, devices):
            same_room = d.get("roomId") == room_id
            device_rows.append({
                "deviceId": did(d),
                "label": label(d),
                "room": str(d.get("roomName") or (room_name if same_room else "Room 미지정")),
                "sameRoom": same_room,
                "isCamera": self._is_camera_device(d, []),
                "live": "webrtc" in self._extract_capabilities(d),
                "t1": d.get("deviceModel") == "ThingsOne T1 Camera",
                "type": str(d.get("type") or ""),
            })
        device_rows.sort(key=lambda x: (not x["sameRoom"], x["room"].casefold(), x["label"].casefold()))

        return {
            "locationId": location_id,
            "locationName": location_name,
            "roomId": room_id,
            "roomName": room_name,
            "devices": device_rows,
            "config": {
                "cameraDeviceId": str(saved.get("cameraDeviceId") or ""),
                "auxCameraIds": saved.get("auxCameraIds", []),
                "cameraRule": saved.get("cameraRule", "primary"),
                "autoRecordClips": bool(saved.get("autoRecordClips", True)),
                "clipRetentionDays": int(saved.get("clipRetentionDays", 90)),
                "eventMode": str(saved.get("eventMode") or "auto"),
                "minGapMinutes": max(30, min(int(saved.get("minGapMinutes") or 120), 720)),
                "searchMarginMinutes": max(60, min(int(saved.get("searchMarginMinutes") or 360), 720)),
                **self._camera_tolerances(saved),
                "updatedAt": str(saved.get("updatedAt") or ""),
            },
        }

    def save_camera_config(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise DashboardError("카메라 연동 설정 형식이 올바르지 않습니다.")
        location_id = str(data.get("locationId") or "")
        room_id = str(data.get("roomId") or "")
        camera_id = str(data.get("cameraDeviceId") or "")
        mode = str(data.get("eventMode") or "auto").lower()
        if mode not in ("auto", "person", "presence", "motion"):
            mode = "auto"
        try:
            min_gap = max(30, min(int(data.get("minGapMinutes") or 120), 720))
        except Exception:
            min_gap = 120
        try:
            margin = max(60, min(int(data.get("searchMarginMinutes") or 360), 720))
        except Exception:
            margin = 360

        if room_id in ("", "__ALL__"):
            raise DashboardError("카메라 연동은 개별 Room을 선택한 상태에서 설정하세요.")
        devices, _, _ = self._select_devices(location_id, room_id)
        rule = data.get("cameraRule", "primary")
        if not isinstance(rule, str) or rule not in CAMERA_RULES:
            raise DashboardError("교차 검증 방식을 선택하세요.")
        aux = data.get("auxCameraIds", [])
        allowed = {did(d) for d in self._camera_candidates(location_id, devices) if self._is_camera_device(d, [])}
        if (not isinstance(aux, list) or any(not isinstance(key, str) or key not in allowed for key in aux)
                or len(set(aux)) != len(aux) or camera_id in aux
                or (aux and (camera_id not in allowed or mode not in ("auto", "person")))):
            raise DashboardError("복수 연동은 서로 다른 카메라와 자동 또는 Person 감지 기준을 선택하세요.")
        if camera_id and self._room_reference_camera(location_id, devices, camera_id) is None:
            raise DashboardError("현재 장소(Location)에서 연동할 수 있는 장치인지 확인하세요.")

        with self.lock:
            cfg_all = self.load_camera_map()
            rooms = cfg_all["rooms"]
            key = self._camera_map_key(location_id, room_id)
            if camera_id:
                saved = rooms.get(key)
                tolerances = self._camera_tolerances(saved if isinstance(saved, dict) else {})
                for field, previous in tolerances.items():
                    seconds = data.get(field, previous)
                    if type(seconds) is not int or not 0 <= seconds <= MAX_CAMERA_TOLERANCE_SECONDS:
                        raise DashboardError(f"입실·퇴실 전후 허용 시간은 각각 0~{MAX_CAMERA_TOLERANCE_SECONDS}초의 정수로 입력하세요.")
                    tolerances[field] = seconds
                rooms[key] = {
                    "locationId": location_id,
                    "roomId": room_id,
                    "cameraDeviceId": camera_id,
                    "auxCameraIds": aux,
                    "cameraRule": rule,
                    "autoRecordClips": bool(data.get("autoRecordClips", True)),
                    "clipRetentionDays": int(data.get("clipRetentionDays", 90)) if str(data.get("clipRetentionDays", 90)).isdigit() and int(data.get("clipRetentionDays", 90)) in (0, 30, 90, 365) else 90,
                    "eventMode": mode,
                    "minGapMinutes": min_gap,
                    "searchMarginMinutes": margin,
                    **tolerances,
                    "updatedAt": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
                }
            else:
                rooms.pop(key, None)

            self.camera_map_file.parent.mkdir(parents=True, exist_ok=True)
            self.camera_map_file.write_text(
                json.dumps(cfg_all, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        return self.get_camera_config(location_id, room_id)

    def _reference_camera_history(
        self,
        camera: dict[str, Any],
        history: dict[str, list[dict[str, Any]]],
        start: datetime,
        end: datetime,
        limit: int,
    ) -> list[dict[str, Any]]:
        camera_id = did(camera)
        if camera_id in history:
            return history[camera_id]

        # An external reference does not participate in the selected Room's report totals.
        live_start = start if self.demo else max(start, self._live_history_cutoff())
        with self.camera_backfill_lock:
            data = {camera_id: []}
            if live_start < end:
                data, _, _ = self.get_history_with_incremental_cache(
                    camera.get("locationId") or "", camera.get("roomId") or "", [camera],
                    live_start, end, limit,
                )
            if not self.demo:
                try:
                    data, _ = self._archive_and_merge_history(data, start, end, limit)
                except (DashboardError, OSError) as e:
                    if start < live_start:
                        raise
                    log_error("archive reference camera history", e)
        return data.get(camera_id, [])

    def _camera_analysis_events(
        self,
        camera: dict[str, Any],
        events: list[dict[str, Any]],
        start: datetime,
        limit: int,
        *,
        expected_cache: dict | None = None,
    ) -> list[dict[str, Any]]:
        """Recover the linked camera's older transitions when the report caps its raw rows."""
        if len(events) < limit:
            return events
        oldest = min((dt for event in events if (dt := evt_time(event)) is not None), default=start)
        if oldest <= start:
            return events

        device_id = did(camera)
        key = (device_id, start)
        with self.lock:
            cache = self.camera_backfill_cache
            if expected_cache is not None and cache is not expected_cache:
                return events
            covered_end, older = cache.get(key, (start, []))
        if covered_end < oldest:
            with self.camera_backfill_lock:
                with self.lock:
                    if cache is not self.camera_backfill_cache:
                        return events
                    covered_end, older = cache.get(key, (start, []))
                if covered_end < oldest:
                    extra = []
                    live_start = covered_end
                    if not self.demo:
                        live_start = max(covered_end, self._live_history_cutoff())
                        try:
                            with self.raw_archive_lock:
                                archived = self._load_raw_history({device_id}, covered_end, oldest)[device_id]
                        except (DashboardError, OSError) as e:
                            if covered_end < live_start:
                                raise
                            log_error("camera backfill Raw CSV; using recent history", e)
                            archived = []
                        extra.extend(event for event in archived if self._camera_event_class(event) is not None)
                    cursor = oldest
                    while cursor > live_start:
                        rows = self.fetch_device_histories([camera], live_start, cursor)[device_id]
                        extra.extend(event for event in rows if self._camera_event_class(event) is not None)
                        if len(rows) < MAX_DEVICE_HISTORY:
                            break
                        next_cursor = min((dt for event in rows if (dt := evt_time(event)) is not None), default=cursor)
                        if next_cursor >= cursor:
                            raise DashboardError("기준 카메라의 이전 기록을 끝까지 조회하지 못했습니다.")
                        cursor = next_cursor
                    older = list({self._event_identity(event): event for event in (older + extra)}.values())
                    with self.lock:
                        cache[key] = (oldest, older)
                        if len(cache) > ROOM_REPORT_CACHE_SIZE:
                            del cache[next(iter(cache))]
        return events + [event for event in older if (dt := evt_time(event)) is not None and dt < oldest]

    @staticmethod
    def _combine_camera_rows(groups, rule="primary"):
        # Prefer the primary for the whole period. Without its history, use OR on auxiliaries.
        if rule == "primary":
            groups = groups[:1] if groups[0] else groups[1:]
            rule = "any"
        # Process simultaneous changes as one observation.

        updates = defaultdict(dict)
        for index, rows in enumerate(groups):
            for row in rows:
                batch = updates[row["dt"]]
                if index not in batch or row["positive"]:
                    batch[index] = row
        states = {}
        combined = []
        for dt, batch in sorted(updates.items()):
            states.update({key: row["positive"] for key, row in batch.items()})
            present = all(states.values()) if rule == "all" else any(states.values())
            # For OR a single detection suffices, for AND a single release suffices.
            if len(states) < len(groups):
                if (rule == "all" and present) or (rule == "any" and not present):
                    continue
            if combined and combined[-1]["positive"] == present:
                continue
            combined.append(next(row for row in batch.values() if row["positive"] == present))
        return combined

    def _linked_camera_records(self, config, location_id, devices, data, start, end, limit, *, inspect=False):
        groups, records, names = [], [], []
        keys = [config["cameraDeviceId"], *config["auxCameraIds"]]
        rule = config.get("cameraRule", "primary")
        if not inspect and not self.demo and end >= datetime.now(KST) - timedelta(minutes=15):
            selected = [d for d in self._camera_candidates(location_id, devices) if did(d) in keys]
            health = self.get_device_health_batch(selected)
        else:
            health = None
        for key in keys:
            if rule == "primary" and not inspect and groups and groups[0]:
                break
            device = self._room_reference_camera(location_id, devices, key)
            if not device:
                raise DashboardError("연동 카메라를 찾지 못했습니다. 카메라 설정을 확인하세요.")
            name = label(device)
            if health is not None and health.get(key, {}).get("state") != "ONLINE":
                raise DashboardError(f"{name} 온라인 상태 미확인 · 복수 카메라 판정 보류")
            names.append(name)
            events = self._reference_camera_history(device, data, start, end, limit)
            events = self._camera_analysis_events(device, events, start, limit)
            _, rows = self._camera_activity_events(events, "person")
            if not rows and not inspect and not (rule == "primary" and key == keys[0]):
                raise DashboardError(f"{name} 사람 감지 이력이 없어 복수 카메라 판정을 보류합니다.")
            for row in rows:
                row["cameraLabel"] = name
                row["cameraId"] = key
            records.extend(rows)
            groups.append(rows)
        records.sort(key=lambda row: row["dt"])
        rule_label = CAMERA_RULES[rule]
        if rule == "primary" and not groups[0]:
            rule_label += " · 보조 기록 사용"
        return self._combine_camera_rows(groups, rule), records, " + ".join(names) + f" ({rule_label})"

    def _camera_person_crosscheck(
        self,
        location_id: str,
        room_id: str,
        devices: list[dict[str, Any]],
        data: dict[str, list[dict[str, Any]]],
        report_start: datetime,
        report_end: datetime,
        limit: int,
    ) -> dict[str, Any]:
        """Classify observed sensor detections using camera entry, occupancy and exit history."""
        config = self._camera_room_config(location_id, room_id)
        camera_id = str(config.get("cameraDeviceId") or "")
        tolerances = self._camera_tolerances(config)
        before = tolerances["entryBeforeSeconds"]
        after = tolerances["entryAfterSeconds"]
        verification = {**tolerances, "toleranceSeconds": before if before == after else None}
        if not camera_id:
            return {
                "enabled": False,
                "cameraId": "",
                "cameraLabel": "",
                **verification,
                "personTimes": [],
                "rawEventCount": 0,
            }

        camera = self._room_reference_camera(location_id, devices, camera_id)
        if camera is None:
            raise DashboardError(
                "연동된 카메라를 현재 장소에서 찾을 수 없습니다. "
                "[카메라 연동 설정]에서 다시 연동하거나 연동 해제하세요."
            )

        camera_label = label(camera)
        if config.get("auxCameraIds"):
            rows, camera_events, camera_label = self._linked_camera_records(
                config, location_id, devices, data, report_start, report_end, limit)
            transitions = [(row["dt"], row["positive"]) for row in rows]
        else:
            events = self._reference_camera_history(camera, data, report_start, report_end, limit)
            camera_events = self._camera_analysis_events(camera, events, report_start, limit)
            if not camera_events:
                raise DashboardError(
                    f"연동 카메라 {label(camera)}의 조회기간 History가 없습니다. "
                    "리포트 조회 후 다시 분석하세요."
                )

            transitions: list[tuple[datetime, bool]] = []
            for e in camera_events:
                state = self._camera_event_class(e, strict_person=True)
                if state is not None:
                    dt = evt_time(e)
                    if dt is not None:
                        transitions.append((dt, state[1]))
        if not transitions:
            raise DashboardError(f"연동 카메라 {label(camera)}의 조회기간에 person/personDisappear 기록이 없습니다.")

        transitions.sort(key=lambda event: event[0])
        person_times: list[datetime] = []
        entry_times: list[datetime] = []
        exit_times: list[datetime] = []
        occupied_periods: list[tuple[datetime, datetime]] = []
        entry = None
        for dt, present in transitions:
            if present:
                person_times.append(dt)
                if entry is None:
                    entry = dt
                    entry_times.append(dt)
            else:
                exit_times.append(dt)
                if entry is not None and entry < dt:
                    occupied_periods.append((entry, dt))
                entry = None
        occupied_starts = [start for start, _ in occupied_periods]

        def match(dt: datetime) -> tuple[str, datetime | None]:
            index = bisect_left(person_times, dt)
            nearby_entries = (
                pt for pt in person_times[max(0, index - 1):index + 1]
                if -before <= (dt - pt).total_seconds() <= after
            )
            nearest = min(nearby_entries, key=lambda pt: abs(pt - dt), default=None)
            if nearest is not None:
                return "entry_window", nearest

            index = bisect_right(occupied_starts, dt) - 1
            if index >= 0:
                start, end = occupied_periods[index]
                if dt < end:
                    return "confirmed_occupancy", start
            if entry is not None and entry <= dt:
                return "unconfirmed_exit", entry
            index = bisect_right(exit_times, dt) - 1
            if index >= 0:
                return "after_exit", exit_times[index]
            return "outside_camera_window", None

        return {
            "enabled": True,
            "cameraId": camera_id,
            "cameraLabel": camera_label,
            **verification,
            "personTimes": person_times,
            "entryTimes": entry_times,
            "exitTimes": exit_times,
            "rawEventCount": len(camera_events),
            "personEventCount": len(person_times),
            "match": match,
        }

    @staticmethod
    def _camera_event_class(e: dict[str, Any], *, strict_person: bool = False) -> tuple[str, bool] | None:
        """SmartThings camera raw Event를 occupancy 의미로 정규화한다.

        실제 확인된 IP Camera Event:
        - cameraEvent / event / person          -> 사람 감지(입실/재실)
        - cameraEvent / event / personDisappear -> 사람 사라짐(퇴실)
        - motionSensor / motion / active        -> 움직임 감지
        - motionSensor / motion / inactive      -> 움직임 해제

        cameraEvent의 person/personDisappear를 1순위로 사용하고,
        motionSensor는 자동 무인시간 판정의 보조 검증 및 fallback으로 사용한다.
        """
        if strict_person:
            key = event_key(e, is_camera=True)
            if key in ("presence_present", "presence_not_present"):
                return "person", key == "presence_present"
            return None

        cap = str(e.get("capability") or e.get("capabilityId") or "").strip().lower()
        attr = str(e.get("attribute") or e.get("attributeName") or "").strip().lower()
        raw = e.get("value")
        if isinstance(raw, (dict, list)):
            val = json.dumps(raw, ensure_ascii=False).strip().lower()
        else:
            val = str(raw or "").strip().strip('"').lower()

        # Compare a compact token too, because SmartThings values can be camelCase.
        compact = re.sub(r"[\s_\-]+", "", val)

        # Exact event set observed from the SmartThings IP camera.
        if cap == "cameraevent" and attr == "event":
            if compact in ("person", "persondetected", "human", "humandetected"):
                return "person", True
            if compact in (
                "persondisappear", "persondisappeared", "personnotdetected",
                "humandisappear", "humandisappeared", "humannotdetected",
            ):
                return "person", False

        if cap == "motionsensor" and attr == "motion":
            if compact == "active":
                return "motion", True
            if compact == "inactive":
                return "motion", False

        # Generic fallback for other SmartThings cameras.
        normalized = re.sub(r"[_-]+", " ", val)
        text = f"{cap} {attr}"
        pos = {
            "active", "present", "detected", "occupied", "true", "1", "on",
            "person detected", "human detected", "person", "human",
        }
        neg = {
            "inactive", "not present", "not detected", "unoccupied", "false", "0", "off",
            "person not detected", "human not detected", "person disappear",
            "person disappeared", "human disappear", "human disappeared",
            "clear", "none",
        }

        positive = None
        if normalized in pos:
            positive = True
        elif normalized in neg:
            positive = False
        elif ("disappear" in normalized or "not detected" in normalized):
            positive = False
        elif ("person" in normalized or "human" in normalized) and "not" not in normalized and "no " not in normalized:
            positive = True
        elif "detect" in normalized and "not" not in normalized and "no " not in normalized:
            positive = True

        if positive is None:
            return None

        if "person" in text or "human" in text or cap == "cameraevent":
            return "person", positive
        if "occup" in text or cap == "presencesensor" or attr == "presence":
            return "presence", positive
        if cap == "motionsensor" or attr == "motion" or "motion" in text:
            return "motion", positive
        return None


    def _camera_activity_events(
        self,
        events: list[dict[str, Any]],
        mode: str,
    ) -> tuple[str, list[dict[str, Any]]]:
        buckets: dict[str, list[dict[str, Any]]] = {"person": [], "presence": [], "motion": []}
        for e in events:
            cls = self._camera_event_class(e)
            if not cls:
                continue
            family, positive = cls
            if family == "person" and self._camera_event_class(e, strict_person=True) is None:
                continue
            dt = evt_time(e)
            if dt is None:
                continue
            buckets[family].append({
                "dt": dt,
                "positive": bool(positive),
                "event": e,
                "family": family,
            })

        for rows in buckets.values():
            rows.sort(key=lambda x: x["dt"])

        mode = str(mode or "auto").lower()
        if mode not in buckets and mode != "auto":
            mode = "auto"

        if mode == "auto":
            # Prefer a family that actually has both EXIT(false) and ENTRY(true) transitions.
            # cameraEvent personDisappear/person is the primary source, then presence, then motion.
            family = "motion"
            selected = False
            for candidate in ("person", "presence", "motion"):
                has_exit = any(not x["positive"] for x in buckets[candidate])
                has_entry = any(x["positive"] for x in buckets[candidate])
                if has_exit and has_entry:
                    family = candidate
                    selected = True
                    break
            if not selected:
                for candidate in ("person", "presence", "motion"):
                    if buckets[candidate]:
                        family = candidate
                        break
        else:
            family = mode

        return family, list(buckets.get(family, []))


    def _camera_cached_context(
        self,
        location_id: str,
        room_id: str,
        report_start_s: str,
        report_end_s: str,
        limit: int,
        *,
        inspect: bool = False,
        history: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        if not self.inventory:
            raise DashboardError("먼저 SmartThings에 연결하세요.")

        def parse_local(value: str) -> datetime:
            try:
                if "T" in value:
                    return datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=KST)
                return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
            except ValueError as e:
                raise DashboardError("리포트 날짜/시간 형식 오류") from e

        report_start = parse_local(report_start_s)
        report_end = parse_local(report_end_s)
        devices, room_names, location_name = self._select_devices(location_id, room_id)
        if room_id in ("", "__ALL__"):
            raise DashboardError("카메라 기준 분석은 개별 Room에서 사용하세요.")
        if not devices:
            raise DashboardError("선택한 Room에 Device가 없습니다.")

        saved = self._camera_room_config(location_id, room_id)
        if not str(saved.get("cameraDeviceId") or ""):
            raise DashboardError("현재 Room에 기준 카메라가 설정되지 않았습니다. [카메라 연동 설정]을 먼저 실행하세요.")
        camera_id = str(saved.get("cameraDeviceId") or "")
        camera = self._room_reference_camera(location_id, devices, camera_id)
        if camera is None:
            raise DashboardError("설정된 카메라를 현재 장소에서 찾지 못했습니다. 카메라 연동을 다시 설정하세요.")

        limit = max(100, min(int(limit), MAX_DEVICE_HISTORY))
        data = history if history is not None else self._analysis_history(
            location_id, room_id, devices, report_start_s, report_end_s, report_start, report_end, limit
        )

        camera_label = label(camera)
        if saved.get("auxCameraIds"):
            family = "person"
            camera_rows, camera_all_rows, camera_label = self._linked_camera_records(
                saved, location_id, devices, data, report_start, report_end, limit, inspect=inspect)
        else:
            events = self._reference_camera_history(camera, data, report_start, report_end, limit)
            camera_events = self._camera_analysis_events(camera, events, report_start, limit)
            family, camera_rows = self._camera_activity_events(
                camera_events,
                self._camera_record_mode(camera, camera_events, saved),
            )
            camera_all_rows = []
            for e in camera_events:
                cls = self._camera_event_class(e)
                if not cls:
                    continue
                row_family, positive = cls
                dt = evt_time(e)
                if dt is None:
                    continue
                camera_all_rows.append({
                    "dt": dt,
                    "positive": bool(positive),
                    "event": e,
                    "family": row_family,
                })
            camera_all_rows.sort(key=lambda x: x["dt"])
        return {
            "locationId": location_id,
            "locationName": location_name,
            "roomId": room_id,
            "roomName": room_names[0] if room_names else "",
            "reportStart": report_start,
            "reportEnd": report_end,
            "limit": limit,
            "devices": devices,
            "data": data,
            "camera": camera,
            "cameraId": camera_id,
            "cameraLabel": camera_label,
            "family": family,
            "cameraRows": camera_rows,
            "cameraAllRows": camera_all_rows,
            "config": saved,
        }

    def camera_events_for_room(
        self,
        location_id: str,
        room_id: str,
        report_start_s: str,
        report_end_s: str,
        limit: int,
    ) -> dict[str, Any]:
        ctx = self._camera_cached_context(
            location_id, room_id, report_start_s, report_end_s, limit, inspect=True
        )
        family_label = {"person": "Person/Human", "presence": "Presence/Occupancy", "motion": "Motion"}.get(ctx["family"], ctx["family"])
        mode = str(ctx.get("config", {}).get("eventMode") or "auto").lower()
        source_rows = ctx.get("cameraAllRows", []) if mode == "auto" or ctx["config"].get("auxCameraIds") else ctx["cameraRows"]

        rows = []
        for x in reversed(source_rows[-500:]):
            e = x["event"]
            value = e.get("value")
            if isinstance(value, (dict, list)):
                value_text = json.dumps(value, ensure_ascii=False, sort_keys=True)
            else:
                value_text = "" if value is None else str(value)

            role = ""
            if x["family"] == "person":
                role = "입실" if x["positive"] else "퇴실"
            elif x["family"] == "motion":
                role = "Motion ON" if x["positive"] else "Motion OFF"
            elif x["family"] == "presence":
                role = "재실" if x["positive"] else "퇴실"

            rows.append({
                "time": x["dt"].strftime("%Y-%m-%d %H:%M:%S"),
                "positive": bool(x["positive"]),
                "family": x["family"],
                "role": role,
                "camera": x.get("cameraLabel", ctx["cameraLabel"]),
                "cameraId": x.get("cameraId", ctx["cameraId"]),
                "capability": str(e.get("capability") or e.get("capabilityId") or ""),
                "attribute": str(e.get("attribute") or e.get("attributeName") or ""),
                "value": value_text,
            })
        self._attach_camera_clips(rows)
        return {
            "roomName": ctx["roomName"],
            "cameraDeviceId": ctx["cameraId"],
            "camera": ctx["cameraLabel"],
            "cameraRoomName": str(ctx["camera"].get("roomName") or ""),
            "family": ctx["family"],
            "familyLabel": family_label,
            "count": len(rows),
            "rows": rows,
        }


    def _render_report_extra_section(self) -> str:
        cfg = self.load_report_extra()
        if not cfg.get("enabled"):
            return ""

        title = html.escape(str(cfg.get("title") or "추가 자료"))
        body_html = self._sanitize_report_extra_html(str(cfg.get("html") or ""))

        figures = []
        for x in cfg.get("images", []):
            data_url = html.escape(str(x.get("dataUrl") or ""), quote=True)
            caption = html.escape(str(x.get("caption") or ""))
            name = html.escape(str(x.get("name") or "첨부 이미지"))
            if not data_url:
                continue
            figcap = caption or name
            figures.append(
                "<figure class='extra-figure'>"
                f"<img src='{data_url}' alt='{figcap}'>"
                f"<figcaption>{figcap}</figcaption>"
                "</figure>"
            )

        image_html = ""
        if figures:
            image_html = (
                "<div class='extra-gallery'>"
                + "".join(figures)
                + "</div>"
            )

        if not body_html.strip() and not image_html:
            return ""

        return (
            "<section class='page extra-page'>"
            "<div class='topline'>"
            f"<h2>{title}</h2>"
            "<div class='biz'>Smart input device&nbsp;&nbsp;Business</div>"
            "</div>"
            "<div class='extra-edit-note'>자료 편집 메뉴에서 내용/이미지를 수정할 수 있습니다.</div>"
            f"<div class='extra-content'>{body_html}</div>"
            f"{image_html}"
            "<div class='footer'><span>Additional Material</span><span>SAMJIN Confidential</span></div>"
            "</section>"
        )

    def generate_report_html(
        self,
        location_id: str,
        room_id: str,
        start_s: str,
        end_s: str,
        limit: int,
        idle_start_s: str,
        idle_end_s: str,
        *,
        idle_options: IdleAnalysisOptions | None = None,
        save_local: bool = True,
    ) -> tuple[bytes, str]:
        payload = self._report_payload(
            location_id,
            room_id,
            start_s,
            end_s,
            limit,
            idle_start_s,
            idle_end_s,
            idle_options=idle_options,
        )

        esc = self._html_escape
        pct = self._html_pct
        dur = self._html_duration

        meta = payload["meta"]
        summary = payload["summary"]
        caps = payload["capabilities"]
        devices = payload["devices"]
        idle = payload["idle"]
        camera_label = ((idle.get("camera") or {}).get("label")
                        or (idle.get("cameraVerification") or {}).get("cameraLabel"))
        extra_section = self._render_report_extra_section()

        def pct_class(v: Any) -> str:
            if v is None:
                return "neutral"
            try:
                n = float(v)
            except Exception:
                return "neutral"
            if n > 0:
                return "good"
            if n < 0:
                return "bad"
            return "neutral"

        cap_rows = []
        for x in caps:
            split_html = (
                f"<div class='metric-split'><span class='good'>Online {esc(x.get('online'))}</span> · "
                f"<span class='bad'>Offline {esc(x.get('offline'))}</span>"
                + (f" · Other {esc(x.get('other'))}" if int(x.get("other", 0) or 0) else "")
                + "</div>"
            )
            if x.get("item") == "Total Report":
                previous_cell = (
                    f"<td class='num'><span class='previous-rating-value'>{esc(x.get('previous'))}</span>"
                    f"<div class='previous-all-note'>전체 {esc(x.get('previousAll'))}</div></td>"
                )
            else:
                previous_cell = f"<td class='num'>{esc(x.get('previous'))}</td>"

            cap_rows.append(
                "<tr>"
                f"<td>{esc(x.get('item'))}</td>"
                f"<td class='num current-metric'><span class='current-value'>{esc(x.get('current'))}</span>{split_html}</td>"
                + previous_cell
                + f"<td class='num'>{esc(x.get('delta'))}</td>"
                + f"<td class='num {pct_class(x.get('reductionPct'))}'>{pct(x.get('reductionPct'))}</td>"
                + "</tr>"
            )

        device_rows = []
        for x in devices:
            false_class = "bad" if int(x.get("falsePresent", 0) or 0) > 0 else "good"
            health_state = str(x.get("healthState") or "UNKNOWN").upper()
            health_class = (
                "bad" if health_state == "OFFLINE"
                else ("warnhealth" if health_state == "UNHEALTHY"
                      else ("good" if health_state == "ONLINE" else "neutral"))
            )
            device_rows.append(
                "<tr>"
                f"<td>{esc(x.get('device'))}</td>"
                f"<td class='{health_class}'>{esc(health_state)}</td>"
                f"<td class='num'>{esc(x.get('currentTotal'))}</td>"
                f"<td class='num'>{esc(x.get('previousTotal'))}</td>"
                f"<td class='num {pct_class(x.get('reductionPct'))}'>{pct(x.get('reductionPct'))}</td>"
                f"<td class='num'>{esc(x.get('illuminance'))}</td>"
                f"<td class='num'>{esc(x.get('temperature'))}</td>"
                f"<td class='num'>{esc(x.get('humidity'))}</td>"
                f"<td class='num'>{esc(x.get('present'))}</td>"
                f"<td class='num'>{esc(x.get('notPresent'))}</td>"
                f"<td class='num {false_class}'>{esc(x.get('falsePresent'))}</td>"
                f"<td class='num {false_class}'>{esc(x.get('falseEpisodes'))}</td>"
                "</tr>"
            )

        idle_rows = []
        for x in idle.get("devices", []):
            pending = x.get("pendingPresentEvents", 0)
            pending_note = f"<div class='previous-all-note'>확인 필요 {esc(pending)}건</div>" if pending else ""
            excluded = x["excludedPresentEvents"]
            excluded_note = f"<div class='previous-all-note'>오탐 제외 {excluded}건</div>" if excluded else ""
            exit_count = x["trueNotPresentEvents"]
            exit_note = f"<div class='previous-all-note'>퇴실 정탐 {exit_count}건</div>" if exit_count else ""
            verdict_class = "bad" if x["verdict"] in ("오탐", "미탐") else "warnhealth" if x["verdict"] == "확인 필요" else "good"
            idle_rows.append(
                "<tr>"
                f"<td>{esc(x.get('device'))}</td>"
                f"<td class='num'>{esc(x.get('presentEvents'))}{pending_note}{excluded_note}</td>"
                f"<td class='num'>{esc(x.get('notPresentEvents'))}{exit_note}</td>"
                f"<td class='num'>{esc(x.get('episodes'))}</td>"
                f"<td>{esc(x.get('firstFalse') or '-')}</td>"
                f"<td>{esc(x.get('lastFalse') or '-')}</td>"
                f"<td>{esc(dur(x.get('maxEpisodeSeconds')))}</td>"
                f"<td class='num'>{x['missedPresentEvents'] if x['entryChecks'] else '—'}</td>"
                f"<td class='{verdict_class}'>{esc(x.get('verdict'))}</td>"
                "</tr>"
            )

        event_rows = []
        detail_events = (
            idle["falseEvents"] + idle["excludedEvents"] + idle["pendingEvents"] + idle["missedEvents"]
            + [row for row in idle["trueEvents"] if row["cameraReason"] in ("confirmed_occupancy", "exit_window")]
        )
        for x in sorted(detail_events, key=lambda row: row["time"], reverse=True):
            verdict_class = "bad" if x["verdict"] in ("오탐", "미탐") else "warnhealth" if x["verdict"] == "확인 필요" else "good"
            verdict = "오탐 확정" if x.get("reviewDecision") == "confirmed" else x["verdict"]
            missed = x["verdict"] == "미탐"
            time_source = "<div class='previous-all-note'>카메라 입실</div>" if missed else ""
            camera_note = f"<div class='previous-all-note'>{esc(x['cameraTime'])}</div>" if not missed else ""
            event_rows.append(
                "<tr>"
                f"<td>{esc(x.get('time'))}{time_source}</td>"
                f"<td>{esc(x.get('device'))}</td>"
                f"<td>{esc(x.get('capability'))}</td>"
                f"<td>{esc(x.get('attribute'))}</td>"
                f"<td>{esc(x.get('value'))}</td>"
                f"<td class='{verdict_class if verdict != '오탐 제외' else ''}'>{esc(verdict)}</td>"
                f"<td>{esc(x['judgmentReason'] or '—')}"
                f"{camera_note}</td>"
                "</tr>"
            )

        most_reduced = summary.get("mostReduced")
        most_increased = summary.get("mostIncreased")
        reduced_text = (
            f"{esc(most_reduced.get('device'))} / {pct(most_reduced.get('reductionPct'))}"
            if most_reduced else "-"
        )
        increased_text = (
            f"{esc(most_increased.get('device'))} / {pct(most_increased.get('reductionPct'))}"
            if most_increased else "-"
        )

        overall_red = summary.get("reductionPct")
        false_present = int(summary.get("falsePresent", 0) or 0)
        false_episode = int(summary.get("falseEpisodes", 0) or 0)
        pending_present = idle["pendingPresentEvents"]
        pending_note = f" · 확인 필요 {pending_present}건" if pending_present else ""
        excluded_present = idle["excludedPresentEvents"]
        if excluded_present:
            pending_note += f" · 오탐 제외 {excluded_present}건"
        missed_note = ""
        if entry_check := idle.get("cameraEntryCheck"):
            missed_count = f"{idle['missedPresentEvents']}건" if idle["entryChecks"] else "판정 가능 구간 없음"
            missed_note = (
                f"<br>미탐 {missed_count} · 카메라 입실 전 {entry_check['entryBeforeSeconds']}초"
                f"~후 {entry_check['entryAfterSeconds']}초 이내 재실 감지 없음"
            )
        false_status = "오탐 확인" if false_present else "확인 필요" if pending_present else "오탐 없음"
        false_status_class = "bad" if false_present else "warnhealth" if pending_present else "good"

        report_html = f"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(APP_TITLE)} - {esc(meta.get('room'))}</title>
<style>
  :root {{
    --navy:#173b70; --navy2:#24387d; --text:#1f2937; --sub:#667085;
    --line:#d9dee6; --light:#f5f7fa; --good:#067647; --bad:#b42318; --white:#fff;
  }}
  *{{box-sizing:border-box}}
  body{{margin:0;background:#eef2f6;color:var(--text);font-family:"Malgun Gothic","Noto Sans KR",Arial,sans-serif}}
  .toolbar{{position:sticky;top:0;z-index:5;background:#fff;border-bottom:1px solid var(--line);padding:10px 18px;display:flex;gap:8px;justify-content:flex-end}}
  .toolbar button{{border:1px solid var(--line);background:#f7f8fa;border-radius:8px;padding:9px 14px;font-weight:700;cursor:pointer}}
  .wrap{{max-width:1220px;margin:20px auto 50px}}
  .page{{background:#fff;margin:0 0 18px;padding:32px 38px 28px;min-height:680px;box-shadow:0 1px 7px rgba(16,24,40,.09);page-break-after:always}}
  .cover{{display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center;min-height:720px}}
  .cover h1{{font-size:34px;margin:0 0 14px;color:#102a50;line-height:1.35}}
  .cover .date{{font-size:18px;color:var(--sub);line-height:1.7}}
  .cover .team{{margin-top:20px;font-size:14px;color:var(--sub)}}
  .topline{{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:14px}}
  .topline h2{{margin:0;font-size:24px;color:#142b4b}}
  .biz{{font-size:11px;color:var(--navy2)}}
  .meta{{font-size:12px;color:var(--sub);margin-bottom:16px}}
  .cards{{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin:12px 0 18px}}
  .card{{border:1px solid var(--line);background:var(--light);border-radius:10px;padding:12px 14px}}
  .card .k{{font-size:11px;color:var(--sub);margin-bottom:5px}}
  .card .v{{font-size:23px;font-weight:800}}
  .card .small{{font-size:11px;color:var(--sub);margin-top:4px;line-height:1.2;white-space:nowrap}}
  .metric-split{{font-size:11px;font-weight:700;line-height:1.2;margin-top:4px;white-space:nowrap}}
  .report-total-primary{{font-size:24px!important;font-weight:800!important;line-height:1.15}}
  .current-value{{font-size:16px;font-weight:800;line-height:1.15}}
  .previous-rating-value{{font-size:16px;font-weight:800;line-height:1.15}}
  .previous-all-note{{font-size:10px;color:var(--sub);margin-top:4px;line-height:1.2}}
  .good{{color:var(--good)!important;font-weight:700}}
  .bad{{color:var(--bad)!important;font-weight:700}}
  .warnhealth{{color:#b54708!important;font-weight:700}}
  .neutral{{color:var(--text)!important}}
  .section-note{{padding:10px 12px;background:#f8fafc;border:1px solid var(--line);border-radius:8px;font-size:12px;color:var(--sub);margin:8px 0 14px}}
  table{{width:100%;border-collapse:collapse;table-layout:fixed;font-size:11px}}
  th{{background:var(--navy2);color:#fff;padding:8px 7px;border:1px solid #e5e7eb;text-align:center}}
  td{{padding:7px;border:1px solid var(--line);vertical-align:middle;word-break:keep-all;overflow-wrap:anywhere}}
  tbody tr:nth-child(even) td{{background:#fafbfc}}
  td.num{{text-align:center}}
  .footer{{display:flex;justify-content:space-between;color:#7a8699;font-size:10px;margin-top:18px}}
  .conclusion{{margin-top:14px;border:1px solid var(--line);border-radius:10px;overflow:hidden}}
  .conclusion .row{{display:grid;grid-template-columns:180px 1fr 150px;border-bottom:1px solid var(--line)}}
  .conclusion .row:last-child{{border-bottom:0}}
  .conclusion .row>div{{padding:11px}}
  .conclusion .head{{background:var(--navy2);color:#fff;font-weight:700;text-align:center}}
  .formula{{font-size:11px;color:var(--sub);line-height:1.8;margin-top:20px}}
  .extra-edit-note{{font-size:11px;color:var(--sub);margin:-6px 0 14px}}
  .extra-content{{font-size:12px;line-height:1.6}}
  .extra-content h2,.extra-content h3{{color:#173b70;margin:14px 0 8px}}
  .extra-content table{{margin:8px 0 16px;font-size:11px}}
  .extra-content th{{background:#e8eef6;color:#173b70;border:1px solid var(--line)}}
  .extra-content td{{background:#fff}}
  .extra-gallery{{display:grid;grid-template-columns:1fr;gap:14px;margin-top:14px}}
  .extra-figure{{margin:0;break-inside:avoid}}
  .extra-figure img{{display:block;max-width:100%;width:auto;max-height:540px;margin:0 auto;border:1px solid var(--line);object-fit:contain}}
  .extra-figure figcaption{{font-size:10px;color:var(--sub);text-align:center;margin-top:5px}}
  @media print {{
    @page{{size:A4 landscape;margin:10mm}}
    body{{background:#fff}}
    .toolbar{{display:none}}
    .wrap{{max-width:none;margin:0}}
    .page{{box-shadow:none;margin:0;min-height:0;padding:16px 20px}}
  }}
</style>
</head>
<body>
<div class="toolbar">
  <button onclick="window.print()">인쇄 / PDF 저장</button>
  <button onclick="window.close()">닫기</button>
</div>
<div class="wrap">

<section class="page cover">
  <h1>{esc(APP_TITLE)}<br>오탐 / Report Count 분석</h1>
  <div class="date">{esc(meta.get('generatedDate'))}<br>{esc(meta.get('location'))} / {esc(meta.get('room'))}</div>
  <div class="team">Hardware Team</div>
</section>

<section class="page">
  <div class="topline"><h2>{esc(APP_TITLE)} : Summary</h2><div class="biz">Smart input device&nbsp;&nbsp;Business</div></div>
  <div class="meta">현재 {esc(meta.get('currentStart'))} ~ {esc(meta.get('currentEnd'))} &nbsp;|&nbsp;
    비교 {esc(meta.get('previousStart'))} ~ {esc(meta.get('previousEnd'))} &nbsp;|&nbsp; 기준: 직전 동일기간</div>
  {''.join(f'<div class="section-note warnhealth">{esc(warning)}</div>' for warning in meta.get('archiveWarnings', []))}
  <div class="cards">
    <div class="card"><div class="k">현재 Total Report</div><div class="v report-total-primary">{esc(summary.get('currentTotal'))}</div><div class="small"><span class="good">Online {esc(summary.get('onlineReportCount'))}</span> · <span class="bad">Offline {esc(summary.get('offlineReportCount'))}</span>{(" · Other " + esc(summary.get('otherHealthReportCount'))) if int(summary.get('otherHealthReportCount',0) or 0) else ""}</div></div>
    <div class="card"><div class="k">직전 동일기간 Total</div><div class="v">{esc(summary.get('ratingOnlinePreviousTotal'))}</div><div class="small">ONLINE Rating 기준 · 전체 {esc(summary.get('previousTotal'))}</div></div>
    <div class="card"><div class="k">Report 감소율</div><div class="v {pct_class(overall_red)}">{pct(overall_red)}</div><div class="small">ONLINE Device 기준</div></div>
    <div class="card"><div class="k">오탐 Episode</div><div class="v {'bad' if false_episode else 'good'}">{false_episode}</div></div>
    <div class="card"><div class="k">Offline Device</div><div class="v {'bad' if int(summary.get('offlineDevices',0) or 0) else 'good'}">{esc(summary.get('offlineDevices'))}/{esc(summary.get('healthDeviceCount'))}</div></div>
  </div>
  <div class="section-note">
    {esc(idle.get('scope') or '무인시간')} {esc(idle.get('idleStart'))} ~ {esc(idle.get('idleEnd'))} &nbsp;|&nbsp;
    오탐 Present {esc(summary.get('falsePresent'))}건 / 오탐 Device {esc(summary.get('falseDevices'))}/{esc(summary.get('deviceCount'))}
    / Present 대비 {esc(summary.get('falseSharePct'))}%<br>
    연결상태: Offline {esc(summary.get('offlineDevices'))}/{esc(summary.get('healthDeviceCount'))}
    &nbsp;|&nbsp; Report 합계: Online {esc(summary.get('onlineReportCount'))} / Offline {esc(summary.get('offlineReportCount'))}
    &nbsp;|&nbsp; Health 확인 {esc(summary.get('healthCheckedAt'))}
  </div>
  <table>
    <thead><tr><th>구분</th><th>현재 기간</th><th>직전 동일기간</th><th>증감</th><th>감소율 %</th></tr></thead>
    <tbody>{''.join(cap_rows)}</tbody>
  </table>
<div style="margin:8px 2px 18px 2px;font-size:11px;line-height:1.55;color:#667085;">
  ※ <b>현재 Total</b>: 현재 설정된 시작 일시 ~ 종료 일시의 전체 Report 합계
  (조도 + 온도 + 습도 + Present + Not Present 등)<br>
  ※ <b>이전 Total</b>: 현재 기간과 동일한 길이의 직전 기간 전체 Report 합계<br>
  ※ <b>Online / Offline Report</b>: 현재 Device 연결상태 기준으로 해당 Device가 조회기간 동안 발생시킨 Report 합계<br>
  ※ <b>Total Report 감소율</b>: 현재 ONLINE Device만 Rating 대상이며 OFFLINE Device는 감소율 계산에서 제외<br>
  ※ <b>직전 동일기간 Total</b>: 감소율과 동일하게 현재 ONLINE Device와 동일한 Device들의 직전기간 Report 합계로 표시하며, 전체 Device 합계는 보조값으로 표시
</div>
  <div class="footer"><span>Page 2</span><span>SAMJIN Confidential</span></div>
</section>

<section class="page">
  <div class="topline"><h2>Device별 Report Count 비교 / 감소율</h2><div class="biz">Smart input device&nbsp;&nbsp;Business</div></div>
  <div class="meta">감소율(+) = 직전 동일기간 대비 Report 횟수 감소</div>
  <table>
    <thead><tr>
      <th>Device</th><th>상태</th><th>현재 Total</th><th>이전 Total</th><th>감소율 %</th>
      <th>조도</th><th>온도</th><th>습도</th><th>Present</th><th>Not Present</th><th>오탐 Present</th><th>오탐 Episode</th>
    </tr></thead>
    <tbody>{''.join(device_rows)}</tbody>
  </table>
  <div class="footer"><span>Page 3</span><span>SAMJIN Confidential</span></div>
</section>

<section class="page">
  <div class="topline"><h2>무인시간 오탐지 분석</h2><div class="biz">Smart input device&nbsp;&nbsp;Business</div></div>
  <div class="meta">
    {esc(idle.get('scope') or '무인시간')} {esc(idle.get('idleStart'))} ~ {esc(idle.get('idleEnd'))} · OFFLINE 제외
    &nbsp;|&nbsp; 적용 {esc(idle.get('windowCount'))}구간 · 총 무인시간 {esc(dur(idle.get('idleSeconds')))}{pending_note}
    {f" · 카메라 판정 보류 {esc(idle['unresolvedCount'])}일" if idle.get("unresolvedCount") else ""}<br>
    {("연동 카메라 · " + esc(camera_label) + "<br>") if camera_label else ""}
    {esc(idle.get('rule'))}{missed_note}
  </div>
  <div class="cards">
    <div class="card"><div class="k">오탐 Present</div><div class="v {'bad' if false_present else 'good'}">{false_present}</div></div>
    <div class="card"><div class="k">오탐 Episode</div><div class="v {'bad' if false_episode else 'good'}">{false_episode}</div></div>
    <div class="card"><div class="k">오탐 Device</div><div class="v {'bad' if int(summary.get('falseDevices',0) or 0) else 'good'}">{esc(summary.get('falseDevices'))}/{esc(summary.get('deviceCount'))}</div></div>
    <div class="card"><div class="k">Present 대비 오탐</div><div class="v {'bad' if float(summary.get('falseSharePct',0) or 0) else 'good'}">{esc(summary.get('falseSharePct'))}%</div></div>
  </div>
  <table>
    <thead><tr><th>Device</th><th>오탐 Present</th><th>Not Present</th><th>Episode</th><th>최초 오탐</th><th>마지막 오탐</th><th>최대 유지</th><th>미탐</th><th>판정</th></tr></thead>
    <tbody>{''.join(idle_rows)}</tbody>
  </table>
  <div class="footer"><span>Page 4</span><span>SAMJIN Confidential</span></div>
</section>

<section class="page">
  <div class="topline"><h2>오탐·미탐 및 지연 감지 상세</h2><div class="biz">Smart input device&nbsp;&nbsp;Business</div></div>
  <table>
    <thead><tr><th>Time</th><th>Device</th><th>Capability</th><th>Attribute</th><th>Value</th><th>판정</th><th>판정 근거</th></tr></thead>
    <tbody>{''.join(event_rows) if event_rows else "<tr><td colspan='7' style='text-align:center'>오탐·미탐 및 지연 감지 기록 없음</td></tr>"}</tbody>
  </table>
  <div class="footer"><span>Page 5</span><span>SAMJIN Confidential</span></div>
</section>

<section class="page">
  <div class="topline"><h2>내부 검토 요약</h2><div class="biz">Smart input device&nbsp;&nbsp;Business</div></div>
  <div class="conclusion">
    <div class="row"><div class="head">검토 항목</div><div class="head">결과</div><div class="head">판단</div></div>
    <div class="row"><div>Report Count</div><div>ONLINE Rating 현재 {esc(summary.get('ratingOnlineCurrentTotal'))} / 이전 {esc(summary.get('ratingOnlinePreviousTotal'))} / 감소율 {pct(overall_red)} · 전체 현재 {esc(summary.get('currentTotal'))} / 전체 이전 {esc(summary.get('previousTotal'))}</div><div class="{pct_class(overall_red)}">{'감소' if (overall_red is not None and float(overall_red)>0) else ('증가' if (overall_red is not None and float(overall_red)<0) else '동일/비교')}</div></div>
    <div class="row"><div>무인시간 오탐</div><div>Present {false_present}건 / Episode {false_episode}회 / Device {esc(summary.get('falseDevices'))}대{pending_note}</div><div class="{false_status_class}">{false_status}</div></div>
    <div class="row"><div>Device 연결상태</div><div>Offline {esc(summary.get('offlineDevices'))}/{esc(summary.get('healthDeviceCount'))}대 / Report Online {esc(summary.get('onlineReportCount'))} · Offline {esc(summary.get('offlineReportCount'))} / Health 확인 {esc(summary.get('healthCheckedAt'))}</div><div class="{'bad' if int(summary.get('offlineDevices',0) or 0) else 'good'}">{'오프라인 확인' if int(summary.get('offlineDevices',0) or 0) else '정상'}</div></div>
    <div class="row"><div>Report 감소 최대 Device</div><div>{reduced_text}</div><div>감소 기여</div></div>
    <div class="row"><div>Report 증가 Device</div><div>{increased_text}</div><div>추가 확인</div></div>
  </div>
  <div class="formula">
    ※ Report 감소율(%) = 현재 ONLINE Device만 대상으로 (직전 동일기간 Report - 현재 Report) / 직전 동일기간 Report × 100<br>
    ※ 오탐 판정 기준: {esc(idle.get('rule'))}<br>
    ※ 비교기간 = 현재 조회기간과 길이가 동일한 직전 기간<br>
    ※ Offline Device는 SmartThings Device Health의 현재 연결상태이며 Report 이벤트 Total과 별도 집계
  </div>
  <div class="footer"><span>Page 6</span><span>SAMJIN Confidential</span></div>
</section>

{extra_section}

</div>
</body>
</html>"""

        safe_room = re.sub(r'[^0-9A-Za-z가-힣_-]+', "_", meta.get("room", "") or "Room")
        date_stamp = datetime.now(KST).strftime("%Y%m%d")

        # 같은 날짜/같은 Room 기준으로 01, 02, 03... 순번 자동 증가.
        report_bytes = report_html.encode("utf-8")
        if not save_local:
            return report_bytes, f"SmartThings_Report_{safe_room}_{date_stamp}.html"
        self.report_dir.mkdir(parents=True, exist_ok=True)
        seq = 1
        while True:
            filename = f"SmartThings_Report_{safe_room}_{date_stamp}_{seq:02d}.html"
            saved_path = self.report_dir / filename
            try:
                with saved_path.open("xb") as output:
                    output.write(report_bytes)
                return report_bytes, filename
            except FileExistsError:
                seq += 1

    def export_csv(self, job_id: str = "", *, session: ReportSession | None = None) -> bytes:
        report = self._report_for_export(job_id, session).report
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([
            "Location", "Room", "Device", "조도 Report", "온도 Report", "습도 Report",
            "Present", "Not Present", "재실 전체", "Total",
            "History 조회건수", "상한도달",
        ])
        for d in report["devices"]:
            c = d["counts"]
            w.writerow([
                d.get("location", report.get("selectedLocation", "")), d["room"], d["label"],
                c["illuminance"], c["temperature"],
                c["humidity"], c["presence_present"], c["presence_not_present"],
                c["presence_total"], c["total"], d["eventFetched"],
                "Y" if d["truncated"] else "",
            ])

        w.writerow([])
        w.writerow(["날짜별 Room 집계"])
        w.writerow([
            "Date", "Location", "Room", "조도", "온도", "습도",
            "Present", "Not Present", "재실 전체", "Total", "기록 상태",
        ])
        for row in report["daily"]:
            for room in report["roomNames"]:
                c = row["rooms"][room]
                w.writerow([
                    row["date"], report.get("selectedLocation", ""), room,
                    c["illuminance"], c["temperature"],
                    c["humidity"], c["presence_present"],
                    c["presence_not_present"], c["presence_total"], c["total"],
                    "탐지기록 없음" if row["missing"] else "",
                ])

        w.writerow([])
        w.writerow(["날짜별 Device Report Count"])
        w.writerow([
            "Date", "Location", "Room", "Device",
            "조도 Report", "온도 Report", "습도 Report",
            "Present", "Not Present", "재실 전체", "Total", "기록 상태",
        ])
        for row in report.get("dailyDevices", []):
            c = row["counts"]
            w.writerow([
                row["date"], report.get("selectedLocation", ""),
                row["room"], row["label"],
                c["illuminance"], c["temperature"], c["humidity"],
                c["presence_present"], c["presence_not_present"],
                c["presence_total"], c["total"],
                "탐지기록 없음" if row["missing"] else "",
            ])

        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    def export_raw_csv(self, job_id: str = "", *, session: ReportSession | None = None) -> bytes:
        snapshot = self._report_for_export(job_id, session)

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([
            "Time(KST)", "Location", "Room", "Device",
            "Component", "Capability", "Attribute",
            "Value", "Unit", "집계대상",
        ])
        location_name = snapshot.report.get("selectedLocation", "")
        for row in snapshot.raw_rows:
            w.writerow([
                row.get("time", ""),
                location_name,
                row.get("room", ""),
                row.get("device", ""),
                row.get("component", ""),
                row.get("capability", ""),
                row.get("attribute", ""),
                row.get("value", ""),
                row.get("unit", ""),
                "Y" if row.get("aggregate") else "",
            ])
        return ("\ufeff" + buf.getvalue()).encode("utf-8")


PAGE = r'''<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__APP_TITLE__</title>
<style>
:root{--bg:#f2f4f7;--panel:#fff;--text:#182230;--sub:#667085;--line:#e4e7ec;--blue:#2f6fed;--side:#e9eef6;--active:#dbe7fb;--good:#067647;--bad:#b42318}
*{box-sizing:border-box} body{margin:0;background:var(--bg);font-family:"Segoe UI","Malgun Gothic",Arial,sans-serif;color:var(--text)}
.top{background:#fff;border-bottom:1px solid #e6e9ef;padding:14px 22px;position:sticky;top:0;z-index:5}
.toprow{display:flex;gap:10px;align-items:end;flex-wrap:wrap}.report-actions{display:flex;gap:10px;align-items:center;justify-content:flex-start;flex-wrap:wrap;margin-top:10px}.brand-wrap{display:flex;align-items:center;gap:8px;margin-right:12px;max-width:calc(100% - 12px);align-self:center}.brand{font-size:23px;font-weight:800}.brand-version{display:inline-flex;align-items:center;padding:4px 8px;border:1px solid #dbe7fb;border-radius:999px;background:#eff4ff;color:#175cd3;font-size:11px;font-weight:700;line-height:1;white-space:nowrap}
.field{min-width:160px}.field.wide{min-width:260px}.field label{font-size:11px;color:var(--sub);display:block;margin-bottom:4px}
select,input{width:100%;padding:8px 10px;border:1px solid #d0d5dd;border-radius:8px;background:#fff}
button,.btn{border:0;border-radius:8px;padding:9px 13px;font-weight:700;cursor:pointer;text-decoration:none}
.primary{background:var(--blue);color:#fff}.ghost{background:#f2f4f7;color:#344054}
.extra-modal{position:fixed;inset:0;z-index:100;background:rgba(15,23,42,.48);display:none;align-items:flex-start;justify-content:center;padding:28px 18px;overflow:auto}
.extra-panel{width:min(1050px,96vw);background:#fff;border-radius:14px;box-shadow:0 18px 60px rgba(16,24,40,.25);overflow:hidden}
.extra-head{display:flex;align-items:center;justify-content:space-between;padding:14px 18px;border-bottom:1px solid var(--line)}
.extra-head h2{margin:0;font-size:18px}
.extra-body{padding:16px 18px 18px}
.extra-row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:10px}
.extra-row label{font-size:12px;color:var(--sub)}
.extra-title{max-width:460px}
.extra-editor-tools{display:flex;gap:7px;flex-wrap:wrap;margin:10px 0}
.extra-editor{min-height:260px;border:1px solid #d0d5dd;border-radius:10px;padding:14px;background:#fff;overflow:auto;line-height:1.55;font-size:13px}
.extra-editor:focus{outline:2px solid #dbe7fb;border-color:#84adff}
.extra-editor table{width:100%;border-collapse:collapse;margin:8px 0}
.extra-editor th,.extra-editor td{border:1px solid #d0d5dd;padding:7px}
.extra-editor th{background:#e8eef6;color:#173b70}
.extra-images{display:grid;grid-template-columns:repeat(2,minmax(280px,1fr));gap:10px;margin-top:12px}
.extra-image-item{border:1px solid var(--line);border-radius:10px;padding:10px;background:#fafbfc}
.extra-image-item img{display:block;width:100%;height:180px;object-fit:contain;background:#fff;border:1px solid var(--line);border-radius:6px}
.extra-image-item input{margin-top:8px}
.extra-image-actions{display:flex;justify-content:flex-end;margin-top:7px}
.extra-foot{display:flex;justify-content:flex-end;gap:8px;padding:12px 18px;border-top:1px solid var(--line);background:#fafbfc}
.extra-help{font-size:11px;color:var(--sub);line-height:1.5;margin:8px 0}
.camera-panel{width:min(1000px,96vw);max-height:94vh;overflow:auto}
.camera-config-grid{display:grid;grid-template-columns:2fr 1.2fr 1fr;gap:10px;align-items:end}
.camera-tolerance-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:10px}
.camera-history-scroll{max-height:520px;overflow:auto;border:1px solid var(--line);border-radius:9px}
.camera-history-scroll table{margin:0}
#cameraHistoryModal{position:fixed;inset:0;z-index:95;display:none;pointer-events:none}
#cameraHistoryModal .cam-window{position:absolute;pointer-events:auto;max-height:calc(100dvh - 16px);display:flex;flex-direction:column;overflow:hidden;border:1px solid #cdd5e1;box-shadow:0 14px 46px #10182830}
#cameraHistoryModal .cam-window[hidden]{display:none}
#cameraRecordsWindow{width:min(960px,calc(100vw - min(32vw,460px) - 36px))}
#cameraLiveWindow{width:min(32vw,460px)}
.cam-window .extra-head{padding:10px 14px;cursor:move;touch-action:none;user-select:none;background:#f8fafc;gap:6px}
.cam-window .extra-head h2{font-size:15px;flex:1}
.cam-window .extra-head h2:before{content:"⠿";color:#98a2b3;margin-right:8px}
.cam-window .extra-head button{padding:6px 9px;min-height:28px;font-size:12px}
.cam-window .extra-body{overflow:auto;padding:12px}
.cam-window .camera-history-scroll{max-height:60vh}
.cam-window .camera-history-scroll td{white-space:nowrap}
.cam-toolbar,.cam-pad-row,.cam-tracking{display:flex;align-items:center;gap:8px}
.cam-toolbar select{min-width:0;flex:1;width:0}
.cam-toolbar button{white-space:nowrap}
.cam-screen{background:#212226;border-radius:16px;aspect-ratio:16/9;margin-top:10px;overflow:hidden;display:grid;place-items:center}
.cam-screen>*{grid-area:1/1}
#liveVideo{width:100%;height:100%;object-fit:contain;min-height:0}
#livePlaceholder{color:#bbc2cd;font-size:13px}
#liveState,#camCommandState{display:block;font-size:12px;line-height:1.5;color:#475467;overflow-wrap:anywhere;margin:6px 0}
.cam-pad-row{gap:14px;justify-content:space-between}
.cam-pad{display:grid;grid-template:repeat(3,1fr)/repeat(3,1fr);width:40%;aspect-ratio:1;background:#f1f3f6;border-radius:50%;overflow:hidden}
.cam-pad button{background:transparent;color:#576071;min-width:0;min-height:0;padding:0;font-size:17px;border-radius:50%}
.cam-pad button:hover:enabled{background:#dbe8ff;color:#154ecd}
.cam-pad span{background:#868e9b;border-radius:50%;pointer-events:none}
.cam-preset{display:grid;gap:8px;flex:1;min-width:0}
.cam-preset button{border-radius:24px;border:1px solid #d0d5dd;background:#fff;color:#344054}
.cam-preset button:first-child{background:#eaecf0}
.cam-preset select{max-width:100%;width:100%}
.cam-tracking{justify-content:space-between;border-top:1px solid var(--line);padding:12px 3px 2px;margin-top:12px;font-weight:700}
#camTracking{appearance:none;width:44px;height:24px;border-radius:15px;background:#c8cfda;cursor:pointer;padding:3px;border:0}
#camTracking:checked{background:#3478f6}
#camTracking:before{content:"";display:block;width:18px;height:18px;background:white;border-radius:50%}
#camTracking:checked:before{transform:translateX(20px)}
#camControls{border:0;margin:0;min-width:0;padding:8px;background:#fafbfd;border-radius:16px}
#camControls:disabled{opacity:.62}
#liveNetwork{margin:9px 0;font-size:12px;color:#475467;line-height:1.6}
#liveNetwork summary{cursor:pointer;font-weight:700;color:#264381}
#liveDiagnostic{margin-top:6px;padding:8px;background:#f1f5fa;border-radius:8px;overflow-wrap:anywhere}
#liveNetworkOptions{border:0;margin:0;padding:0;min-width:0}
#liveNetworkOptions label{display:grid;grid-template-columns:94px 1fr;align-items:center;margin:6px 0}
#liveNetworkOptions input,#liveNetworkOptions select{width:100%;min-width:0}
@media(max-width:980px){
  #cameraRecordsWindow,#cameraLiveWindow{width:calc(100vw - 16px)}
  #cameraHistoryModal .cam-window{max-height:calc(50dvh - 13px)}
  #cameraHistoryModal.solo .cam-window{max-height:calc(100dvh - 16px)}
  .cam-pad{max-width:155px}.cam-screen{max-height:38vh;margin-inline:auto}
}
#cameraRules label{display:flex;align-items:center;gap:6px;margin:6px 0;cursor:pointer}
#cameraRules input{width:auto;height:auto;accent-color:#2563eb}
.camera-positive{font-weight:800;color:#175cd3}
.camera-negative{color:#667085}
.camera-source{font-size:10px;color:#667085;margin-top:2px}
@media(max-width:800px){.camera-config-grid,.camera-tolerance-grid{grid-template-columns:1fr}}
@media(max-width:760px){.extra-images{grid-template-columns:1fr}}
.statusbar{display:flex;gap:7px;margin-top:10px;flex-wrap:wrap}
.end-datetime-field{
  position:relative;
}
.test-period-inline{
  position:absolute;
  left:2px;
  top:calc(100% + 4px);
  margin:0;
  padding:0;
  min-height:24px;
  font-size:18px;
  font-weight:800;
  line-height:24px;
  color:#3f5f91;
  white-space:nowrap;
  z-index:2;
}
}
.login-help{font-size:11px !important;color:#667085;margin-top:6px}.pill{font-size:11px;padding:4px 8px;background:#f2f4f7;border-radius:999px;color:#475467}.pill.good{background:#ecfdf3;color:var(--good)}
.shell{display:grid;grid-template-columns:220px 1fr;min-height:calc(100vh - 110px)}
.sidebar{background:var(--side);padding:14px 10px;border-right:1px solid #d8dee9}.side-title{font-size:12px;color:#667085;padding:5px 9px 10px}
.room-btn{width:100%;text-align:left;background:transparent;color:#344054;border:0;padding:11px 12px;border-radius:10px;margin:2px 0;font-weight:650}.room-btn:hover{background:#e1e7f1}.room-btn.active{background:#fff;color:#1d2939;box-shadow:0 1px 2px rgba(16,24,40,.08)}
.room-count{float:right;color:#98a2b3;font-size:11px}
.main{padding:20px}.hero{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}.hero h1{font-size:26px;margin:0}.hero .sub{color:#667085;margin-top:4px;font-size:13px}
.msg{padding:10px 12px;border-radius:8px;margin-bottom:13px;font-size:13px;white-space:pre-wrap}.info{background:#eff8ff;color:#175cd3}.err{background:#fef3f2;color:#b42318}.warn{background:#fffaeb;color:#b54708}
.progress{height:6px;background:#e4e7ec;border-radius:99px;overflow:hidden;margin-bottom:14px}.progress span{display:block;height:100%;width:0;background:var(--blue)}
.summary{display:grid;grid-template-columns:repeat(6,minmax(120px,1fr));gap:10px;margin-bottom:16px}.sumcard{background:#fff;border:1px solid #e4e7ec;border-radius:13px;padding:13px}.sumcard .k{font-size:11px;color:#667085}.sumcard .v{font-size:23px;font-weight:800;margin-top:3px}
.sumcard .sub{font-size:16px;color:#667085;margin-top:4px;line-height:1.2;white-space:nowrap}.sumcard .sub .on{color:#067647;font-weight:800}.sumcard .sub .off{color:#b42318;font-weight:800}
.grid{display:grid;grid-template-columns:repeat(4,minmax(220px,1fr));gap:12px}.device{background:#fff;border:1px solid #e4e7ec;border-radius:16px;padding:16px;min-height:145px;box-shadow:0 1px 2px rgba(16,24,40,.05)}
.device.offline-device{border:2px solid #f04438;background:#fff8f7}
.device.unhealthy-device{border:2px solid #f79009;background:#fffcf5}
.device-name-line{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.health-badge{display:inline-flex;align-items:center;border-radius:999px;padding:2px 7px;font-size:10px;font-weight:800;line-height:1.35}
.health-badge.offline{background:#fee4e2;color:#b42318;border:1px solid #fecdca}
.health-badge.unhealthy{background:#fef0c7;color:#b54708;border:1px solid #fedf89}
.health-badge.online{background:#d1fadf;color:#067647;border:1px solid #a6f4c5}
.health-badge.unknown{background:#f2f4f7;color:#667085;border:1px solid #e4e7ec}
.limit-usage{margin-left:5px;font-weight:400;color:#475467}
.device-top{display:flex;justify-content:space-between;gap:8px}.device-name{font-weight:800;font-size:17px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.total{font-size:12px;background:#f2f4f7;padding:4px 7px;border-radius:99px;color:#475467}.device-room{font-size:11px;color:#98a2b3;margin-top:3px}
.metrics{display:grid;grid-template-columns:1fr 1fr;gap:7px;margin-top:14px}.metric{background:#f8fafc;border-radius:9px;padding:8px}.metric .k{font-size:10px;color:#667085}.metric .v{font-size:16px;font-weight:750;margin-top:2px}.presence{margin-top:9px;font-size:11px;color:#667085}
.tablebox{margin-top:18px;background:#fff;border:1px solid #e4e7ec;border-radius:13px;overflow:auto}
.raw-tablebox{overflow:visible;position:relative;z-index:3}.table-title{font-weight:800;padding:13px 14px;border-bottom:1px solid #eaecf0}table{width:100%;border-collapse:collapse;font-size:12px}th,td{padding:8px 10px;border-bottom:1px solid #f0f2f5;text-align:right;white-space:nowrap}th{background:#f9fafb;color:#667085}th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left}
.empty{background:#fff;border:1px dashed #d0d5dd;border-radius:14px;padding:40px;text-align:center;color:#667085}
.raw-console-box{background:#111;border-radius:12px;overflow:hidden;border:1px solid #333;margin-top:12px}
.raw-console-head{display:flex;justify-content:space-between;gap:12px;align-items:center;padding:11px 14px;background:#1b1b1b;color:#fff;border-bottom:1px solid #3d3d3d}
.raw-console-title{font-weight:800;font-size:15px}
.raw-console-meta{font-size:11px;color:#bdbdbd}
.raw-scroll{overflow:auto;max-height:520px}
.raw-console{width:100%;border-collapse:collapse;font-family:Consolas,"Courier New","Malgun Gothic",monospace;font-size:12px;background:#111;color:#e8e8e8}
.raw-console th,.raw-console td{padding:7px 10px;border-bottom:1px solid #2f2f2f;text-align:left;white-space:nowrap}
.raw-console th{position:sticky;top:0;background:#111;color:#d7d7d7;border-bottom:2px solid #aaa;z-index:1}
.raw-console td.value{font-weight:700}
.raw-console tr.day-break td{border-top:2px solid #888}
.raw-console tr.aggregate td:last-child{color:#7fd17f}
.raw-tools{display:flex;gap:7px;align-items:center;flex-wrap:wrap}
.raw-tools select{width:auto;min-width:180px;padding:6px 8px}
.multi-filter{position:relative;display:inline-block}
.multi-filter-btn{min-width:210px;background:#fff;border:1px solid #d0d5dd;border-radius:8px;padding:7px 10px;text-align:left;font-weight:600;color:#344054}
.multi-filter-menu{display:none;position:absolute;right:0;top:calc(100% + 5px);z-index:100;min-width:230px;max-height:360px;overflow-y:auto;background:#fff;border:1px solid #d0d5dd;border-radius:10px;box-shadow:0 8px 24px rgba(16,24,40,.16);padding:8px}
.multi-filter.open .multi-filter-menu{display:block}
.multi-filter-menu label{display:flex;align-items:center;gap:8px;padding:7px 8px;margin:0;border-radius:7px;color:#344054;font-size:13px;cursor:pointer}
.multi-filter-menu label:hover{background:#f2f4f7}
.multi-filter-menu input{width:auto;margin:0}
.multi-filter-actions{display:flex;gap:6px;padding:7px 8px 3px;border-top:1px solid #eaecf0;margin-top:5px}
.multi-filter-actions button{padding:6px 8px;font-size:12px}

.idle-box{overflow:visible}
.idle-controls,.idle-fields,.idle-actions,.idle-views{display:flex;gap:10px;align-items:end;flex-wrap:wrap}
.idle-controls,.idle-views{padding:13px 14px;border-bottom:1px solid #eaecf0}
.idle-fields input[type=datetime-local]{min-width:198px}
.idle-check{display:flex;align-items:center;gap:6px;min-height:40px;padding:0 6px;font-size:13px;font-weight:600;color:#344054;white-space:nowrap}
.idle-check input{width:auto;margin:0}
.idle-camera-note{padding:9px 14px;font-size:12px;color:#b54708;background:#fffaeb;border-bottom:1px solid #eaecf0}
.idle-actions{gap:8px}
.idle-note{font-size:12px;color:#475467;padding:9px 14px;background:#f9fafb;border-bottom:1px solid #eaecf0}
.idle-summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(125px,1fr));gap:10px;padding:12px 14px}
.idle-summary .sumcard{margin:0}
.idle-summary-head{display:flex;align-items:center;gap:8px 12px;flex-wrap:wrap;padding:10px 14px 0}
.idle-summary-head .idle-section-title{padding:0}
.idle-summary-picker summary{min-width:0;font-size:13px;cursor:pointer}
.idle-summary-picker .multi-filter-menu{left:0;right:auto;min-width:min(260px,calc(100vw - 64px))}
.idle-summary-picker[open] .multi-filter-menu{display:block}
.idle-summary-picker label{overflow-wrap:anywhere}
.idle-verdict-ok{color:#067647;font-weight:800}
.idle-verdict-bad{color:#b42318;font-weight:800}
.idle-verdict-pending{color:#93370d;font-weight:800}
.idle-detail{padding:0 14px 14px}
.idle-detail summary{cursor:pointer;font-weight:800;padding:9px 0;color:#344054}
.idle-event-table{border:1px solid #eaecf0;border-radius:9px;overflow:auto;max-height:340px}
.idle-trend-controls{display:flex;align-items:end;gap:8px;flex-wrap:wrap;margin:2px 0 12px}
.idle-trend-controls .field{min-width:145px}
.idle-trend-controls select{padding:6px 8px}
.idle-trend-legend{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin:0 0 8px;font-size:11px;color:#475467}
.idle-trend-legend span{display:inline-flex;align-items:center;gap:5px}
.idle-trend-swatch{width:10px;height:10px;border-radius:2px}
.idle-trend-chart-scroll{overflow:auto;border:1px solid #eaecf0;border-radius:9px;padding:8px}
.idle-trend-chart{display:grid;grid-template-columns:repeat(24,minmax(25px,1fr));gap:3px;min-width:720px}
.idle-hour-bar{display:grid;grid-template-rows:17px 106px 18px;justify-items:center;align-items:end;gap:2px;padding:3px 1px;background:transparent;color:#475467;border:1px solid transparent;border-radius:6px}
.idle-hour-bar:hover,.idle-hour-bar[aria-pressed=true]{background:#eff6ff;border-color:#84adff}
.idle-hour-count,.idle-hour-label{font-size:10px;line-height:14px;font-variant-numeric:tabular-nums}
.idle-hour-track{display:flex;align-items:flex-end;justify-content:center;width:100%;height:100%;border-bottom:1px solid #d0d5dd}
.idle-hour-axis-label{min-width:720px;padding-top:4px;text-align:center;font-size:11px;color:#667085}
.idle-hour-stack{display:flex;flex-direction:column-reverse;width:min(16px,75%);min-height:0;border-radius:3px 3px 0 0;overflow:hidden}
.idle-hour-stack span{min-height:2px}
.idle-hour-auto{background:#2e90fa}
.idle-hour-confirmed{background:#12b76a}
.idle-hour-excluded{background:#98a2b3}
.idle-trend-meta{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;padding:9px 0;font-size:12px;color:#475467}
.idle-trend-summary{border:1px solid #eaecf0;border-radius:9px;overflow:auto;max-height:240px}
.idle-trend-summary table{min-width:720px}
.idle-trend-summary td:nth-child(2),.idle-trend-summary td:nth-child(3),.idle-trend-summary td:nth-child(4){font-variant-numeric:tabular-nums}
.idle-trend-cases{border:1px solid #eaecf0;border-radius:9px;overflow:auto;max-height:340px}
.idle-trend-cases table{min-width:850px}
.idle-trend-status{font-weight:700}
.idle-trend-status.auto{color:#175cd3}
.idle-trend-status.confirmed{color:#067647}
.idle-trend-status.excluded{color:#667085}
.idle-section-title{font-size:12px;font-weight:800;color:#344054;padding:10px 14px 6px}
.idle-day-link{color:#175cd3;background:none;padding:0;text-decoration:underline;text-underline-offset:2px;font-weight:700}
.idle-previous-note{color:#475467;font-size:12px;padding:0 14px 8px}
.idle-false-link{color:inherit}
.idle-explanation-dialog{width:min(620px,calc(100% - 32px));border:1px solid #d0d5dd;border-radius:12px;padding:16px;color:#182230}
.idle-explanation-dialog::backdrop{background:#10182866}
.idle-explanation-dialog header{display:flex;align-items:center;justify-content:space-between;gap:12px}
.idle-explanation-dialog h3{margin:0;overflow-wrap:anywhere}
.idle-explanation-dialog ol{padding-left:28px;max-height:50vh;overflow:auto;font-variant-numeric:tabular-nums;line-height:1.8}
.idle-explanation-dialog ol>li+li{border-top:1px solid #eaecf0;margin-top:8px;padding-top:8px}
.idle-explanation-detection{font-weight:700}
.idle-explanation-evidence{margin:6px 0 0;padding-left:18px;font-size:13px;color:#475467}
.idle-review-fields{display:grid;grid-template-columns:minmax(120px,1fr) minmax(0,2fr);gap:8px 12px;margin-top:10px}
.idle-review-fields label{display:flex;flex-direction:column;gap:4px;min-width:0;font-size:12px;font-weight:700;color:#344054}
.idle-review-fields input,.idle-review-fields textarea{width:100%;font:inherit;font-weight:400}
.idle-review-fields input{padding:8px 10px}
.idle-review-fields textarea{padding:8px 10px;border:1px solid #d0d5dd;border-radius:8px;resize:vertical}
@media(max-width:480px){.idle-review-fields{grid-template-columns:minmax(0,1fr)}}
.idle-review-actions{display:flex;align-items:center;flex-wrap:wrap;gap:6px 8px;margin-top:8px}
.idle-review-actions button{font-size:12px;padding:5px 9px}
.idle-review-state{font-size:12px;font-weight:700;color:#344054}
.idle-review-status:not(:empty){font-size:13px;color:#344054;margin-bottom:8px}
.idle-views [aria-pressed=true]{background:#eaf1ff;color:#1849a9;box-shadow:inset 0 0 0 1px #b9cef6}
.idle-views .idle-fields{align-items:center}
.idle-box [hidden]{display:none}
@media(max-width:630px){.idle-controls .field{width:100%}.idle-fields{width:100%}}
.fluct-box{margin-top:18px;background:#fff;border:1px solid #e4e7ec;border-radius:13px;overflow:hidden;container-type:inline-size}
.fluct-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;padding:13px 14px;border-bottom:1px solid #eaecf0}
.fluct-title{font-weight:800}
.fluct-tools{display:flex;gap:7px;align-items:center;flex-wrap:wrap}
.fluct-tools select{width:auto;min-width:150px;padding:6px 8px}
.chart-zoom-help{flex-basis:100%;display:flex;align-items:center;gap:6px 14px;flex-wrap:wrap;margin:0}
.chart-zoom-range{font-weight:600;color:#334155}
.fluct-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;padding:12px}
.fluct-card{border:1px solid #e4e7ec;border-radius:12px;padding:12px;min-width:0}
.fluct-card h3{font-size:14px;margin:0 0 3px}
.fluct-meta{font-size:11px;color:#667085;margin-bottom:8px}
.timeline-content{padding:12px 14px}
#presenceTimeline{overflow:visible}
#presenceTimeline [hidden]{display:none}
.timeline-picker summary{min-width:150px;font-size:13px;cursor:pointer}
.timeline-picker summary[aria-disabled=true]{cursor:default;opacity:.55}
.timeline-picker[open] .multi-filter-menu{display:block;left:0;right:auto;min-width:min(240px,calc(100vw - 64px))}
.timeline-picker fieldset{border:0;padding:0;margin:0;min-width:0}
.timeline-picker label{overflow-wrap:anywhere}
.timeline-picker fieldset:disabled label{cursor:default;opacity:.65}
.timeline-picker label.timeline-select-all{font-weight:700;border-bottom:1px solid #eaecf0;margin-bottom:4px}
.timeline-key{display:flex;align-items:center;flex-wrap:wrap;gap:4px 18px;color:#475467;font-size:12px;margin-bottom:8px}
.timeline-key span::before{content:"";display:inline-block;width:12px;height:8px;margin-right:5px;border-radius:2px;background:#2563eb}
.timeline-key .timeline-round-key::before{background:#e2e8f0}
.timeline-key .timeline-open-key::before{background:#93b5f3;border-right:2px dashed #1849a9}
.timeline-key .timeline-delay-key::before{background:#fee2e2;border:1px solid #b42318;vertical-align:middle}
.timeline-delay-control{display:flex;align-items:center;gap:6px;color:#344054;font-size:13px;white-space:nowrap}
.timeline-delay-control select{min-width:72px}
.timeline-scroll{max-height:500px;overflow:auto;border:1px solid #e4e7ec;border-radius:9px}
.timeline-canvas{display:block;width:100%;min-width:340px;cursor:crosshair;touch-action:pan-y}
.timeline-canvas.can-pan{cursor:grab}
.timeline-canvas.is-panning{cursor:grabbing}
.timeline-detail{margin:8px 0 0;color:#344054;font-size:12px;min-height:2.6em;overflow-wrap:anywhere}
.timeline-status{font-size:12px;color:#475467;margin:0}
.timeline-status[data-error=true]{color:#b42318}
.chart-wrap{position:relative;min-height:332px}
.fluct-svg{display:block;width:100%;height:332px;cursor:crosshair}
.chart-wrap.can-pan .fluct-svg{cursor:grab;touch-action:pan-y;user-select:none}
.chart-wrap.is-panning,.chart-wrap.is-panning .fluct-svg{cursor:grabbing;user-select:none}
.chart-plot{fill:#f8fafc}
.chart-axis{stroke:#64748b;stroke-width:1}
.chart-grid{stroke:#cbd5e1;stroke-width:1}
.chart-grid-minor{stroke:#e2e8f0;stroke-width:1;stroke-dasharray:2 3}
.chart-line{fill:none;stroke-width:2.25;stroke-linejoin:round;stroke-linecap:round}
.chart-state-line{stroke-width:3;stroke-opacity:.55}
.chart-state-line-zoomed{stroke-width:4;stroke-opacity:.9}
.chart-state-absence{stroke-dasharray:5 3}
.chart-state-transition{stroke-width:2.5;stroke-opacity:.75}
.chart-state-transition-zoomed{stroke-width:3.5;stroke-opacity:.95}
.chart-dot{stroke:#fff;stroke-width:1.5}
.chart-overlap{fill:none;stroke:#334155;stroke-width:1.25}
.chart-tooltip{position:absolute;z-index:8;pointer-events:none;max-width:min(295px,100%);padding:8px 10px;border:1px solid #334155;border-radius:8px;background:#0f172a;color:#fff;font-size:12px;line-height:1.4;box-shadow:0 4px 14px #0003;overflow-wrap:anywhere}
.chart-tooltip .tt-time{color:#bfdbfe;margin-bottom:4px}
.chart-tooltip .tt-device{font-weight:700}
.chart-label{font-size:11px;font-weight:600;fill:#334155;font-family:"Segoe UI","Malgun Gothic",Arial,sans-serif}
.chart-axis-title,.chart-date{font-size:10px;fill:#475569}
.chart-legend{display:flex;gap:10px;flex-wrap:wrap;margin-top:7px;font-size:12px;font-weight:600;color:#475467}
.legend-item{display:inline-flex;align-items:center;gap:5px}
.legend-swatch{width:18px;height:3px;border-radius:3px;display:inline-block;background:currentColor}
.legend-event .legend-swatch{width:8px;height:8px;border-radius:50%}
.fluct-empty{height:332px;display:flex;align-items:center;justify-content:center;color:#667085;background:#f9fafb;border-radius:9px}
@media(max-width:1000px){.fluct-grid{grid-template-columns:1fr}}
@container(max-width:880px){.fluct-grid{grid-template-columns:1fr}}

@media(max-width:1250px){.grid{grid-template-columns:repeat(3,1fr)}.summary{grid-template-columns:repeat(3,1fr)}}@media(max-width:900px){.shell{grid-template-columns:1fr}.sidebar{display:flex;overflow:auto;border-right:0;border-bottom:1px solid #d8dee9}.side-title{display:none}.room-btn{min-width:150px}.grid{grid-template-columns:repeat(2,1fr)}}@media(max-width:600px){.grid{grid-template-columns:1fr}.summary{grid-template-columns:1fr 1fr}}
@media(max-width:600px){
  .top{position:static;padding:10px}
  .toprow .field,.toprow .field.wide{width:100%;min-width:0}
  .shell>*{min-width:0}
  .brand-wrap{flex-wrap:wrap}
}
</style>
</head><body>
<div class="top">
 <div class="toprow">
  <div class="brand-wrap"><div class="brand">__APP_TITLE__</div><span class="brand-version" id="appVersionBadge">V__APP_VERSION__</span></div>
<div class="field wide"><label>장소 (개인/공유)</label><select id="location" disabled onchange="locationChanged(true)"><option>연결 후 선택</option></select></div>
  <div class="field"><label>시작 일시</label><input id="start" type="datetime-local" step="60"></div>
  <div class="field end-datetime-field"><label>종료 일시</label><input id="end" type="datetime-local" step="60">
    <div class="test-period-inline"><span id="testPeriodText">테스트기간 -</span></div></div>
  <div class="field" style="min-width:120px"><label for="limit">CLI 장치별 상한 <span id="limitUsage" class="limit-usage" aria-live="polite">사용량 -</span></label><input id="limit" type="number" min="100" max="5000" step="100" value="2000"></div>
  <button id="connect" class="ghost" onclick="connect()">연결 / 로그인</button>
  <button id="autoLogin" class="ghost" onclick="autoLoginConnect()">자동로그인</button>
  <button id="logoutBtn" class="ghost" onclick="logoutSmartThings()">로그아웃</button>
  <button id="serverLatest" class="ghost" style="display:none" onclick="loadServerReport()">서버 화면 불러오기</button>
  <button id="deviceAccessBtn" class="ghost" style="display:none" onclick="openDeviceAccess()">사용자·기기 관리</button>
  <a id="sharedBtn" class="btn ghost" style="display:none" href="/shared/">공유 센서</a>
  <button id="signOutBtn" style="display:none" class="ghost" onclick="signOutBrowser()">로그아웃</button>
  <button id="run" class="primary" onclick="startReport(true)">리포트 조회</button>
  <button class="ghost" onclick="setRange(0)">오늘</button>
  <button class="ghost" onclick="setRange(7)">7일</button>
  <button class="ghost" onclick="setRange(10)">10일</button>
  <button class="ghost" onclick="setRange(20)">20일</button>
  <button class="ghost" onclick="setRange(30)">30일</button>
 </div>
 <div class="report-actions">
  <a id="reportHtmlBtn" class="btn ghost" href="#" onclick="openReportHtml();return false;">Report HTML</a>
  <a id="reportExtraBtn" class="btn ghost" href="#" onclick="openReportExtraEditor();return false;">자료 편집</a>
  <a class="btn ghost" href="/api/export_raw.csv" data-export="/api/export_raw.csv">Raw CSV</a>
  <a class="btn ghost" href="/api/export.csv" data-export="/api/export.csv">Report CSV</a>
 </div>
 <div id="status" class="statusbar"></div>
 <div class="login-help" style="font-size:11px !important;line-height:1.25 !important;">※ Device 상한 기본 2000 / 최대 5000. 사용량은 테스트기간 리포트에서 가장 많이 조회된 Device의 이벤트 건수를 기준으로 표시합니다. 브라우저 새로고침(Ctrl+R) 시 완료된 리포트가 캐시에 있으면 먼저 표시하고, 종료 일시가 늘어난 구간을 이어서 조회합니다.</div>
</div>
<div class="shell">
 <aside class="sidebar"><div class="side-title">ROOM</div><div id="roomList"></div></aside>
 <main class="main">
  <div class="hero"><div><h1 id="pageTitle">Room을 선택하세요</h1><div id="pageSub" class="sub">SmartThings 앱처럼 장소 → Room을 선택합니다.</div></div></div>
  <div id="message"></div><div id="progressBox" class="progress" style="display:none"><span id="progressBar"></span></div>
  <div id="summary" class="summary" style="display:none"></div>
  <details id="dailyCoverage" class="tablebox" style="max-height:320px;overflow:auto" hidden>
    <summary class="table-title" style="cursor:pointer" id="coverageTitle"></summary>
    <table><thead><tr><th>날짜</th><th>Report Count</th><th>기록 상태</th></tr></thead>
      <tbody id="coverageRows"></tbody>
    </table>
  </details>
  <div id="deviceGrid" class="grid"><div class="empty">연결 후 왼쪽에서 Room을 선택하고 리포트 조회를 누르세요.</div></div>
  <div class="tablebox">
    <div class="table-title" style="display:flex;justify-content:space-between;gap:10px;align-items:center">
      <span>Device별 Report Count</span>
      <span id="deviceTableRange" class="pill"></span>
    </div>
    <table>
      <thead>
        <tr>
          <th>Room</th>
          <th>Device</th>
          <th>조도</th>
          <th>온도</th>
          <th>습도</th>
          <th>Present</th>
          <th>Not Present</th>
          <th>재실 전체</th>
          <th>Total</th>
          <th>상태</th>
        </tr>
      </thead>
      <tbody id="dailyRows"><tr><td colspan="10" style="text-align:center">데이터 없음</td></tr></tbody>
    </table>
  </div>


  <section class="tablebox idle-box" aria-labelledby="idleTitle">
    <div class="table-title" style="display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;align-items:center">
      <span id="idleTitle">무인시간 오탐 분석</span>
      <span id="idleReportRange" class="pill">리포트 조회 후 사용</span>
    </div>
    <div class="idle-controls">
      <div class="field">
        <label for="idleMode">분석 방식</label>
        <select id="idleMode">
          <option value="schedule">매일 같은 시간대</option>
          <option value="camera">카메라 기준 자동</option>
          <option value="manual">실제 퇴실·입실 직접 입력</option>
        </select>
      </div>
      <div id="idleScheduleFields" class="idle-fields">
        <div class="field">
          <label for="idleRangeMode">분석 기간</label>
          <select id="idleRangeMode">
            <option value="report">상단 테스트기간</option>
            <option value="custom">기간 직접 지정</option>
          </select>
        </div>
        <div id="idleCustomRange" class="idle-fields" hidden>
          <div class="field">
            <label for="idleRangeStart">기간 시작일</label>
            <input id="idleRangeStart" type="date">
          </div>
          <div class="field">
            <label for="idleRangeEnd">기간 종료일</label>
            <input id="idleRangeEnd" type="date">
          </div>
        </div>
        <div class="field">
          <label id="idleDailyStartLabel" for="idleDailyStart">매일 무인 시작</label>
          <input id="idleDailyStart" type="time" value="19:00" step="60">
        </div>
        <div class="field">
          <label id="idleDailyEndLabel" for="idleDailyEnd">매일 무인 종료</label>
          <input id="idleDailyEnd" type="time" value="07:00" step="60">
        </div>
        <div id="idleSpecialDayOptions" class="idle-fields" role="group" aria-label="주말·공휴일 무인시간 추가 옵션">
          <label class="idle-check"><input id="idleApplyWeekends" type="checkbox"> 주말 24시간 무인 처리</label>
          <label class="idle-check"><input id="idleApplyHolidays" type="checkbox"> 공휴일 24시간 무인 처리</label>
        </div>
      </div>
      <div id="idleManualFields" class="idle-fields" hidden>
        <div class="field">
          <label for="idleLastExit">마지막 실제 퇴실</label>
          <input id="idleLastExit" type="datetime-local" step="60">
        </div>
        <div class="field">
          <label for="idleFirstEntry">최초 실제 입실</label>
          <input id="idleFirstEntry" type="datetime-local" step="60">
        </div>
      </div>
      <div class="idle-actions">
        <button id="idleAnalyzeBtn" type="button" class="primary" onclick="analyzeIdle()" disabled>오탐 분석</button>
        <button type="button" class="ghost" onclick="openCameraHistory()">카메라 기록 확인 · LIVE</button>
        <button type="button" class="ghost" onclick="openCameraConfig()">카메라 연동 설정</button>
      </div>
    </div>
    <div id="idleCameraSpecialNotice" class="idle-camera-note" role="status" hidden></div>
    <div id="idleHint" class="idle-note" role="status">상단에서 리포트를 조회한 뒤 오탐 분석을 실행하세요.</div>

    <div id="idleResults" hidden>
      <div class="idle-views">
        <div class="idle-fields" role="group" aria-label="분석 결과 보기">
          <button id="idlePeriodView" type="button" class="ghost" aria-pressed="true" onclick="showIdleView('period')">기간 누적</button>
          <button id="idleDayView" type="button" class="ghost" aria-pressed="false" onclick="showIdleView('day')">일별 (Day)</button>
        </div>
        <div class="field" id="idleDayField" hidden>
          <label for="idleDay">기준일</label>
          <select id="idleDay" onchange="renderIdleResults()"></select>
        </div>
      </div>
      <div id="idleSummaryHead" class="idle-summary-head">
        <div id="idleSummaryScope" class="idle-section-title" aria-live="polite">요약 · ONLINE 기기 기준</div>
        <details id="idleSummaryPicker" class="multi-filter idle-summary-picker" hidden>
          <summary class="multi-filter-btn">요약 기기 선택 <span id="idleSummarySelectionCount"></span></summary>
          <div class="multi-filter-menu">
            <div class="multi-filter-actions">
              <button type="button" class="ghost" id="idleSummarySelectAll">전체 선택</button>
              <button type="button" class="ghost" id="idleSummaryClearSelection">선택 해제</button>
            </div>
            <div id="idleSummarySensorOptions"></div>
          </div>
        </details>
      </div>
      <div id="idleSummary" class="idle-summary"></div>

      <div id="idleDaysSection">
        <div class="idle-section-title">날짜별 결과 · ONLINE 분석 기기 기준 · 날짜를 누르면 일별 상세를 엽니다</div>
        <div style="overflow:auto">
          <table>
            <thead><tr><th>기준일</th><th>적용 시간</th><th>무인시간</th><th>오탐 Present</th><th>Not Present</th><th>오탐 Episode</th><th>오탐 Device</th><th>오탐율</th><th>미탐</th><th>판정</th></tr></thead>
            <tbody id="idleDayRows"></tbody>
          </table>
        </div>
      </div>

      <div id="idleDevicesSection">
        <div id="idleDeviceTitle" class="idle-section-title">Device별 결과</div>
        <div id="idlePreviousHint" class="idle-previous-note" role="status"></div>
        <div style="overflow:auto">
          <table>
            <thead><tr><th>Room</th><th>Device</th><th>오탐 Present</th><th>Not Present</th><th>오탐 Episode</th><th>오탐 구간</th><th>오탐율</th><th>최초 오탐</th><th>마지막 오탐</th><th>최대 유지시간</th><th>미탐</th><th>판정</th><th>이전 오탐 이력</th></tr></thead>
            <tbody id="idleDeviceRows"></tbody>
          </table>
        </div>
      </div>

      <dialog id="idleExplanationDialog" class="idle-explanation-dialog" aria-labelledby="idleExplanationTitle">
        <header>
          <h3 id="idleExplanationTitle"></h3>
          <form method="dialog"><button class="ghost" autofocus>닫기</button></form>
        </header>
        <p id="idleExplanationPeriod"></p>
        <div id="idleReviewStatus" class="idle-review-status" role="status"></div>
        <ol id="idleExplanationEvents"></ol>
      </dialog>

      <div id="idleEventsSection" class="idle-detail">
        <details id="idleDetailBox">
          <summary>오탐·미탐 및 지연 감지 상세 <span id="idleEventCount" class="pill">오탐 0건</span></summary>
          <div class="idle-event-table">
            <table>
              <thead><tr><th>기준일</th><th>Time</th><th>Device</th><th>Capability</th><th>Attribute</th><th>Value</th><th>판정</th><th>판정 근거</th></tr></thead>
              <tbody id="idleEventRows"></tbody>
            </table>
          </div>
        </details>
      </div>
      <div id="idleTrendSection" class="idle-detail" hidden>
        <details id="idleTrendBox">
          <summary>오탐 추이 데이터 <span id="idleTrendTotal" class="pill">오탐 0건</span></summary>
          <div class="idle-trend-controls">
            <div class="field">
              <label for="idleTrendDevice">기기</label>
              <select id="idleTrendDevice" onchange="renderIdleTrend()"><option value="">전체 기기</option></select>
            </div>
            <div class="field">
              <label for="idleTrendStatus">판정</label>
              <select id="idleTrendStatus" onchange="renderIdleTrend()">
                <option value="all">오탐 전체</option>
                <option value="auto">자동 오탐</option>
                <option value="confirmed">오탐 확정</option>
                <option value="excluded">오탐 제외</option>
              </select>
            </div>
          </div>
          <div class="idle-section-title">시간대별 발생 건수 · 막대를 누르면 해당 시간 사례만 표시</div>
          <div class="idle-trend-legend" aria-label="시간대별 판정 범례">
            <span><i class="idle-trend-swatch idle-hour-auto"></i>자동 오탐</span>
            <span><i class="idle-trend-swatch idle-hour-confirmed"></i>오탐 확정</span>
            <span><i class="idle-trend-swatch idle-hour-excluded"></i>오탐 제외</span>
          </div>
          <div class="idle-trend-chart-scroll">
            <div id="idleTrendHours" class="idle-trend-chart" role="group" aria-label="시간대별 오탐 발생 차트"></div>
            <div class="idle-hour-axis-label">시간 (HR)</div>
          </div>
          <div id="idleTrendSummaryTitle" class="idle-section-title">디바이스별 기준 · Day는 오탐 발생일 해당 디바이스의 하루 전체 재실 감지 · 기간 누적은 해당 디바이스의 테스트기간 전체 재실 감지</div>
          <div class="idle-trend-summary">
            <table>
              <thead><tr><th>시간대</th><th>오탐 건수<br><small>Day(해당 시간대) / 기간 누적</small></th><th>전체 재실 감지<br><small>Day 전체 / 기간 전체</small></th><th>오탐률<br><small>Day / 기간 누적</small></th><th>디바이스</th></tr></thead>
              <tbody id="idleTrendSummaryRows"></tbody>
            </table>
          </div>
          <div class="idle-trend-meta">
            <span id="idleTrendCaseCount" role="status">발생 사례 0건</span>
            <div class="idle-actions">
              <button type="button" class="ghost" onclick="selectIdleTrendHour('')">전체 시간 보기</button>
              <button type="button" class="ghost" onclick="exportIdleTrendCsv()">CSV 저장</button>
            </div>
          </div>
          <div class="idle-trend-cases">
            <table>
              <thead><tr><th>발생 시각</th><th>Device</th><th>Capability</th><th>Attribute</th><th>Value</th><th>판정</th><th>판정 근거</th></tr></thead>
              <tbody id="idleTrendRows"></tbody>
            </table>
          </div>
        </details>
      </div>
    </div>
  </section>

  <div class="fluct-box">
    <div class="fluct-head">
      <div>
        <div class="fluct-title">Sensor Fluctuation Dashboard</div>
        <div class="fluct-meta">선택 조회기간의 Raw History 기준 시간 변화</div>
      </div>
      <div class="fluct-tools">
        <select id="chartMetric" onchange="refreshFluctuationCharts()">
          <option value="illuminance">조도</option>
          <option value="temperature">온도</option>
          <option value="humidity">습도</option>
          <option value="presence">재실</option>
          <option value="absence">퇴실</option>
          <option value="presence_absence">재실/퇴실</option>
        </select>
        <select id="chartDevice" onchange="refreshFluctuationCharts()">
          <option value="">Device 선택</option>
        </select>
        <button type="button" class="ghost" onclick="refreshFluctuationCharts()">그래프 새로고침</button>
        <button id="chartResetZoom" type="button" class="ghost" onclick="resetChartZoom()" disabled>전체 보기</button>
      </div>
      <div class="fluct-meta chart-zoom-help">
        <span>그래프 위에서 휠 ↑ 확대 · 휠 ↓ 축소 · 확대 후 좌우로 드래그</span>
        <span>점은 Raw History 이벤트, 가로선은 상태 유지, 세로선은 재실↔퇴실 전환, 점선은 퇴실 상태입니다.</span>
        <span id="chartZoomRange" class="chart-zoom-range" hidden></span>
      </div>
    </div>
    <div class="fluct-grid">
      <section class="fluct-card">
        <h3>선택 Device Fluctuation</h3>
        <div id="chartSingleMeta" class="fluct-meta">리포트 조회 후 표시됩니다.</div>
        <div id="chartSingle" class="chart-wrap"><div class="fluct-empty">데이터 없음</div></div>
        <div id="chartSingleLegend" class="chart-legend"></div>
      </section>
      <section class="fluct-card">
        <h3>전체 Device Fluctuation 비교</h3>
        <div id="chartAllMeta" class="fluct-meta">같은 센싱 항목을 Device별로 비교합니다.</div>
        <div id="chartAll" class="chart-wrap"><div class="fluct-empty">데이터 없음</div></div>
        <div id="chartAllLegend" class="chart-legend"></div>
      </section>
    </div>
  </div>

  <section class="fluct-box" id="presenceTimeline" aria-labelledby="timelineTitle">
    <div class="fluct-head">
      <div>
        <div class="fluct-title" id="timelineTitle">재실 타임라인</div>
        <p class="timeline-status" id="timelineStatus" role="status">리포트 조회 후 표시됩니다.</p>
      </div>
      <div class="fluct-tools">
        <details class="multi-filter timeline-picker" id="timelineDevicePicker">
          <summary class="multi-filter-btn" id="timelineDeviceSummary" aria-label="타임라인 장치 선택" aria-disabled="true">장치 선택</summary>
          <div class="multi-filter-menu">
            <fieldset id="timelineDeviceOptions" aria-label="표시 및 측정할 장치" disabled>
              <label class="timeline-select-all"><input type="checkbox" id="timelineDeviceAll"> 전체 선택</label>
              <div id="timelineDeviceList"></div>
            </fieldset>
          </div>
        </details>
        <select id="timelineRange" aria-label="타임라인 표시 범위" disabled>
          <option value="0">전체 구간</option>
          <option value="5">최근 5분</option>
          <option value="15">최근 15분</option>
          <option value="60">최근 1시간</option>
        </select>
        <label class="timeline-delay-control">빨간 박스 기준
          <select id="timelineDelayThreshold"><option value="50">50초</option></select>
        </label>
        <button id="timelineReset" type="button" class="ghost" disabled>확대 해제</button>
        <button id="timelineLive" type="button" disabled>측정 시작</button>
        <button id="timelineLiveStop" type="button" class="ghost" disabled>측정 중지</button>
      </div>
    </div>
    <div class="timeline-content" id="timelineContent" hidden>
      <div class="timeline-key">
        <span>재실 감지 구간</span><span class="timeline-round-key">감지 회차</span><span class="timeline-open-key">해제 미확인</span>
        <span class="timeline-delay-key" id="timelineDelayKey">카메라 퇴실 후 재실 유지 50초 이상</span>
        <div id="timelineDelayHint" hidden></div>
        <div>휠로 확대·축소 · 확대 후 좌우 드래그로 이동 · Shift+드래그로 구간 확대</div>
      </div>
      <p class="fluct-empty" id="timelineEmpty" hidden>표시할 장치를 선택하세요.</p>
      <div class="timeline-scroll" id="timelineScroll">
        <canvas id="timelineCanvas" class="timeline-canvas" tabindex="0" aria-label="장치별 재실 타임라인. 방향키로 구간을 탐색할 수 있습니다."></canvas>
      </div>
      <p class="timeline-detail" id="timelineDetail" aria-live="polite"></p>
    </div>
  </section>

  <div class="tablebox raw-tablebox">
    <div class="table-title" style="display:flex;justify-content:space-between;gap:10px;align-items:center">
      <span>Device별 Raw History (CMD 동일 소스) <span id="rawCount" class="pill"></span></span>
      <div class="raw-tools">
        <select id="rawDeviceFilter" onchange="renderRawFiltered()">
          <option value="__ALL__">전체 Device</option>
        </select>
        <div id="rawMultiFilter" class="multi-filter">
          <button id="rawMultiFilterBtn" type="button" class="multi-filter-btn" onclick="toggleRawMultiFilter(event)">전체 Event</button>
          <div class="multi-filter-menu" onclick="event.stopPropagation()">
            <label><input type="checkbox" class="raw-type" value="illuminance" onchange="rawTypeChanged()"> 조도</label>
            <label><input type="checkbox" class="raw-type" value="temperature" onchange="rawTypeChanged()"> 온도</label>
            <label><input type="checkbox" class="raw-type" value="humidity" onchange="rawTypeChanged()"> 습도</label>
            <label><input type="checkbox" class="raw-type" value="presence" onchange="rawTypeChanged()"> 재실</label>
            <label><input type="checkbox" class="raw-type" value="absence" onchange="rawTypeChanged()"> 퇴실</label>
            <label><input type="checkbox" class="raw-type" value="other" onchange="rawTypeChanged()"> 기타 Event</label>
            <div class="multi-filter-actions">
              <button type="button" class="ghost" onclick="setRawTypes(['presence','absence'])">재실+퇴실</button>
              <button type="button" class="ghost" onclick="setRawTypes([])">전체</button>
            </div>
          </div>
        </div>
        <a class="btn ghost" href="/api/export_raw.csv" data-export="/api/export_raw.csv">Raw CSV</a>
      </div>
    </div>

    <div id="rawConsoleBox" class="raw-console-box">
      <div class="raw-console-head">
        <div>
          <div id="rawConsoleTitle" class="raw-console-title">Raw History</div>
          <div id="rawConsoleMeta" class="raw-console-meta">리포트 조회 후 표시됩니다.</div>
        </div>
      </div>
      <div class="raw-scroll">
        <table class="raw-console">
          <thead>
            <tr>
              <th>Time</th>
              <th>Component</th>
              <th>Capability</th>
              <th>Attribute</th>
              <th>Value</th>
              <th>집계</th>
            </tr>
          </thead>
          <tbody id="rawRows">
            <tr><td colspan="6" style="text-align:center;color:#aaa">Raw Data 없음</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
 </main>
</div>

<div id="extraModal" class="extra-modal" onclick="if(event.target===this)closeReportExtraEditor()">
  <div class="extra-panel">
    <div class="extra-head">
      <h2>Report HTML 추가자료 편집</h2>
      <button type="button" class="ghost" onclick="closeReportExtraEditor()">닫기</button>
    </div>
    <div class="extra-body">
      <div class="extra-row">
        <label style="display:flex;align-items:center;gap:7px;font-weight:700;color:#344054">
          <input id="extraEnabled" type="checkbox" style="width:auto"> Report HTML에 추가자료 포함
        </label>
        <label>제목</label>
        <input id="extraTitle" class="extra-title" type="text" value="추가 자료">
      </div>
      <div class="extra-help">
        아래 영역은 직접 수정할 수 있습니다. 표를 추가하거나 기존 HTML 파일을 불러와 다시 편집할 수 있으며,
        캡처 이미지는 여러 장 추가/삭제하고 캡션을 수정할 수 있습니다.
      </div>
      <div class="extra-editor-tools">
        <button type="button" class="ghost" onclick="insertExtraHeading()">소제목 추가</button>
        <button type="button" class="ghost" onclick="insertExtraTable()">표 추가</button>
        <button type="button" class="ghost" onclick="$('extraHtmlFile').click()">HTML 파일 불러오기</button>
        <button type="button" class="ghost" onclick="$('extraImageFile').click()">캡처/이미지 추가</button>
        <button type="button" class="ghost" onclick="clearExtraEditor()">내용 지우기</button>
        <input id="extraHtmlFile" type="file" accept=".html,.htm,text/html" style="display:none" onchange="loadExtraHtmlFile(this.files)">
        <input id="extraImageFile" type="file" accept="image/png,image/jpeg,image/webp,image/gif" multiple style="display:none" onchange="addExtraImages(this.files)">
      </div>
      <div id="extraEditor" class="extra-editor" contenteditable="true"></div>
      <div class="extra-help">첨부 이미지</div>
      <div id="extraImages" class="extra-images"></div>
    </div>
    <div class="extra-foot">
      <button type="button" class="ghost" onclick="closeReportExtraEditor()">취소</button>
      <button id="extraSaveBtn" type="button" class="primary" onclick="saveReportExtra()">저장</button>
    </div>
  </div>
</div>

<div id="cameraConfigModal" class="extra-modal" onclick="if(event.target===this)closeCameraConfig()">
  <div class="extra-panel camera-panel">
    <div class="extra-head">
      <h2>Room별 카메라 연동 설정</h2>
      <button type="button" class="ghost" onclick="closeCameraConfig()">닫기</button>
    </div>
    <div class="extra-body">
      <div id="cameraConfigRoom" class="extra-help">Room을 선택하세요.</div>
      <div id="cameraCurrentLink" class="extra-help" style="font-weight:700;color:#344054">현재 연동: 확인 중...</div>
      <div class="camera-config-grid">
        <div class="field" style="min-width:0"><label>기준 카메라 Device</label><select id="cameraDeviceSelect"><option value="">카메라 선택</option></select></div>
        <div class="field" style="min-width:0"><label>감지 Event 기준</label>
          <select id="cameraEventMode">
            <option value="auto">자동 (장치 이벤트 기준)</option>
            <option value="person">Person / Human</option>
            <option value="presence">Presence / Occupancy</option>
            <option value="motion">Motion active</option>
          </select>
        </div>
        <div class="field" style="min-width:0"><label>최소 무활동 (분)</label><input id="cameraMinGap" type="number" min="30" max="720" step="30" value="120"></div>
      </div>
      <fieldset style="margin:12px 0;border:1px solid var(--line);border-radius:10px">
        <legend>보조 카메라 · 복수 선택</legend>
        <div id="cameraAux" style="display:flex;gap:12px;flex-wrap:wrap"></div>
        <div class="extra-help">자동 또는 Person 기준으로 같은 공간을 비추는 카메라를 선택하세요.</div>
      </fieldset>
      <fieldset id="cameraRules" style="margin:12px 0;border:1px solid var(--line);border-radius:10px">
        <legend>교차 검증 방식</legend>
        <label><input type="radio" name="cameraRule" value="any"> 하나라도 사람 감지 시 재실</label>
        <label><input type="radio" name="cameraRule" value="primary" checked> 기준 카메라 우선 (기본)</label>
        <label><input type="radio" name="cameraRule" value="all"> 전체 카메라 일치 시 재실</label>
        <div class="extra-help" id="cameraRuleHint" aria-live="polite"></div>
      </fieldset>
      <fieldset style="margin:12px 0;border:1px solid var(--line);border-radius:10px">
        <legend>10초 이벤트 영상 자동 녹화 (방식 2)</legend>
        <label style="display:flex;align-items:center;gap:6px;margin-bottom:8px"><input id="cameraAutoRecord" type="checkbox" style="width:auto;height:auto" checked> 사람 입실(person) · 퇴실(personDisappear) 감지 시 10초 자동 녹화</label>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <label for="cameraClipRetention">영상 보관 기간</label>
          <select id="cameraClipRetention" style="width:auto">
            <option value="30">30일</option>
            <option value="90" selected>90일 (기본)</option>
            <option value="365">365일</option>
            <option value="0">무제한</option>
          </select>
        </div>
        <div class="extra-help">Raw CSV\카메라 영상\YYYY-MM-DD\ 폴더와 카메라 영상 DB(camera_clips.sqlite3)에 저장되며, 카메라 기록 확인 표에서 바로 재생할 수 있습니다.</div>
      </fieldset>
      <div class="camera-tolerance-grid">
        <div class="field" style="min-width:0">
          <label for="cameraEntryBefore">카메라 입실 전 허용 오차 (초)</label>
          <input id="cameraEntryBefore" type="number" min="0" max="600" step="1" value="120" required aria-describedby="cameraCrosscheckHelp">
        </div>
        <div class="field" style="min-width:0">
          <label for="cameraEntryAfter">카메라 입실 후 허용 오차 (초)</label>
          <input id="cameraEntryAfter" type="number" min="0" max="600" step="1" value="120" required aria-describedby="cameraCrosscheckHelp">
        </div>
      </div>
      <div class="camera-tolerance-grid">
        <div class="field" style="min-width:0">
          <label for="cameraExitBefore">카메라 퇴실 전 허용 오차 (초)</label>
          <input id="cameraExitBefore" type="number" min="0" max="600" step="1" value="120" required aria-describedby="cameraExitHelp">
        </div>
        <div class="field" style="min-width:0">
          <label for="cameraExitAfter">카메라 퇴실 후 허용 오차 (초)</label>
          <input id="cameraExitAfter" type="number" min="0" max="600" step="1" value="120" required aria-describedby="cameraExitHelp">
        </div>
      </div>
      <div id="cameraCrosscheckHelp" class="extra-help">카메라와 센서의 리포트 시각 차이를 입실·퇴실 전후 각각 0~600초(0~10분)까지 허용합니다. 기본값은 각각 120초(2분)입니다. 입실 전 120초는 카메라 입실보다 센서가 최대 2분 먼저 재실을 보고할 수 있다는 뜻입니다.</div>
      <div id="cameraExitHelp" class="extra-help">퇴실 허용 오차는 카메라 퇴실 리포트 시각을 기준으로 적용합니다. 허용 범위 안의 센서 재실 리포트는 퇴실 전환으로, 센서 퇴실 리포트는 퇴실 정탐으로 집계합니다. 매일 같은 시간대와 퇴실·입실 직접 입력에서는 카메라 재실·퇴실 기록도 함께 확인합니다.</div>
      <div class="extra-help">카메라 입실 전후 허용 범위가 조회기간 안에 들어오고 재실 감지가 없으면 센서별로 미탐 1건을 집계합니다.</div>
      <div class="extra-help">
        자동 분석은 기준 야간시간과 가장 크게 겹치는 Camera 퇴실→입실 구간을 찾습니다.\n        cameraEvent personDisappear를 마지막 실제 퇴실, 다음 person을 최초 실제 입실로 사용하며 motion inactive/active는 보조 검증합니다.
        카메라의 재실·퇴실 건수는 사람 감지(person)와 해제(personDisappear) 기록으로 집계합니다.
      </div>
    </div>
    <div class="extra-foot">
      <button id="cameraUnlinkBtn" type="button" class="ghost" onclick="unlinkCameraConfig()" disabled>카메라 연동 해제</button>
      <button type="button" class="ghost" onclick="closeCameraConfig()">취소</button>
      <button id="cameraConfigSaveBtn" type="button" class="primary" onclick="saveCameraConfig()">연동 저장</button>
    </div>
  </div>
</div>

<div id="cameraHistoryModal">
  <section id="cameraRecordsWindow" class="extra-panel cam-window" aria-label="카메라 기록">
    <div class="extra-head">
      <h2>카메라 기록 확인</h2>
      <button class="ghost" onclick="showCameraWindow('cameraLiveWindow')">라이브 뷰</button>
      <button class="ghost" onclick="arrangeCameras(true)">위치 초기화</button>
      <button class="ghost" onclick="hideCameraWindow('cameraRecordsWindow')">닫기</button>
    </div>
    <div class="extra-body">
      <div id="cameraHistoryMeta" class="extra-help">조회 중...</div>
      <div id="clipPlayerBox" hidden style="margin:8px 0;padding:10px;border:1px solid var(--line);border-radius:10px;background:#0f172a;color:#f8fafc">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px">
          <span id="clipPlayerTitle" style="font-size:13px;font-weight:600"></span>
          <div style="display:flex;gap:6px">
            <a id="clipPlayerDownload" class="ghost" style="color:#f8fafc;border-color:#475569;text-decoration:none;padding:4px 8px;border-radius:6px;font-size:12px" download>다운로드</a>
            <button type="button" class="ghost" style="color:#f8fafc;border-color:#475569;padding:4px 8px;font-size:12px" onclick="closeClipPlayer()">닫기</button>
          </div>
        </div>
        <video id="clipPlayerVideo" controls autoplay playsinline style="width:100%;max-height:280px;border-radius:8px;background:#000"></video>
      </div>
      <div class="camera-history-scroll">
        <table>
          <thead><tr><th>Time</th><th>카메라</th><th>판정 Event</th><th>Capability</th><th>Attribute</th><th>Value</th><th>영상</th><th>시간 적용</th></tr></thead>
          <tbody id="cameraHistoryRows"><tr><td colspan="8" style="text-align:center">데이터 없음</td></tr></tbody>
        </table>
      </div>
      <div class="extra-help">퇴실 또는 입실 적용을 누르면 무인시간 오탐 분석의 직접 입력에 반영합니다.</div>
    </div>
  </section>
  <section id="cameraLiveWindow" class="extra-panel cam-window" aria-label="라이브 뷰">
    <div class="extra-head">
      <h2>라이브 뷰</h2>
      <button class="ghost" onclick="showCameraWindow('cameraRecordsWindow')">기록 확인</button>
      <button class="ghost" onclick="hideCameraWindow('cameraLiveWindow')">닫기</button>
    </div>
    <div class="extra-body">
      <div class="cam-toolbar">
        <select id="liveCamera" aria-label="라이브 카메라" onchange="onLiveCameraChange()"></select>
        <button id="liveStart" class="primary" onclick="startCameraLive()" disabled>▶ 라이브 보기</button>
        <button id="liveRecord" class="ghost" onclick="recordLiveClip()" disabled>● 10초 녹화</button>
        <button id="liveStop" class="ghost" onclick="stopCameraLive()" disabled>중지</button>
      </div>
      <div class="cam-screen">
        <span id="livePlaceholder">라이브 대기 중</span>
        <video id="liveVideo" hidden muted autoplay playsinline controls></video>
      </div>
      <span id="liveState" role="status"></span>
      <details id="liveNetwork">
        <summary>연결 진단 및 설정</summary>
        <div id="liveDiagnostic" aria-live="polite">재생 시 연결 단계가 표시됩니다.</div>
        <fieldset id="liveNetworkOptions">
          <label>연결 방식
            <select id="liveRoute">
              <option value="direct">직접 연결 · 기본</option>
              <option id="t1StunOption" value="stun" disabled>T1 외부 STUN 사용</option>
            </select>
          </label>
          <span id="stunNotice" hidden>재생 시 stun.st-av.net으로 네트워크 주소 정보가 전달됩니다. 사내 정책이 허용하는 경우에만 선택하세요.</span>
        </fieldset>
      </details>
      <fieldset id="camControls" disabled>
        <div class="cam-pad-row">
          <div class="cam-pad">
            <i></i><button data-move="up" aria-label="위로">▲</button><i></i>
            <button data-move="left" aria-label="왼쪽">◀</button><span></span><button data-move="right" aria-label="오른쪽">▶</button>
            <i></i><button data-move="down" aria-label="아래로">▼</button><i></i>
          </div>
          <div class="cam-preset">
            <button data-move="home">원위치</button>
            <button id="camAdd" onclick="addCameraPreset()">프리셋 추가</button>
            <select id="camPresets" hidden aria-label="저장한 위치로 이동"></select>
          </div>
        </div>
        <label class="cam-tracking">사람 추적<input type="checkbox" role="switch" id="camTracking"></label>
      </fieldset>
      <span id="camCommandState" role="status"></span>
    </div>
  </section>
</div>

<dialog id="accessDialog" style="width:min(630px,92vw);border:1px solid #cbd5e1;border-radius:14px;padding:22px">
  <button class="ghost" style="float:right" onclick="$('accessDialog').close()">닫기</button>
  <h3 id="accessTitle">사용자·기기 관리</h3>
  <button class="ghost" onclick="userAdmin('users')">연결 상태 새로고침</button>
  <div id="accessAdmin" hidden>
    <h3>사용자 ID와 CLI 연결</h3>
    <p>추가 계정은 한 사람씩 전용으로 사용하세요. 계정 수 제한 없이 새 계정을 추가할 수 있습니다. 처음 연결한 뒤 해당 계정 화면에서 장소와 장치를 확인하고 승인하세요.</p>
    <p><select id="userSlot" onchange="userAdmin('users')"><option value="2">계정 2</option><option value="3">계정 3</option><option value="0">+ 새 계정 추가</option></select>
    <input id="userId" placeholder="사용자 ID (2~32자)" maxlength="32">
    <button class="primary" id="createUser" onclick="userAdmin('create')">ID 등록</button></p>
    <div id="userControls" hidden>
      <p id="userState"></p>
      <button class="primary" id="issueUser" onclick="userAdmin('ticket')">로그인 코드 발급</button>
      <button class="ghost" id="connectUser" onclick="userAdmin('connect')">Samsung 계정 연결</button>
      <button class="ghost" id="confirmUser" onclick="userAdmin('verify')">CLI 계정 확인 및 승인</button>
      <button class="ghost" id="toggleUser"></button>
      <p id="issuedCode" style="color:#1246ac;font-weight:bold;word-break:break-all"></p>
      <p id="inviteRow" hidden style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <code id="inviteUrl" style="font-size:12px;word-break:break-all;background:#f1f5f9;padding:4px 8px;border-radius:6px"></code>
        <button class="secondary ghost" id="copyInviteBtn" type="button">초대 링크 복사</button>
      </p>
      <details><summary>기본 계정에서 공유할 센서</summary>
      <p>선택한 센서의 보관 이력과 CSV를 이 사용자에게 공유합니다. 체크를 해제하고 저장하면 공유가 중단됩니다.</p>
      <div id="shareOptions" style="max-height:220px;overflow:auto;display:grid;gap:6px"></div>
      <button class="primary" onclick="userAdmin('share')">공유 설정 저장</button></details>
    </div>
    <p id="userFeedback" role="status"></p>
    <details><summary>최근 접속 및 권한 변경 이력</summary>
    <div id="userLogs" style="max-height:220px;overflow:auto"></div></details>
    <h3>관리자 본인 기기</h3>
    <p>로그인 화면의 ‘관리자 본인 기기 등록’에서 받은 코드를 입력하세요. 사용자에게는 위에서 발급한 로그인 코드만 전달하세요.</p>
    <p><input id="accessCode" inputmode="numeric" maxlength="8" placeholder="8자리 코드" autocomplete="off">
    <input id="accessName" maxlength="48" placeholder="기기 이름 (예: 작업 PC)"></p>
    <p><button class="primary" onclick="manageDevice('approve')">등록</button></p>
    <div id="accessList"></div>
  </div>
  <p id="accessMessage" role="status"></p>
</dialog>
<script>
const $=id=>document.getElementById(id);let inventory=null, selectedRoomId="", rawData=[], rawRequestSeq=0, reportUiSeq=0, autoReportTimer=null;
async function userAdmin(action){
  const requestedSlot=Number($("userSlot").value);
  const uid=$("userId").value.trim();
  if(action==="verify"&&!confirm("계정 "+requestedSlot+"의 장소와 센서가 "+uid+" 본인 것인지 확인했나요?"))return;
  if(action==="disable"&&!confirm("해당 사용자의 활성 세션을 모두 종료하고 사용을 중지할까요?"))return;
  $("userFeedback").textContent="";
  $("issuedCode").textContent="";
  $("inviteRow").hidden=true;
  $("inviteUrl").textContent="";
  try{
    const sensors=[...$("shareOptions").querySelectorAll("input:checked")].map(i=>i.value);
    const data=await postJSON("/api/device/manage",{action,slot:requestedSlot,uid,sensors});
    if(Number($("userSlot").value)!==requestedSlot)return;
    const slot=typeof data.slot==="number"?data.slot:requestedSlot;
    const bySlot=new Map(data.users.map(u=>[u.slot,u]));
    const slots=Array.isArray(data.slots)&&data.slots.length?data.slots:[...new Set([2,3,...bySlot.keys()])].sort((a,b)=>a-b);
    const sel=$("userSlot");
    sel.replaceChildren();
    for(const n of slots){
      const opt=document.createElement("option"),u=bySlot.get(n);
      opt.value=String(n);
      opt.textContent=u?`계정 ${n} (${u.uid})`:`계정 ${n}`;
      sel.append(opt);
    }
    const addOpt=document.createElement("option");
    addOpt.value="0";
    addOpt.textContent="+ 새 계정 추가";
    sel.append(addOpt);
    sel.value=String(slot===0||slots.includes(slot)?slot:slots[0]);
    const user=bySlot.get(Number(sel.value));
    $("userId").value=user?.uid||"";
    $("userId").disabled=!!user;
    $("createUser").hidden=!!user;
    $("userControls").hidden=!user;
    if(user){
      $("userState").textContent=[user.enabled?"사용 중":"사용 중지",
        user.connected?"CLI 연결됨":user.connecting?"CLI 연결 진행 중 (서버 PC Samsung 창 확인)":"CLI 연결 대기",
        user.verified?"승인 완료":"첫 연결 후 승인 필요"].join(" · ");
      $("issueUser").disabled=!user.enabled;
      $("connectUser").disabled=!user.enabled||user.connected||user.connecting;
      $("confirmUser").disabled=!user.connected||!!user.verified;
      $("toggleUser").textContent=user.enabled?"사용 중지":"다시 활성화";
      $("toggleUser").onclick=()=>userAdmin(user.enabled?"disable":"enable");
      if(data.code)$("issuedCode").textContent=user.uid+" · "+data.code+" (일회용, 10분간 유효)";
      if(data.inviteUrl){
        $("inviteUrl").textContent=data.inviteUrl;
        $("inviteRow").hidden=false;
        $("copyInviteBtn").onclick=async()=>{
          try{await navigator.clipboard.writeText(data.inviteUrl);}
          catch(_){
            const ta=document.createElement("textarea");ta.value=data.inviteUrl;
            document.body.append(ta);ta.select();document.execCommand("copy");ta.remove();
          }
          $("userFeedback").textContent="초대 링크를 복사했습니다. 메신저로 전달하세요.";
        };
      }
      if(user.connecting&&$("accessDialog").open){
        clearTimeout(window._userAdminTimer);
        window._userAdminTimer=setTimeout(()=>{if($("accessDialog").open)userAdmin("users");},4000);
      }
      $("shareOptions").replaceChildren();
      for(const sensor of data.sensors){
        const line=document.createElement("label"),box=document.createElement("input");
        box.type="checkbox";box.value=sensor.id;box.checked=user.grants.includes(sensor.id);
        line.append(box,document.createTextNode(" "+sensor.label));$("shareOptions").append(line);
      }
      if(!data.sensors.length)$("shareOptions").textContent="기본 계정의 센서를 먼저 연결하세요.";
    }
    $("userLogs").replaceChildren();
    for(const item of data.logs){
      const line=document.createElement("p");
      line.textContent=[item.at,item.uid,item.event,item.address].join(" · ");$("userLogs").append(line);
    }
    if(action!=="users")$("userFeedback").textContent=action==="create"?`계정 ${slot}에 등록했습니다.`:
      action==="connect"?"서버 PC에서 Samsung 로그인 창이 열립니다. 본인 계정으로 인증하면 자동 승인됩니다.":"적용했습니다.";
  }catch(e){$("userFeedback").textContent=e.message}
}
async function signOutBrowser(){
  const res=await fetch("/api"+"/user",{method:"POST",headers:{"Content-Type":"application/json","X-Presence-Action":"user"},body:JSON.stringify({action:"logout"})});
  if(res.ok)location.replace("/");else msg("로그아웃 실패. 다시 시도하세요.","warn");
}
async function openDeviceAccess(){
  if(lanView)return;
  $("accessMessage").textContent="";
  $("accessDialog").showModal();
  $("accessAdmin").hidden=false;
  await Promise.all([userAdmin("users"),manageDevice("list")]);
}
async function manageDevice(action,id){
  if(action==="revoke"&&!confirm("이 브라우저의 등록을 해제할까요?"))return;
  try{
    const result=await postJSON("/api/device/manage",{action,id,code:$("accessCode").value,
      name:$("accessName").value});
    $("accessList").replaceChildren();
    for(const item of result.devices){
      const row=document.createElement("p"),remove=document.createElement("button");
      row.textContent=item.name+" · "+item.approved+" ";
      remove.textContent="해제";
      remove.className="ghost";
      remove.onclick=()=>manageDevice("revoke",item.id);
      row.append(remove);
      $("accessList").append(row);
    }
    $("accessCode").value=$("accessName").value="";
    $("accessMessage").textContent=action==="list"?"":action==="approve"?"기기를 등록했습니다.":"등록을 해제했습니다.";
  }catch(e){$("accessMessage").textContent=e.message;}
}
const DEFAULT_DEVICE_LIMIT=2000;
const DASHBOARD_VIEW_KEY="smartthings_sensor_dashboard_view_v166";
const DEVICE_LIMIT_DEFAULT_MIGRATION_KEY="smartthings_sensor_dashboard_limit_default_v2000";

function saveDashboardView(){
  try{
    const start=$("start")?.value||"";
    const limit=$("limit")?.value||"";
    const matchingReport=idleReportIsSelected()&&lastReportResult.requestedStartDate===start&&
      lastReportResult.limitPerDevice===Number(limit||DEFAULT_DEVICE_LIMIT);
    const state={
      locationId:$("location")?.value||"",
      roomId:selectedRoomId||"",
      start,
      limit,
      reportJobId:matchingReport?lastReportResult.jobId||"":"",
      idleLastExit:$("idleLastExit")?.value||"",
      idleFirstEntry:$("idleFirstEntry")?.value||"",
      idleMode:$("idleMode").value,
      idleRangeMode:$("idleRangeMode").value,
      idleRangeStart:$("idleRangeStart").value,
      idleRangeEnd:$("idleRangeEnd").value,
      idleDailyStart:$("idleDailyStart").value,
      idleDailyEnd:$("idleDailyEnd").value,
      idleApplyWeekends:$("idleApplyWeekends").checked,
      idleApplyHolidays:$("idleApplyHolidays").checked,
      idleView
    };
    localStorage.setItem(DASHBOARD_VIEW_KEY,JSON.stringify(state));
  }catch(e){}
}

function loadDashboardView(){
  try{
    const raw=localStorage.getItem(DASHBOARD_VIEW_KEY);
    const saved=raw?JSON.parse(raw):null;
    if(saved&&!localStorage.getItem(DEVICE_LIMIT_DEFAULT_MIGRATION_KEY)){
      try{
        if(Number(saved.limit)===1000){
          saved.limit=String(DEFAULT_DEVICE_LIMIT);
          localStorage.setItem(DASHBOARD_VIEW_KEY,JSON.stringify(saved));
        }
        localStorage.setItem(DEVICE_LIMIT_DEFAULT_MIGRATION_KEY,"1");
      }catch(e){console.warn("기본 Device 상한 설정을 저장하지 못했습니다.",e);}
    }
    return saved;
  }catch(e){
    return null;
  }
}

function isBrowserReload(){
  try{
    const nav=performance.getEntriesByType("navigation");
    if(nav&&nav.length)return nav[0].type==="reload";
    return performance.navigation&&performance.navigation.type===1;
  }catch(e){
    return false;
  }
}

function esc(s){return String(s??"").replace(/[&<>"']/g,m=>({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[m]))}
function localDT(d){const x=new Date(d.getTime()-d.getTimezoneOffset()*60000);return x.toISOString().slice(0,16)}
function updateTestPeriod(){
  const out=$("testPeriodText");
  if(!out)return;
  const sv=$("start")?.value||"";
  const ev=$("end")?.value||"";
  if(!sv||!ev){
    out.textContent="테스트기간 -";
    return;
  }
  const s=new Date(sv);
  const e=new Date(ev);
  const ms=e.getTime()-s.getTime();
  if(!Number.isFinite(ms)||ms<=0){
    out.textContent="테스트기간 -";
    return;
  }
  const days=ms/86400000;
  out.textContent=`테스트기간 ${days.toFixed(1)}일`;
}
function setRange(back){
  const e=new Date();
  e.setSeconds(0,0);
  const s=new Date(e);
  s.setDate(e.getDate()-back);
  if(back===0){s.setHours(0,0,0,0)}
  $("start").value=localDT(s);
  $("end").value=localDT(e);
  updateTestPeriod();
  updateDeviceLimitUsage(null);
}
setRange(0);
function msg(t,type="info"){$("message").innerHTML=t?`<div class="msg ${type}">${esc(t)}</div>`:""}function busy(x){$("serverLatest").disabled=x;$("connect").disabled=x;$("autoLogin").disabled=x;$("logoutBtn").disabled=x;$("run").disabled=x}
async function getJSON(url,signal){let r;try{r=await fetch(url,{cache:"no-store",signal})}catch(e){throw new Error("Python 서버 연결이 끊겼습니다.")}if(lanView&&(r.status===401||(sharedOnly&&r.status===403)))window.location.replace("/");
let j={};try{j=await r.json()}catch(e){throw new Error("서버 응답 해석 실패")}if(!r.ok)throw new Error(j.error||`HTTP ${r.status}`);return j}
async function status(){
  try{
    const s=await getJSON("/api/status");
    if(s.lan){
      $("status").textContent=(s.deviceRole==="owner"?"내 기기":"일반 사용자")+" · "+(s.deviceName||"사내망")+" · V"+s.appVersion+" · "+s.archiveStatus;
      if(lanUser&&!sharedOnly)$("sharedBtn").style.display=s.hasShared?"inline-flex":"none";
      return;
    }
    if(s.manageDevices)$("deviceAccessBtn").style.display="inline-flex";
    for(const slot of [s,...(s.additionalAccounts||[])]){
      const badge=$("accountStatus"+slot.account);
      if(badge)badge.textContent=slot.archiveStatus;
    }
    const pendingDates=Array.isArray(s.rawCsvPendingSyncDates)?s.rawCsvPendingSyncDates:[];
    const rawCsvLabel=s.rawCsvLastStorage==="fallback"
      ? `Raw CSV 로컬 임시 저장 · NAS 동기화 대기 ${pendingDates.length}일`
      : s.rawCsvLastStorage==="network"
        ? "Raw CSV 네트워크 저장"
        : s.rawCsvNetworkConfigured
          ? "Raw CSV 네트워크 경로 설정"
          : "Raw CSV 로컬 저장";
    const rawCsvTitle=s.rawCsvLastStorage==="fallback"
      ? `${s.rawCsvFallbackPath}\nNAS 동기화 대기 날짜: ${pendingDates.join(", ")}`
      : s.rawCsvPath;
    const rawCsvPill=s.demo?"":`<span class="pill" title="${esc(rawCsvTitle)}">${rawCsvLabel} · ${esc(s.archiveStatus)}</span>`;
    $("status").innerHTML=`<span id="serverPill" class="pill good">서버 연결</span><span class="pill">앱 V${esc(s.appVersion)}</span><span class="pill">CLI ${esc(s.cliVersion||"-")}</span><span class="pill">${esc(s.cliPath||"-")}</span><span class="pill">${s.inventoryLoaded?"장소/장치 로드됨":"목록 미로드"}</span>${rawCsvPill}`;
    if(s.inventoryLoaded&&!inventory&&!$("autoLogin").disabled){
      await applyInventory(await getJSON("/api/inventory/current"),"서버 목록 복원");
    }
  }catch(e){
    const old=$("status").innerHTML;
    if(old){
      $("status").innerHTML=old.replace('id="serverPill" class="pill good">서버 연결','id="serverPill" class="pill">서버 확인중');
    }
  }
}
function scheduleAutoReport(){
  ++reportUiSeq;
  if(autoReportTimer) clearTimeout(autoReportTimer);
  autoReportTimer=setTimeout(()=>{
    autoReportTimer=null;
    startReport();
  },250);
}

function locationChanged(autoReport=false){
  if(!inventory)return;

  const lid=$("location").value;
  const rooms=inventory.rooms.filter(r=>r.locationId===lid);
  const box=$("roomList");
  box.innerHTML="";

  rooms.forEach((r,i)=>{
    const b=document.createElement("button");
    b.type="button";
    b.className="room-btn"+(i===0?" active":"");
    b.dataset.id=r.roomId;
    b.innerHTML=`${esc(r.name)} <span class="room-count">${r.deviceCount}</span>`;
    b.onclick=()=>selectRoom(r.roomId,b,r.name,true);
    box.appendChild(b);
  });

  if(rooms.length){
    selectedRoomId=rooms[0].roomId;
    $("pageTitle").textContent=rooms[0].name;
    $("pageSub").textContent=$("location").selectedOptions[0].text+" · 센서 리포트";

    // Only a real user Location change triggers an immediate report.
    // Initial login inventory loading calls locationChanged(false).
    if(autoReport){
      saveDashboardView();
      scheduleAutoReport();
    }
  }else{
    selectedRoomId="";
    $("pageTitle").textContent="Room 없음";
    $("pageSub").textContent="선택한 장소에 Room이 없습니다.";
  }
  updateDeviceLimitUsage(lastReportResult);
  void refreshIdleSpecialDayCameraState();
  if(!idleReportIsSelected()){
    resetIdleAnalysisForReport(null);
    void loadPresenceTimeline(null);
  }
}

function selectRoom(id,btn,name,autoReport=true){
  if(selectedRoomId!==id&&$("cameraHistoryModal").style.display==="block")closeCameraHistory();
  selectedRoomId=id;
  void refreshIdleSpecialDayCameraState();
  if(!idleReportIsSelected()){
    resetIdleAnalysisForReport(null);
    void loadPresenceTimeline(null);
  }
  document.querySelectorAll(".room-btn").forEach(x=>x.classList.remove("active"));
  btn.classList.add("active");
  $("pageTitle").textContent=name;
  $("pageSub").textContent=$("location").selectedOptions[0].text+" · 센서 리포트";
  updateDeviceLimitUsage(lastReportResult);

  if(autoReport){
    saveDashboardView();
    scheduleAutoReport();
  }
}
async function applyInventory(newInventory, loginLabel){
  inventory=newInventory;

  const loc=$("location");
  loc.innerHTML="";
  inventory.locations.forEach(x=>{
    const o=document.createElement("option");
    o.value=x.locationId;
    o.textContent=`${x.name} · Room ${x.roomCount} · 장치 ${x.deviceCount}`;
    loc.appendChild(o);
  });
  loc.disabled=!inventory.locations.length;

  locationChanged(false);
  msg(`${loginLabel} 완료 · 장소 ${inventory.locations.length}개 / Room ${inventory.rooms.length}개 / 장치 ${inventory.devices.length}개 자동 로드 완료`,"info");
  await status();
}

async function connect(){
  busy(true);
  msg("Samsung Account 로그인을 시작합니다. 브라우저 인증을 완료하세요.","info");

  try{
    // Fresh login: CLI session is cleared, then SmartThings CLI starts Samsung Account OAuth.
    const newInventory=await getJSON("/api/connect?auth=fresh");
    await applyInventory(newInventory,"Samsung Account 로그인");
  }catch(e){
    msg("Samsung Account 로그인/연결 실패: "+e.message,"err");
  }finally{
    busy(false);
  }
}

async function loadServerReport(){
  if(!lanView)return;
  clearTimeout(autoReportTimer);
  const seq=++reportUiSeq;
  const fields=()=>["location","start","end","limit"].map(id=>$(id).value).join("|");
  const initial=fields();
  busy(true);
  try{
    const {result:r,jobId}=await getJSON("/api/report/server-latest");
    if(seq!==reportUiSeq||fields()!==initial)return;
    if(!r){
      msg("서버 PC에 완료된 리포트가 없습니다. Room을 선택해 조회하세요.","info");
      return;
    }
    const room=inventory?.rooms.find(x=>x.locationId===r.selectedLocationId&&x.roomId===r.selectedRoomId);
    if(!room||!inventory.locations.some(x=>x.locationId===r.selectedLocationId)){
      msg("서버 목록 새로고침 후 다시 불러오세요.","warn");
      return;
    }
    $("location").value=r.selectedLocationId;
    $("start").value=r.requestedStartDate;
    $("end").value=r.requestedEndDate;
    $("limit").value=r.limitPerDevice;
    updateTestPeriod();
    locationChanged(false);
    const button=[...document.querySelectorAll(".room-btn")].find(b=>b.dataset.id===room.roomId);
    selectRoom(room.roomId,button,room.name,false);
    $("progressBox").style.display="none";
    render({...r,jobId,serverCopy:true});
    saveDashboardView();
    const note="서버 PC의 최근 완료 리포트 · 생성 "+r.generatedAt+" · 최신 데이터는 리포트 조회를 누르세요.";
    msg(r.warning?note+" · "+r.warning:note,r.warning?"warn":"info");
  }catch(e){
    if(seq===reportUiSeq)msg("서버 화면을 불러오지 못했습니다. "+e.message,"warn");
  }finally{
    if(seq===reportUiSeq)busy(false);
  }
}

async function restoreLanSavedView(){
  const saved=loadDashboardView();
  if(!saved||!inventory)return false;
  const loc=$("location");
  if(!saved.locationId||![...loc.options].some(o=>o.value===saved.locationId))return false;
  if(saved.start&&/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(saved.start))$("start").value=saved.start;
  if(saved.limit&&/^\d+$/.test(String(saved.limit))){
    $("limit").value=String(Math.max(100,Math.min(5000,Number(saved.limit))));
  }
  const refreshedNow=new Date();
  refreshedNow.setSeconds(0,0);
  $("end").value=localDT(refreshedNow);
  if($("start").value){
    const spanMs=new Date($("end").value)-new Date($("start").value);
    if(isNaN(spanMs)||spanMs<=0||spanMs>31*86400000)setRange(0);
  }
  updateTestPeriod();
  loc.value=saved.locationId;
  locationChanged(false);
  if(saved.roomId){
    const roomBtn=[...document.querySelectorAll(".room-btn")].find(b=>b.dataset.id===saved.roomId);
    const roomObj=(inventory.rooms||[]).find(r=>r.roomId===saved.roomId&&r.locationId===saved.locationId);
    if(roomBtn&&roomObj){
      selectRoom(saved.roomId,roomBtn,roomObj.name,false);
    }else if(saved.roomId==="__ALL__"){
      const allBtn=document.querySelector('.room-btn[data-id="__ALL__"]');
      if(allBtn)selectRoom("__ALL__",allBtn,"전체 Room",false);
    }
  }
  const seq=reportUiSeq;
  if(saved.reportJobId&&selectedRoomId===saved.roomId&&loc.value===saved.locationId){
    const query=new URLSearchParams({id:saved.reportJobId});
    const cached=await getJSON("/api/report/job?"+query).catch(()=>null);
    if(seq!==reportUiSeq||selectedRoomId!==saved.roomId||loc.value!==saved.locationId)return true;
    const report=cached?.result;
    if(cached?.status==="done"&&cached.snapshotAvailable&&report?.selectedRoomId===selectedRoomId&&
        report?.selectedLocationId===loc.value&&report.requestedStartDate===$("start").value&&
        report.limitPerDevice===Number($("limit").value||DEFAULT_DEVICE_LIMIT)&&report.requestedEndDate<=$("end").value){
      render({...report,jobId:saved.reportJobId,cameraPreparation:cached.cameraPreparation});
      saveDashboardView();
      if(report.requestedEndDate===$("end").value){
        const summary="조회 완료 · 이전에 조회한 화면을 복원했습니다.";
        msg(report.warning?`${summary} · ${report.warning}`:summary,report.warning?"warn":"info");
        return true;
      }
    }
  }
  startReport();
  return true;
}

async function autoLoginConnect(manual=false){
  busy(true);
  if(lanView){
    try{
      await applyInventory(await getJSON("/api/inventory/current"),"서버 목록 연결");
      if(!autoReportTimer){
        const restored=!manual&&await restoreLanSavedView();
        if(!restored&&!sharedOnly)await loadServerReport();
        if(!restored&&sharedOnly)msg("공유 센서 · Room을 선택하거나 리포트 조회를 누르세요. 저장된 이력만 표시합니다.","info");
      }
    }catch(e){msg(e.message,"warn");}
    finally{busy(false);}
    return;
  }
  msg("기존 SmartThings CLI 인증 세션으로 자동 연결합니다.","info");

  try{
    // Reuse the already-authorized CLI session; no forced logout/auth flow.
    const newInventory=await getJSON("/api/connect?auth=session");
    await applyInventory(newInventory,"자동로그인");
  }catch(e){
    msg("자동로그인 실패 · 인증 세션이 없으면 [연결 / 로그인]으로 Samsung Account 로그인을 진행하세요: "+e.message,"warn");
  }finally{
    busy(false);
  }
}

async function logoutSmartThings(){
  if(!confirm("현재 계정의 자동 수집을 중지하고 로그아웃할까요? 저장한 CSV는 유지됩니다."))return;
  busy(true);
  try{
    const result=await getJSON("/api/logout");
    if(!result.ok)alert("자동 수집은 중지했지만 CLI 로그아웃을 확인하지 못했습니다. 다시 로그아웃하세요.");
    location.reload();
  }catch(e){
    msg("로그아웃 실패: "+e.message,"err");
    busy(false);
  }
}
function toggleRawMultiFilter(ev){
  ev?.stopPropagation();
  $("rawMultiFilter").classList.toggle("open");
}
document.addEventListener("click",()=>{const box=$("rawMultiFilter");if(box)box.classList.remove("open")});
function getRawTypes(){return [...document.querySelectorAll(".raw-type:checked")].map(x=>x.value)}
function rawTypeLabel(types){
  if(!types.length)return "전체 Event";
  const names={illuminance:"조도",temperature:"온도",humidity:"습도",presence:"재실",absence:"퇴실",other:"기타 Event"};
  if(types.length===2&&types.includes("presence")&&types.includes("absence"))return "재실 + 퇴실";
  return types.map(x=>names[x]||x).join(" + ");
}
function updateRawTypeButton(){const types=getRawTypes();$("rawMultiFilterBtn").textContent=rawTypeLabel(types)}
function rawTypeChanged(){updateRawTypeButton();renderRawFiltered()}
function setRawTypes(types){document.querySelectorAll(".raw-type").forEach(x=>x.checked=types.includes(x.value));updateRawTypeButton();renderRawFiltered()}


let lastReportResult=null;
function updateDeviceLimitUsage(report=lastReportResult){
  const output=$("limitUsage");
  if(!output)return;
  const limit=Number($("limit").value||DEFAULT_DEVICE_LIMIT);
  const isCurrent=report&&report.selectedLocationId===$("location").value&&
    report.selectedRoomId===selectedRoomId&&report.requestedStartDate===$("start").value&&
    report.requestedEndDate===$("end").value&&Number(report.limitPerDevice)===limit;
  if(!isCurrent){
    output.textContent="사용량 -";
    output.title="리포트를 조회하면 사용량이 표시됩니다.";
    return;
  }
  const maxEvents=(report.devices||[]).reduce((max,device)=>{
    const count=Number(device.cliEventCount??device.eventFetched??device.counts?.total)||0;
    return Math.max(max,count);
  },0);
  output.textContent=`사용량 ${((maxEvents/limit)*100).toFixed(1)}%`;
  output.title=`장치별 CLI 조회 최대 ${maxEvents.toLocaleString()}건 / 상한 ${limit.toLocaleString()}건 · Raw CSV 복원 제외`;
}
let chartRequestSeq=0;
let fluctuationData=null;
const chartColors=["#1d4ed8","#b91c1c","#047857","#6d28d9","#b45309","#0e7490","#be123c","#4338ca","#4d7c0f","#9e268b","#0f766e","#c2410c"];
const chartLeft=64,chartRight=40;
let chartDrawFrame=0;
let chartPan=null;
const chartTimestamp=new Intl.DateTimeFormat("ko-KR",{
  year:"numeric",month:"2-digit",day:"2-digit",
  hour:"2-digit",minute:"2-digit",second:"2-digit",
  hourCycle:"h23",timeZone:"Asia/Seoul"
});

function chartMetricInfo(metric){
  return {
    illuminance:{mode:"illuminance",label:"조도",unit:"lx"},
    temperature:{mode:"temperature",label:"온도",unit:"°C"},
    humidity:{mode:"humidity",label:"습도",unit:"%"},
    presence:{mode:"presence",label:"재실",unit:""},
    absence:{mode:"absence",label:"퇴실",unit:""},
    presence_absence:{mode:"presence_absence",label:"재실/퇴실",unit:""}
  }[metric]||{mode:"illuminance",label:"조도",unit:"lx"};
}

function isPresenceMetric(metric){
  return metric==="presence"||metric==="absence"||metric==="presence_absence";
}

function rawNumericValue(row,metric){
  if(isPresenceMetric(metric)){
    if(row.eventKey==="presence_present")return 1;
    if(row.eventKey==="presence_not_present")return 0;
    return null;
  }
  const n=parseFloat(String(row.value??"").replace(/[^0-9+\-.eE]/g,""));
  return Number.isFinite(n)?n:null;
}

function rawChartEventLabel(row,metric){
  if(!isPresenceMetric(metric))return "";
  const present=row.eventKey==="presence_present";
  const cap=String(row.capability||"").trim().toLowerCase();
  if(cap==="cameraevent")return present?"재실 · person":"퇴실 · personDisappear";
  if(cap==="motionsensor")return present?"재실 · motion active":"퇴실 · motion inactive";
  return present?"재실 · Present":"퇴실 · Not Present";
}

function parseChartTime(s){
  const t=Date.parse(String(s||"").replace(" ","T")+"+09:00");
  return Number.isFinite(t)?t:null;
}

function formatChartTooltipTime(t){
  const parts=chartTimestamp.formatToParts(t);
  const get=type=>parts.find(x=>x.type===type)?.value||"";
  return `${get("year")}-${get("month")}-${get("day")} ${get("hour")}:${get("minute")}:${get("second")}`;
}

let timeline=null,timelineLoad=0,timelineRun=0,timelineTimer=0,timelineHistoryTimer=0;
let timelineZoom=null,timelineGeometry=null,timelineDrag=null,timelineSelected=null;
let timelineAbort=null,timelineDrawFrame=0;
const timelineHistoryDelay=60000;
const timelineLiveEventLimit=5000;
const TIMELINE_DELAY_THRESHOLD_KEY="stTimelineDelayThresholdSeconds";
const timelineTime=t=>formatChartTooltipTime(t);

function timelineLanes(){
  return (timeline?.lanes||[]).filter(lane=>timeline.selectedIds.has(lane.deviceId));
}

function timelineMessage(message,error=false){
  $("timelineStatus").textContent=message;
  $("timelineStatus").dataset.error=String(error);
}

function timelineControls(){
  const lanes=timelineLanes();
  const liveAllowed=timeline&&!timeline.demo&&!timeline.limitReached&&
    lanes.every(lane=>lane.checkedUntil>=Math.max(timeline.liveFrom,timeline.end-900000));
  const running=Boolean(timelineAbort);
  const total=timeline?.lanes.length||0;
  const summary=$("timelineDeviceSummary");
  summary.textContent=total&&lanes.length===total?"전체 장치":lanes.length?`장치 ${lanes.length}대 선택`:"장치 선택";
  summary.setAttribute("aria-label",`타임라인 장치 선택 · ${lanes.length}/${total}대 선택`);
  summary.setAttribute("aria-disabled",String(!total));
  summary.title=running?"측정 중지를 누른 뒤 장치 선택을 변경할 수 있습니다.":"";
  $("timelineDeviceOptions").disabled=!total||running;
  $("timelineDeviceAll").checked=total>0&&lanes.length===total;
  $("timelineDeviceAll").indeterminate=lanes.length>0&&lanes.length<total;
  $("timelineRange").disabled=!lanes.length;
  $("timelineReset").disabled=!timelineZoom;
  $("timelineLive").disabled=running||!liveAllowed||!lanes.length||lanes.length>timeline?.maxLiveDevices;
  $("timelineLiveStop").disabled=!running;
  $("timelineLive").title=!timeline||timeline.demo?"":!liveAllowed
    ?"최근 15분 이내까지 리포트를 조회하세요."
    :lanes.length>timeline.maxLiveDevices?`측정할 장치를 ${timeline.maxLiveDevices}대 이하로 선택하세요.`:"";
}

function timelineStop(){
  ++timelineRun;
  clearTimeout(timelineTimer);
  clearTimeout(timelineHistoryTimer);
  timelineAbort?.abort();
  timelineAbort=null;
  if(timeline)timeline.starting=false;
}

async function loadPresenceTimeline(report){
  const seq=++timelineLoad;
  timelineStop();
  timeline=null;
  timelineZoom=timelineGeometry=timelineDrag=timelineSelected=null;
  $("timelineContent").hidden=true;
  $("timelineDevicePicker").open=false;
  $("timelineDeviceList").replaceChildren();
  $("timelineRange").value="0";
  timelineControls();
  if(!report?.jobId){
    timelineMessage("리포트 조회 후 표시됩니다.");
    return;
  }
  timelineMessage("리포트의 재실 이벤트를 불러오는 중입니다.");
  try{
    const result=await getJSON("/api/presence-timeline?"+new URLSearchParams({jobId:report.jobId}));
    if(seq!==timelineLoad)return;
    timeline={...result,jobId:report.jobId,selectedIds:new Set(result.lanes.map(lane=>lane.deviceId)),liveError:"",historyError:""};
    for(const [index,lane] of timeline.lanes.entries()){
      lane.color=chartColors[index%chartColors.length];
      lane.history=new Map();
      lane.statusPoints=new Map();
      lane.checkedUntil=timeline.end;
      lane.sampleAt=timeline.end;
      timelineAddPoints(lane.history,lane.points);
      lane.initialEvents=lane.history.size;
      delete lane.points;
    }
    $("timelineDeviceList").innerHTML=timeline.lanes.map(lane=>`<label><input type="checkbox" value="${esc(lane.deviceId)}" checked> ${esc(lane.label)}${lane.otherRoom?` · ${esc(lane.room||"Room 미지정")}`:""}</label>`).join("");
    if(!timeline.lanes.length||timeline.end<=timeline.start){
      timelineMessage("조회기간에 표시할 재실 이벤트 또는 장치가 없습니다.");
      return;
    }
    $("timelineContent").hidden=false;
    $("timelineDetail").textContent="막대를 선택하면 재실 시작, 해제, 유지시간을 확인할 수 있습니다.";
    timelineStatusText();
    drawPresenceTimeline();
  }catch(error){
    if(seq===timelineLoad)timelineMessage(error.message,true);
  }
}

function timelineAddPoints(target,points){
  for(const [at,present] of points){
    target.set(at,(target.get(at)||0)|(present?2:1));
  }
}

function timelineStatusText(){
  if(!timeline)return;
  timelineControls();
  const running=Boolean(timelineAbort);
  const limits=timelineLanes().some(lane=>lane.truncated)?" · 일부 장치는 리포트 조회 상한 도달":"";
  const error=[timeline.archiveError,timeline.liveError,timeline.historyError,timeline.cameraWarning].filter(Boolean).join(" · ");
  const live=timeline.starting?"네트워크 CSV 준비 중":running?`측정 중 · 상태 ${timeline.statusPollMs/1000}초 간격, 이력 1분 간격`:timeline.hasTracked?"측정 중지 · 마지막 수신 기록":"리포트 조회 범위";
  const recording=timeline.recordingName?` · CSV ${timeline.recordingName}`:"";
  timelineMessage(`${live} · ${timelineTime(timeline.start)} ~ ${timelineTime(timeline.end)} KST${limits}${recording}${error?" · "+error:""}`,Boolean(error));
}

function timelineIntervals(lane){
  if(lane.intervals)return lane.intervals;
  const points=new Map(lane.statusPoints);
  for(const [at,value] of lane.history)points.set(at,value);
  const intervals=[],vacancies=[];
  let active=null;
  const close=(end,closed,provisional)=>{
    if(!active||active.start>=end)return;
    const target=active.state===2?intervals:(lane.reference||lane.auxiliary)?vacancies:null;
    target?.push({start:active.start,end,closed,provisional:active.provisional||provisional});
  };
  for(const [at,state] of [...points].sort((a,b)=>a[0]-b[0])){
    if(at>=lane.sampleAt)break;
    if(active?.state===state)continue;
    const known=state===1||state===2,provisional=!lane.history.has(at);
    close(at,known,provisional);
    active=known?{start:at,state,provisional}:null;
  }
  const openEnd=lane.health==="OFFLINE"?Math.min(lane.sampleAt,lane.offlineSince??lane.sampleAt):lane.sampleAt;
  close(openEnd,false,false);
  lane.vacancies=vacancies;
  return lane.intervals=intervals;
}

function timelineComparisonCamera(lanes){
  const main=lanes.find(l=>l.reference);
  if(!main)return null;
  timelineIntervals(main);
  if(!main.auxCount)return main;
  const rule=main.cameraRule||"primary";
  if(rule==="primary"&&(main.intervals.length||main.vacancies.length))return main;
  const others=lanes.filter(l=>l.auxiliary);
  if(others.length!==main.auxCount)return null;
  const cameras=rule==="primary"?others:[main,...others];
  for(const lane of cameras){
    timelineIntervals(lane);
    if(!lane.intervals.length&&!lane.vacancies.length)return null;
  }
  const checkedUntil=Math.min(...cameras.map(l=>l.checkedUntil));
  if(rule==="all"){
    const vacancies=[];
    for(const v of cameras.flatMap(l=>l.vacancies).sort((a,b)=>a.start-b.start)){
      const last=vacancies[vacancies.length-1];
      if(!last||v.start>last.end)vacancies.push({...v});
      else{
        last.end=Math.max(last.end,v.end);
        last.provisional=last.provisional||v.provisional;
      }
    }
    return {vacancies,checkedUntil};
  }
  let vacancies=cameras[0].vacancies;
  for(const lane of cameras.slice(1)){
    const overlap=[];
    let i=0,j=0;
    while(i<vacancies.length&&j<lane.vacancies.length){
      const a=vacancies[i],b=lane.vacancies[j];
      const start=Math.max(a.start,b.start),end=Math.min(a.end,b.end);
      if(start<end)overlap.push({start,end,provisional:a.provisional||b.provisional});
      if(a.end<=b.end)i++;
      if(b.end<=a.end)j++;
    }
    vacancies=overlap;
  }
  return {vacancies,checkedUntil};
}

function timelineDelayRanges(lane,camera){
  const vacancies=camera?.vacancies;
  if(!vacancies?.length||lane.source!=="presenceSensor")return [];
  const thresholdMs=Number($("timelineDelayThreshold").value)*1000;
  const cached=lane.delayCache;
  if(cached?.thresholdMs===thresholdMs&&cached.intervals===lane.intervals&&cached.vacancies===vacancies)return cached.ranges;
  const result=[];
  const checkedUntil=Math.min(lane.checkedUntil,camera.checkedUntil);
  let index=0;
  for(const absence of vacancies){
    while(index<lane.intervals.length&&lane.intervals[index].end<=absence.start)index++;
    const interval=lane.intervals[index];
    if(!interval)break;
    if(interval.start>absence.start)continue;
    const start=absence.start+thresholdMs;
    const end=Math.min(interval.end,absence.end);
    if(end<start)continue;
    result.push({
      start,end,cameraExit:absence.start,intervalStart:interval.start,
      provisional:interval.provisional||absence.provisional||end>checkedUntil,
    });
  }
  lane.delayCache={thresholdMs,intervals:lane.intervals,vacancies,ranges:result};
  return result;
}

function timelineRounds(lanes){
  const intervals=lanes.filter(lane=>!lane.reference&&lane.source==="presenceSensor")
    .flatMap(lane=>lane.intervals).sort((a,b)=>a.start-b.start);
  const rounds=[];
  for(const {start,end,closed} of intervals){
    const last=rounds.at(-1);
    if(last&&start<=last.end+(last.closed?6000:0)){
      if(end>last.end)Object.assign(last,{end,closed});
      else if(end===last.end)last.closed=last.closed&&closed;
    }else rounds.push({start,end,closed});
  }
  return rounds;
}

function timelineDetail(lane,interval,at){
  const duration=(interval.end-interval.start)/1000;
  const seconds=Math.floor(duration);
  const clock=[Math.floor(seconds/3600),Math.floor((seconds%3600)/60),seconds%60]
    .map(value=>String(value).padStart(2,"0")).join(":");
  const information=[
    lane.label,`시작 ${timelineTime(interval.start)}`,
    interval.closed?`해제 ${timelineTime(interval.end)}`:`${timelineTime(interval.end)}까지 해제 미확인`,
    `유지 ${clock} (시:분:초)`
  ];
  if(interval.provisional)information.push("실시간 상태 기준 · 이력 확인 전");
  const delayed=lane.delays.filter(range=>range.intervalStart===interval.start);
  const marked=delayed.find(range=>at>=range.start&&at<=range.end)||delayed[0];
  if(marked){
    const elapsed=((marked.end-marked.cameraExit)/1000).toLocaleString("ko-KR",{maximumFractionDigits:3});
    information.push(`카메라 감지 해제 ${timelineTime(marked.cameraExit)} · 퇴실 후 재실 유지 ${elapsed}초`);
    if(marked.provisional&&!interval.provisional)information.push("실시간 상태 기준 · 이력 확인 전");
  }
  const reference=timelineGeometry.lanes.find(item=>item.reference);
  if(reference&&!reference.auxCount&&lane.source==="presenceSensor"&&interval.closed){
    const camera=reference.intervals;
    let i=firstChartItemAt(camera,interval.start,"end");
    while(i<camera.length&&camera[i].end<=interval.start)i++;
    const match=camera[i];
    if(match?.closed&&match.start<interval.end&&!(camera[i+1]?.start<interval.end)){
      const diff=(interval.end-match.end)/1000;
      information.push(`카메라 해제 ${timelineTime(match.end).slice(11)} 대비 ${diff===0?"동시":
        Math.abs(diff).toLocaleString("ko-KR",{maximumFractionDigits:3})+"초 "+(diff>0?"늦음":"빠름")}`);
    }
  }
  $("timelineDetail").textContent=information.join(" · ");
}

function timelineVisibleRange(){
  const minutes=Number($("timelineRange").value);
  return timelineZoom||[minutes?Math.max(timeline.start,timeline.end-minutes*60000):timeline.start,timeline.end];
}

function setTimelineRange(start,span){
  const current=timelineVisibleRange();
  const fullSpan=timeline.end-timeline.start;
  span=Math.round(Math.min(fullSpan,Math.max(Math.min(1000,fullSpan),span)));
  start=clampChartStart(timeline,start,span);
  const end=start+span;
  if(start===current[0]&&end===current[1])return false;
  timelineZoom=[start,end];
  scheduleTimelineDraw();
  return true;
}

function scheduleTimelineDraw(){
  if(timelineDrawFrame)return;
  timelineDrawFrame=requestAnimationFrame(()=>{
    timelineDrawFrame=0;
    drawPresenceTimeline();
  });
}

function drawPresenceTimeline(){
  if(!timeline||$("timelineContent").hidden)return;
  const selected=timelineLanes();
  $("timelineScroll").hidden=!selected.length;
  $("timelineEmpty").hidden=Boolean(selected.length);
  if(!selected.length){
    timelineGeometry=null;
    return;
  }
  const canvas=$("timelineCanvas"),width=canvas.clientWidth;
  if(!width)return;
  const camera=timelineComparisonCamera(timeline.lanes);
  const hint=$("timelineDelayHint");
  hint.hidden=Boolean(camera?.vacancies.length);
  const hintText=timeline.lanes.some(l=>l.reference)?"선택한 검증 방식으로 확인된 무인 구간이 없습니다.":"기준 카메라를 연동하면 비교할 수 있습니다.";
  if(hint.textContent!==hintText)hint.textContent=hintText;
  const lanes=selected.map(lane=>{
    const intervals=timelineIntervals(lane);
    return {...lane,intervals,delays:timelineDelayRanges(lane,camera)};
  });
  const left=Math.min(180,Math.round(width*.34)),plotWidth=width-left-18,row=37,top=25;
  const plotBottom=top+lanes.length*row,height=plotBottom+41;
  const scale=window.devicePixelRatio||1;
  canvas.width=Math.round(width*scale);
  canvas.height=Math.round(height*scale);
  canvas.style.height=height+"px";
  const ctx=canvas.getContext("2d");
  ctx.scale(scale,scale);
  const [start,end]=timelineVisibleRange();
  const last=timeline.end;
  const axis=chartTimeAxis(start,Math.max(start+1,end),plotWidth,true);
  const x=at=>left+(at-axis.start)/(axis.end-axis.start)*plotWidth;
  const timeAt=px=>Math.round(axis.start+(px-left)/plotWidth*(axis.end-axis.start));
  timelineGeometry={lanes,left,row,top,plotBottom,plotRight:left+plotWidth,plotWidth,timeAt};
  canvas.classList.toggle("can-pan",end-start<timeline.end-timeline.start);
  canvas.classList.toggle("is-panning",Boolean(timelineDrag?.pan&&timelineDrag.moved));
  $("timelineReset").disabled=!timelineZoom;
  ctx.font="11px system-ui, sans-serif";
  ctx.fillStyle="#f8fafc";
  ctx.fillRect(left,top,plotWidth,plotBottom-top);
  ctx.save();
  ctx.beginPath();
  ctx.rect(left,0,plotWidth,plotBottom);
  ctx.clip();
  const rounds=timeline.rounds??=timelineRounds(lanes);
  let rightLabel=left-12;
  rounds.forEach((band,i)=>{
    if(band.end<=axis.start||band.start>=axis.end)return;
    const lo=Math.max(left,x(band.start)),hi=Math.min(left+plotWidth,x(band.end));
    ctx.fillStyle="#e6ecf3";
    ctx.fillRect(lo,top,Math.max(1,hi-lo),plotBottom-top);
    const name=`${i+1}회차`,labelWidth=ctx.measureText(name).width;
    if(hi-lo>=labelWidth&&lo>rightLabel+8){
      ctx.fillStyle="#475569";
      ctx.fillText(name,lo+2,16);
      rightLabel=lo+labelWidth;
    }
  });
  for(const tick of axis.ticks){
    ctx.fillStyle="#ced8e5";
    ctx.fillRect(x(tick.time),top,1,plotBottom-top);
  }
  lanes.forEach((lane,index)=>{
    const y=top+index*row;
    ctx.fillStyle="#dbe3ed";
    ctx.fillRect(left,y+row-1,plotWidth,1);
    for(const interval of lane.intervals){
      if(interval.end<=axis.start||interval.start>=axis.end)continue;
      const lo=Math.max(left,x(interval.start)),hi=Math.min(left+plotWidth,x(interval.end));
      ctx.fillStyle=lane.reference?"#334155":lane.color;
      ctx.globalAlpha=interval.closed&&!interval.provisional ? .87 : .45;
      ctx.fillRect(lo,y+8,Math.max(2,hi-lo),20);
      ctx.globalAlpha=1;
      if(timelineSelected?.deviceId===lane.deviceId&&timelineSelected.start===interval.start){
        ctx.strokeStyle="#0f172a";
        ctx.strokeRect(lo,y+7,Math.max(2,hi-lo),22);
      }
    }
    for(const range of lane.delays){
      if(range.end<axis.start||range.start>axis.end)continue;
      const lo=Math.max(left,Math.min(x(range.start),left+plotWidth-2));
      const width=Math.max(2,Math.min(left+plotWidth,x(range.end))-lo);
      ctx.fillStyle="#fecaca88";
      ctx.fillRect(lo,y+8,width,20);
      ctx.strokeStyle="#b42318";
      ctx.lineWidth=2;
      if(range.provisional)ctx.setLineDash([4,2]);
      ctx.strokeRect(lo,y+7,width,22);
      ctx.setLineDash([]);
      ctx.lineWidth=1;
    }
  });
  if(last>=axis.start&&last<=axis.end){
    ctx.fillStyle="#64748b";
    ctx.fillRect(Math.min(x(last),left+plotWidth-1),top,1,plotBottom-top);
  }
  if(timelineDrag&&!timelineDrag.pan){
    ctx.fillStyle="#1d4ed833";
    ctx.fillRect(Math.min(timelineDrag.start,timelineDrag.end),top,Math.abs(timelineDrag.end-timelineDrag.start),plotBottom-top);
  }
  ctx.restore();
  lanes.forEach((lane,index)=>{
    const y=top+index*row;
    ctx.fillStyle="#111827";
    ctx.fillText(lane.label,8,y+15,left-16);
    ctx.fillStyle=lane.health==="OFFLINE"?"#b42318":"#475569";
    const source=lane.reference?"기준 카메라":lane.auxiliary?"보조 카메라":lane.source==="cameraEvent"?"카메라":lane.source==="motionSensor"?"움직임":"재실 센서";
    const detail=lane.otherRoom?` · ${lane.room||"Room 미지정"}`:"";
    ctx.fillText(source+detail+(lane.health==="OFFLINE"?" · OFFLINE":""),8,y+29,left-16);
  });
  ctx.textAlign="center";
  ctx.fillStyle="#475569";
  for(const tick of axis.ticks){
    if(!tick.label)continue;
    const px=x(tick.time);
    if(px>left+plotWidth-18)continue;
    ctx.fillText(tick.label,px,plotBottom+15);
    if(tick.date)ctx.fillText(tick.date,px,plotBottom+30);
  }
  if(timelineSelected){
    const lane=lanes.find(item=>item.deviceId===timelineSelected.deviceId);
    const interval=lane?.intervals.find(item=>item.start===timelineSelected.start);
    if(interval)timelineDetail(lane,interval,timelineSelected.at);
  }
}

function timelinePollParams(extra){
  const params=new URLSearchParams({
    jobId:timeline.jobId,recordingId:timeline.recordingId,...extra,
  });
  for(const deviceId of timeline.selectedIds)params.append("deviceIds",deviceId);
  return params;
}

function timelineCheckRecording(result){
  if(!result.recordingError)return true;
  timeline.archiveError=result.recordingError;
  timelineStop();
  timelineStatusText();
  return false;
}

function timelineFinishUpdate(){
  if(timelineLanes().some(lane=>lane.history.size-lane.initialEvents+lane.statusPoints.size>=timelineLiveEventLimit)){
    timelineStop();
    timeline.limitReached=true;
    timeline.historyError="누적 이벤트 상한에 도달했습니다. 최신 리포트를 조회한 후 추적을 다시 시작하세요.";
  }
  timeline.rounds=null;
  timelineStatusText();
  drawPresenceTimeline();
}

async function timelinePollStatus(run){
  let wait=timeline.statusPollMs;
  try{
    const result=await getJSON("/api/presence-timeline?"+timelinePollParams({mode:"status"}),timelineAbort.signal);
    if(run!==timelineRun)return;
    if(!timelineCheckRecording(result))return;
    timeline.liveError="";
    for(const update of result.lanes){
      const lane=timeline.lanes.find(item=>item.deviceId===update.deviceId);
      if(!lane)continue;
      lane.intervals=null;
      lane.health=update.health;
      if(update.health==="OFFLINE"){
        lane.offlineSince=update.healthAt??lane.offlineSince??lane.sampleAt;
        continue;
      }
      lane.offlineSince=null;
      if(update.point)lane.sampleAt=Math.max(lane.sampleAt,result.at+1);
      if(update.point?.[0]>=timeline.start&&update.point[0]<=result.at&&!lane.history.has(update.point[0])){
        timelineAddPoints(lane.statusPoints,[update.point]);
      }
    }
    timeline.end=Math.max(timeline.end,result.at);
  }catch(error){
    if(run!==timelineRun)return;
    timeline.liveError=`상태 갱신 지연 (${error.message})`;
    wait=15000;
  }
  timelineFinishUpdate();
  if(run===timelineRun)timelineTimer=setTimeout(()=>timelinePollStatus(run),wait);
}

async function timelinePollHistory(run){
  try{
    const after=Math.min(...timelineLanes().map(lane=>lane.checkedUntil));
    const result=await getJSON("/api/presence-timeline?"+timelinePollParams({after}),timelineAbort.signal);
    if(run!==timelineRun)return;
    if(!timelineCheckRecording(result))return;
    timeline.historyError="";
    for(const update of result.lanes){
      const lane=timeline.lanes.find(item=>item.deviceId===update.deviceId);
      if(!lane)continue;
      lane.intervals=null;
      timelineAddPoints(lane.history,update.points);
      lane.checkedUntil=result.end;
      lane.sampleAt=Math.max(lane.sampleAt,result.end);
      for(const at of lane.statusPoints.keys()){
        if(lane.history.has(at))lane.statusPoints.delete(at);
      }
    }
    timeline.end=Math.max(timeline.end,result.end);
  }catch(error){
    if(run!==timelineRun)return;
    timeline.historyError=`이력 보충 지연 (${error.message})`;
    if(timeline.end-Math.min(...timelineLanes().map(lane=>lane.checkedUntil))>900000){
      timelineStop();
      timeline.historyError="최근 이력의 공백이 15분을 넘었습니다. 리포트를 다시 조회하세요.";
    }
  }
  timelineFinishUpdate();
  if(run===timelineRun)timelineHistoryTimer=setTimeout(()=>timelinePollHistory(run),timelineHistoryDelay);
}

async function timelineActivate(){
  if(!timeline||$("timelineLive").disabled)return;
  timelineAbort=new AbortController();
  const run=++timelineRun;
  timeline.starting=true;
  timeline.archiveError=timeline.liveError=timeline.historyError="";
  timeline.recordingName="";
  timelineStatusText();
  try{
    const recording=await postJSON("/api/presence-timeline/recording",{
      jobId:timeline.jobId,deviceIds:[...timeline.selectedIds],
    },timelineAbort.signal);
    if(run!==timelineRun)return;
    timeline.recordingId=recording.recordingId;
    timeline.recordingName=recording.filename;
  }catch(error){
    if(run!==timelineRun)return;
    timeline.archiveError=error.message;
    timelineStop();
    timelineStatusText();
    return;
  }
  timeline.starting=false;
  timeline.hasTracked=true;
  $("timelineRange").value="15";
  timelineZoom=null;
  timelineStatusText();
  drawPresenceTimeline();
  void timelinePollStatus(run);
  void timelinePollHistory(run);
}

function timelineSelect(lane,interval,at){
  timelineSelected={deviceId:lane.deviceId,start:interval.start,at};
  drawPresenceTimeline();
}

function timelinePointerOnPlot(event,g){
  return g&&event.offsetX>=g.left&&event.offsetX<=g.plotRight&&event.offsetY>=g.top&&event.offsetY<g.plotBottom;
}

function setupPresenceTimeline(){
  const canvas=$("timelineCanvas");
  const picker=$("timelineDevicePicker"),summary=$("timelineDeviceSummary");
  const list=$("timelineDeviceList"),all=$("timelineDeviceAll");
  const threshold=$("timelineDelayThreshold");
  for(let seconds=51;seconds<=60;seconds++)threshold.append(new Option(`${seconds}초`,String(seconds)));
  try{
    const saved=localStorage.getItem(TIMELINE_DELAY_THRESHOLD_KEY);
    if([...threshold.options].some(option=>option.value===saved))threshold.value=saved;
  }catch(e){}
  const updateThresholdLabel=()=>{
    $("timelineDelayKey").textContent=`카메라 퇴실 후 재실 유지 ${threshold.value}초 이상`;
  };
  updateThresholdLabel();
  threshold.onchange=()=>{
    try{localStorage.setItem(TIMELINE_DELAY_THRESHOLD_KEY,threshold.value);}catch(e){}
    updateThresholdLabel();
    drawPresenceTimeline();
  };
  new ResizeObserver(drawPresenceTimeline).observe(canvas.parentElement);
  $("timelineLive").onclick=timelineActivate;
  $("timelineLiveStop").onclick=()=>{
    timelineStop();
    timelineStatusText();
  };
  summary.onclick=event=>{
    if(summary.getAttribute("aria-disabled")==="true")event.preventDefault();
  };
  document.addEventListener("click",event=>{
    if(picker.open&&!picker.contains(event.target))picker.open=false;
  });
  picker.addEventListener("keydown",event=>{
    if(event.key==="Escape"&&picker.open){
      picker.open=false;
      summary.focus();
    }
  });
  const updateSelection=()=>{
    timeline.selectedIds=new Set([...list.querySelectorAll("input:checked")].map(input=>input.value));
    timelineSelected=null;
    timeline.rounds=null;
    $("timelineDetail").textContent="막대를 선택하면 재실 시작, 해제, 유지시간을 확인할 수 있습니다.";
    timelineStatusText();
    drawPresenceTimeline();
  };
  list.onchange=updateSelection;
  all.onchange=()=>{
    for(const input of list.querySelectorAll("input"))input.checked=all.checked;
    updateSelection();
  };
  const reset=()=>{
    timelineZoom=null;
    timelineControls();
    drawPresenceTimeline();
  };
  $("timelineRange").onchange=reset;
  $("timelineReset").onclick=reset;
  canvas.ondblclick=reset;
  canvas.addEventListener("wheel",event=>{
    const g=timelineGeometry;
    if(timelineDrag||event.ctrlKey||event.metaKey||!timelinePointerOnPlot(event,g))return;
    const [start,end]=timelineVisibleRange(),span=end-start;
    const unit=event.deltaMode===1?32:event.deltaMode===2?160:1;
    const sideways=Math.abs(event.deltaX)>Math.abs(event.deltaY)||event.shiftKey;
    const delta=(sideways?(event.deltaX||event.deltaY):event.deltaY)*unit;
    if(!delta)return;
    if(sideways){
      if(setTimelineRange(start+delta*span/g.plotWidth,span))event.preventDefault();
    }else{
      const factor=Math.exp(Math.max(-240,Math.min(240,delta))*0.0025);
      const nextSpan=Math.round(Math.min(timeline.end-timeline.start,Math.max(1000,span*factor)));
      const position=(event.offsetX-g.left)/g.plotWidth;
      if(setTimelineRange(start+position*(span-nextSpan),nextSpan))event.preventDefault();
    }
  },{passive:false});
  canvas.onpointerdown=event=>{
    const g=timelineGeometry;
    if(timelineDrag||event.button!==0||!timelinePointerOnPlot(event,g))return;
    const [start,end]=timelineVisibleRange(),span=end-start;
    timelineDrag={
      pointerId:event.pointerId,start:event.offsetX,end:event.offsetX,clientX:event.clientX,
      rangeStart:start,span,pan:!event.shiftKey&&span<timeline.end-timeline.start,moved:false,
    };
    canvas.setPointerCapture(event.pointerId);
  };
  canvas.onpointermove=event=>{
    const g=timelineGeometry,drag=timelineDrag;
    if(!g||drag?.pointerId!==event.pointerId)return;
    const dx=event.clientX-drag.clientX;
    if(Math.abs(dx)>6)drag.moved=true;
    if(!drag.moved)return;
    if(drag.pan)setTimelineRange(drag.rangeStart-dx*drag.span/g.plotWidth,drag.span);
    else drag.end=Math.max(g.left,Math.min(g.plotRight,event.offsetX));
    scheduleTimelineDraw();
  };
  canvas.onpointerup=event=>{
    const g=timelineGeometry,drag=timelineDrag;
    if(!g||drag?.pointerId!==event.pointerId)return;
    timelineDrag=null;
    if(!drag.pan&&drag.moved&&Math.abs(drag.start-drag.end)>6){
      const start=g.timeAt(Math.min(drag.start,drag.end)),end=g.timeAt(Math.max(drag.start,drag.end));
      setTimelineRange(start,end-start);
    }else if(!drag.moved){
      const lane=g.lanes[Math.floor((event.offsetY-g.top)/g.row)];
      const index=lane&&firstChartItemAt(lane.intervals,g.timeAt(drag.start-2),"end");
      const interval=lane?.intervals[index];
      if(interval&&interval.start<=g.timeAt(drag.start+2))timelineSelect(lane,interval,g.timeAt(drag.start));
    }
    scheduleTimelineDraw();
  };
  const cancelDrag=event=>{
    if(timelineDrag?.pointerId!==event.pointerId)return;
    timelineDrag=null;
    scheduleTimelineDraw();
  };
  canvas.onpointercancel=cancelDrag;
  canvas.onlostpointercapture=cancelDrag;
  canvas.onkeydown=event=>{
    const g=timelineGeometry;
    if(!g||!["ArrowLeft","ArrowRight","ArrowUp","ArrowDown"].includes(event.key))return;
    event.preventDefault();
    const at=timelineSelected?.start??g.timeAt(g.left);
    const index=g.lanes.findIndex(lane=>lane.deviceId===timelineSelected?.deviceId);
    const delta=event.key==="ArrowDown"?1:event.key==="ArrowUp"?-1:0;
    const lane=g.lanes[Math.min(g.lanes.length-1,Math.max(0,index+delta))];
    if(!lane?.intervals.length)return;
    const found=firstChartItemAt(lane.intervals,at,"start");
    const step=index<0||delta?0:event.key==="ArrowLeft"?-1:1;
    const interval=lane.intervals[Math.min(lane.intervals.length-1,Math.max(0,found+step))];
    timelineSelect(lane,interval);
  };
}

function chartTimeAxis(first,last,plotWidth,exactBounds,forceDateLabels=false){
  const day=86400000,kstOffset=9*3600000;
  const span=last-first;
  const pad=exactBounds?0:Math.max(500,(10000-span)/2,span*0.015);
  const interval=(span+2*pad)/Math.max(2,Math.min(20,Math.floor(plotWidth/78)));
  const stepSeconds=[1,2,5,10,15,20,30,60,120,180,300,600,900,1200,1800,3600,7200,10800,14400,21600,28800,43200,86400,172800,259200,604800,1209600,2592000,5184000,7776000,15552000,31536000];
  const step=1000*(stepSeconds.find(seconds=>seconds*1000>=interval)||Math.ceil(interval/day)*86400);
  const start=exactBounds?first:Math.floor((first-pad+kstOffset)/step)*step-kstOffset;
  const end=exactBounds?last:Math.ceil((last+pad+kstOffset)/step)*step-kstOffset;
  const firstTick=Math.ceil((start+kstOffset)/step)*step-kstOffset;
  const firstDate=formatChartTooltipTime(start).slice(0,10),lastDate=formatChartTooltipTime(end).slice(0,10);
  const showDates=forceDateLabels||firstDate!==lastDate,dayTicks=step>=day;
  const showYear=firstDate.slice(0,4)!==lastDate.slice(0,4);
  const labelEvery=Math.max(1,Math.ceil(64*(end-start)/(plotWidth*step)));
  const ticks=[];
  for(let time=firstTick;time<=end;time+=step){
    const tick={time};
    if(ticks.length%labelEvery===0){
      const stamp=formatChartTooltipTime(time),date=stamp.slice(showYear?0:5,10);
      tick.label=dayTicks?date:stamp.slice(11,step<60000?19:16);
      if(showDates&&!dayTicks)tick.date=date;
    }
    ticks.push(tick);
  }
  return {start,end,ticks,step,showDates:showDates&&!dayTicks};
}

function chartTooltipValue(metric,v){
  if(isPresenceMetric(metric))return v===1?"재실":"퇴실";
  return `${v.toLocaleString("ko-KR",{maximumSignificantDigits:15})} ${chartMetricInfo(metric).unit}`;
}

function firstChartItemAt(rows,value,key){
  let low=0,high=rows.length;
  while(low<high){
    const middle=(low+high)>>>1;
    if(rows[middle][key]<value)low=middle+1;
    else high=middle;
  }
  return low;
}

function chartStateIntervals(points){
  const states=new Map(),intervals=[];
  for(const point of points){
    const previous=states.get(point.source);
    if(previous?.v===point.v)continue;
    if(previous&&previous.t<point.t){
      intervals.push({start:previous.t,end:point.t,v:previous.v,nextV:point.v});
    }
    states.set(point.source,point);
  }
  return intervals;
}

function renderFluctuationChart(target,legend,series,metric,axis,W,zoomed){
  if(!series.length){
    target.innerHTML='<div class="fluct-empty">해당 조건의 Raw Data가 없습니다.</div>';
    legend.innerHTML="";
    return;
  }

  const eventsOnly=isPresenceMetric(metric);
  const {label,unit}=chartMetricInfo(metric);
  let minV=Infinity,maxV=-Infinity;
  for(const item of series){
    minV=Math.min(minV,item.minV);
    maxV=Math.max(maxV,item.maxV);
  }
  if(eventsOnly){minV=-0.14;maxV=1.14;}
  else{
    const pad=minV===maxV?Math.max(1,Math.abs(minV)*0.05):(maxV-minV)*0.08;
    minV=(metric==="illuminance"||metric==="humidity")&&minV>=0?Math.max(0,minV-pad):minV-pad;
    maxV+=pad;
  }

  const H=332,L=chartLeft,R=W-chartRight,T=22,B=H-(axis.showDates?54:42);
  const x=time=>L+(time-axis.start)/(axis.end-axis.start)*(R-L);
  const y=value=>T+(maxV-value)/(maxV-minV)*(B-T);
  const clipId=target.id+"PlotClip";
  const plotRect=`x="${L}" y="${T}" width="${R-L}" height="${B-T}"`;
  const line=(cls,x1,y1,x2,y2)=>`<line class="${cls}" x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}"/>`;
  const text=(cls,xx,yy,anchor,value)=>`<text class="chart-label ${cls}" x="${xx}" y="${yy}" text-anchor="${anchor}">${esc(value)}</text>`;
  let svg=`<svg class="fluct-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(label)} 시간 그래프"><defs><clipPath id="${clipId}"><rect ${plotRect}/></clipPath></defs><rect class="chart-plot" ${plotRect}/>`;
  const yGridSteps=8;
  const yStep=(maxV-minV)/yGridSteps;
  const values=eventsOnly?[1,0.5,0]:Array.from({length:yGridSteps+1},(_,i)=>maxV-yStep*i);
  const precision=Math.max(0,Math.min(10,1-Math.floor(Math.log10(yStep))));
  const numberLabel=new Intl.NumberFormat("ko-KR",{maximumFractionDigits:precision});
  for(const value of values){
    const yy=y(value);
    svg+=line("chart-grid",L,yy,R,yy);
    if(eventsOnly&&value===0.5)continue;
    svg+=text("",L-8,yy+4,"end",eventsOnly?(value===1?"재실":"퇴실"):numberLabel.format(value));
  }
  for(const tick of axis.ticks){
    const xx=x(tick.time);
    const minor=tick.time+axis.step/2;
    if(axis.step>=2000&&minor<axis.end)svg+=line("chart-grid-minor",x(minor),T,x(minor),B);
    svg+=line("chart-grid",xx,T,xx,B);
    if(tick.label)svg+=text("chart-time",xx,B+17,"middle",tick.label);
    if(tick.date)svg+=text("chart-date",xx,B+30,"middle",tick.date);
  }
  svg+=line("chart-axis",L,B,R,B)+line("chart-axis",L,T,L,B);
  svg+=text("chart-axis-title",L,T-6,"start",unit?`${label} (${unit})`:"감지 이벤트");
  svg+=text("chart-axis-title",(L+R)/2,H-6,"middle","시간 (KST)");

  const positions=new Map();
  const stateVisible=value=>metric==="presence_absence"||value===Number(metric==="presence");
  for(const {name,color,points,intervals} of series){
    const from=firstChartItemAt(points,axis.start,"t");
    const to=firstChartItemAt(points,axis.end+1,"t");
    if(!eventsOnly&&points.length>1){
      const connected=points.slice(Math.max(0,from-1),to+1);
      const coordinates=connected.map(p=>`${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`).join(" ");
      if(connected.length>1)svg+=`<polyline class="chart-line" clip-path="url(#${clipId})" stroke="${color}" points="${coordinates}"/>`;
    }
    if(eventsOnly){
      for(const span of intervals){
        const start=Math.max(span.start,axis.start),end=Math.min(span.end,axis.end);
        const zoomClass=zoomed?" chart-state-line-zoomed":"";
        if(stateVisible(span.v)&&start<end){
          const stateClass=span.v===0?" chart-state-absence":"";
          svg+=`<line class="chart-state-line${zoomClass}${stateClass}" x1="${x(start)}" y1="${y(span.v)}" x2="${x(end)}" y2="${y(span.v)}" stroke="${color}"/>`;
        }
        if((stateVisible(span.v)||stateVisible(span.nextV))&&span.end>=axis.start&&span.end<=axis.end){
          const transitionClass=zoomed?" chart-state-transition-zoomed":"";
          svg+=`<line class="chart-state-transition${transitionClass}" x1="${x(span.end)}" y1="${y(span.v)}" x2="${x(span.end)}" y2="${y(span.nextV)}" stroke="${color}"/>`;
        }
      }
    }
    for(const point of points.slice(from,to)){
      const key=`${point.t}/${point.v}`;
      let group=positions.get(key);
      if(!group){
        group={t:point.t,v:point.v,x:x(point.t),y:y(point.v),color,draw:false,records:[]};
        positions.set(key,group);
      }
      group.draw ||= eventsOnly||to-from<=120;
      group.records.push({name,label:point.label});
    }
  }
  const groups=[...positions.values()].sort((a,b)=>a.x-b.x);
  for(const group of groups){
    if(!group.draw)continue;
    const repeated=group.records.length>1;
    svg+=`<circle class="chart-dot" cx="${group.x}" cy="${group.y}" r="${repeated?7:eventsOnly?6:4}" fill="${group.color}"/>`;
    if(repeated)svg+=`<circle class="chart-overlap" cx="${group.x}" cy="${group.y}" r="8"/>`;
  }

  target.innerHTML=svg+'</svg><div class="chart-tooltip" hidden></div>';
  bindChartTooltip(target,groups,metric);
  legend.innerHTML=series.map(s=>`<span class="legend-item${eventsOnly?" legend-event":""}" style="color:${s.color}"><span class="legend-swatch"></span>${esc(s.name)} (${s.points.length})</span>`).join("");
}

function bindChartTooltip(target,groups,metric){
  const svg=target.querySelector("svg"),tooltip=target.querySelector(".chart-tooltip");
  let shown=null;
  const inspect=event=>{
    if(chartPan?.moving)return;
    const rect=svg.getBoundingClientRect();
    const x=event.clientX-rect.left,y=event.clientY-rect.top,radius=12;
    let nearest=null,distance=radius**2;
    for(let i=firstChartItemAt(groups,x-radius,"x");i<groups.length&&groups[i].x<=x+radius;i++){
      const group=groups[i];
      const candidate=(x-group.x)**2+(y-group.y)**2;
      if(candidate<=distance){nearest=group;distance=candidate;}
    }
    tooltip.hidden=!nearest;
    if(!nearest)return;
    if(nearest!==shown){
      const time=formatChartTooltipTime(nearest.t),value=chartTooltipValue(metric,nearest.v);
      const records=nearest.records.slice(0,8).map(row=>`<div><span class="tt-device">${esc(row.name)}</span> · ${esc(row.label||value)}</div>`).join("");
      const remaining=nearest.records.length-8;
      tooltip.innerHTML=`<div class="tt-time">${esc(time)} KST</div>${records}${remaining>0?`<div>외 ${remaining}건</div>`:""}`;
      shown=nearest;
    }
    tooltip.style.left=`${Math.max(0,Math.min(x+12,rect.width-tooltip.offsetWidth))}px`;
    tooltip.style.top=`${y+12+tooltip.offsetHeight<=rect.height?y+12:Math.max(0,y-tooltip.offsetHeight-12)}px`;
  };
  svg.addEventListener("pointermove",inspect);
  svg.addEventListener("pointerdown",inspect);
  svg.addEventListener("pointerleave",()=>{tooltip.hidden=true;});
}

function drawFluctuationCharts(){
  const data=fluctuationData;
  if(!data)return;
  const single=$("chartSingle"),all=$("chartAll");
  const widths=[single.clientWidth,all.clientWidth];
  const sameWidths=data.widths?.every((width,index)=>width===widths[index]);
  if(widths.some(width=>width<=chartLeft+chartRight)||(sameWidths&&data.renderedZoom===data.zoom))return;
  const plotWidth=Math.min(...widths)-chartLeft-chartRight;
  if(!sameWidths&&data.series.length){
    const previous=data.zoom&&data.baseAxis;
    data.baseAxis=previous
      ? chartTimeAxis(previous.start,previous.end,plotWidth,true)
      : chartTimeAxis(data.first,data.last,plotWidth,data.useReportRange);
  }
  data.widths=widths;
  data.renderedZoom=data.zoom;
  const axis=data.zoom?chartTimeAxis(data.zoom.start,data.zoom.end,plotWidth,true,true):data.baseAxis;
  renderFluctuationChart(single,$("chartSingleLegend"),data.selected,data.metric,axis,widths[0],Boolean(data.zoom));
  renderFluctuationChart(all,$("chartAllLegend"),data.series,data.metric,axis,widths[1],Boolean(data.zoom));
  updateChartZoomControls(data.zoom);
}

function updateChartZoomControls(range){
  if(!range)stopChartPan();
  for(const id of ["chartSingle","chartAll"]){
    const target=$(id);
    target.classList.toggle("can-pan",Boolean(range&&target.querySelector(".chart-plot")));
  }
  $("chartResetZoom").disabled=!range;
  const label=$("chartZoomRange");
  label.hidden=!range;
  label.textContent=range?`${formatChartTooltipTime(range.start)} ~ ${formatChartTooltipTime(range.end)} KST`:"";
}

function resetChartZoom(){
  if(!fluctuationData?.zoom)return;
  fluctuationData.zoom=null;
  drawFluctuationCharts();
}

function chartPlotAtPointer(event){
  const rect=event.currentTarget.querySelector(".chart-plot")?.getBoundingClientRect();
  if(rect?.width&&event.clientX>=rect.left&&event.clientX<=rect.right&&event.clientY>=rect.top&&event.clientY<=rect.bottom)return rect;
  return null;
}

function clampChartStart(base,start,span){
  return Math.max(base.start,Math.min(base.end-span,Math.round(start)));
}

function scheduleChartDraw(){
  if(chartDrawFrame)return;
  chartDrawFrame=requestAnimationFrame(()=>{
    chartDrawFrame=0;
    drawFluctuationCharts();
  });
}

function zoomFluctuationChart(event){
  const data=fluctuationData,base=data?.baseAxis;
  if(chartPan||!base||!event.deltaY||event.ctrlKey||event.metaKey)return;
  const rect=chartPlotAtPointer(event);
  if(!rect)return;
  const range=data.zoom||base;
  const currentSpan=range.end-range.start,totalSpan=base.end-base.start;
  const delta=event.deltaY*(event.deltaMode===1?32:event.deltaMode===2?160:1);
  const factor=Math.exp(Math.max(-240,Math.min(240,delta))*0.0025);
  const span=Math.round(Math.min(totalSpan,Math.max(Math.min(5000,totalSpan),currentSpan*factor)));
  if(span===currentSpan)return;

  event.preventDefault();
  const position=(event.clientX-rect.left)/rect.width;
  const start=clampChartStart(base,range.start+position*(currentSpan-span),span);
  data.zoom=span===totalSpan?null:{start,end:start+span};
  scheduleChartDraw();
}

function startChartPan(event){
  const data=fluctuationData;
  if(chartPan||!data?.zoom||!event.isPrimary||event.button!==0)return;
  const rect=chartPlotAtPointer(event);
  if(!rect)return;
  const target=event.currentTarget;
  event.preventDefault();
  // Capture on the chart container because redraws replace its SVG.
  target.setPointerCapture(event.pointerId);
  const {start,end}=data.zoom;
  chartPan={target,data,pointerId:event.pointerId,clientX:event.clientX,width:rect.width,start,span:end-start,moving:false};
}

function moveChartPan(event){
  const pan=chartPan;
  if(pan?.pointerId!==event.pointerId)return;
  if(event.pointerType==="mouse"&&!(event.buttons&1)){
    stopChartPan(event);
    return;
  }
  const dx=event.clientX-pan.clientX;
  if(!pan.moving){
    if(Math.abs(dx)<4)return;
    pan.moving=true;
    pan.target.classList.add("is-panning");
    pan.target.querySelector(".chart-tooltip")?.setAttribute("hidden","");
  }
  const data=pan.data;
  const start=clampChartStart(data.baseAxis,pan.start-dx*pan.span/pan.width,pan.span);
  if(start===data.zoom.start)return;
  data.zoom={start,end:start+pan.span};
  scheduleChartDraw();
}

function stopChartPan(event){
  const pan=chartPan;
  if(!pan||(event&&pan.pointerId!==event.pointerId))return;
  chartPan=null;
  pan.target.classList.remove("is-panning");
  if(pan.target.hasPointerCapture(pan.pointerId))pan.target.releasePointerCapture(pan.pointerId);
}

async function refreshFluctuationCharts(){
  if(!lastReportResult)return;
  const metric=$("chartMetric").value||"illuminance";
  const devId=$("chartDevice").value||"";
  const report=lastReportResult;
  const eventsOnly=isPresenceMetric(metric);
  const seq=++chartRequestSeq;
  const info=chartMetricInfo(metric);
  $("chartSingleMeta").textContent=`${info.label} Raw History 불러오는 중…`;
  $("chartAllMeta").textContent=`전체 Device ${info.label} 비교 불러오는 중…`;

  try{
    const modes=eventsOnly?"presence,absence":metric;
    const q=new URLSearchParams({deviceId:"__ALL__",modes,jobId:report.jobId||""});
    const all=await getJSON("/api/raw?"+q);
    if(seq!==chartRequestSeq)return;

    const devLabel=$("chartDevice").selectedOptions[0]?.textContent||devId;
    const byDevice=new Map();
    let first=Infinity,last=-Infinity;
    for(const r of all.rows||[]){
      const v=rawNumericValue(r,metric),t=parseChartTime(r.time);
      if(v===null||t===null)continue;
      const key=String(r.deviceId||r.device||"Device");
      if(!byDevice.has(key)){
        byDevice.set(key,{name:r.device||key,color:chartColors[byDevice.size%chartColors.length],points:[],intervals:[],minV:Infinity,maxV:-Infinity});
      }
      const item=byDevice.get(key);
      const source=eventsOnly?JSON.stringify([r.component||"main",r.capability,r.attribute]):"";
      item.points.push({t,v,source,label:rawChartEventLabel(r,metric)});
      item.minV=Math.min(item.minV,v);
      item.maxV=Math.max(item.maxV,v);
      first=Math.min(first,t);
      last=Math.max(last,t);
    }
    const showState=value=>metric==="presence_absence"||value===Number(metric==="presence");
    const series=[];
    let count=0;
    for(const item of byDevice.values()){
      item.points.sort((a,b)=>a.t-b.t);
      if(eventsOnly){
        item.intervals=chartStateIntervals(item.points).filter(span=>showState(span.v)||showState(span.nextV));
        item.points=item.points.filter(point=>showState(point.v));
      }
      if(!item.points.length)continue;
      series.push(item);
      count+=item.points.length;
    }
    const selected=byDevice.get(devId);
    const reportStart=parseChartTime(report.startDate),reportEnd=parseChartTime(report.endDate);
    const useReportRange=eventsOnly&&reportStart!==null&&reportEnd!==null&&reportStart<reportEnd;
    const previous=fluctuationData;
    const preserveZoom=series.length&&previous?.report===report&&(previous.metric===metric||(eventsOnly&&isPresenceMetric(previous.metric)));
    stopChartPan();
    fluctuationData={
      series,selected:selected?.points.length?[{...selected,name:devLabel}]:[],metric,useReportRange,report,
      first:useReportRange?reportStart:first,last:useReportRange?reportEnd:last,
      zoom:preserveZoom?previous.zoom:null,baseAxis:preserveZoom?previous.baseAxis:null
    };
    drawFluctuationCharts();
    $("chartSingleMeta").textContent=`${devLabel||"Device"} · ${info.label} · ${selected?.points.length||0}건`;
    const noHumidity=metric==="humidity"?devicesWithoutHumidityHistory(report,byDevice):[];
    const missing=noHumidity.length?` · 이 기간 습도 기록 없음 ${noHumidity.join(", ")}`:"";
    $("chartAllMeta").textContent=`${info.label} · ${series.length}개 Device · ${count}건${missing}`;

  }catch(e){
    if(seq!==chartRequestSeq)return;
    fluctuationData=null;
    updateChartZoomControls(null);
    for(const kind of ["Single","All"]){
      $("chart"+kind).innerHTML=`<div class="fluct-empty">${esc(e.message)}</div>`;
      $("chart"+kind+"Legend").innerHTML="";
      $("chart"+kind+"Meta").textContent=`${info.label} 기록 조회 실패`;
    }
  }
}

function devicesWithoutHumidityHistory(report,byDevice){
  const humidityIds=new Set((inventory?.devices||[])
    .filter(device=>(device.components||[]).some(component=>(component.capabilities||[])
      .some(capability=>capability.id==="relativeHumidityMeasurement")))
    .map(device=>device.deviceId));
  return (report.devices||[])
    .filter(device=>humidityIds.has(device.deviceId)&&!byDevice.has(device.deviceId))
    .map(device=>device.label||device.deviceId);
}

async function postJSON(url,data,signal){
  let r;
  try{
    r=await fetch(url,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data),cache:"no-store",signal});
  }catch(e){throw new Error("Python 서버 연결이 끊겼습니다.")}
  let j={};try{j=await r.json()}catch(e){throw new Error("서버 응답 해석 실패")}
  if(!r.ok)throw new Error(j.error||`HTTP ${r.status}`);
  return j;
}

function currentCameraParams(){
  return {
    location:$('location')?.value||'',
    room:selectedRoomId||'',
    reportStart:lastReportResult?.startDate||$('start')?.value||'',
    reportEnd:lastReportResult?.endDate||$('end')?.value||'',
    limit:String(lastReportResult?.limitPerDevice||$('limit')?.value||DEFAULT_DEVICE_LIMIT)
  };
}

const cameraToleranceInputs={
  entryBeforeSeconds:'cameraEntryBefore',
  entryAfterSeconds:'cameraEntryAfter',
  exitBeforeSeconds:'cameraExitBefore',
  exitAfterSeconds:'cameraExitAfter'
};

let idleCameraCheckSeq=0;
let idleCameraKnownRoomKey="";
let idleCameraKnownLinked=false;
let idleCameraLinkState="unlinked";
function setIdleSpecialDayCameraState(state,detail="",forceClear=false){
  idleCameraLinkState=state;
  const inputs=[$("idleApplyWeekends"),$("idleApplyHolidays")];
  const linked=state==="linked";
  const roomKey=`${$("location")?.value||""}/${selectedRoomId||""}`;
  const enteringLinked=linked&&(forceClear||roomKey!==idleCameraKnownRoomKey||!idleCameraKnownLinked);
  const selected=enteringLinked&&inputs.some(input=>input.checked);
  if(enteringLinked)inputs.forEach(input=>input.checked=false);
  if(state==="linked"||state==="unlinked"){
    idleCameraKnownRoomKey=roomKey;
    idleCameraKnownLinked=linked;
  }
  inputs.forEach(input=>input.disabled=linked||state==="checking"||state==="error");

  const note=$("idleCameraSpecialNotice");
  note.hidden=state==="unlinked";
  note.textContent=state==="linked"
    ?"카메라 연동 Room에서는 매일 시작·종료 및 주말·공휴일 시간 설정을 적용하지 않습니다."
    :state==="checking"
      ?"선택한 Room의 카메라 연동 상태를 확인 중입니다."
      :state==="error"
        ?`카메라 연동 상태를 확인하지 못했습니다. 확인 전까지 옵션을 사용할 수 없습니다. ${detail}`
        :"";
  updateIdleDailyTimeFields();
  $("idleAnalyzeBtn").disabled=!idleReportIsSelected()||idleCameraStateBlocksAnalysis();
  $("idleHint").textContent=idleFormHint();
  if(selected){
    clearIdleResults("카메라 연동 설정으로 매일 및 주말·공휴일 시간 설정을 적용하지 않습니다.");
    saveDashboardView();
  }
  return selected;
}

async function refreshIdleSpecialDayCameraState(){
  const locationId=$("location")?.value||"";
  const roomId=selectedRoomId;
  const requestSeq=++idleCameraCheckSeq;
  if(!locationId||!roomId){
    setIdleSpecialDayCameraState("unlinked");
    return;
  }
  setIdleSpecialDayCameraState("checking");
  try{
    const q=new URLSearchParams({location:locationId,room:roomId});
    const r=await getJSON("/api/camera-config?"+q);
    if(requestSeq!==idleCameraCheckSeq||locationId!==$("location").value||roomId!==selectedRoomId)return;
    const cleared=setIdleSpecialDayCameraState(r.config?.cameraDeviceId?"linked":"unlinked");
    if(cleared)msg("카메라 연동 Room에서는 매일 및 주말·공휴일 시간 설정이 미적용됩니다.","info");
  }catch(e){
    if(requestSeq!==idleCameraCheckSeq||locationId!==$("location").value||roomId!==selectedRoomId)return;
    setIdleSpecialDayCameraState("error",e.message);
  }
}

async function openCameraConfig(){
  const x=currentCameraParams();
  if(!x.location||!x.room){msg("먼저 Location과 Room을 선택하세요.","warn");return;}
  try{
    const q=new URLSearchParams({location:x.location,room:x.room});
    const r=await getJSON('/api/camera-config?'+q);
    if(x.location===$("location").value&&x.room===selectedRoomId){
      ++idleCameraCheckSeq;
      const cleared=setIdleSpecialDayCameraState(r.config?.cameraDeviceId?"linked":"unlinked");
      if(cleared)msg("카메라 연동 Room에서는 매일 및 주말·공휴일 시간 설정이 미적용됩니다.","info");
    }
    $('cameraConfigRoom').textContent=`${r.locationName||''} · ${r.roomName||''}`;
    const sel=$('cameraDeviceSelect');
    sel.innerHTML='<option value="">카메라 선택</option>'+(r.devices||[]).map(d=>`<option value="${esc(d.deviceId)}">${esc([d.label,d.room,d.type].filter(Boolean).join(" · "))}</option>`).join('');
    const currentId=r.config?.cameraDeviceId||'';
    sel.value=currentId;
    const rules=$("cameraRules");
    const descriptions={
      primary:"기준 카메라에 사람 감지·해제 기록이 전혀 없으면 보조 카메라 중 한 대라도 감지할 때 재실로 판단합니다.",
      any:"한 대라도 감지하면 재실, 모두 해제되면 무인 후보로 판단합니다.",
      all:"모두 동시에 감지하는 동안만 재실입니다. 한 대라도 해제하면 무인 후보로 판단합니다."
    };
    const choices=Array.from(rules.querySelectorAll("input"));
    (choices.find(el=>el.value===r.config?.cameraRule)||choices.find(el=>el.value==="primary")).checked=true;
    rules.onchange=()=>{$("cameraRuleHint").textContent=descriptions[rules.querySelector("input:checked").value];};
    rules.onchange();
    const aux=$('cameraAux');
    aux.innerHTML=(r.devices||[]).filter(d=>d.isCamera).map(d=>
      `<label style="display:flex;align-items:center;gap:5px"><input style="width:auto" type="checkbox" value="${esc(d.deviceId)}" ${r.config?.auxCameraIds?.includes(d.deviceId)?'checked':''}>${esc(d.label)} · ${esc(d.room)}</label>`).join('')||'사용 가능한 카메라 없음';
    sel.onchange=()=>{
      for(const input of aux.querySelectorAll('input')){
        input.disabled=!sel.value||sel.value===input.value;
        if(input.disabled)input.checked=false;
      }
    };
    sel.onchange();
    const currentDevice=(r.devices||[]).find(d=>d.deviceId===currentId);
    $('cameraCurrentLink').textContent=currentId
      ? `현재 연동: ${currentDevice?[currentDevice.label,currentDevice.room].filter(Boolean).join(" · "):currentId}`
      : '현재 연동: 없음';
    const helpers=(r.devices||[]).filter(d=>r.config?.auxCameraIds?.includes(d.deviceId));
    if(helpers.length)$('cameraCurrentLink').textContent+=" · 보조 "+helpers.map(d=>d.label).join(", ");
    $('cameraUnlinkBtn').disabled=!currentId;
    $('cameraEventMode').value=r.config?.eventMode||'auto';
    if($('cameraAutoRecord'))$('cameraAutoRecord').checked=r.config?.autoRecordClips!==false;
    if($('cameraClipRetention'))$('cameraClipRetention').value=String(r.config?.clipRetentionDays??90);
    $('cameraMinGap').value=String(r.config?.minGapMinutes||120);
    for(const [field,id] of Object.entries(cameraToleranceInputs)){
      const input=$(id);
      input.value=r.config?.[field]??input.defaultValue;
    }
    $('cameraConfigModal').style.display='flex';
  }catch(e){msg("카메라 연동 설정 불러오기 실패: "+e.message,"err");}
}
function closeCameraConfig(){$('cameraConfigModal').style.display='none';}

async function unlinkCameraConfig(){
  const x=currentCameraParams();
  const current=$('cameraCurrentLink')?.textContent||'현재 연동 카메라';
  if($('cameraUnlinkBtn')?.disabled)return;
  if(!confirm(`${current}\n\n이 Room의 카메라 연동을 해제하시겠습니까?`))return;

  const btn=$('cameraUnlinkBtn');
  const saveBtn=$('cameraConfigSaveBtn');
  btn.disabled=true;
  saveBtn.disabled=true;
  try{
    await postJSON('/api/camera-config',{
      locationId:x.location,
      roomId:x.room,
      cameraDeviceId:'',
      eventMode:'auto',
      minGapMinutes:Number($('cameraMinGap').value||120),
      searchMarginMinutes:360
    });
    if(x.location===$("location").value&&x.room===selectedRoomId){
      ++idleCameraCheckSeq;
      setIdleSpecialDayCameraState("unlinked");
      if(idleReportIsSelected())void loadPresenceTimeline(lastReportResult);
    }
    $('cameraDeviceSelect').value='';
    $('cameraCurrentLink').textContent='현재 연동: 없음';
    closeCameraConfig();
    clearIdleResults();
    msg('카메라 연동을 해제했습니다. 이후 두 자동 분석 방식에서 매일 설정한 시작·종료 시간이 적용됩니다.',"info");
  }catch(e){
    msg("카메라 연동 해제 실패: "+e.message,"err");
    btn.disabled=false;
  }finally{
    saveBtn.disabled=false;
  }
}

async function saveCameraConfig(){
  const x=currentCameraParams();
  const selectedCamera=$('cameraDeviceSelect').value||'';
  if(!selectedCamera){
    msg("연동할 카메라를 선택하세요. 기존 연동을 해제하려면 [카메라 연동 해제]를 누르세요.","warn");
    return;
  }
  const tolerances={};
  for(const [field,id] of Object.entries(cameraToleranceInputs)){
    const input=$(id);
    if(!input.reportValidity())return;
    tolerances[field]=input.valueAsNumber;
  }
  const btn=$('cameraConfigSaveBtn');btn.disabled=true;
  try{
    const r=await postJSON('/api/camera-config',{
      locationId:x.location,roomId:x.room,
      cameraDeviceId:selectedCamera,
      cameraRule:$('cameraRules').querySelector('input:checked').value,
      auxCameraIds:Array.from($('cameraAux').querySelectorAll('input:checked'),el=>el.value),
      autoRecordClips:$('cameraAutoRecord')?$('cameraAutoRecord').checked:true,
      clipRetentionDays:$('cameraClipRetention')?Number($('cameraClipRetention').value):90,
      eventMode:$('cameraEventMode').value||'auto',
      minGapMinutes:Number($('cameraMinGap').value||120),
      ...tolerances,
      searchMarginMinutes:360
    });
    if(x.location===$("location").value&&x.room===selectedRoomId){
      ++idleCameraCheckSeq;
      const cleared=setIdleSpecialDayCameraState(r.config?.cameraDeviceId?"linked":"unlinked","",true);
      if(cleared)msg("카메라 연동 Room에서는 매일 및 주말·공휴일 시간 설정이 미적용됩니다.","info");
      if(idleReportIsSelected())void loadPresenceTimeline(lastReportResult);
    }
    closeCameraConfig();
    clearIdleResults();
    const name=(r.devices||[]).find(d=>d.deviceId===r.config?.cameraDeviceId)?.label||'';
    msg(`카메라 연동 저장 완료 · ${name||r.config?.cameraDeviceId||'-'} · 보조 ${r.config?.auxCameraIds?.length||0}대`,"info");
  }catch(e){msg("카메라 연동 저장 실패: "+e.message,"err");}
  finally{btn.disabled=false;}
}

function applyCameraTime(targetId,timeText){
  const el=$(targetId);
  if(!el)return;
  $("idleMode").value="manual";
  el.value=String(timeText||"").replace(" ","T").slice(0,16);
  updateIdleForm();
  msg(`${targetId==='idleLastExit'?'마지막 실제 퇴실':'최초 실제 입실'}에 ${timeText} 적용`,"info");
}

let currentLive=null,cameraModalSeq=0;
const cameraPanels=[$("cameraRecordsWindow"),$("cameraLiveWindow")];
function cameraPositionKey(panel){
  return "cameraPosition."+panel.id+(innerWidth<=980?".narrow":".wide");
}
function placeCamera(panel,x,y){
  const left=Math.min(Math.max(8,x),Math.max(8,innerWidth-panel.offsetWidth-8));
  const top=Math.min(Math.max(8,y),Math.max(8,innerHeight-panel.offsetHeight-8));
  panel.style.left=left+"px";panel.style.top=top+"px";
}
function arrangeCameras(reset=false){
  const root=$("cameraHistoryModal");
  if(!root.style.display||root.style.display==="none")return;
  const solo=cameraPanels.some(p=>p.hidden);
  root.classList.toggle("solo",solo);
  for(const panel of cameraPanels){
    const key=cameraPositionKey(panel);
    let position;
    try{
      if(reset)localStorage.removeItem(key);
      else position=JSON.parse(localStorage.getItem(key));
    }catch{}
    if(panel.hidden)continue;
    const right=panel.id==="cameraLiveWindow",small=innerWidth<=980;
    const x=right&&!small?innerWidth-panel.offsetWidth-12:small?8:12;
    const y=small?(!right&&!solo?innerHeight/2+4:8):Math.min(78,innerHeight*.1);
    if(!Number.isFinite(position?.x)||!Number.isFinite(position?.y))position={x,y};
    placeCamera(panel,position.x,position.y);
  }
}
function raiseCamera(panel){
  for(const p of cameraPanels)p.style.zIndex=p===panel?"2":"1";
}
function showCameraWindow(id){
  $(id).hidden=false;arrangeCameras();raiseCamera($(id));
}
function hideCameraWindow(id){
  $(id).hidden=true;
  if(id==="cameraLiveWindow"){stopCameraLive();}
  if(cameraPanels.every(p=>p.hidden))closeCameraHistory();
  else arrangeCameras();
}
for(const panel of cameraPanels){
  const head=panel.querySelector(".extra-head");
  let drag=null;
  panel.addEventListener("pointerdown",()=>raiseCamera(panel));
  head.onpointerdown=e=>{
    if(e.button!==0||e.target.closest("button")||drag)return;
    const rect=panel.getBoundingClientRect();
    drag={id:e.pointerId,x:e.clientX-rect.left,y:e.clientY-rect.top};
    head.setPointerCapture(e.pointerId);e.preventDefault();
  };
  head.onpointermove=e=>{
    if(drag?.id===e.pointerId)placeCamera(panel,e.clientX-drag.x,e.clientY-drag.y);
  };
  head.onlostpointercapture=e=>{
    if(drag?.id!==e.pointerId)return;
    drag=null;
    try{localStorage.setItem(cameraPositionKey(panel),JSON.stringify({x:panel.offsetLeft,y:panel.offsetTop}));}catch{}
  };
  new ResizeObserver(()=>{
    if(panel.offsetWidth)placeCamera(panel,panel.offsetLeft,panel.offsetTop);
  }).observe(panel);
}
window.addEventListener("resize",()=>arrangeCameras());
function applyControls(state){
  for(const btn of $("camControls").querySelectorAll("[data-move]"))btn.disabled=!state.motor;
  $("camAdd").disabled=!state.canAdd;
  $("camTracking").disabled=state.tracking==null;
  $("camTracking").checked=state.tracking===true;
  const presets=$("camPresets");
  presets.replaceChildren(new Option("저장한 위치로 이동",""));
  for(const p of state.presets)presets.add(new Option(p.label,String(p.id)));
  presets.hidden=!state.presets.length;
}
async function cameraCommand(action,extra={}){
  const live=currentLive;
  if(!live?.id||live.busy)return;
  live.busy=true;
  const field=$("camControls"),msg=$("camCommandState");
  field.disabled=true;
  msg.textContent=action==="controls"?"제어 상태 확인 중…":"명령 전송 중…";
  try{
    const send=op=>videoRequest({action:op,deviceId:live.deviceId,id:live.id,...extra});
    const result=await send(action);
    if(currentLive!==live)return;
    if(action==="controls")applyControls(result);
    if(["tracking","savePreset"].includes(action)){
      await new Promise(resolve=>setTimeout(resolve,900));
      if(currentLive!==live)return;
      const state=await send("controls");
      if(currentLive!==live)return;
      applyControls(state);
    }
    live.ready=true;
    msg.textContent=action==="controls"?"":"명령 전송 완료";
  }catch(e){
    if(currentLive===live){
      msg.textContent=e.message;
      if(action==="tracking")$("camTracking").checked=!extra.enabled;
    }
  }finally{
    live.busy=false;
    if(currentLive===live)field.disabled=!live.ready;
  }
}
function addCameraPreset(){
  const label=prompt("현재 카메라 위치에 사용할 이름을 입력하세요 (최대 24자).")?.trim();
  if(label)cameraCommand("savePreset",{label});
}
for(const button of $("camControls").querySelectorAll("[data-move]")){
  button.onclick=()=>cameraCommand(button.dataset.move);
}
$("camPresets").onchange=e=>{
  if(e.target.value)cameraCommand("preset",{preset:Number(e.target.value)});
  e.target.value="";
};
$("camTracking").onchange=e=>cameraCommand("tracking",{enabled:e.target.checked});
function videoRequest(data,keepalive=false){
  return fetch("/api/camera-live",{method:"POST",headers:{"Content-Type":"application/json","X-Presence-Action":"camera-live"},
    body:JSON.stringify(data),keepalive,cache:"no-store"}).then(async response=>{
    const result=await response.json();
    if(!response.ok)throw new Error(result.error||"영상 요청 실패");
    return result;
  });
}
function cameraRouteChanged(clearDiag=false){
  const route=$("liveRoute").value;
  $("stunNotice").hidden=route!=="stun";
  if(clearDiag&&!currentLive)$("liveDiagnostic").textContent="재생 시 연결 단계가 표시됩니다.";
}
$("liveRoute").onchange=()=>cameraRouteChanged(true);
function cameraIceOptions(){
  const base={bundlePolicy:"max-bundle",iceServers:[]};
  const route=$("liveRoute").value;
  if(route==="stun"&&!$("t1StunOption").disabled)base.iceServers=[{urls:"stun:stun.st-av.net"}];
  return base;
}
function cameraDiagnostic(live){
  if(currentLive!==live)return;
  const pc=live.pc;
  const types=[...live.types].join(", ")||"없음";
  const errors=[...live.iceErrors].join(", ");
  $("liveDiagnostic").textContent=[
    "카메라 응답 "+(pc.remoteDescription?"수신":live.id?"대기":"준비"),
    "내 연결 후보 "+types,"카메라 후보 "+live.remoteCount+"개",
    "ICE "+pc.iceConnectionState,(errors?"ICE 오류 "+errors:""),
    live.readyFrame?"영상 재생 중":"영상 대기"
  ].filter(Boolean).join(" · ");
}
function onLiveCameraChange(){
  const wasActive=!!currentLive;
  stopCameraLive();
  if(wasActive&&$("liveCamera").value)startCameraLive();
}
function stopCameraLive(message=""){
  const live=currentLive;
  if(live)cameraDiagnostic(live);
  currentLive=null;
  $("liveNetworkOptions").disabled=false;
  $("t1StunOption").disabled=$("liveCamera").selectedOptions[0]?.dataset.t1!=="1";
  if($("t1StunOption").disabled&&$("liveRoute").value==="stun")$("liveRoute").value="direct";
  cameraRouteChanged();
  if(live){
    clearTimeout(live.timeout);
    clearTimeout(live.disconnectTimer);
    live.pc.close();
    if(live.id)videoRequest({action:"end",deviceId:live.deviceId,id:live.id},true).catch(()=>{});
  }
  const video=$("liveVideo");
  video.srcObject=null;video.hidden=true;
  $("livePlaceholder").hidden=false;
  $("camControls").disabled=true;
  applyControls({presets:[]});
  $("camCommandState").textContent="라이브 연결 후 카메라를 조작할 수 있습니다.";
  $("liveStop").disabled=true;
  if($("liveRecord")){$("liveRecord").disabled=true;$("liveRecord").textContent="● 10초 녹화";}
  $("liveStart").disabled=!$("liveCamera").value;
  $("liveState").textContent=message;
}
window.addEventListener("pagehide",()=>{stopCameraLive();});
async function startCameraLive(){
  stopCameraLive();
  const deviceId=$("liveCamera").value;
  if(!deviceId)return;
  if(!window.RTCPeerConnection){stopCameraLive("이 브라우저는 WebRTC를 지원하지 않습니다.");return;}
  let pc;
  try{pc=new RTCPeerConnection(cameraIceOptions());}
  catch(e){$("liveNetwork").open=true;stopCameraLive(e.message);return;}
  const live=currentLive={deviceId,pc,types:new Set(),iceErrors:new Set(),remoteCount:0};
  $("liveNetworkOptions").disabled=true;
  pc.onicecandidate=e=>{
    if(e.candidate)live.types.add(e.candidate.type||"unknown");
    cameraDiagnostic(live);
  };
  pc.onicecandidateerror=e=>{live.iceErrors.add(e.errorCode);cameraDiagnostic(live);};
  pc.oniceconnectionstatechange=()=>cameraDiagnostic(live);
  cameraDiagnostic(live);
  $("liveStart").disabled=true;$("liveStop").disabled=false;
  $("liveState").textContent="카메라 연결 중…";
  live.timeout=setTimeout(()=>{
    if(currentLive===live)stopCameraLive(live.lastError||
      (pc.remoteDescription?"카메라 응답 수신 후 미디어 연결 시간 초과":"카메라 응답 대기 시간 초과"));
  },45000);
  const video=$("liveVideo");
  pc.ontrack=e=>{
    if(currentLive!==live||e.track.kind!=="video")return;
    video.srcObject=new MediaStream([e.track]);video.hidden=false;video.play().catch(()=>{});
    video.onplaying=()=>{
      if(currentLive!==live)return;
      clearTimeout(live.timeout);
      live.readyFrame=true;
      cameraDiagnostic(live);
      $("liveState").textContent="● LIVE · 영상 수신 중";
      $("livePlaceholder").hidden=true;
      if($("liveRecord")&&window.MediaRecorder)$("liveRecord").disabled=false;
      if(!live.ready)cameraCommand("controls");
    };
    e.track.onended=()=>{if(currentLive===live)stopCameraLive("카메라 송출 종료");};
  };
  pc.onconnectionstatechange=()=>{
    if(currentLive!==live)return;
    clearTimeout(live.disconnectTimer);
    const fail=()=>{
      if(currentLive!==live)return;
      $("liveNetwork").open=true;
      stopCameraLive(live.readyFrame?"영상 연결이 끊겼습니다.":"영상 경로 연결 실패 · 연결 진단을 확인하세요.");
    };
    if(pc.connectionState==="failed")fail();
    else if(pc.connectionState==="disconnected")live.disconnectTimer=setTimeout(fail,5000);
  };
  try{
    pc.addTransceiver("video",{direction:"recvonly"});
    // Match the T1 answer without requesting microphone access or attaching a local track.
    pc.addTransceiver("audio",{direction:"sendrecv"});
    await pc.setLocalDescription(await pc.createOffer());
    if(pc.iceGatheringState!=="complete")await new Promise(resolve=>{
      pc.onicegatheringstatechange=()=>{if(pc.iceGatheringState==="complete")resolve();};
      setTimeout(resolve,4000);
    });
    if(currentLive!==live)return;
    const {id}=await videoRequest({action:"offer",deviceId,sdp:pc.localDescription.sdp});
    if(currentLive!==live){videoRequest({action:"end",deviceId,id},true).catch(()=>{});return;}
    live.id=id;
    cameraDiagnostic(live);
    const seen=new Set();
    let waitMs=1500;
    while(currentLive===live&&pc.connectionState!=="connected"){
      await new Promise(resolve=>setTimeout(resolve,waitMs));
      if(currentLive!==live||pc.connectionState==="connected")break;
      let result;
      try{
        result=await videoRequest({action:"status",deviceId,id});
      }catch(e){
        if(currentLive!==live||pc.connectionState==="connected")break;
        if(!(e instanceof TypeError||e instanceof SyntaxError))throw e;
        result={retryMs:2500,reason:"서버 응답 지연"};
      }
      if(currentLive!==live||pc.connectionState==="connected")break;
      if(result.retryMs){
        waitMs=Math.min(result.retryMs,45000);
        live.lastError=result.reason;
        $("liveState").textContent=result.reason+" · "+Math.ceil(waitMs/1000)+"초 후 재시도";
        continue;
      }
      waitMs=2000;
      live.lastError="";
      const {sdp,ice}=result;
      if(sdp&&!pc.remoteDescription){
        live.remoteCount=(sdp.match(/^a=candidate:/gm)||[]).length;
        await pc.setRemoteDescription({type:"answer",sdp});
        cameraDiagnostic(live);
        if(currentLive!==live||pc.connectionState==="connected")break;
        $("liveState").textContent="카메라 응답 확인 · 영상 연결 중…";
      }
      if(pc.remoteDescription&&ice?.candidate&&!seen.has(ice.candidate)){
        seen.add(ice.candidate);await pc.addIceCandidate(ice);
      }
      // T1 includes its ICE candidates in the answer. No CLI polling is needed after that.
      if(pc.remoteDescription?.sdp.includes("a=candidate:"))break;
    }
  }catch(e){if(currentLive===live)stopCameraLive("연결 실패 · "+e.message);}
}

function openClipPlayer(clipId,label,timeText){
  const url="/api/camera-clips?id="+encodeURIComponent(clipId);
  $("clipPlayerTitle").textContent=[label,timeText].filter(Boolean).join(" · ");
  $("clipPlayerDownload").href=url;
  $("clipPlayerBox").hidden=false;
  const v=$("clipPlayerVideo");
  v.src=url;
  v.play().catch(()=>{});
}
function closeClipPlayer(){
  const v=$("clipPlayerVideo");
  if(v){v.pause();v.removeAttribute("src");v.load();}
  if($("clipPlayerBox"))$("clipPlayerBox").hidden=true;
}
async function recordLiveClip(){
  const live=currentLive,video=$("liveVideo"),btn=$("liveRecord");
  if(!live||!live.readyFrame||!video?.srcObject||!window.MediaRecorder)return;
  if(live.recording)return;
  live.recording=true;
  btn.disabled=true;
  const chunks=[];
  let mr;
  try{
    const opts=MediaRecorder.isTypeSupported("video/webm;codecs=vp8")?{mimeType:"video/webm;codecs=vp8"}:{};
    mr=new MediaRecorder(video.srcObject,opts);
  }catch(e){
    live.recording=false;btn.disabled=false;
    $("liveState").textContent="녹화 시작 실패 · "+e.message;
    return;
  }
  mr.ondataavailable=e=>{if(e.data&&e.data.size>0)chunks.push(e.data);};
  let left=10;
  btn.textContent="● 녹화 "+left+"초";
  const tick=setInterval(()=>{left--;if(left>0)btn.textContent="● 녹화 "+left+"초";},1000);
  const done=new Promise(resolve=>{mr.onstop=resolve;});
  const startAt=new Date();
  mr.start(1000);
  setTimeout(()=>{try{if(mr.state!=="inactive")mr.stop();}catch(_){}},10000);
  await done;
  clearInterval(tick);
  const blob=new Blob(chunks,{type:mr.mimeType||"video/webm"});
  btn.textContent="저장 중…";
  try{
    const pad=n=>String(n).padStart(2,"0");
    const ts=`${startAt.getFullYear()}-${pad(startAt.getMonth()+1)}-${pad(startAt.getDate())} ${pad(startAt.getHours())}:${pad(startAt.getMinutes())}:${pad(startAt.getSeconds())}`;
    const camName=($("liveCamera").selectedOptions[0]?.textContent||"").split(" · ")[0];
    const resp=await fetch("/api/camera-clips?"+new URLSearchParams({deviceId:live.deviceId,label:camName,eventType:"manual",eventTime:ts,duration:"10"}),{
      method:"POST",
      headers:{"Content-Type":"video/webm","X-Presence-Action":"camera-clip"},
      body:blob
    });
    const res=await resp.json();
    if(!resp.ok)throw new Error(res.error||"영상 저장 실패");
    $("liveState").textContent="● LIVE · 10초 영상 저장 완료 ("+res.relPath+")";
  }catch(e){
    $("liveState").textContent="영상 저장 실패 · "+e.message;
  }finally{
    if(currentLive===live){live.recording=false;btn.disabled=false;}
    btn.textContent="● 10초 녹화";
  }
}
async function openCameraHistory(){
  const x=currentCameraParams(),seq=++cameraModalSeq;
  closeClipPlayer();
  stopCameraLive();
  $("liveCamera").innerHTML="";
  $("liveStart").disabled=true;
  $("cameraHistoryModal").style.display="block";
  for(const panel of cameraPanels)panel.hidden=false;
  arrangeCameras();
  $("cameraHistoryRows").innerHTML="";
  $("cameraHistoryMeta").textContent="기록 조회 중…";
  try{
    const config=await getJSON("/api/camera-config?"+new URLSearchParams({location:x.location,room:x.room}));
    if(seq!==cameraModalSeq)return;
    const ids=[config.config.cameraDeviceId,...(config.config.auxCameraIds||[])];
    const cams=config.devices.filter(d=>d.live&&(d.sameRoom||ids.includes(d.deviceId)));
    for(const d of cams){
      const option=new Option([d.label,d.room].join(" · "),d.deviceId);
      option.dataset.t1=d.t1?"1":"0";
      $("liveCamera").add(option);
    }
    if(cams.some(d=>d.deviceId===ids[0]))$("liveCamera").value=ids[0];
    stopCameraLive(cams.length?"재생을 누르면 실시간 영상이 열립니다.":"연결 가능한 WebRTC 카메라 없음");
    if(!idleReportIsSelected()||!ids[0]){
      $("cameraHistoryMeta").textContent="이벤트 기록은 기준 카메라 연동 및 리포트 조회 후 확인할 수 있습니다.";return;
    }
    const q=new URLSearchParams({location:x.location,room:x.room,reportStart:x.reportStart,reportEnd:x.reportEnd,limit:x.limit});
    const r=await getJSON('/api/camera-events?'+q);
    if(seq!==cameraModalSeq)return;
    $('cameraHistoryMeta').textContent=[r.camera,r.cameraRoomName,`${r.familyLabel} 기준`,`${r.count}건`].filter(Boolean).join(" · ");
    $('cameraHistoryRows').innerHTML=(r.rows||[]).map(e=>`<tr>
      <td>${esc(e.time)}</td><td>${esc(e.camera)}</td>
      <td class="${e.positive?'camera-positive':'camera-negative'}">${e.positive?'감지':'해제'}</td>
      <td>${esc(e.capability)}</td><td>${esc(e.attribute)}</td><td>${esc(e.value)}</td>
      <td>${e.clipId?`<button type="button" class="ghost" onclick="openClipPlayer(${Number(e.clipId)},'${esc(e.camera)}','${esc(e.time)}')">▶ ${e.clipDuration||10}초</button>`:'-'}</td>
      <td>${e.family==='person'
        ? (e.positive
            ? `<button type="button" class="ghost" onclick="applyCameraTime('idleFirstEntry','${esc(e.time)}')">입실 적용</button>`
            : `<button type="button" class="ghost" onclick="applyCameraTime('idleLastExit','${esc(e.time)}')">퇴실 적용</button>`)
        : (e.family==='motion' ? esc(e.role||'-') : (e.positive?'입실 후보':'퇴실 후보'))}</td>
    </tr>`).join('')||'<tr><td colspan="7" style="text-align:center">인식 가능한 카메라 Event 없음</td></tr>';
  }catch(e){if(seq===cameraModalSeq)$("cameraHistoryMeta").textContent="기록 확인 실패 · "+e.message;}
}
function closeCameraHistory(){++cameraModalSeq;closeClipPlayer();stopCameraLive();$('cameraHistoryModal').style.display='none';}

let idleResult=null;
let idlePrevious=null;
let idlePreviousError="";
let idleView="period";
let idleTrendHour="";
let idleAnalysisSeq=0;
let idleAnalysisParams=null;
let idleReviewSaving=false;
const idleSummarySelections=new Map();
const idleFormFields=["idleMode","idleRangeMode","idleRangeStart","idleRangeEnd","idleDailyStart","idleDailyEnd","idleApplyWeekends","idleApplyHolidays","idleLastExit","idleFirstEntry"];

function formatIdleDuration(seconds){
  const total=Math.max(0,Math.round(Number(seconds)||0));
  if(!total)return "0분";
  if(total<60)return `${total}초`;
  const hours=Math.floor(total/3600);
  const minutes=Math.floor((total%3600)/60);
  return [hours?`${hours}시간`:"",minutes?`${minutes}분`:""].filter(Boolean).join(" ");
}

function idleDateText(value){
  return String(value||"").replace("T"," ");
}

function idleReportIsSelected(){
  return lastReportResult?.selectedRoomId===selectedRoomId &&
    lastReportResult?.selectedLocationId===$("location").value;
}

function idleCameraStateBlocksAnalysis(){
  return $("idleMode").value!=="manual"&&["checking","error"].includes(idleCameraLinkState);
}

function updateIdleDailyTimeFields(){
  const ignored=idleCameraLinkState==="linked"&&$("idleMode").value!=="manual";
  $("idleDailyStart").disabled=ignored;
  $("idleDailyEnd").disabled=ignored;
  $("idleDailyStartLabel").textContent=ignored
    ?"매일 무인 시작 (카메라 연동 시 미적용)"
    :"매일 무인 시작";
  $("idleDailyEndLabel").textContent=ignored
    ?"매일 무인 종료 (카메라 연동 시 미적용)"
    :"매일 무인 종료";
}

function idleFormHint(){
  if(!idleReportIsSelected())return "선택한 Room의 리포트를 먼저 조회하세요.";
  if(lastReportResult.cameraPreparation==="loading")return "기준 카메라의 이전 기록을 준비하고 있습니다…";
  if(lastReportResult.cameraPreparation==="failed")return "오탐 분석을 시작하면 기준 카메라 기록 보충을 다시 시도합니다.";
  if($("idleMode").value==="manual"){
    return "실제 퇴실·입실 시각을 입력하면 연속 무인구간 한 건으로 집계합니다.";
  }
  const rangeNote=$("idleRangeMode").value==="custom"?"기간 시작일과 종료일을 모두 포함합니다. ":"";
  if(idleCameraLinkState==="checking")return "카메라 연동 상태를 확인한 뒤 분석을 시작할 수 있습니다.";
  if(idleCameraLinkState==="error")return "카메라 연동 상태를 확인할 수 없어 분석을 시작할 수 없습니다.";
  if(idleCameraLinkState==="linked"){
    return rangeNote+"카메라 연동 중. 자동·매일 분석은 날짜별 가장 긴 카메라 퇴실·입실 구간을 적용합니다.";
  }
  if($("idleMode").value==="camera"){
    return rangeNote+"카메라 미연동 상태에서는 매일 설정한 시작·종료 시간으로 분석합니다.";
  }
  return rangeNote+"자정을 넘는 무인시간은 무인 시작일에 합산합니다.";
}

function watchCameraPreparation(report){
  if(report.cameraPreparation!=="loading")return;
  setTimeout(async()=>{
    if(report!==lastReportResult)return;
    const params=new URLSearchParams({id:report.jobId,preparation:"1"});
    const job=await getJSON("/api/report/job?"+params).catch(()=>null);
    if(report!==lastReportResult)return;
    const previousHint=idleFormHint();
    report.cameraPreparation=job?.cameraPreparation||"";
    if($("idleHint").textContent===previousHint)$("idleHint").textContent=idleFormHint();
    watchCameraPreparation(report);
  },1200);
}

function clearIdleResults(message){
  idleAnalysisSeq++;
  idleAnalysisParams=null;
  idleResult=null;
  idlePrevious=null;
  idlePreviousError="";
  if($("idleExplanationDialog").open)$("idleExplanationDialog").close();
  $("idleSummaryPicker").open=false;
  $("idleResults").hidden=true;
  $("idleDetailBox").open=false;
  $("idleTrendBox").open=false;
  idleTrendHour="";
  $("idleTrendDevice").value="";
  $("idleTrendStatus").value="all";
  $("idleAnalyzeBtn").disabled=!idleReportIsSelected()||idleCameraStateBlocksAnalysis();
  $("idleHint").textContent=message||idleFormHint();
}

function updateIdleForm(persist=true){
  const mode=$("idleMode").value;
  $("idleManualFields").hidden=mode!=="manual";
  $("idleScheduleFields").hidden=mode==="manual";
  $("idleSpecialDayOptions").hidden=mode!=="schedule";
  const custom=$("idleRangeMode").value==="custom";
  $("idleCustomRange").hidden=!custom;
  if(custom&&idleReportIsSelected())defaultIdleCustomDates(lastReportResult);
  updateIdleDailyTimeFields();
  clearIdleResults();
  if(persist)saveDashboardView();
}

function defaultIdleCustomDates(r){
  if(!$("idleRangeStart").value)$("idleRangeStart").value=r.startDate.slice(0,10);
  if(!$("idleRangeEnd").value)$("idleRangeEnd").value=r.endDate.slice(0,10);
}

function resetIdleAnalysisForReport(r){
  $("idleReportRange").textContent=r
    ? `리포트 조회 ${idleDateText(r.startDate)} ~ ${idleDateText(r.endDate)}`
    : "리포트 조회 후 사용";
  if(r){
    for(const id of ["idleLastExit","idleFirstEntry"]){
      $(id).min=r.startDate;
      $(id).max=r.endDate;
    }
    for(const id of ["idleRangeStart","idleRangeEnd"]){
      $(id).min=r.startDate.slice(0,10);
      $(id).max=r.endDate.slice(0,10);
    }
    if($("idleRangeMode").value==="custom")defaultIdleCustomDates(r);
  }
  clearIdleResults();
}

function idleAnalysisOptions(report){
  if(!idleReportIsSelected()){
    throw new Error("선택한 Room의 리포트를 먼저 조회하세요.");
  }
  const mode=$("idleMode").value;
  const manual=mode==="manual";
  const params={idleMode:mode};
  if(!manual){
    if(["checking","error"].includes(idleCameraLinkState)){
      throw new Error("카메라 연동 상태를 확인한 뒤 다시 시도하세요.");
    }
    if(idleCameraLinkState!=="linked"){
      params.dailyStart=$("idleDailyStart").value;
      params.dailyEnd=$("idleDailyEnd").value;
      if(!params.dailyStart||!params.dailyEnd)throw new Error("매일 적용할 시작과 종료 시간을 입력하세요.");
    }
    if(mode==="schedule"&&idleCameraLinkState!=="linked"){
      params.applyWeekends=$("idleApplyWeekends").checked?"1":"0";
      params.applyHolidays=$("idleApplyHolidays").checked?"1":"0";
    }
  }

  if(manual||$("idleRangeMode").value==="custom"){
    const start=$(manual?"idleLastExit":"idleRangeStart").value;
    const end=$(manual?"idleFirstEntry":"idleRangeEnd").value;
    if(!start||!end){
      throw new Error(manual?"실제 퇴실·입실 일시를 모두 입력하세요.":"기간 시작일과 종료일을 모두 입력하세요.");
    }
    if(manual?end<=start:end<start){
      throw new Error(manual?"입실 일시는 퇴실 일시보다 이후여야 합니다.":"종료일은 시작일과 같거나 이후여야 합니다.");
    }
    const first=manual?report.startDate:report.startDate.slice(0,10);
    const last=manual?report.endDate:report.endDate.slice(0,10);
    if(start<first||end>last){
      throw new Error("분석 기간은 상단 리포트 조회 범위 안에 있어야 합니다.");
    }
    params.analysisStart=start;
    params.analysisEnd=end;
  }
  return params;
}

function idleDayRows(result){
  return [...result.daily,...(result.unresolved||[])].sort((a,b)=>a.date.localeCompare(b.date));
}

function showIdleView(view,day){
  idleView=view;
  if(day)$("idleDay").value=day;
  renderIdleResults();
  if(day)$("idleDayView").focus();
  saveDashboardView();
}

function idlePreviousPeriod(){
  return `${idleDateText(idlePrevious.start)} ~ ${idleDateText(idlePrevious.end)} KST`;
}

function idlePreviousCell(row){
  if(!idlePrevious)return idlePreviousError?"확인 불가":"조회 중…";
  if(idlePrevious.unavailableReason)return "확인 불가";
  const record=idlePrevious.byDevice.get(row.deviceId);
  if(!record)return "—";
  const excluded=record.excludedEvents.length;
  const pending=record.pendingCount?`<div class="camera-source idle-verdict-pending">확인 필요 ${record.pendingCount}건</div>`:"";
  const notes=pending+(record.truncated?'<div class="camera-source">조회 상한 도달</div>':"");
  if(!record.count&&!excluded)return (record.hasPresenceHistory?"0건":"재실 기록 없음")+notes;
  const counts=`오탐 ${record.count}건${excluded?` · 제외 ${excluded}건`:""}`;
  return `<button class="idle-day-link" type="button" data-idle-previous="${esc(row.deviceId)}"
    aria-label="${esc(row.device)} 이전 이력 ${counts}">${counts}</button>
    <div class="camera-source">${esc(record.times[0]||record.excludedEvents[0].time)}</div>${notes}`;
}

const idleReviewLabels={auto:"자동 오탐",confirmed:"오탐 확정",excluded:"오탐 제외"};

function showIdleExplanation(deviceId,device,period,events,previous=false){
  const dialog=$("idleExplanationDialog");
  dialog.dataset.deviceId=deviceId;
  dialog.dataset.previous=previous?"1":"0";
  const scope=previous?"이전 ":"";
  const basis=events[0].cameraBased?"카메라 기준 ":"";
  const excluded=events.filter(event=>event.reviewDecision==="excluded").length;
  $("idleExplanationTitle").textContent=`${device} · ${basis}${scope}오탐 ${events.length-excluded}건${excluded?` · 제외 ${excluded}건`:""}`;
  $("idleExplanationPeriod").textContent=`분석 기간 ${period}`;
  $("idleReviewStatus").textContent="";
  $("idleExplanationEvents").innerHTML=events.sort((a,b)=>b.time.localeCompare(a.time)).map(event=>`<li data-review-event="${esc(event.reviewId)}">
    <div class="idle-explanation-detection">센서 재실 리포트 <time>${esc(event.time)}</time></div>
    <div>${esc(event.reason)}</div>
    <ul class="idle-explanation-evidence">${event.evidence.map(note=>`<li>${esc(note)}</li>`).join("")}</ul>
    <div class="idle-review-fields">
      <label>펌웨어 버전
        <input type="text" name="firmwareVersion" maxlength="100" autocomplete="off" value="${esc(event.firmwareVersion)}">
      </label>
      <label>Remark
        <textarea name="remark" rows="2" maxlength="500">${esc(event.remark)}</textarea>
      </label>
    </div>
    <div class="idle-review-actions">
      <span class="idle-review-state">${idleReviewLabels[event.reviewDecision]}</span>
      <button type="button" class="ghost" data-idle-review="confirmed" data-event-id="${esc(event.reviewId)}">오탐 확정</button>
      <button type="button" class="ghost" data-idle-review="excluded" data-event-id="${esc(event.reviewId)}">오탐 제외</button>
      ${event.reviewDecision!=="auto"?`<button type="button" class="ghost" data-idle-review="auto" data-event-id="${esc(event.reviewId)}">자동 판정으로 되돌리기</button>`:""}
    </div>
  </li>`).join("");
  if(!dialog.open)dialog.showModal();
}

function showIdlePreviousDevice(deviceId){
  const record=idlePrevious?.byDevice.get(deviceId);
  const device=idleResult?.devices.find(row=>row.deviceId===deviceId);
  if(!record||!device)return;
  const events=[...record.events,...record.excludedEvents];
  if(!events.length)return;
  const period=idlePreviousPeriod()+(record.truncated?" · 조회 상한 도달":"");
  showIdleExplanation(deviceId,device.device,period,events,true);
}

function showIdleFalseDevice(deviceId){
  const result=idleResult;
  if(!result)return;
  const day=idleView==="day"?result.daily.find(row=>row.date===$("idleDay").value):null;
  const events=[...result.falseEvents,...result.excludedEvents]
    .filter(event=>event.deviceId===deviceId&&(!day||event.scheduleDate===day.date));
  if(!events.length)return;
  const period=`${idleDateText(day?.start||result.idleStart)} ~ ${idleDateText(day?.end||result.idleEnd)} KST`;
  showIdleExplanation(deviceId,events[0].device,period,events);
}

async function saveIdleReview(button){
  const params=idleAnalysisParams;
  if(idleReviewSaving||!params)return;
  const report=lastReportResult;
  const sequence=idleAnalysisSeq;
  const dialog=$("idleExplanationDialog");
  const {deviceId,previous}=dialog.dataset;
  const {eventId,idleReview:decision}=button.dataset;
  const record=button.closest("[data-review-event]");
  const firmwareVersion=record.querySelector('[name="firmwareVersion"]').value;
  const remark=record.querySelector('[name="remark"]').value;
  const current=()=>sequence===idleAnalysisSeq&&report===lastReportResult&&idleReportIsSelected();
  const showing=()=>dialog.open&&dialog.dataset.deviceId===deviceId&&dialog.dataset.previous===previous&&current();
  const controls=dialog.querySelectorAll("button[data-idle-review]:enabled,.idle-review-fields :is(input,textarea):enabled");
  const status=$("idleReviewStatus");
  idleReviewSaving=true;
  controls.forEach(control=>control.disabled=true);
  status.textContent="판정을 저장하고 있습니다…";
  let saved=false;
  try{
    await postJSON("/api/idle-event-review",{eventId,decision,firmwareVersion,remark});
    saved=true;
    if(!current())return;
    const isPrevious=previous==="1";
    const route=isPrevious?"/api/idle-previous-history?":"/api/idle-overview?";
    const result=await getJSON(route+params);
    if(!current())return;
    if(isPrevious)setIdlePrevious(result);
    else idleResult=result;
    renderIdleResults();
    if(showing()){
      const drafts=new Map();
      for(const row of dialog.querySelectorAll("[data-review-event]")){
        if(row.dataset.reviewEvent===eventId)continue;
        const edits=[...row.querySelectorAll(".idle-review-fields :is(input,textarea)")].filter(field=>field.value!==field.defaultValue);
        if(edits.length)drafts.set(row.dataset.reviewEvent,new Map(edits.map(field=>[field.name,field.value])));
      }
      if(isPrevious)showIdlePreviousDevice(deviceId);
      else showIdleFalseDevice(deviceId);
      for(const row of dialog.querySelectorAll("[data-review-event]")){
        const edits=drafts.get(row.dataset.reviewEvent);
        if(!edits)continue;
        for(const field of row.querySelectorAll(".idle-review-fields :is(input,textarea)")){
          if(edits.has(field.name))field.value=edits.get(field.name);
        }
      }
      status.textContent=decision==="auto"?"자동 판정으로 되돌렸습니다.":`${idleReviewLabels[decision]} 판정을 저장했습니다.`;
    }
  }catch(e){
    if(showing())status.textContent=saved?`판정 저장 완료 · 결과 갱신 실패 · ${e.message}`:e.message;
  }finally{
    idleReviewSaving=false;
    controls.forEach(control=>control.disabled=false);
  }
}

function setIdlePrevious(result){
  idlePrevious={...result,byDevice:new Map(result.devices.map(row=>[row.deviceId,row]))};
  idlePreviousError="";
}

async function loadIdlePrevious(params,sequence,report){
  try{
    const result=await getJSON("/api/idle-previous-history?"+params);
    if(sequence!==idleAnalysisSeq||report!==lastReportResult||!idleReportIsSelected())return;
    setIdlePrevious(result);
  }catch(e){
    if(sequence!==idleAnalysisSeq||report!==lastReportResult||!idleReportIsSelected())return;
    idlePreviousError=e.message;
  }
  renderIdleResults();
}

function setupIdleSummaryPicker(result){
  const onlineIds=new Set(result.onlineSensorIds);
  const selection=idleSummarySelections.get(result.roomId);
  const devices=result.devices.filter(row=>onlineIds.has(row.deviceId));
  devices.sort((a,b)=>a.device.localeCompare(b.device,"ko",{numeric:true}));
  $("idleSummaryPicker").hidden=!devices.length;
  $("idleSummarySensorOptions").innerHTML=devices.map(row=>
    `<label><input type="checkbox" value="${esc(row.deviceId)}"${!selection||selection.has(row.deviceId)?" checked":""}>
      ${esc(row.device)}</label>`
  ).join("");
}

function changeIdleSummarySelection(action){
  const result=idleResult;
  if(!result)return;
  const inputs=Array.from($("idleSummarySensorOptions").querySelectorAll("input"));
  if(action)inputs.forEach(input=>{input.checked=action==="all";});
  const selected=inputs.filter(input=>input.checked).map(input=>input.value);
  if(selected.length===inputs.length)idleSummarySelections.delete(result.roomId);
  else idleSummarySelections.set(result.roomId,new Set(selected));

  const byDay=idleView==="day";
  const shown=byDay?result.daily.find(day=>day.date===$("idleDay").value):result;
  if(shown)renderIdleSummary(result,shown,byDay);
}

function summarizeIdleSelection(result,shown,selectedIds,byDay){
  if(selectedIds.size===result.onlineSensorIds.length)return shown.onlineSensorSummary;
  const totals={
    deviceCount:0,falseDeviceCount:0,presentEvents:0,notPresentEvents:0,
    episodes:0,truePresentEvents:0,pendingPresentEvents:0,excludedPresentEvents:0,
    trueNotPresentEvents:0,missedPresentEvents:0,entryChecks:0
  };
  for(const row of shown.devices){
    if(!selectedIds.has(row.deviceId))continue;
    totals.deviceCount++;
    totals.falseDeviceCount+=Number(row.presentEvents>0);
    totals.presentEvents+=row.presentEvents;
    totals.notPresentEvents+=row.notPresentEvents;
    totals.episodes+=row.episodes;
    totals.truePresentEvents+=row.truePresentEvents;
    totals.pendingPresentEvents+=row.pendingPresentEvents;
    totals.excludedPresentEvents+=row.excludedPresentEvents;
    totals.trueNotPresentEvents+=row.trueNotPresentEvents;
    totals.missedPresentEvents+=row.missedPresentEvents;
    totals.entryChecks+=row.entryChecks;
  }
  const denominator=totals.presentEvents+totals.notPresentEvents;
  totals.falseRatePct=denominator?totals.presentEvents/denominator*100:0;
  if(!byDay){
    totals.falseWindowCount=result.daily.filter(day=>
      day.devices.some(row=>selectedIds.has(row.deviceId)&&row.presentEvents>0)
    ).length;
  }
  return totals;
}

function idleMissedCount(row){return row.entryChecks?row.missedPresentEvents:"—";}
function idleOnlineRate(row){return row.deviceCount?row.falseRatePct.toFixed(2)+"%":"—";}
function idleMissedRule(check){
  return check?`카메라 입실 전 ${check.entryBeforeSeconds}초~후 ${check.entryAfterSeconds}초 이내 재실 감지가 없으면 미탐`:"";
}

function renderIdleSummary(result,shown,byDay){
  const selection=idleSummarySelections.get(result.roomId);
  const selectedIds=new Set(result.onlineSensorIds.filter(id=>!selection||selection.has(id)));
  const available=result.onlineSensorIds.length;
  const selectedCount=selectedIds.size;
  const summary=summarizeIdleSelection(result,shown,selectedIds,byDay);
  const evaluated=summary.deviceCount>0;
  $("idleSummarySelectionCount").textContent=`(${selectedCount}/${available})`;
  $("idleSummaryScope").textContent=!available?"요약 · 집계 대상 ONLINE 기기 없음":
    !selectedCount?"요약 · 선택된 기기 없음":
    selectedCount===available?"요약 · ONLINE 기기 기준":"요약 · 선택한 ONLINE 기기 기준";
  const cards=[
    [byDay?"무인시간":"총 무인시간",formatIdleDuration(byDay?shown.seconds:result.idleSeconds)],
    ["오탐 Present",evaluated?summary.presentEvents:"—"],
    ["오탐 Episode",evaluated?summary.episodes:"—"],
    ["오탐 Device",evaluated?`${summary.falseDeviceCount}/${summary.deviceCount}`:"—"],
    ["오탐율",idleOnlineRate(summary),result.falseRateRule]
  ];
  if(!byDay)cards.push(["오탐 구간",evaluated?`${summary.falseWindowCount}/${result.windowCount}`:"—"]);
  if(summary.excludedPresentEvents)cards.push(["오탐 제외",summary.excludedPresentEvents]);
  if(result.cameraEntryCheck)cards.push(["정탐 Present",evaluated?summary.truePresentEvents:"—"]);
  if(result.cameraExitCheck)cards.push(["퇴실 정탐",evaluated?summary.trueNotPresentEvents:"—"]);
  if(summary.pendingPresentEvents)cards.push(["확인 필요 Present",summary.pendingPresentEvents]);
  if(result.cameraEntryCheck)cards.push(["미탐",idleMissedCount(summary),summary.entryChecks?
    idleMissedRule(result.cameraEntryCheck):"판정 가능한 카메라 입실 구간 없음"]);
  $("idleSummary").innerHTML=cards.map(([label,value,title])=>
    `<div class="sumcard"${title?` title="${esc(title)}"`:""}><div class="k">${esc(label)}</div><div class="v">${esc(value)}</div></div>`
  ).join("");
}

function renderIdleResults(){
  if(!idleResult)return;
  const r=idleResult;
  const byDay=idleView==="day";
  $("idleDayView").setAttribute("aria-pressed",String(byDay));
  $("idlePeriodView").setAttribute("aria-pressed",String(!byDay));
  $("idleDayField").hidden=!byDay;
  $("idleDaysSection").hidden=byDay;

  const date=$("idleDay").value;
  const day=byDay?r.daily.find(row=>row.date===date):null;
  const shown=byDay?day:r;
  $("idleSummaryHead").hidden=!shown;
  $("idleSummary").hidden=!shown;
  $("idleDevicesSection").hidden=!shown;
  $("idleEventsSection").hidden=!shown;
  $("idleTrendSection").hidden=!shown;
  if(!shown){
    const unresolved=(r.unresolved||[]).find(row=>row.date===date);
    $("idleHint").textContent=`${date} · 확인 필요 · ${unresolved?.reason||"집계된 무인구간이 없습니다."}`;
    return;
  }

  const start=byDay?day.start:r.idleStart;
  const end=byDay?day.end:r.idleEnd;
  const camera=r.camera?.label||r.cameraVerification?.cameraLabel;
  const cameraInfo=camera?` · 카메라 ${camera}`:"";
  const pending=!byDay&&r.unresolvedCount?` · 확인 필요 ${r.unresolvedCount}일`:"";
  const scheduleTypeLabels={weekend:"주말 24시간",holiday:"공휴일 24시간","weekend-holiday":"주말·공휴일 24시간"};
  const scheduleNote=byDay
    ? scheduleTypeLabels[day.scheduleType]||""
    : [r.applyWeekends&&"주말 24시간 반영",r.applyHolidays&&"공휴일 24시간 반영"].filter(Boolean).join(" · ");
  const entryCheck=r.cameraEntryCheck;
  const missedRule=idleMissedRule(entryCheck);
  $("idleHint").textContent=`${byDay?date+" · ":"기간 누적 · "}${idleDateText(start)} ~ ${idleDateText(end)}${scheduleNote?" · "+scheduleNote:""}${cameraInfo}${pending} · ${r.rule}${missedRule?" · "+missedRule:""}`;
  $("idleDeviceTitle").textContent=byDay?`${date} Device별 결과 · OFFLINE 제외`:"Device별 누적 결과 · OFFLINE 제외";
  if(idlePrevious){
    const manual=idlePrevious.manualStart
      ? ` · 비교용 무인구간 ${idleDateText(idlePrevious.manualStart)} ~ ${idleDateText(idlePrevious.manualEnd)}`:"";
    const unresolved=idlePrevious.unresolvedCount?` · 무인구간 확인 필요 ${idlePrevious.unresolvedCount}일`:"";
    const unavailable=idlePrevious.unavailableReason?` · 이전 오탐 이력 확인 불가 · ${idlePrevious.unavailableReason}`:"";
    $("idlePreviousHint").textContent=`직전 동일기간 ${idlePreviousPeriod()}${manual}${unresolved}${unavailable}`;
  }else{
    $("idlePreviousHint").textContent=idlePreviousError?`이전 오탐 이력 확인 불가 · ${idlePreviousError}`:"직전 동일기간의 오탐 이력을 조회하고 있습니다…";
  }
  renderIdleSummary(r,shown,byDay);

  const verdictClass=row=>["오탐","미탐"].includes(row.verdict)?"idle-verdict-bad":row.verdict==="확인 필요"?"idle-verdict-pending":"idle-verdict-ok";
  const deviceVerdict=row=>{
    if(!row.presentEvents&&!row.excludedPresentEvents)return esc(row.verdict);
    const label=row.presentEvents?"오탐 상세":`제외 ${row.excludedPresentEvents}건 상세`;
    const link=`<button class="idle-day-link idle-false-link" type="button" data-idle-false="${esc(row.deviceId)}"
      aria-label="${esc(row.device)} ${label}">${label}</button>`;
    return row.presentEvents?link:`${esc(row.verdict)}<div class="camera-source">${link}</div>`;
  };
  const presentCount=row=>`<b>${row.presentEvents}</b>${entryCheck?`<div class="camera-source">정탐 ${row.truePresentEvents}</div>`:""}
    ${row.pendingPresentEvents?`<div class="camera-source idle-verdict-pending">확인 필요 ${row.pendingPresentEvents}</div>`:""}`;
  if(!byDay){
    $("idleDayRows").innerHTML=idleDayRows(r).map(row=>{
      const dateButton=`<button class="idle-day-link" type="button" data-idle-day="${esc(row.date)}">${esc(row.date)}</button>`;
      if(row.reason)return `<tr><td>${dateButton}</td><td colspan="8">${esc(row.reason)}</td><td class="idle-verdict-bad">확인 필요</td></tr>`;
      const evidence=row.cameraLastDetection
        ? `<div class="camera-source">카메라 ${esc(row.cameraLastDetection)} → ${row.cameraOpenEnded?"조회 종료":esc(row.cameraFirstDetection)} · ${esc(row.cameraConfidence)}</div>`
        : "";
      const scheduleLabel=scheduleTypeLabels[row.scheduleType];
      const stats=row.onlineSensorSummary;
      return `<tr><td>${dateButton}</td><td>${esc(row.start)} ~ ${esc(row.end)}${scheduleLabel?`<div class="camera-source">${esc(scheduleLabel)}</div>`:""}${evidence}</td>
        <td>${formatIdleDuration(row.seconds)}</td><td>${presentCount(stats)}</td><td>${stats.notPresentEvents}</td>
        <td>${stats.episodes}</td><td>${stats.falseDeviceCount}</td><td>${idleOnlineRate(stats)}</td><td>${idleMissedCount(stats)}</td>
        <td class="${stats.deviceCount?verdictClass(stats):""}">${stats.deviceCount?esc(stats.verdict):"집계 대상 없음"}</td></tr>`;
    }).join("");
  }

  $("idleDeviceRows").innerHTML=shown.devices.map(row=>
    `<tr><td>${esc(row.room)}</td><td>${esc(row.device)}</td><td>${presentCount(row)}</td>
      <td>${row.notPresentEvents}${row.trueNotPresentEvents?`<div class="camera-source">퇴실 정탐 ${row.trueNotPresentEvents}건</div>`:""}</td>
      <td>${row.episodes}</td><td>${row.falseWindows}</td><td>${row.falseRatePct.toFixed(2)}%</td>
      <td>${esc(row.firstFalse||"-")}</td><td>${esc(row.lastFalse||"-")}</td>
      <td>${row.maxEpisodeSeconds?formatIdleDuration(row.maxEpisodeSeconds):"-"}</td><td>${idleMissedCount(row)}</td>
      <td class="${verdictClass(row)}">${deviceVerdict(row)}</td><td>${idlePreviousCell(row)}</td></tr>`
  ).join("")||'<tr><td colspan="13" style="text-align:center">분석 대상 Device 없음</td></tr>';

  const inView=events=>byDay?events.filter(row=>row.scheduleDate===date):events;
  const falseEvents=inView(r.falseEvents);
  const excludedEvents=inView(r.excludedEvents);
  const trueEvents=inView(r.trueEvents);
  const delayed=trueEvents.filter(row=>row.cameraReason==="confirmed_occupancy");
  const exitAccepted=trueEvents.filter(row=>row.cameraReason==="exit_window");
  const pendingEvents=inView(r.pendingEvents);
  const missedEvents=inView(r.missedEvents);
  const events=[...falseEvents,...excludedEvents,...delayed,...exitAccepted,...pendingEvents,...missedEvents].sort((a,b)=>b.time.localeCompare(a.time));
  $("idleEventCount").textContent=[
    `오탐 ${falseEvents.length}건`,
    excludedEvents.length?`제외 ${excludedEvents.length}건`:"",
    entryCheck?`미탐 ${missedEvents.length}건`:"",
    delayed.length?`지연 정탐 ${delayed.length}건`:"",
    exitAccepted.length?`퇴실 전환 허용 ${exitAccepted.length}건`:"",
    pendingEvents.length?`확인 필요 ${pendingEvents.length}건`:""
  ].filter(Boolean).join(" · ");
  $("idleEventRows").innerHTML=events.map(row=>
    `<tr><td>${esc(row.scheduleDate)}</td><td>${esc(row.time)}${row.verdict==="미탐"?'<div class="camera-source">카메라 입실</div>':""}</td><td>${esc(row.device)}</td>
      <td>${esc(row.capability||"—")}</td><td>${esc(row.attribute||"—")}</td><td>${esc(row.value||"—")}</td>
      <td class="${row.reviewDecision==="excluded"?"":verdictClass(row)}">${esc(row.reviewDecision==="confirmed"?"오탐 확정":row.verdict)}</td>
      <td>${esc(row.judgmentReason||"—")}${row.cameraTime&&row.verdict!=="미탐"?`<div class="camera-source">${esc(row.cameraTime)}</div>`:""}</td></tr>`
  ).join("")||'<tr><td colspan="8" style="text-align:center">오탐·미탐 및 지연 감지 기록 없음</td></tr>';
  renderIdleTrend();
}

function selectIdleTrendHour(hour){
  idleTrendHour=hour;
  renderIdleTrend();
}

function idleTrendEventsForView(){
  const byDay=idleView==="day";
  const day=byDay?idleResult.daily.find(row=>row.date===$("idleDay").value):null;
  const matchesDay=event=>!byDay||event.scheduleDate===day?.date;
  return [
    ...idleResult.falseEvents.filter(matchesDay).map(event=>({
      ...event,
      trendStatus:event.reviewDecision==="confirmed"?"confirmed":"auto"
    })),
    ...idleResult.excludedEvents.filter(matchesDay).map(event=>({...event,trendStatus:"excluded"}))
  ];
}

function idleTrendEventsForFilters(){
  const selectedDevice=$("idleTrendDevice").value;
  const selectedStatus=$("idleTrendStatus").value;
  return idleTrendEventsForView().filter(event=>
    (!selectedDevice||event.deviceId===selectedDevice)&&
    (selectedStatus==="all"||event.trendStatus===selectedStatus)
  );
}

function renderIdleTrend(){
  if(!idleResult)return;
  const events=idleTrendEventsForView();
  const allTrendEvents=[
    ...(idleResult.falseEvents||[]).map(event=>({
      ...event,
      trendStatus:event.reviewDecision==="confirmed"?"confirmed":"auto"
    })),
    ...(idleResult.excludedEvents||[]).map(event=>({...event,trendStatus:"excluded"}))
  ];
  const deviceSelect=$("idleTrendDevice");
  const previousDevice=deviceSelect.value;
  const devices=[...new Map(allTrendEvents.map(event=>[event.deviceId,event.device])).entries()]
    .sort((a,b)=>a[1].localeCompare(b[1],"ko",{numeric:true}));
  deviceSelect.innerHTML='<option value="">전체 기기</option>'+devices.map(([id,name])=>
    `<option value="${esc(id)}">${esc(name)}</option>`
  ).join("");
  deviceSelect.value=devices.some(([id])=>id===previousDevice)?previousDevice:"";

  const filtered=idleTrendEventsForFilters();
  const counts=Array.from({length:24},()=>({auto:0,confirmed:0,excluded:0}));
  for(const event of filtered){
    const hour=Number(String(event.time||"").slice(11,13));
    if(Number.isInteger(hour)&&hour>=0&&hour<24)counts[hour][event.trendStatus]++;
  }
  const maxCount=Math.max(1,...counts.map(count=>count.auto+count.confirmed+count.excluded));
  $("idleTrendHours").innerHTML=counts.map((count,hour)=>{
    const total=count.auto+count.confirmed+count.excluded;
    const height=total?Math.max(3,Math.round(total/maxCount*96)):0;
    const segments=[
      ["auto",count.auto,"자동 오탐"],
      ["confirmed",count.confirmed,"오탐 확정"],
      ["excluded",count.excluded,"오탐 제외"]
    ].filter(([,value])=>value).map(([name,value])=>
      `<span class="idle-hour-${name}" style="flex:${value}" aria-hidden="true"></span>`
    ).join("");
    const label=`${String(hour).padStart(2,"0")}시`;
    const detail=`자동 오탐 ${count.auto}건, 오탐 확정 ${count.confirmed}건, 오탐 제외 ${count.excluded}건`;
    return `<button type="button" class="idle-hour-bar" data-hour="${String(hour).padStart(2,"0")}"
      aria-label="${label}: ${detail}" aria-pressed="${idleTrendHour===String(hour).padStart(2,"0")}">
      <span class="idle-hour-count">${total||""}</span>
      <span class="idle-hour-track">${total
        ? `<span class="idle-hour-stack" style="height:${height}px">${segments}</span>`
        : ""}</span>
      <span class="idle-hour-label">${String(hour).padStart(2,"0")}</span>
    </button>`;
  }).join("");

  const selectedDevice=deviceSelect.value;
  const presenceByDate=idleResult.presenceDetectionsByDate||{};
  const dayFalseByHour=Array.from({length:24},()=>new Map());
  const periodFalseByHour=Array.from({length:24},()=>new Map());
  const periodFalseByDevice=new Map();
  for(const event of allTrendEvents){
    if(event.trendStatus==="excluded"||(selectedDevice&&event.deviceId!==selectedDevice))continue;
    const occurrenceDate=String(event.time||"").slice(0,10);
    if(!/^\d{4}-\d{2}-\d{2}$/.test(occurrenceDate))continue;
    const hour=Number(String(event.time||"").slice(11,13));
    if(!Number.isInteger(hour)||hour<0||hour>=24)continue;
    const periodCount=periodFalseByHour[hour].get(event.deviceId)||{count:0,name:event.device};
    periodCount.count++;
    periodFalseByHour[hour].set(event.deviceId,periodCount);
    const totalPeriodCount=periodFalseByDevice.get(event.deviceId)||{count:0,name:event.device};
    totalPeriodCount.count++;
    periodFalseByDevice.set(event.deviceId,totalPeriodCount);
    let dayCounts=dayFalseByHour[hour].get(occurrenceDate);
    if(!dayCounts){
      dayCounts=new Map();
      dayFalseByHour[hour].set(occurrenceDate,dayCounts);
    }
    const dayCount=dayCounts.get(event.deviceId)||{count:0,name:event.device};
    dayCount.count++;
    dayCounts.set(event.deviceId,dayCount);
  }
  function presenceCountForDate(date,deviceId){
    const deviceCounts=presenceByDate[date]||{};
    return Number(deviceCounts[deviceId]||0);
  }
  function sumDeviceCounts(deviceCounts){
    return [...deviceCounts.values()].reduce((total,row)=>total+row.count,0);
  }
  function falseRate(falseCount,presenceCount){
    return presenceCount?`${(falseCount/presenceCount*100).toFixed(1)}%`:"—";
  }
  function dayLines(dayRows,field,format){
    const lines=dayRows.map(row=>`<div>Day ${esc(row.date)}: ${format(row[field])}</div>`);
    return lines.join("")||"<div>Day: —</div>";
  }
  const summaryRows=[];
  for(let hour=0;hour<24;hour++){
    const devicesByHour=[...periodFalseByHour[hour].entries()]
      .sort(([,deviceA],[,deviceB])=>deviceA.name.localeCompare(deviceB.name,"ko",{numeric:true}));
    for(const [deviceId,hourDevice] of devicesByHour){
      const dayRows=[...dayFalseByHour[hour].entries()]
        .sort(([dateA],[dateB])=>dateA.localeCompare(dateB))
        .flatMap(([date,deviceCounts])=>{
          const falseCount=deviceCounts.get(deviceId);
          if(!falseCount)return [];
          const presenceCount=presenceCountForDate(date,deviceId);
          return [{
            date,
            falseCount:falseCount.count,
            presenceCount,
            falseRate:falseRate(falseCount.count,presenceCount),
          }];
        });
      const periodDevice=periodFalseByDevice.get(deviceId)||hourDevice;
      const periodFalse=periodDevice.count;
      const periodPresence=Object.keys(presenceByDate).reduce(
        (total,date)=>total+presenceCountForDate(date,deviceId),0
      );
      const periodRate=falseRate(periodFalse,periodPresence);
      const nextHour=(hour+1)%24;
      summaryRows.push(`<tr><td>${String(hour).padStart(2,"0")}~${String(nextHour).padStart(2,"0")}시</td>
        <td>${dayLines(dayRows,"falseCount",value=>`${value}건`)}<div>기간 누적: ${periodFalse}건</div></td>
        <td>${dayLines(dayRows,"presenceCount",value=>`${value}건`)}<div>기간 누적: ${periodPresence}건</div></td>
        <td>${dayLines(dayRows,"falseRate",value=>value)}<div>기간 누적: ${periodRate}</div></td>
        <td>${esc(periodDevice.name)}</td></tr>`);
    }
  }
  $("idleTrendSummaryRows").innerHTML=summaryRows.join("")||
    '<tr><td colspan="5" style="text-align:center">오탐 발생 시간대가 없습니다.</td></tr>';

  const samples=filtered.filter(event=>!idleTrendHour||String(event.time||"").slice(11,13)===idleTrendHour)
    .sort((a,b)=>b.time.localeCompare(a.time));
  const decisionLabels={auto:"자동 오탐",confirmed:"오탐 확정",excluded:"오탐 제외"};
  $("idleTrendTotal").textContent=`오탐 ${events.length-events.filter(event=>event.trendStatus==="excluded").length}건 · 제외 ${events.filter(event=>event.trendStatus==="excluded").length}건`;
  $("idleTrendCaseCount").textContent=`${idleTrendHour?`${idleTrendHour}시 · `:""}발생 사례 ${samples.length}건`;
  $("idleTrendRows").innerHTML=samples.map(event=>
    `<tr><td>${esc(event.time)}</td><td>${esc(event.device)}</td><td>${esc(event.capability||"—")}</td>
      <td>${esc(event.attribute||"—")}</td><td>${esc(event.value||"—")}</td>
      <td><span class="idle-trend-status ${event.trendStatus}">${decisionLabels[event.trendStatus]}</span></td>
      <td>${esc(event.judgmentReason||"—")}</td></tr>`
  ).join("")||'<tr><td colspan="7" style="text-align:center">선택한 조건의 오탐 사례가 없습니다.</td></tr>';
}

function exportIdleTrendCsv(){
  if(!idleResult)return;
  const decisionLabels={auto:"자동 오탐",confirmed:"오탐 확정",excluded:"오탐 제외"};
  const samples=idleTrendEventsForFilters()
    .filter(event=>!idleTrendHour||String(event.time||"").slice(11,13)===idleTrendHour)
    .sort((a,b)=>b.time.localeCompare(a.time));
  const quoteCsv=value=>`"${String(value??"").replaceAll('"','""')}"`;
  const rows=[
    ["발생 시각","Device","Capability","Attribute","Value","판정","판정 근거"],
    ...samples.map(event=>[
      event.time,event.device,event.capability,event.attribute,event.value,
      decisionLabels[event.trendStatus],event.judgmentReason
    ])
  ];
  const csv="\uFEFF"+rows.map(row=>row.map(quoteCsv).join(",")).join("\r\n");
  const url=URL.createObjectURL(new Blob([csv],{type:"text/csv;charset=utf-8"}));
  const link=document.createElement("a");
  link.href=url;
  link.download="idle_false_alarm_trend.csv";
  link.click();
  setTimeout(()=>URL.revokeObjectURL(url),0);
}

async function analyzeIdle(){
  const report=lastReportResult;
  let options;
  try{
    options=idleAnalysisOptions(report);
  }catch(e){
    $("idleHint").textContent=e.message;
    return;
  }

  clearIdleResults(report.cameraPreparation==="loading"
    ? "기준 카메라의 이전 기록을 보충한 뒤 오탐을 계산합니다…"
    : "무인시간 오탐을 분석하고 있습니다…");
  const sequence=idleAnalysisSeq;
  const button=$("idleAnalyzeBtn");
  button.disabled=true;
  try{
    const params=new URLSearchParams({
      location:report.selectedLocationId,room:report.selectedRoomId,
      reportStart:report.startDate,reportEnd:report.endDate,limit:report.limitPerDevice,
      ...options
    });
    const result=await getJSON("/api/idle-overview?"+params);
    if(sequence!==idleAnalysisSeq||report!==lastReportResult||!idleReportIsSelected())return;
    idleAnalysisParams=params;
    idleResult=result;
    setupIdleSummaryPicker(result);
    const daySelect=$("idleDay");
    const previousDay=daySelect.value;
    const dates=idleDayRows(result);
    daySelect.innerHTML=dates.map(row=>
      `<option value="${esc(row.date)}">${esc(row.date)}${row.reason?" · 확인 필요":""}</option>`
    ).join("");
    daySelect.value=dates.some(row=>row.date===previousDay)?previousDay:result.daily.at(-1)?.date||"";
    if(options.idleMode==="manual")idleView="day";
    $("idleResults").hidden=false;
    renderIdleResults();
    saveDashboardView();
    void loadIdlePrevious(params,sequence,report);
  }catch(e){
    if(sequence===idleAnalysisSeq)$("idleHint").textContent=e.message;
  }finally{
    if(sequence===idleAnalysisSeq)button.disabled=!idleReportIsSelected();
  }
}

async function fetchReportExtra(){
  const r=await fetch("/api/report-extra",{cache:"no-store"});
  const j=await r.json();
  if(!r.ok)throw new Error(j.error||`HTTP ${r.status}`);
  return j;
}

function renderExtraImages(){
  const box=$("extraImages");
  if(!box)return;
  box.innerHTML=reportExtraImages.map((x,i)=>`
    <div class="extra-image-item">
      <img src="${x.dataUrl}" alt="${esc(x.caption||x.name||"첨부 이미지")}">
      <input type="text" value="${esc(x.caption||"")}" placeholder="이미지 캡션"
        oninput="reportExtraImages[${i}].caption=this.value">
      <div class="extra-image-actions">
        <button type="button" class="ghost" onclick="removeExtraImage(${i})">삭제</button>
      </div>
    </div>
  `).join("")||'<div class="extra-help">첨부 이미지 없음</div>';
}

async function openReportExtraEditor(){
  try{
    const x=await fetchReportExtra();
    $("extraEnabled").checked=!!x.enabled;
    $("extraTitle").value=x.title||"추가 자료";
    $("extraEditor").innerHTML=x.html||"";
    reportExtraImages=Array.isArray(x.images)?x.images:[];
    renderExtraImages();
    $("extraModal").style.display="flex";
  }catch(e){
    msg("추가자료 불러오기 실패: "+e.message,"err");
  }
}

function closeReportExtraEditor(){
  $("extraModal").style.display="none";
}

function insertExtraHeading(){
  const el=$("extraEditor");
  el.focus();
  document.execCommand("insertHTML",false,"<h3>소제목</h3><p>내용을 입력하세요.</p>");
}

function insertExtraTable(){
  const el=$("extraEditor");
  el.focus();
  const html=`<h3>표 제목</h3>
  <table>
    <thead><tr><th>항목</th><th>내용</th><th>비고</th></tr></thead>
    <tbody>
      <tr><td>1</td><td>내용 입력</td><td></td></tr>
      <tr><td>2</td><td>내용 입력</td><td></td></tr>
    </tbody>
  </table><p><br></p>`;
  document.execCommand("insertHTML",false,html);
}

function clearExtraEditor(){
  if(confirm("편집 내용을 지울까요? 이미지 첨부는 유지됩니다.")){
    $("extraEditor").innerHTML="";
  }
}

async function loadExtraHtmlFile(files){
  const f=files&&files[0];
  if(!f)return;
  try{
    const txt=await f.text();
    const doc=new DOMParser().parseFromString(txt,"text/html");
    doc.querySelectorAll("script,iframe,object").forEach(x=>x.remove());
    const body=doc.body?doc.body.innerHTML:txt;
    $("extraEditor").innerHTML=body;
  }catch(e){
    msg("HTML 파일 불러오기 실패: "+e.message,"err");
  }finally{
    $("extraHtmlFile").value="";
  }
}

async function addExtraImages(files){
  const arr=Array.from(files||[]);
  if(!arr.length)return;
  const remaining=Math.max(0,8-reportExtraImages.length);
  for(const f of arr.slice(0,remaining)){
    if(!/^image\/(png|jpeg|webp|gif)$/i.test(f.type||""))continue;
    if(f.size>8*1024*1024){
      msg(`${f.name}: 8MB 이하 이미지로 사용하세요.`,"warn");
      continue;
    }
    const dataUrl=await new Promise((resolve,reject)=>{
      const fr=new FileReader();
      fr.onload=()=>resolve(String(fr.result||""));
      fr.onerror=()=>reject(fr.error||new Error("이미지 읽기 실패"));
      fr.readAsDataURL(f);
    });
    reportExtraImages.push({name:f.name,caption:f.name,dataUrl});
  }
  renderExtraImages();
  $("extraImageFile").value="";
}

function removeExtraImage(i){
  reportExtraImages.splice(i,1);
  renderExtraImages();
}

async function saveReportExtra(){
  const btn=$("extraSaveBtn");
  btn.disabled=true;
  try{
    const payload={
      enabled:$("extraEnabled").checked,
      title:$("extraTitle").value||"추가 자료",
      html:$("extraEditor").innerHTML||"",
      images:reportExtraImages
    };
    const r=await fetch("/api/report-extra",{
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify(payload)
    });
    const j=await r.json();
    if(!r.ok)throw new Error(j.error||`HTTP ${r.status}`);
    reportExtraImages=Array.isArray(j.images)?j.images:[];
    closeReportExtraEditor();
    msg(`추가자료 저장 완료 · ${j.enabled?"Report HTML에 포함":"Report HTML에서 제외"} · 이미지 ${reportExtraImages.length}장`,"ok");
  }catch(e){
    msg("추가자료 저장 실패: "+e.message,"err");
  }finally{
    btn.disabled=false;
  }
}

async function openReportHtml(){
  if(!lastReportResult){
    msg("먼저 리포트를 조회하세요.","warn");
    return;
  }

  let options;
  try{
    options=idleAnalysisOptions(lastReportResult);
    if(idleResult&&idleView==="day"){
      const date=$("idleDay").value;
      if(!idleResult.daily.some(row=>row.date===date)){
        throw new Error("판정된 무인구간이 있는 기준일을 선택하세요.");
      }
      options.analysisDay=date;
    }
  }catch(e){
    msg(e.message,"warn");
    return;
  }

  const q=new URLSearchParams({
    location:lastReportResult.selectedLocationId,
    room:lastReportResult.selectedRoomId,
    start:lastReportResult.startDate,
    end:lastReportResult.endDate,
    limit:lastReportResult.limitPerDevice,
    ...options
  });

  const url="/api/report.html?"+q.toString();
  const w=window.open(url,"_blank");
  if(!w){
    msg("팝업이 차단되었습니다. 이 사이트의 팝업을 허용해주세요.","warn");
  }else{
    msg("Report HTML을 열었습니다. 선택한 오탐 분석과 직전 동일기간 비교가 포함됩니다.","info");
  }
}

function setupRawFilters(r){
  const sel=$("rawDeviceFilter");
  sel.innerHTML='<option value="__ALL__">전체 Device</option>';

  (r.devices||[]).forEach(d=>{
    const o=document.createElement("option");
    o.value=d.deviceId;
    o.textContent=d.label;
    o.dataset.label=d.label;
    sel.appendChild(o);
  });

  if((r.devices||[]).length){
    sel.value=r.devices[0].deviceId;
  }

  $("rawCount").textContent=`전체 ${r.rawEventCount||0}건 · CLI 장치별 상한 ${r.limitPerDevice||DEFAULT_DEVICE_LIMIT}건 · CSV 복원 ${r.rawArchiveRestoredCount||0}건`;
  updateRawTypeButton();
  lastReportResult=r;
  updateDeviceLimitUsage(r);
  document.querySelectorAll("[data-export]").forEach(link=>{
    link.href=link.dataset.export+"?"+new URLSearchParams({jobId:r.jobId});
  });
  renderRawFiltered();
  const chartSel=$("chartDevice");
  const oldChartDevice=chartSel.value;
  chartSel.innerHTML="";
  (r.devices||[]).forEach(d=>{
    const o=document.createElement("option");
    o.value=d.deviceId;
    o.textContent=d.label;
    chartSel.appendChild(o);
  });
  if(oldChartDevice && [...chartSel.options].some(o=>o.value===oldChartDevice))chartSel.value=oldChartDevice;
  refreshFluctuationCharts();
}

async function renderRawFiltered(){
  const sel=$("rawDeviceFilter");
  const deviceId=sel?.value||"__ALL__";
  const deviceLabel=deviceId==="__ALL__" ? "전체 Device" : (sel.selectedOptions[0]?.textContent||deviceId);
  const types=getRawTypes();
  const modeText=rawTypeLabel(types);

  $("rawConsoleTitle").textContent=deviceLabel;
  $("rawConsoleMeta").textContent=`${modeText} 불러오는 중…`;
  $("rawRows").innerHTML='<tr><td colspan="6" style="text-align:center;color:#aaa">Raw History 조회 중…</td></tr>';

  const seq=++rawRequestSeq;

  try{
    const q=new URLSearchParams({deviceId,modes:types.join(","),jobId:lastReportResult?.jobId||""});
    const result=await getJSON("/api/raw?"+q);

    if(seq!==rawRequestSeq) return;

    rawData=result.rows||[];
    $("rawConsoleMeta").textContent=`${result.count||0}건 표시 · ${modeText}`;

    let prevDate="";
    $("rawRows").innerHTML=rawData.map(x=>{
      const dateOnly=(x.time||"").slice(0,10);
      const cls=[];
      if(prevDate && dateOnly!==prevDate) cls.push("day-break");
      if(x.aggregate) cls.push("aggregate");
      prevDate=dateOnly;

      const valueText=x.unit ? `${x.value} ${x.unit}` : x.value;

      return `<tr class="${cls.join(" ")}">
        <td>${esc(x.time)}</td>
        <td>${esc(x.component)}</td>
        <td>${esc(x.capability)}</td>
        <td>${esc(x.attribute)}</td>
        <td class="value">${esc(valueText)}</td>
        <td>${x.aggregate?"Y":""}</td>
      </tr>`;
    }).join("") || '<tr><td colspan="6" style="text-align:center;color:#aaa">조건에 해당하는 Raw Event가 없습니다.</td></tr>';

  }catch(e){
    if(seq!==rawRequestSeq) return;
    $("rawConsoleMeta").textContent="Raw History 조회 오류";
    $("rawRows").innerHTML=`<tr><td colspan="6" style="text-align:center;color:#f99">${esc(e.message)}</td></tr>`;
  }
}

function render(r){
  const metrics=[
    ["illuminance","조도 Report"],["temperature","온도 Report"],["humidity","습도 Report"],
    ["presence_present","재실 Present"],["total","Total"]
  ];
  const metricCards=metrics.map(([key,label])=>{
    const counts={ONLINE:0,OFFLINE:0,OTHER:0};
    for(const device of r.devices){
      const state=String(device.healthState||"UNKNOWN").toUpperCase();
      const group=state==="ONLINE"||state==="OFFLINE"?state:"OTHER";
      counts[group]+=Number(device.counts?.[key]||0);
    }
    const total=counts.ONLINE+counts.OFFLINE+counts.OTHER;
    const other=counts.OTHER?` · Other ${counts.OTHER}`:"";
    return `<div class="sumcard"><div class="k">${label}</div><div class="v">${total}</div>
      <div class="sub"><span class="on">Online ${counts.ONLINE}</span> · <span class="off">Offline ${counts.OFFLINE}</span>${other}</div>
      </div>`;
  }).join("");
  const off=Number(r.offlineDeviceCount||0);
  const healthTotal=Number(r.healthDeviceCount||r.devices.length);
  $("summary").style.display="grid";
  $("summary").innerHTML=metricCards+`<div class="sumcard"><div class="k">Offline Device</div>
    <div class="v ${off?'idle-verdict-bad':'idle-verdict-ok'}">${off}/${healthTotal}</div></div>`;

$("deviceGrid").innerHTML=r.devices.map(d=>{const x=d.counts;const hs=String(d.healthState||"UNKNOWN").toUpperCase();const cls=hs==="OFFLINE"?"offline-device":(hs==="UNHEALTHY"?"unhealthy-device":"");const badge=hs==="OFFLINE"?'<span class="health-badge offline">OFFLINE</span>':(hs==="UNHEALTHY"?'<span class="health-badge unhealthy">UNHEALTHY</span>':"");return `<div class="device ${cls}"><div class="device-top"><div><div class="device-name-line"><div class="device-name">${esc(d.label)}</div>${badge}</div><div class="device-room">${esc(d.room)}</div></div><div class="total">Total ${x.total}</div></div><div class="metrics"><div class="metric"><div class="k">조도</div><div class="v">${x.illuminance}</div></div><div class="metric"><div class="k">온도</div><div class="v">${x.temperature}</div></div><div class="metric"><div class="k">습도</div><div class="v">${x.humidity}</div></div><div class="metric"><div class="k">재실</div><div class="v">${x.presence_total}</div></div></div><div class="presence">Present ${x.presence_present} · Not Present ${x.presence_not_present}</div></div>`}).join("")||'<div class="empty">해당 기간의 센싱 이벤트가 없습니다.</div>';
let rows="";
(r.devices||[]).forEach(d=>{
  const x=d.counts;
  rows+=`<tr>
    <td>${esc(d.room)}</td>
    <td>${esc(d.label)}</td>
    <td>${x.illuminance}</td>
    <td>${x.temperature}</td>
    <td>${x.humidity}</td>
    <td>${x.presence_present}</td>
    <td>${x.presence_not_present}</td>
    <td>${x.presence_total}</td>
    <td><b>${x.total}</b></td>
    <td class="${d.healthState==="OFFLINE"?"idle-verdict-bad":""}">${esc(d.healthState||"UNKNOWN")}</td>
  </tr>`;
});
$("dailyRows").innerHTML=rows||'<tr><td colspan="10" style="text-align:center">데이터 없음</td></tr>';
$("deviceTableRange").textContent=r.coveredDateCount
  ? `실제 집계 ${r.startDate.replace("T"," ")} ~ ${r.endDate.replace("T"," ")}`
  : "0건 · 탐지기록 없음";
$("dailyCoverage").hidden=false;
$("dailyCoverage").open=r.rawArchiveMissingDates.length>0;
$("coverageTitle").textContent=`날짜별 집계 · ${r.daily.length}개 날짜 중 기록 확인 ${r.coveredDateCount}일 · 탐지기록 없음 ${r.rawArchiveMissingDates.length}일`;
$("coverageRows").innerHTML=r.daily.map(day=>{
  const total=Object.values(day.rooms).reduce((sum,counts)=>sum+counts.total,0);
  return `<tr><td>${esc(day.date)}</td><td>${total.toLocaleString()}건</td><td>${day.missing?"탐지기록 없음":"조회 완료"}</td></tr>`;
}).join("");
setupRawFilters(r);
void loadPresenceTimeline(r);
resetIdleAnalysisForReport(r);
watchCameraPreparation(r)}
async function startReport(manual=false){
  clearTimeout(autoReportTimer);
  autoReportTimer=null;
  const previous=lastReportResult;
  if(manual&&previous?.serverCopy&&idleReportIsSelected()&&
     $("start").value===previous.requestedStartDate&&$("end").value===previous.requestedEndDate){
    const now=localDT(new Date());
    if(now>$("end").value&&new Date(now)-new Date($("start").value)<=31*86400000){
      $("end").value=now;
    }
  }
  updateTestPeriod();
  if(!$("location").value||!selectedRoomId){
    msg("먼저 장소와 Room을 선택하세요.","warn");
    return;
  }

  saveDashboardView();
  updateDeviceLimitUsage(null);

  const seq=++reportUiSeq;
  const requestedRoom=selectedRoomId;
  const requestedName=$("pageTitle").textContent||"선택 Room";

  busy(true);
  $("progressBox").style.display="block";
  $("progressBar").style.width="3%";
  msg(`${requestedName} 조회를 시작합니다.`,"info");

  try{
    const p=new URLSearchParams({
      location:$("location").value,
      room:requestedRoom,
      start:$("start").value,
      end:$("end").value,
      limit:$("limit").value||String(DEFAULT_DEVICE_LIMIT)
    });

    const j=await getJSON("/api/report/start?"+p);

    // If the user already chose another Room while /start was running,
    // this old job is ignored by the browser and superseded by the server.
    if(seq!==reportUiSeq)return;

    poll(j.jobId,seq,requestedRoom,requestedName,0);

  }catch(e){
    if(seq!==reportUiSeq)return;
    busy(false);
    $("progressBox").style.display="none";
    msg(e.message,"err");
  }
}

async function poll(id,seq,requestedRoom,requestedName,failCount=0){
  if(seq!==reportUiSeq)return;

  try{
    const j=await getJSON("/api/report/job?id="+id);
    if(seq!==reportUiSeq)return;

    failCount=0;
    const pct=j.total?Math.round(j.done/j.total*100):5;
    $("progressBar").style.width=Math.max(5,pct)+"%";

    if(j.status==="done"){
      if(requestedRoom!==selectedRoomId)return;

      render({...j.result,jobId:id,cameraPreparation:j.cameraPreparation});
      saveDashboardView();
      busy(false);
      $("progressBar").style.width="100%";

      const modeText={
        full:"전체 조회",
        incremental:"증분 조회",
        archive:"보관 이력 조회",
        cache:"캐시 재집계"
      }[j.result.queryMode]||"조회";

      const summary=`조회 완료 · ${modeText} · ${j.result.queryDetail||""} · ${j.result.devices.length}개 장치`;
      const warning=j.result.warning;
      msg(warning?`${summary} · ${warning}`:summary,warning?"warn":"info");
      return;
    }

    if(j.status==="superseded"){
      return;
    }

    if(j.status==="error"){
      busy(false);
      $("progressBox").style.display="none";
      msg(j.error,"err");
      return;
    }

    msg(j.message||`${requestedName} 조회 중`,"info");
    setTimeout(()=>poll(id,seq,requestedRoom,requestedName,0),600);

  }catch(e){
    if(seq!==reportUiSeq)return;

    const next=failCount+1;
    if(next<=10){
      msg(`Python 서버 응답이 일시적으로 없습니다. 자동 재시도 중 (${next}/10)…`,"warn");
      setTimeout(()=>poll(id,seq,requestedRoom,requestedName,next),1000);
      return;
    }

    busy(false);
    $("progressBox").style.display="none";
    msg("Python 서버 응답이 10회 연속 실패했습니다. 실행창을 확인하세요.","err");
  }
}

async function restoreAfterBrowserRefresh(){
  if(!isBrowserReload())return;

  const saved=loadDashboardView();
  if(!saved||!saved.locationId||!saved.roomId)return;

  const now=new Date();
  now.setSeconds(0,0);

  if(saved.start)$("start").value=saved.start;
  $("end").value=localDT(now);
  updateTestPeriod();
  if(saved.limit)$("limit").value=saved.limit;
  if(saved.idleLastExit)$("idleLastExit").value=saved.idleLastExit;
  if(saved.idleFirstEntry)$("idleFirstEntry").value=saved.idleFirstEntry;
  const previousDailyStart=saved.scheduleStartDateTime?.slice(11,16)||saved.scheduleIdleStart;
  const previousDailyEnd=saved.scheduleEndDateTime?.slice(11,16)||saved.scheduleIdleEnd;
  $("idleMode").value=["schedule","camera","manual"].includes(saved.idleMode)?saved.idleMode:"schedule";
  $("idleRangeMode").value=saved.idleRangeMode==="custom"?"custom":"report";
  $("idleRangeStart").value=String(saved.idleRangeStart||"").slice(0,10);
  $("idleRangeEnd").value=String(saved.idleRangeEnd||"").slice(0,10);
  $("idleDailyStart").value=saved.idleDailyStart||previousDailyStart||"19:00";
  $("idleDailyEnd").value=saved.idleDailyEnd||previousDailyEnd||"07:00";
  $("idleApplyWeekends").checked=saved.idleApplyWeekends===true;
  $("idleApplyHolidays").checked=saved.idleApplyHolidays===true;
  idleView=saved.idleView==="day"?"day":"period";
  updateIdleForm(false);

  msg("브라우저 새로고침 · 기존 Room과 리포트를 복원합니다.","info");

  try{
    let inv;
    try{
      // Fast path: reuse Location/Room/Device list already held by Python server.
      inv=await getJSON("/api/inventory/current");
    }catch(e){
      // If Python was restarted too, reuse existing SmartThings CLI login session.
      inv=await getJSON("/api/connect?auth=session");
    }

    await applyInventory(inv,"브라우저 새로고침 자동복원");

    const loc=$("location");
    if(Array.from(loc.options).some(o=>o.value===saved.locationId)){
      loc.value=saved.locationId;
      locationChanged(false);
    }

    const roomBtn=Array.from(document.querySelectorAll(".room-btn"))
      .find(b=>b.dataset.id===saved.roomId);

    if(roomBtn){
      const room=inventory.rooms.find(r=>r.roomId===saved.roomId);
      selectRoom(saved.roomId,roomBtn,room?room.name:roomBtn.textContent.trim(),false);
    }

    // Ensure end time is the actual refresh time after any inventory load delay.
    const refreshedNow=new Date();
    refreshedNow.setSeconds(0,0);
    $("end").value=localDT(refreshedNow);
    updateTestPeriod();

    const sequence=reportUiSeq;
    if(saved.reportJobId&&selectedRoomId===saved.roomId&&loc.value===saved.locationId){
      const query=new URLSearchParams({id:saved.reportJobId});
      const cached=await getJSON("/api/report/job?"+query).catch(()=>null);
      if(sequence!==reportUiSeq||selectedRoomId!==saved.roomId||loc.value!==saved.locationId)return;
      const report=cached?.result;
      if(cached?.status==="done"&&cached.snapshotAvailable&&report?.selectedRoomId===selectedRoomId&&
          report?.selectedLocationId===loc.value&&report.requestedStartDate===$("start").value&&
          report.limitPerDevice===Number($("limit").value||DEFAULT_DEVICE_LIMIT)&&report.requestedEndDate<=$("end").value){
        render({...report,jobId:saved.reportJobId,cameraPreparation:cached.cameraPreparation});
        saveDashboardView();
        if(report.requestedEndDate===$("end").value){
          const summary="조회 완료 · 이전에 완료된 리포트를 복원했습니다.";
          msg(report.warning?`${summary} · ${report.warning}`:summary,report.warning?"warn":"info");
          return;
        }
      }
    }
    startReport();

  }catch(e){
    msg("브라우저 새로고침 자동복원 실패: "+e.message+" · 필요 시 [자동로그인]을 눌러주세요.","warn");
  }
}

async function heartbeat(){
  try{
    await getJSON("/api/health");
    const p=$("serverPill");
    if(p){p.className="pill good";p.textContent="서버 연결";}
  }catch(e){
    const p=$("serverPill");
    if(p){p.className="pill";p.textContent="서버 재확인중";}
  }
}
const lanView=/*LAN_VIEW*/false;
const lanUser=/*LAN_USER*/false,sharedOnly=/*SHARED_ONLY*/false;
if(lanUser){
  $("signOutBtn").style.display="inline-flex";
  if(sharedOnly||/*HAS_SHARED*/false)$("sharedBtn").style.display="inline-flex";
  if(sharedOnly){
    $("sharedBtn").href="/";$("sharedBtn").textContent="내 센서";
    $("reportHtmlBtn").style.display=$("reportExtraBtn").style.display="none";
    document.querySelector(".idle-box").style.display="none";
  }
}
if(lanView){
  document.body.classList.add("lan-view");
  $("connect").style.display=$("logoutBtn").style.display="none";
  $("autoLogin").textContent="서버 목록 새로고침";
  if(!sharedOnly)$("serverLatest").style.display="inline-flex";
}
status();
setupPresenceTimeline();

["start","end"].forEach(id=>{
  const el=$(id);
  if(el)el.addEventListener("change",()=>{updateTestPeriod();updateDeviceLimitUsage(lastReportResult);});
});

["start","limit"].forEach(id=>$(id).addEventListener("change",saveDashboardView));
$("limit").addEventListener("change",()=>updateDeviceLimitUsage(lastReportResult));
idleFormFields.forEach(id=>$(id).addEventListener("change",updateIdleForm));
$("idleSummarySensorOptions").addEventListener("change",()=>changeIdleSummarySelection());
$("idleSummarySelectAll").addEventListener("click",()=>changeIdleSummarySelection("all"));
$("idleSummaryClearSelection").addEventListener("click",()=>changeIdleSummarySelection("clear"));
const idleSummaryPicker=$("idleSummaryPicker");
document.addEventListener("click",event=>{
  if(idleSummaryPicker.open&&!idleSummaryPicker.contains(event.target))idleSummaryPicker.open=false;
});
idleSummaryPicker.addEventListener("keydown",event=>{
  if(event.key==="Escape"&&idleSummaryPicker.open){
    idleSummaryPicker.open=false;
    idleSummaryPicker.querySelector("summary").focus();
  }
});
const chartResizeObserver=new ResizeObserver(drawFluctuationCharts);
["chartSingle","chartAll"].forEach(id=>{
  const target=$(id);
  chartResizeObserver.observe(target);
  target.addEventListener("wheel",zoomFluctuationChart,{passive:false});
  target.addEventListener("pointerdown",startChartPan);
  target.addEventListener("lostpointercapture",stopChartPan);
});
window.addEventListener("pointermove",moveChartPan);
window.addEventListener("pointerup",stopChartPan);
window.addEventListener("pointercancel",stopChartPan);
window.addEventListener("blur",()=>stopChartPan());
$("idleDayRows").addEventListener("click",event=>{
  const button=event.target.closest("button[data-idle-day]");
  if(button)showIdleView("day",button.dataset.idleDay);
});
$("idleTrendHours").addEventListener("click",event=>{
  const button=event.target.closest("button[data-hour]");
  if(button)selectIdleTrendHour(button.dataset.hour);
});
$("idleDeviceRows").addEventListener("click",event=>{
  const current=event.target.closest("button[data-idle-false]");
  if(current){showIdleFalseDevice(current.dataset.idleFalse);return;}
  const button=event.target.closest("button[data-idle-previous]");
  if(button)showIdlePreviousDevice(button.dataset.idlePrevious);
});
$("idleExplanationEvents").addEventListener("click",event=>{
  const button=event.target.closest("button[data-idle-review]");
  if(button)void saveIdleReview(button);
});

updateTestPeriod();
if(lanView)autoLoginConnect();
else restoreAfterBrowserRefresh();
setInterval(heartbeat,5000);
setInterval(status,30000);
</script></body></html>
'''


RECORDER_PAGE = r"""<!doctype html><html lang="ko"><meta charset="utf-8"><title>Clip Recorder</title><body>
<video id="v" muted autoplay playsinline></video>
<script>
(async()=>{
  const q=new URLSearchParams(location.search);
  const token=q.get("token")||"";
  const prefix=location.pathname.replace(/\/camera-recorder$/,"");
  const api=p=>prefix+p;
  const finish=async(blob,err="")=>{
    try{
      await fetch(api("/api/camera-clips?token="+encodeURIComponent(token)+(err?"&error="+encodeURIComponent(err):"")),{
        method:"POST",headers:{"Content-Type":"video/webm"},body:blob||new Blob()
      });
    }catch(_){}
  };
  const cfg=window.__REC_CFG__;
  if(!cfg||!token){await finish(null,"invalid");return;}
  let pc,liveId="";
  try{
    pc=new RTCPeerConnection({bundlePolicy:"max-bundle",iceServers:[]});
    const tracks=[];
    const stream=new MediaStream();
    const gotTrack=new Promise(resolve=>{
      pc.ontrack=e=>{
        stream.addTrack(e.track);
        tracks.push(e.track);
        if(e.track.kind==="video"){
          const v=document.getElementById("v");
          v.srcObject=stream;
          v.play().catch(()=>{});
          resolve();
        }
      };
    });
    pc.addTransceiver("video",{direction:"recvonly"});
    pc.addTransceiver("audio",{direction:"sendrecv"});
    await pc.setLocalDescription(await pc.createOffer());
    if(pc.iceGatheringState!=="complete")await new Promise(r=>{
      pc.onicegatheringstatechange=()=>{if(pc.iceGatheringState==="complete")r();};
      setTimeout(r,3000);
    });
    const offerResp=await fetch(api("/api/camera-live?recToken="+encodeURIComponent(token)),{
      method:"POST",headers:{"Content-Type":"application/json","X-Presence-Action":"camera-live"},
      body:JSON.stringify({action:"offer",deviceId:cfg.deviceId,sdp:pc.localDescription.sdp})
    });
    const offerJson=await offerResp.json();
    if(!offerResp.ok)throw new Error(offerJson.error||"offer failed");
    liveId=offerJson.id;
    for(let i=0;i<15;i++){
      await new Promise(r=>setTimeout(r,1200));
      const sr=await fetch(api("/api/camera-live?recToken="+encodeURIComponent(token)),{
        method:"POST",headers:{"Content-Type":"application/json","X-Presence-Action":"camera-live"},
        body:JSON.stringify({action:"status",deviceId:cfg.deviceId,id:liveId})
      });
      const sj=await sr.json();
      if(sj.sdp){
        await pc.setRemoteDescription({type:"answer",sdp:sj.sdp});
        break;
      }
    }
    if(!pc.remoteDescription)throw new Error("no answer");
    await Promise.race([gotTrack,new Promise((_,rej)=>setTimeout(()=>rej(new Error("no track")),10000))]);
    await Promise.race([
      new Promise(r=>{
        if(pc.connectionState==="connected")r();
        else pc.onconnectionstatechange=()=>{if(pc.connectionState==="connected")r();};
      }),
      new Promise((_,rej)=>setTimeout(()=>rej(new Error("ice timeout")),12000))
    ]);
    await new Promise(r=>setTimeout(r,500));
    const chunks=[];
    const opts=MediaRecorder.isTypeSupported("video/webm;codecs=vp8")?{mimeType:"video/webm;codecs=vp8"}:{};
    const mr=new MediaRecorder(stream,opts);
    mr.ondataavailable=e=>{if(e.data&&e.data.size>0)chunks.push(e.data);};
    const stopped=new Promise(r=>{mr.onstop=r;});
    mr.start(1000);
    await new Promise(r=>setTimeout(r,(cfg.durationSec||10)*1000));
    if(mr.state!=="inactive")mr.stop();
    await stopped;
    const blob=new Blob(chunks,{type:mr.mimeType||"video/webm"});
    if(blob.size<1024)throw new Error("empty clip");
    await finish(blob);
  }catch(e){
    await finish(null,String(e&&e.message||e));
  }finally{
    try{if(liveId)await fetch(api("/api/camera-live?recToken="+encodeURIComponent(token)),{
      method:"POST",headers:{"Content-Type":"application/json","X-Presence-Action":"camera-live"},
      body:JSON.stringify({action:"end",deviceId:cfg.deviceId,id:liveId})
    });}catch(_){}
    try{if(pc)pc.close();}catch(_){}
  }
})();
</script></body></html>"""

LOGIN_PAGE = r"""<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>재실 센서 · 로그인</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f3f6fa;color:#132a47;font:15px/1.6 'Malgun Gothic',sans-serif}
main{width:min(440px,94vw);margin:8vh auto;padding:28px;background:white;border-radius:18px;box-shadow:0 8px 24px #14346a10}
h1{font-size:23px;margin:6px 0 20px}small{font-weight:700;color:#2867da;letter-spacing:1px}
input,button{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid #dce3ec;width:100%;margin:5px 0 13px}
button{cursor:pointer;background:#2464d9;color:white;font-weight:bold;border:0}
.secondary{background:#edf2fa;color:#284973}p{color:#52657d}strong{font-size:30px;letter-spacing:4px}
.code-row{display:flex;gap:8px;align-items:center;margin:5px 0 13px}.code-row input{margin:0;flex:1}
.code-row .toggle{width:auto;margin:0;white-space:nowrap;padding:10px 12px}
#notice{color:#aa4400}details{border-top:1px solid #dde4ee;padding-top:16px}summary{cursor:pointer}
</style><main><small>PRESENCE SENSOR</small><h1>재실 센서 모니터</h1>
<section id="guest" hidden>
<form id="login"><label>사용자 ID<input id="uid" autocomplete="username" maxlength="32" required></label>
<label for="code">일회용 로그인 코드</label>
<div class="code-row"><input type="password" id="code" autocomplete="one-time-code" required maxlength="16"><button type="button" id="toggleCode" class="secondary toggle" aria-pressed="false">표시</button></div>
<button>내 SmartThings 계정 연결</button></form>
<p>서버 관리자에게 ID와 10분간 유효한 코드를 받으세요. Samsung 비밀번호는 여기에 입력하지 마세요.</p>
<details><summary>관리자 본인 기기 등록</summary><p>서버 PC 기본 계정의 사용자·기기 관리에서 아래 코드를 등록하세요.</p>
<button class="secondary" id="pair">등록 코드 받기</button><strong id="number"></strong></details>
</section>
<section id="waiting" hidden><p id="state"></p>
<div id="remoteOauth" hidden style="margin:12px 0;padding:14px;border-radius:12px;background:#f8fafc;border:1px solid #dce3ec">
<p style="margin:0 0 8px;font-weight:700;color:#132a47">1단계 · 본인 PC에서 Samsung 로그인</p>
<button id="openSamsung" type="button">Samsung 로그인 열기</button>
<p id="oauthLinkBox" hidden style="font-size:13px;margin:0 0 10px">새 탭이 안 열리면 <a id="oauthLink" target="_blank" rel="noopener">여기를 클릭</a>하세요.</p>
<p style="margin:10px 0 6px;font-weight:700;color:#132a47">2단계 · 완료 주소 붙여넣기</p>
<p style="margin:0 0 8px;font-size:13px">로그인 후 <b>‘연결할 수 없습니다’</b> 화면이 뜨면, 브라우저 주소창 전체(<code>http://localhost:61973/finish?code=...</code>)를 복사해 아래에 붙여넣으세요.</p>
<input id="callbackUrl" placeholder="http://localhost:61973/finish?code=..." autocomplete="off">
<button id="finishSamsung" type="button">연결 완료</button>
</div>
<button id="retry" class="secondary">서버 PC에서 연결 시도</button>
<button id="exit" class="secondary">이 기기 로그아웃</button></section>
<p id="notice" role="alert"></p></main>
<script>
const el=id=>document.getElementById(id);
async function request(path,body){
 const r=await fetch(path,body?{method:"POST",headers:{"Content-Type":"application/json","X-Presence-Action":"user"},body:JSON.stringify(body)}:{cache:"no-store"});
 const obj=await r.json();if(!r.ok)throw Error(obj.error||"요청 실패");return obj;
}
async function check(){
 const s=await request("/api/user/status");
 if(s.ready){location.replace("/");return}
 el("guest").hidden=s.owner||s.signedIn;
 el("waiting").hidden=!el("guest").hidden;
 el("exit").hidden=!s.signedIn;
 el("remoteOauth").hidden=!s.signedIn||s.connected;
 el("retry").hidden=!s.signedIn||s.busy||s.connected;
 el("state").textContent=s.owner?"서버 PC에서 기본 SmartThings 계정에 연결하면 자동으로 열립니다.":
 s.connected?"CLI 연결 완료. 관리자가 서버 PC에서 연결된 계정을 확인하면 화면이 열립니다.":
 s.busy?"Samsung 인증을 기다리는 중입니다. 아래 1·2단계로 본인 PC에서 완료하거나 서버 PC에서 인증하세요.":
 "본인 SmartThings 계정을 1회 연결하면 이후부터 자동으로 열립니다.";
}
async function act(action){
 el("notice").textContent="";
 try{
 if(action==="pair"){el("number").textContent=(await request("/api/device/pair")).code;return}
 if(action==="oauth_start"){
  el("openSamsung").disabled=true;
  try{
   const res=await request("/api/user",{action:"oauth_start"});
   if(res.alreadyConnected){await check();return}
   if(res.authUrl){
    el("oauthLink").href=res.authUrl;el("oauthLinkBox").hidden=false;
    window.open(res.authUrl,"_blank","noopener");
   }
  }finally{el("openSamsung").disabled=false}
  await check();return;
 }
 if(action==="oauth_finish"){
  const url=el("callbackUrl").value.trim();
  if(!url){el("notice").textContent="주소창의 http://localhost:.../finish?code=... 주소를 붙여넣으세요.";return}
  el("finishSamsung").disabled=true;
  try{
   await request("/api/user",{action:"oauth_finish",callbackUrl:url});
   el("callbackUrl").value="";location.replace("/");return;
  }finally{el("finishSamsung").disabled=false}
 }
 await request("/api/user",{action,uid:el("uid").value,code:el("code").value});
 el("code").value="";await check();
 }catch(e){el("notice").textContent=e.message}
}
el("login").onsubmit=e=>{e.preventDefault();act("login")};
el("toggleCode").onclick=()=>{const c=el("code"),show=c.type==="password";c.type=show?"text":"password";el("toggleCode").textContent=show?"숨김":"표시";el("toggleCode").setAttribute("aria-pressed",String(show))};
el("openSamsung").onclick=()=>act("oauth_start");
el("finishSamsung").onclick=()=>act("oauth_finish");
el("retry").onclick=()=>act("connect");el("exit").onclick=()=>act("logout");el("pair").onclick=()=>act("pair");
const inviteParams=new URLSearchParams(location.search);
const inviteUid=(inviteParams.get("uid")||"").trim(),inviteCode=(inviteParams.get("code")||"").trim();
if(inviteUid&&inviteCode){
 el("uid").value=inviteUid;el("code").value=inviteCode;
 history.replaceState({},"","/");
}
async function poll(){try{await check()}catch(e){el("notice").textContent=e.message}setTimeout(poll,4000)}
(async()=>{
 if(inviteUid&&inviteCode){
  try{const s=await request("/api/user/status");if(!s.ready&&!s.signedIn){await act("login");}}
  catch(e){el("notice").textContent=e.message}
 }
 poll();
})();
</script></html>"""


class SharedSensors(State):
    """A per-user view of only the selected sensors in the owner's saved CSV."""
    shared_only = True

    def __init__(self, owner, inventory, slot, allowed):
        super().__init__(account=slot)
        self.cli = None
        self.owner = owner
        self.source_inventory = inventory
        self.allowed = allowed
        self.archive_status = "관리자가 공유한 센서 · 저장 이력"
        devices = [d for d in inventory["devices"] if did(d) in allowed]
        rooms = [dict(r, deviceCount=sum(d.get("roomId") == r["roomId"] for d in devices))
                 for r in inventory["rooms"] if any(d.get("roomId") == r["roomId"] for d in devices)]
        locations = [dict(loc, roomCount=sum(r["locationId"] == loc["locationId"] for r in rooms),
                          deviceCount=sum(d.get("locationId") == loc["locationId"] for d in devices))
                     for loc in inventory["locations"] if any(r["locationId"] == loc["locationId"] for r in rooms)]
        self.inventory = dict(locations=locations, rooms=rooms, devices=devices)

    def _archive_and_merge_history(self, data, start, end, per_device_limit, missing_days=None):
        with self.owner.raw_archive_lock:
            rows = self.owner._load_raw_history(set(data) & self.allowed, start, end, missing_days=missing_days)
        return rows, sum(map(len, rows.values()))

    def _camera_room_config(self, *args):
        return {}

    def _prepare_report_camera(self, *args):
        pass

    def _get_room_report_cache(self, *args):
        # Reload the allowed CSV on an explicit refresh.
        return None


class DeviceAccess:
    """Browser approvals survive server restarts. Pairing codes expire in memory."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.pending = {}
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT, digest TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL, approved TEXT NOT NULL)""")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users(
                    slot INTEGER PRIMARY KEY CHECK(slot >= 2), uid TEXT NOT NULL UNIQUE,
                    enabled INTEGER NOT NULL DEFAULT 1, verified INTEGER NOT NULL DEFAULT 0,
                    grants TEXT NOT NULL DEFAULT '[]', ticket TEXT, deadline REAL);
                CREATE TABLE IF NOT EXISTS web_sessions(
                    digest TEXT PRIMARY KEY, slot INTEGER NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS access_log(
                    id INTEGER PRIMARY KEY, at TEXT, uid TEXT, event TEXT, address TEXT);
            """)
            schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
            if schema and "IN (2,3)" in (schema[0] or ""):
                db.executescript("""
                    CREATE TABLE users_new(
                        slot INTEGER PRIMARY KEY CHECK(slot >= 2), uid TEXT NOT NULL UNIQUE,
                        enabled INTEGER NOT NULL DEFAULT 1, verified INTEGER NOT NULL DEFAULT 0,
                        grants TEXT NOT NULL DEFAULT '[]', ticket TEXT, deadline REAL);
                    INSERT INTO users_new(slot,uid,enabled,verified,grants,ticket,deadline)
                        SELECT slot,uid,enabled,verified,grants,ticket,deadline FROM users;
                    DROP TABLE users;
                    ALTER TABLE users_new RENAME TO users;
                """)
        self.shared = {}
        self.connecting = set()
        self.remote_oauth = {}

    @staticmethod
    def audit(db, uid, event, address=""):
        db.execute("INSERT INTO access_log(at,uid,event,address) VALUES(?,?,?,?)",
                   (datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"), uid, event, address[:64]))
        db.execute("DELETE FROM access_log WHERE id <= (SELECT max(id)-5000 FROM access_log)")

    def log(self, uid, event, address):
        with closing(sqlite3.connect(self.path)) as db, db:
            self.audit(db, uid, event, address)

    def admin(self, data):
        action = data.get("action")
        slot = data.get("slot")
        uid = str(data.get("uid", "")).strip()
        if action == "create":
            if slot not in (None, 0) and (type(slot) is not int or slot < 2):
                raise DashboardError("추가 계정 번호는 2 이상이어야 합니다.")
        elif action != "users" and (type(slot) is not int or slot < 2 or slot not in EXTRA_ACCOUNTS):
            raise DashboardError("유효한 추가 계정을 선택하세요.")
        devices = (STATE.inventory or {}).get("devices", [])
        catalog = [{"id": did(d), "label": " / ".join(str(x or "-") for x in
                    (d.get("locationName"), d.get("roomName"), label(d)))} for d in devices]
        result = {"sensors": catalog}
        connect_user = None
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            if action != "users":
                if action == "create" and slot in (None, 0):
                    used = [1, *EXTRA_ACCOUNTS.keys(), *(r[0] for r in db.execute("SELECT slot FROM users"))]
                    slot = max(used) + 1
                user = db.execute("SELECT * FROM users WHERE slot=?", (slot,)).fetchone()
                if action == "create":
                    if not re.fullmatch(r"[가-힣A-Za-z0-9_.-]{2,32}", uid) or user or db.execute(
                            "SELECT 1 FROM users WHERE uid=?", (uid,)).fetchone():
                        raise DashboardError("사용하지 않은 계정과 고유 ID(2~32자)를 입력하세요.")
                    ensure_extra_account(slot, storage_name=uid)
                    db.execute("INSERT INTO users(slot,uid) VALUES(?,?)", (slot, uid))
                    result["slot"] = slot
                elif not user:
                    if action == "disconnect":
                        return {}
                    raise DashboardError("먼저 사용자 ID를 등록하세요.")
                else:
                    uid = user["uid"]
                    if action == "ticket" and user["enabled"]:
                        code = secrets.token_hex(8)
                        db.execute("UPDATE users SET ticket=?, deadline=? WHERE slot=?",
                                   (self.digest(code), time.time()+600, slot))
                        result["code"] = code
                        lan_url = lan_base_url()
                        if lan_url:
                            result["inviteUrl"] = f"{lan_url}/?uid={quote(uid, safe='')}&code={code}"
                    elif action == "connect" and user["enabled"]:
                        connect_user = dict(user)
                    elif action == "verify" and ensure_extra_account(slot).inventory is not None:
                        db.execute("UPDATE users SET verified=1 WHERE slot=?", (slot,))
                    elif action in ("disable", "enable", "disconnect"):
                        db.execute("DELETE FROM web_sessions WHERE slot=?", (slot,))
                        db.execute("UPDATE users SET enabled=?,ticket=NULL,verified=? WHERE slot=?",
                                   (user["enabled"] if action == "disconnect" else int(action == "enable"),
                                    0 if action == "disconnect" else user["verified"], slot))
                    elif action == "share":
                        selected = data.get("sensors")
                        if (not isinstance(selected, list) or not all(isinstance(x, str) for x in selected)
                                or not set(selected) <= {d["id"] for d in catalog}):
                            raise DashboardError("현재 기본 계정의 센서를 선택하세요.")
                        db.execute("UPDATE users SET grants=? WHERE slot=?", (json.dumps(sorted(set(selected))), slot))
                    else:
                        raise DashboardError("사용자 활성화 상태와 CLI 연결을 확인하세요.")
                if action in ("disable", "share", "disconnect"):
                    self.shared.pop(slot, None)
                events = {"create":"ID 등록", "ticket":"코드 발급", "connect":"CLI 연결 요청", "verify":"CLI 승인",
                          "share":"공유 변경", "disable":"사용 중지", "enable":"활성화", "disconnect":"CLI 해제"}
                self.audit(db, uid, events[action], "서버 PC")
        if connect_user is not None:
            self.connect(connect_user, "서버 PC", auto_verify=True)
        with self.lock, closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            result["users"] = []
            for row in db.execute("SELECT slot,uid,enabled,verified,grants FROM users ORDER BY slot"):
                state = ensure_extra_account(row["slot"], storage_name=row["uid"])
                result["users"].append(dict(dict(row), grants=json.loads(row["grants"]),
                                            connected=state.inventory is not None,
                                            connecting=row["slot"] in self.connecting or state.login_lock.locked()))
            result["slots"] = sorted(EXTRA_ACCOUNTS.keys())
            result["logs"] = [dict(r) for r in db.execute(
                "SELECT at,uid,event,address FROM access_log ORDER BY id DESC LIMIT 60")]
        return result

    @staticmethod
    def digest(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def login(self, data, address):
        uid = str(data.get("uid", "")).strip()[:32]
        code = str(data.get("code", "")).strip()
        token = secrets.token_hex(32)
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            now = time.time()
            db.execute("DELETE FROM web_sessions WHERE expires<=?", (now,))
            row = db.execute("SELECT slot FROM users WHERE uid=? AND enabled=1 AND ticket=? AND deadline>?",
                             (uid, self.digest(code), now)).fetchone()
            if row:
                db.execute("UPDATE users SET ticket=NULL WHERE slot=?", row)
                db.execute("INSERT INTO web_sessions VALUES(?,?,?)", (self.digest(token),row[0],now+31536000))
            self.audit(db, uid, "로그인" if row else "로그인 실패", address)
        if not row:
            raise DashboardError("사용자 ID와 일회용 코드를 확인하세요.")
        return token

    def touch_session(self, token):
        if not re.fullmatch("[0-9a-f]{64}", token):
            return
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE web_sessions SET expires=? WHERE digest=?", (time.time() + 31536000, self.digest(token)))

    def principal(self, token):
        if not re.fullmatch("[0-9a-f]{64}", token):
            return None
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("""SELECT u.slot,uid,verified,grants FROM web_sessions s
                JOIN users u ON u.slot=s.slot WHERE u.enabled=1 AND s.digest=? AND s.expires>?""",
                (self.digest(token),time.time())).fetchone()

    def sign_out(self, token, address):
        user = self.principal(token)
        if user:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("DELETE FROM web_sessions WHERE digest=?", (self.digest(token),))
                self.audit(db, user["uid"], "로그아웃", address)

    def connect(self, user, address, *, auto_verify: bool = False):
        slot = user["slot"]
        state = ensure_extra_account(slot)
        with self.lock:
            if state.inventory is not None or slot in self.connecting or state.login_lock.locked():
                return
            if self.connecting:
                raise DashboardError("다른 CLI 인증이 진행 중입니다. 잠시 후 다시 시도하세요.")
            self.connecting.add(slot)
        def run():
            try:
                self.log(user["uid"], "CLI 연결 시작", address)
                state.load_inventory()
                if auto_verify:
                    with self.lock, closing(sqlite3.connect(self.path)) as db, db:
                        db.execute("UPDATE users SET verified=1 WHERE slot=?", (slot,))
                        self.audit(db, user["uid"], "CLI 승인", address)
                self.log(user["uid"], "CLI 연결 완료", address)
            except Exception as exc:
                log_error(f"CLI slot {slot}", exc)
                self.log(user["uid"], "CLI 연결 실패", address)
            finally:
                with self.lock:
                    self.connecting.discard(slot)
        threading.Thread(target=run, daemon=True).start()

    def start_remote_oauth(self, user, address):
        import http.client
        slot = user["slot"]
        uid = user["uid"]
        state = ensure_extra_account(slot, storage_name=uid)
        if state.inventory is not None:
            return {"alreadyConnected": True}
        if state.demo or not state.cli:
            raise DashboardError("SmartThings CLI를 찾을 수 없습니다.")
        with self.lock:
            existing = self.remote_oauth.get(slot)
            if existing and existing["proc"].poll() is None and existing.get("auth_url"):
                return {"authUrl": existing["auth_url"]}
            if any(s != slot and item["proc"].poll() is None for s, item in self.remote_oauth.items()):
                raise DashboardError("다른 사용자의 Samsung 인증이 진행 중입니다. 잠시 후 다시 시도하세요.")
            if existing:
                try:
                    existing["proc"].kill()
                except Exception:
                    pass
                self.remote_oauth.pop(slot, None)
            if self.connecting - {slot}:
                raise DashboardError("다른 CLI 인증이 진행 중입니다. 잠시 후 다시 시도하세요.")
            self.connecting.add(slot)
        proc = None
        try:
            proc = subprocess.Popen(
                [state.cli, "locations", "-j", "--profile", f"presence{slot}"],
                env=cli_environment(slot),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(BASE_DIR),
                creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
            )
            auth_url = ""
            found_port = 0
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate()
                    if proc.returncode == 0:
                        state.load_inventory()
                        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
                            db.execute("UPDATE users SET verified=1 WHERE slot=?", (slot,))
                            self.audit(db, uid, "CLI 원격 연결 및 자동 승인", address)
                        with self.lock:
                            self.connecting.discard(slot)
                        return {"alreadyConnected": True}
                    raise DashboardError((err or out or "SmartThings CLI 시작 실패").strip()[-500:])
                for port in (61973, 61974, 61975):
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                        conn.request("GET", "/start")
                        resp = conn.getresponse()
                        loc = resp.getheader("Location") or ""
                        resp.read()
                        conn.close()
                        if resp.status in (301, 302, 303, 307, 308) and loc.startswith("https://"):
                            auth_url = loc
                            found_port = port
                            break
                    except OSError:
                        pass
                if auth_url:
                    break
                time.sleep(0.25)
            if not auth_url:
                raise DashboardError("Samsung 로그인 주소를 준비하지 못했습니다. 잠시 후 다시 시도하세요.")
            with self.lock:
                self.remote_oauth[slot] = {
                    "proc": proc, "port": found_port, "auth_url": auth_url,
                    "started": time.monotonic(), "uid": uid,
                }
            self.log(uid, "원격 Samsung 로그인 시작", address)

            def watchdog(p_ref, s_ref):
                try:
                    p_ref.wait(timeout=300)
                except subprocess.TimeoutExpired:
                    try:
                        p_ref.kill()
                    except Exception:
                        pass
                finally:
                    with self.lock:
                        cur = self.remote_oauth.get(s_ref)
                        if cur and cur["proc"] is p_ref:
                            self.remote_oauth.pop(s_ref, None)
                        self.connecting.discard(s_ref)

            threading.Thread(target=watchdog, args=(proc, slot), daemon=True).start()
            return {"authUrl": auth_url}
        except Exception:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            with self.lock:
                self.remote_oauth.pop(slot, None)
                self.connecting.discard(slot)
            raise

    def finish_remote_oauth(self, user, callback_url: str, address: str):
        import http.client
        slot = user["slot"]
        uid = user["uid"]
        state = ensure_extra_account(slot, storage_name=uid)
        raw = str(callback_url or "").strip()
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        if (parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1")
                or parsed.path != "/finish" or parsed.port not in (61973, 61974, 61975)
                or not qs.get("code")):
            raise DashboardError("Samsung 로그인 완료 후 주소창의 http://localhost:61973/finish?code=... 주소 전체를 복사해 붙여넣으세요.")
        with self.lock:
            entry = self.remote_oauth.get(slot)
        if not entry or entry["proc"].poll() is not None:
            raise DashboardError("진행 중인 Samsung 인증이 만료되었습니다. [Samsung 로그인 열기]를 다시 눌러주세요.")
        if parsed.port != entry["port"]:
            raise DashboardError(f"인증 포트가 일치하지 않습니다({entry['port']}). [Samsung 로그인 열기]로 새로 로그인해 주세요.")
        try:
            conn = http.client.HTTPConnection("127.0.0.1", entry["port"], timeout=15)
            conn.request("GET", f"{parsed.path}?{parsed.query}")
            resp = conn.getresponse()
            resp.read()
            conn.close()
        except OSError as exc:
            raise DashboardError("인증 코드 전달에 실패했습니다. [Samsung 로그인 열기]를 다시 눌러주세요.") from exc
        try:
            entry["proc"].wait(timeout=20)
        except subprocess.TimeoutExpired:
            try:
                entry["proc"].kill()
            except Exception:
                pass
            raise DashboardError("SmartThings CLI 인증 완료 확인 시간이 초과되었습니다.")
        finally:
            with self.lock:
                self.remote_oauth.pop(slot, None)
                self.connecting.discard(slot)
        state.load_inventory()
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE users SET verified=1 WHERE slot=?", (slot,))
            self.audit(db, uid, "CLI 원격 연결 및 자동 승인", address)
        return {"ok": True, "ready": True}

    def shared_view(self, user):
        inventory = STATE.inventory
        allowed = frozenset(json.loads(user["grants"]))
        slot = user["slot"]
        if not inventory or not allowed:
            return None
        with self.lock:
            view = self.shared.get(slot)
            if not view or view.source_inventory is not inventory or view.allowed != allowed:
                view = self.shared[slot] = SharedSensors(STATE, inventory, slot, allowed)
            return view if view.inventory["rooms"] else None

    def identify(self, token):
        if not re.fullmatch("[0-9a-f]{64}", token):
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT name FROM devices WHERE digest=?", (digest,)).fetchone()
            return row[0] if row else None

    def pair(self, token):
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            now = time.monotonic()
            self.pending = {k: v for k, v in self.pending.items() if v[1] > now}
            for code, (key, _) in self.pending.items():
                if key == digest:
                    return code, token
            if len(self.pending) >= 128:
                raise DashboardError("등록 요청이 많습니다. 잠시 후 다시 시도하세요.")
            token = secrets.token_hex(32)
            digest = hashlib.sha256(token.encode()).hexdigest()
            while True:
                code = f"{secrets.randbelow(100000000):08d}"
                if code not in self.pending:
                    self.pending[code] = (digest, now + 600)
                    return code, token

    def manage(self, data):
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            action = data.get("action")
            if action == "approve":
                name = str(data.get("name") or "").strip()
                code = str(data.get("code", "")).strip()
                if not 1 <= len(name) <= 48:
                    raise DashboardError("기기 이름을 확인하세요.")
                entry = self.pending.get(code)
                if not entry or entry[1] <= time.monotonic():
                    raise DashboardError("등록 코드가 올바르지 않거나 만료됐습니다.")
                db.execute("INSERT INTO devices(digest,name,approved) VALUES (?,?,?)",
                           (entry[0], name, datetime.now(KST).strftime("%Y-%m-%d %H:%M")))
                self.audit(db, name, "본인 기기 승인", "서버 PC")
                del self.pending[code]
            elif action == "revoke" and type(data.get("id")) is int:
                existing = db.execute("SELECT name FROM devices WHERE id=?", (data["id"],)).fetchone()
                if existing:
                    self.audit(db, existing[0], "본인 기기 해제", "서버 PC")
                db.execute("DELETE FROM devices WHERE id=?", (data["id"],))
            elif action != "list":
                raise DashboardError("기기 관리 요청을 확인하세요.")
            db.row_factory = sqlite3.Row
            return {"devices": [dict(row) for row in db.execute(
                "SELECT id,name,approved FROM devices ORDER BY id DESC")]}


class Handler(BaseHTTPRequestHandler):
    @staticmethod
    def _idle_options(q: dict[str, list[str]]) -> IdleAnalysisOptions:
        return IdleAnalysisOptions(
            mode=q.get("idleMode", ["schedule"])[0],
            start=q.get("analysisStart", [""])[0],
            end=q.get("analysisEnd", [""])[0],
            daily_start=q.get("dailyStart", ["19:00"])[0],
            daily_end=q.get("dailyEnd", ["07:00"])[0],
            day=q.get("analysisDay", [""])[0],
            apply_weekends=q.get("applyWeekends", ["0"])[0] == "1",
            apply_holidays=q.get("applyHolidays", ["0"])[0] == "1",
        )

    @staticmethod
    def _schedule_args(q: dict[str, list[str]]) -> tuple:
        start_s = q.get("scheduleStartDateTime", [""])[0]
        end_s = q.get("scheduleEndDateTime", [""])[0]
        if not start_s and not end_s:
            return (
                q.get("scheduleStart", ["19:00"])[0],
                q.get("scheduleEnd", ["07:00"])[0],
                q.get("applyStartDate", [""])[0],
                q.get("applyEndDate", [""])[0],
            )
        try:
            start = datetime.strptime(start_s, "%Y-%m-%dT%H:%M").replace(tzinfo=KST)
            end = datetime.strptime(end_s, "%Y-%m-%dT%H:%M").replace(tzinfo=KST)
        except ValueError as e:
            raise DashboardError("무인 시작/종료 일시 형식을 확인하세요.") from e
        if end <= start:
            raise DashboardError("무인 종료 일시는 무인 시작 일시보다 이후여야 합니다.")
        return (
            start.strftime("%H:%M"), end.strftime("%H:%M"),
            start.date().isoformat(), end.date().isoformat(), (start, end),
        )

    def log_message(self, fmt, *args):
        if sys.stdout is not None:
            sys.stdout.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def send_bytes(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except ConnectionError:
            pass

    def send_json(self, obj: Any, code: int = 200):
        self.send_bytes(
            code,
            json.dumps(obj, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _check_timeline_connection(self) -> None:
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable or self.connection.recv(1, socket.MSG_PEEK):
                return
        except OSError:
            pass
        raise ConnectionAbortedError("실시간 측정을 중지했습니다.")

    def user_token(self):
        try:
            return SimpleCookie(self.headers.get("Cookie", ""))["ps_user"].value
        except (CookieError, KeyError):
            return ""

    def lan_identity(self, devices):
        token = self.device_token()
        name = devices.identify(token)
        if name:
            self.principal_key = devices.digest(token)
            return name, None, STATE
        token = self.user_token()
        user = devices.principal(token)
        if user:
            self.principal_key = devices.digest(token)
            return user["uid"], user, EXTRA_ACCOUNTS.get(user["slot"])
        return None, None, None

    def user_action(self):
        devices = getattr(self.server, "device_access", None)
        if not devices or self.headers.get("X-Presence-Action") != "user":
            return self.send_json({"error": "잘못된 요청입니다."}, 403)
        address = self.headers.get("X-Presence-Client", "")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                raise ValueError()
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError()
            name, user, state = self.lan_identity(devices)
            action = data.get("action")
            if action == "login" and not state:
                self.new_user = devices.login(data, address)
                user = devices.principal(self.new_user)
                if user:
                    slot_state = ensure_extra_account(user["slot"], storage_name=user["uid"])
                    if slot_state.demo or slot_state.resume_cli.is_file():
                        devices.connect(user, address)
            elif action == "logout" and user:
                devices.sign_out(self.user_token(), address)
                self.new_user = ""
            elif action == "connect" and user:
                devices.connect(user, address)
            elif action == "oauth_start" and user:
                return self.send_json(devices.start_remote_oauth(user, address))
            elif action == "oauth_finish" and user:
                return self.send_json(devices.finish_remote_oauth(user, data.get("callbackUrl", ""), address))
            else:
                return self.send_json({"error": "계정 변경은 서버 PC에서만 가능합니다."}, 403)
            return self.send_json({"ok": True})
        except (ValueError, DashboardError) as e:
            return self.send_json({"error": str(e) if isinstance(e, DashboardError) else "요청 형식 오류"}, 400)

    def lan_view(self, *, create: bool) -> ReportSession:
        self.view_cookie = "ps_shared" if self.view_state.shared_only else "ps_view"
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            key = cookies[self.view_cookie].value if self.view_cookie in cookies else ""
        except CookieError:
            key = ""
        now = time.monotonic()
        with self.view_state.lock:
            views = self.view_state.lan_views
            for old, (seen, session) in list(views.items()):
                if now - seen > 1800 and not session.running():
                    del views[old]
            if key in views and views[key][1].principal == self.principal_key:
                session = views[key][1]
            elif not create:
                raise DashboardError("조회 세션이 만료되었습니다. 리포트를 다시 조회하세요.")
            else:
                if len(views) >= 32:
                    raise DashboardError("사내망 조회 사용자가 많습니다. 잠시 후 다시 시도하세요.")
                key = uuid.uuid4().hex
                self.new_view = key
                session = ReportSession(principal=self.principal_key)
            views[key] = (now, session)
            return session

    @staticmethod
    def _limit(q):
        values = q.get("limit", [str(DEFAULT_LIMIT)])
        if len(values) != 1 or not re.fullmatch(r"[0-9]{1,9}", values[0]):
            raise DashboardError("장치별 조회 상한은 숫자로 입력하세요.")
        return max(100, min(MAX_DEVICE_HISTORY, int(values[0])))

    def device_token(self):
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            return cookies["ps_device"].value if "ps_device" in cookies else ""
        except CookieError:
            return ""

    def can_manage_devices(self):
        host = self.headers.get("Host", "")
        return (getattr(self.server, "device_access", None) is not None
                and self.client_address[0] == "127.0.0.1"
                and self.headers.get("X-Presence-LAN") != "1"
                and host in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"))

    def end_headers(self):
        if hasattr(self, "new_user"):
            age = 31536000 if self.new_user else 0
            self.send_header("Set-Cookie", f"ps_user={self.new_user}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}")
        if getattr(self, "new_device", None):
            self.send_header("Set-Cookie", f"ps_device={self.new_device}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000")
        if getattr(self, "new_view", None):
            self.send_header("Set-Cookie", f"{self.view_cookie}={self.new_view}; Path=/; HttpOnly; SameSite=Strict")
        super().end_headers()

    def account_route(self, parsed):
        if not parsed.path.startswith("/accounts/"):
            return STATE, parsed
        match = re.fullmatch(r"/accounts/([1-9][0-9]*)(/.*)", parsed.path)
        if not match or self.headers.get("X-Presence-LAN") == "1" or self.client_address[0] != "127.0.0.1":
            return None, parsed
        number = int(match[1])
        if number < 2:
            return None, parsed
        return EXTRA_ACCOUNTS.get(number), parsed._replace(path=match[2])

    def do_GET(self):
        if self.client_address[0] != "127.0.0.1":
            return self.send_json({"error": "LAN 프록시로 접속하세요."}, 403)
        p = urlparse(self.path)
        q = parse_qs(p.query)
        lan = self.headers.get("X-Presence-LAN") == "1"
        redirect = bool(re.fullmatch(r"/accounts/[1-9][0-9]*", p.path))
        if redirect:
            p = p._replace(path=p.path + "/")
            target = p.path + ("?" + p.query if p.query else "")
        state, p = self.account_route(p)
        if state is None:
            return self.send_json({"error": "Not Found"}, 404)
        if redirect:
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        session = None
        interactive = False
        try:
            if p.path == "/favicon.ico":
                return self.send_bytes(204, b"", "image/x-icon")
            if lan:
                if p.path == "/api/health":
                    return self.send_json({"ok": True, "lan": True})
                if p.path in ("/api/connect", "/api/logout"):
                    return self.send_json({"error": "계정 관리는 서버 PC에서만 가능합니다."}, 403)
                devices = getattr(self.server, "device_access", None)
                if devices is None:
                    return self.send_json({"error": "접근 관리 준비 중입니다."}, 503)
                name, user, state = self.lan_identity(devices)
                address = self.headers.get("X-Presence-Client", "")
                if p.path == "/api/device/pair" and state is None:
                    code, self.new_device = devices.pair(self.device_token())
                    return self.send_json({"code": code})
                connected = state is not None and state.inventory is not None
                ready = connected and (user is None or bool(user["verified"]))
                if p.path == "/api/user/status":
                    return self.send_json({"ready": ready, "signedIn": user is not None, "connected": connected,
                                           "owner": state is STATE, "busy": bool(user and (
                                               user["slot"] in devices.connecting or state.login_lock.locked()))})
                if not ready:
                    if p.path == "/":
                        devices.log(name or "미인증", "로그인 화면", address)
                        page = LOGIN_PAGE
                        server_ip = lan_server_ip()
                        if address and (address == server_ip or address == "127.0.0.1"):
                            banner = (
                                '<div style="margin:0 0 16px;padding:12px 14px;border-radius:10px;'
                                'background:#eff6ff;border:1px solid #bfdbfe;color:#1e3a8a;font-weight:700">'
                                '관리자 PC는 <a href="http://127.0.0.1:8765/" style="color:#1d4ed8">'
                                'http://127.0.0.1:8765/</a>로 접속하세요.</div>'
                            )
                            page = page.replace("<h1>재실 센서 모니터</h1>", "<h1>재실 센서 모니터</h1>" + banner, 1)
                        return self.send_bytes(200, page.encode(), "text/html; charset=utf-8")
                    return self.send_json({"error": "인증 또는 CLI 연결이 필요합니다."}, 401)
                shared = p.path.startswith("/shared/")
                if shared:
                    state = devices.shared_view(user) if user else None
                    if not state:
                        return self.send_json({"error": "공유된 센서가 없습니다."}, 403)
                    p = p._replace(path=p.path[len("/shared"):])
                    if p.path not in ("/", "/api/status", "/api/health", "/api/inventory/current",
                                      "/api/report/start", "/api/report/job", "/api/report/server-latest",
                                      "/api/raw", "/api/export.csv", "/api/export_raw.csv",
                                      "/api/presence-timeline", "/api/camera-config"):
                        return self.send_json({"error": "공유 센서 조회만 가능합니다."}, 403)
                    if p.path == "/api/presence-timeline" and ("after" in q or "mode" in q):
                        return self.send_json({"error": "공유 센서 실시간 추적은 지원하지 않습니다."}, 403)
                    if p.path == "/api/health":
                        return self.send_json({"ok": True, "lan": True})
                self.view_state = state
                if p.path == "/":
                    devices.log(name, "공유 화면" if shared else "접속", address)
                if p.path == "/api/status":
                    if user is None:
                        self.new_device = self.device_token()
                    else:
                        token = self.user_token()
                        devices.touch_session(token)
                        self.new_user = token
                    return self.send_json({"lan": True, "appVersion": APP_VERSION,
                                           "deviceRole": "user" if user else "owner",
                                           "hasShared": bool(user and json.loads(user["grants"])),
                                           "deviceName": name, "archiveStatus": state.archive_status})
                if p.path == "/api/report/server-latest":
                    with state.lock:
                        snapshot = state.local_session.active_report
                        result = {"result": None}
                        if state.inventory is not None and snapshot is not None:
                            result = self.lan_view(create=True).share_completed(snapshot)
                    return self.send_json(result)
            if p.path not in {
                "/", "/api/status", "/api/health", "/api/connect", "/api/logout",
                "/api/report-extra", "/api/camera-config", "/api/camera-events", "/api/camera-clips", "/camera-recorder",
                "/api/inventory/current", "/api/report/start", "/api/report/job",
                "/api/idle-analysis", "/api/idle-overview", "/api/idle-previous-history",
                "/api/idle-schedule-analysis", "/api/idle-camera-auto-analysis",
                "/api/presence-timeline", "/api/raw", "/api/report.html",
                "/api/export.csv", "/api/export_raw.csv",
            }:
                return self.send_json({"error": "Not Found"}, 404)
            limit = self._limit(q)
            if lan and state.inventory is None and p.path != "/":
                raise DashboardError("서버 PC에서 SmartThings에 연결한 뒤 서버 목록을 새로고침하세요.")
            if lan and p.path in {"/api/report/job", "/api/presence-timeline", "/api/raw",
                                  "/api/export.csv", "/api/export_raw.csv"}:
                session = self.lan_view(create=False)
            if p.path.startswith("/api/idle-") or p.path in {"/api/report.html", "/api/camera-events"}:
                with state.lock:
                    state.interactive_requests += 1
                    interactive = True
            if p.path == "/":
                # The reverse proxy overwrites the LAN header on every request.
                page = PAGE.replace("__APP_TITLE__", html.escape(APP_TITLE)).replace("__APP_VERSION__", APP_VERSION)
                if lan:
                    hide_selectors = (
                        "#timelineLive" if (user and not shared)
                        else "#extraSaveBtn,#cameraConfigSaveBtn,#cameraUnlinkBtn,#timelineLive,[data-idle-review]"
                    )
                    page = page.replace("/*LAN_VIEW*/false", "true").replace(
                        "</head>", f"<style>.lan-view :is({hide_selectors}){{display:none!important}}"
                        "</style></head>")
                    if user:
                        page = page.replace("/*LAN_USER*/false", "true")
                        page = page.replace("smartthings_sensor_dashboard_", f"user{user['slot']}_dashboard_")
                        page = page.replace("/*HAS_SHARED*/false", "true" if json.loads(user["grants"]) else "false")
                    if shared:
                        page = page.replace("/api/", "/shared/api/").replace("/*SHARED_ONLY*/false", "true")
                        page = page.replace("dashboard_view_", "shared_view_")
                elif EXTRA_ACCOUNTS and self.client_address[0] == "127.0.0.1":
                    if state.account != 1:
                        prefix = f"/accounts/{state.account}"
                        page = page.replace("/api/", prefix + "/api/")
                        for key in ("smartthings_sensor_dashboard_", "stTimelineDelayThresholdSeconds"):
                            page = page.replace(key, f"account{state.account}_{key}")
                    links = []
                    for number, slot in ((1, STATE), *sorted(EXTRA_ACCOUNTS.items())):
                        url = "/" if number == 1 else f"/accounts/{number}/"
                        label = "기본 계정 1" if number == 1 else f"계정 {number}"
                        css = "pill good" if slot is state else "pill"
                        links.append(
                            f'<a class="{css}" href="{url}">{label} · '
                            f'<span id="accountStatus{number}">{html.escape(slot.archive_status)}</span></a>'
                        )
                    nav = '<nav class="statusbar" aria-label="SmartThings 계정">' + "".join(links) + "</nav>"
                    page = page.replace('<div id="status"', nav + '<div id="status"', 1)
                return self.send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")
            if p.path == "/api/status":
                result = state.status()
                result["account"] = state.account
                result["manageDevices"] = state is STATE and self.can_manage_devices()
                if self.client_address[0] == "127.0.0.1":
                    result["additionalAccounts"] = [
                        {"account": n, "archiveStatus": slot.archive_status, "inventoryLoaded": slot.inventory is not None,
                         "rawCsvPendingSyncDates": sorted(str(d) for d in slot.raw_archive_pending_sync_dates.copy()),
                         "registered": slot.resume_cli.is_file() or slot.inventory is not None}
                        for n, slot in ((1, STATE), *sorted(EXTRA_ACCOUNTS.items())) if slot is not state
                    ]
                return self.send_json(result)

            if p.path == "/api/report-extra":
                return self.send_json(state.load_report_extra())

            if p.path == "/api/camera-config":
                return self.send_json(state.get_camera_config(
                    q.get("location", [""])[0],
                    q.get("room", [""])[0],
                ))

            if p.path == "/camera-recorder":
                if lan or self.client_address[0] != "127.0.0.1":
                    return self.send_json({"error": "Forbidden"}, 403)
                tok = q.get("token", [""])[0]
                with state.lock:
                    entry = state.clip_recorder_tokens.get(tok)
                    valid = bool(entry and entry["expires"] >= time.monotonic())
                if not valid:
                    return self.send_json({"error": "Invalid recorder token"}, 403)
                cfg_js = json.dumps({"deviceId": entry["deviceId"], "durationSec": entry["durationSec"]})
                page_html = RECORDER_PAGE.replace("<script>", f"<script>window.__REC_CFG__={cfg_js};", 1)
                return self.send_bytes(200, page_html.encode("utf-8"), "text/html; charset=utf-8")

            if p.path == "/api/camera-clips":
                if shared:
                    return self.send_json({"error": "본인 카메라 영상만 볼 수 있습니다."}, 403)
                cid_s = q.get("id", [""])[0].strip()
                if cid_s:
                    if not cid_s.isdigit():
                        raise DashboardError("잘못된 영상 ID입니다.")
                    path, meta = state.get_camera_clip_file(int(cid_s))
                    body = path.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "video/webm")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "private, max-age=300")
                    self.send_header("Content-Disposition", f'inline; filename="clip_{meta["id"]}.webm"')
                    self.end_headers()
                    self.wfile.write(body)
                    return
                return self.send_json({"clips": state.list_camera_clips(q.get("deviceId", [""])[0], limit)})

            if p.path == "/api/camera-events":
                return self.send_json(state.camera_events_for_room(
                    q.get("location", [""])[0],
                    q.get("room", [""])[0],
                    q.get("reportStart", [""])[0],
                    q.get("reportEnd", [""])[0],
                    limit,
                ))

            if p.path == "/api/inventory/current":
                with state.lock:
                    current_inventory = state.inventory
                if current_inventory is None:
                    raise DashboardError("현재 로드된 Location/Room/Device 목록이 없습니다.")
                if lan:
                    # The UI only needs IDs and capability names from CLI device details.
                    devices = [
                        {"deviceId": did(d), "components": [
                            {"capabilities": [{"id": c.get("id")} for c in component.get("capabilities") or []]}
                            for component in d.get("components") or []]}
                        for d in current_inventory["devices"]
                    ]
                    return self.send_json({**current_inventory, "devices": devices})
                return self.send_json(current_inventory)

            if p.path == "/api/health":
                return self.send_json({
                    "ok": True,
                    "appVersion": APP_VERSION,
                    "sourceHash": APP_SOURCE_HASH,
                    "lanAuthRequired": getattr(self.server, "device_access", None) is not None,
                    "demo": state.demo,
                    "time": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
                })
            if p.path == "/api/connect":
                if state.account != 1 and q.get("auth") == ["fresh"]:
                    self.disconnect_slot(state)
                auth_mode = q.get("auth", ["session"])[0]
                return self.send_json(state.load_inventory(force_login=(auth_mode == "fresh")))

            if p.path == "/api/logout":
                if state.account != 1:
                    self.disconnect_slot(state)
                return self.send_json(state.logout())
            if p.path == "/api/report/start":
                location_id = q.get("location", [""])[0]
                room_id = q.get("room", ["__ALL__"])[0]
                now = datetime.now(KST).replace(second=0, microsecond=0)
                today_start = now.replace(hour=0, minute=0).strftime("%Y-%m-%dT%H:%M")
                now_local = now.strftime("%Y-%m-%dT%H:%M")
                start = q.get("start", [today_start])[0]
                end = q.get("end", [now_local])[0]
                if lan:
                    try:
                        duration = datetime.fromisoformat(end) - datetime.fromisoformat(start)
                    except (ValueError, TypeError) as exc:
                        raise DashboardError("조회 일시 형식이 올바르지 않습니다.") from exc
                    if not timedelta(0) < duration <= timedelta(days=31):
                        raise DashboardError("조회 기간은 0일 초과 31일 이하여야 합니다.")
                    with state.lock:
                        if state.inventory is None or not state._select_devices(location_id, room_id)[0]:
                            raise DashboardError("조회할 장치가 없습니다.")
                        session = self.lan_view(create=True)
                job_id = state.start_report_job(location_id, room_id, start, end, limit, session=session)
                return self.send_json({"jobId": job_id})
            if p.path == "/api/report/job":
                job_id = q.get("id", [""])[0]
                preparation_only = q.get("preparation", [""])[0] == "1"
                return self.send_json(state.job_status(job_id, preparation_only=preparation_only, session=session))
            if p.path == "/api/idle-analysis":
                return self.send_json(state.analyze_idle_false_alarms(
                    q.get("location", [""])[0],
                    q.get("room", [""])[0],
                    q.get("reportStart", [""])[0],
                    q.get("reportEnd", [""])[0],
                    limit,
                    q.get("idleStart", [""])[0],
                    q.get("idleEnd", [""])[0],
                ))

            if p.path == "/api/idle-overview":
                return self.send_json(state.analyze_idle_overview(
                    q.get("location", [""])[0],
                    q.get("room", [""])[0],
                    q.get("reportStart", [""])[0],
                    q.get("reportEnd", [""])[0],
                    limit,
                    self._idle_options(q),
                ))

            if p.path == "/api/idle-previous-history":
                return self.send_json(state.analyze_previous_idle_history(
                    q.get("location", [""])[0],
                    q.get("room", [""])[0],
                    q.get("reportStart", [""])[0],
                    q.get("reportEnd", [""])[0],
                    limit,
                    self._idle_options(q),
                ))

            if p.path == "/api/idle-schedule-analysis":
                return self.send_json(state.analyze_idle_schedule(
                    q.get("location", [""])[0],
                    q.get("room", [""])[0],
                    q.get("reportStart", [""])[0],
                    q.get("reportEnd", [""])[0],
                    limit,
                    *self._schedule_args(q),
                ))

            if p.path == "/api/idle-camera-auto-analysis":
                return self.send_json(state.analyze_idle_camera_auto(
                    q.get("location", [""])[0],
                    q.get("room", [""])[0],
                    q.get("reportStart", [""])[0],
                    q.get("reportEnd", [""])[0],
                    limit,
                    *self._schedule_args(q),
                ))

            if p.path == "/api/presence-timeline":
                job_id = q.get("jobId", [""])[0]
                if not job_id:
                    raise DashboardError("먼저 리포트를 조회하세요.")
                after = q.get("after", [""])[0]
                if after and (len(after) > 15 or not after.isdecimal()):
                    raise DashboardError("실시간 조회 시각 형식이 올바르지 않습니다.")
                try:
                    result = state.presence_timeline(
                        job_id, int(after) if after else None, q.get("deviceId", [""])[0],
                        session=session, status=q.get("mode", [""])[0] == "status",
                        check_connection=self._check_timeline_connection,
                        recording_id=q.get("recordingId", [""])[0],
                        device_ids=q.get("deviceIds"),
                    )
                except ConnectionAbortedError:
                    return
                return self.send_json(result)

            if p.path == "/api/raw":
                device_id = q.get("deviceId", ["__ALL__"])[0]
                mode = q.get("mode", ["all"])[0]
                modes_csv = q.get("modes", [""])[0]
                modes = [x for x in modes_csv.split(",") if x]
                rows = state.raw_rows_for_device(device_id, mode, modes, job_id=q.get("jobId", [""])[0], session=session)
                return self.send_json({
                    "count": len(rows),
                    "rows": rows,
                })

            if p.path == "/api/report.html":
                location_id = q.get("location", [""])[0]
                room_id = q.get("room", [""])[0]
                start_s = q.get("start", [""])[0]
                end_s = q.get("end", [""])[0]
                idle_start_s = q.get("idleStart", [""])[0]
                idle_end_s = q.get("idleEnd", [""])[0]

                data, filename = state.generate_report_html(
                    location_id,
                    room_id,
                    start_s,
                    end_s,
                    limit,
                    idle_start_s,
                    idle_end_s,
                    save_local=not lan,
                    idle_options=self._idle_options(q) if "idleMode" in q else None,
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")

                # BaseHTTPRequestHandler encodes header values as latin-1.
                # Korean Room names in filename can trigger UnicodeEncodeError.
                # Use ASCII fallback + RFC 5987 UTF-8 filename*.
                ascii_filename = "SmartThings_Report.html"
                utf8_filename = quote(filename, safe="")
                self.send_header(
                    "Content-Disposition",
                    f"inline; filename=\"{ascii_filename}\"; filename*=UTF-8''{utf8_filename}",
                )

                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return

            if p.path == "/api/export.csv":
                data = state.export_csv(q.get("jobId", [""])[0], session=session)
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="smartthings_sensor_report.csv"')
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return

            if p.path == "/api/export_raw.csv":
                data = state.export_raw_csv(q.get("jobId", [""])[0], session=session)
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="smartthings_raw_history.csv"')
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            return self.send_json({"error": "Not Found"}, 404)
        except DashboardError as e:
            return self.send_json({"error": str(e)}, 400)
        except Exception as e:
            log_error("HTTP handler", e)
            if lan:
                return self.send_json({"error": "서버 PC의 오류 로그를 확인하세요."}, 500)
            return self.send_json({
                "error": f"예상하지 못한 오류: {e}",
                "log": str(ERROR_LOG),
            }, 500)
        finally:
            if interactive:
                with state.lock:
                    state.interactive_requests -= 1

    def disconnect_slot(self, state):
        devices = getattr(self.server, "device_access", None)
        if devices:
            devices.admin({"action": "disconnect", "slot": state.account})

    def do_POST(self):
        if self.client_address[0] != "127.0.0.1":
            return self.send_json({"error": "LAN 프록시로 접속하세요."}, 403)
        if self.headers.get("X-Presence-LAN") == "1":
            if self.path == "/api/user":
                return self.user_action()
            path_only = urlparse(self.path).path
            if path_only in ("/api/camera-live", "/api/camera-clips", "/api/camera-config", "/api/idle-event-review", "/api/report-extra"):
                devices = getattr(self.server, "device_access", None)
                if devices is None:
                    return self.send_json({"error": "접근 관리 준비 중입니다."}, 503)
                _, user, state = self.lan_identity(devices)
                if path_only in ("/api/camera-live", "/api/camera-clips"):
                    if not state or (user is not None and not user["verified"]) or (user is None and state is not STATE):
                        return self.send_json({"error": "본인 카메라만 볼 수 있습니다."}, 403)
                elif user is None or not user["verified"] or state is None or state is STATE or state.inventory is None:
                    return self.send_json({"error": "저장은 서버 PC 또는 인증된 본인 계정에서만 가능합니다."}, 403)
                p = urlparse(self.path)
            else:
                return self.send_json({"error": "저장은 서버 PC에서만 가능합니다."}, 403)
        else:
            state, p = self.account_route(urlparse(self.path))
            if state is None:
                return self.send_json({"error": "Not Found"}, 404)
        try:
            if p.path == "/api/camera-clips":
                lan = self.headers.get("X-Presence-LAN") == "1"
                q = parse_qs(p.query)
                rec_tok = q.get("token", [""])[0]
                if rec_tok and not lan and self.client_address[0] == "127.0.0.1":
                    with state.lock:
                        entry = state.clip_recorder_tokens.get(rec_tok)
                    if not entry or entry["expires"] < time.monotonic():
                        return self.send_json({"error": "Invalid token"}, 403)
                    err = q.get("error", [""])[0]
                    size = int(self.headers.get("Content-Length", "0") or 0)
                    payload = self.rfile.read(size) if 0 < size <= CAMERA_CLIP_MAX_BYTES else b""
                    if err or len(payload) < 1024:
                        entry["error"] = err or "empty"
                        entry["done"].set()
                        return self.send_json({"ok": False})
                    saved = state.save_camera_clip(
                        entry["deviceId"], entry["cameraLabel"], entry["eventType"],
                        entry["eventTime"], payload, entry["durationSec"], source="auto",
                    )
                    entry["result"] = saved
                    entry["done"].set()
                    return self.send_json(saved)
                if (self.headers.get("X-Presence-Action") != "camera-clip"
                        or (not lan and (not self.can_manage_devices()
                            or self.headers.get("Origin") != "http://" + self.headers.get("Host", "")))):
                    return self.send_json({"error": "영상 저장 권한을 확인하세요."}, 403)
                size = int(self.headers.get("Content-Length", "0") or 0)
                if not 1024 <= size <= CAMERA_CLIP_MAX_BYTES:
                    raise DashboardError("영상 크기를 확인하세요.")
                payload = self.rfile.read(size)
                dev_id = q.get("deviceId", [""])[0].strip()
                if not dev_id:
                    raise DashboardError("카메라 정보가 누락되었습니다.")
                saved = state.save_camera_clip(
                    dev_id,
                    q.get("label", [""])[0].strip() or "camera",
                    q.get("eventType", ["manual"])[0].strip() or "manual",
                    q.get("eventTime", [""])[0].strip(),
                    payload,
                    float(q.get("duration", [CAMERA_CLIP_DEFAULT_DURATION])[0] or CAMERA_CLIP_DEFAULT_DURATION),
                    source="manual",
                )
                return self.send_json(saved)

            if p.path == "/api/camera-live":
                lan = self.headers.get("X-Presence-LAN") == "1"
                q = parse_qs(p.query)
                rec_tok = q.get("recToken", [""])[0]
                rec_valid = False
                if rec_tok and not lan and self.client_address[0] == "127.0.0.1":
                    with state.lock:
                        e = state.clip_recorder_tokens.get(rec_tok)
                        rec_valid = bool(e and e["expires"] >= time.monotonic())
                if (self.headers.get("X-Presence-Action") != "camera-live"
                        or self.headers.get_content_type() != "application/json"
                        or (not lan and not rec_valid and (not self.can_manage_devices()
                            or self.headers.get("Origin") != "http://" + self.headers.get("Host", "")))):
                    return self.send_json({"error": "영상 요청 권한을 확인하세요."}, 403)
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 65536:
                        raise ValueError()
                    data = json.loads(self.rfile.read(size))
                    if not isinstance(data, dict):
                        raise ValueError()
                except ValueError:
                    raise DashboardError("영상 요청 형식 오류")
                client_ip = self.headers.get("X-Presence-Client", "") if lan else lan_server_ip()
                return self.send_json(state.camera_live(data, self.principal_key if lan else "local", client_ip=client_ip))
            if p.path == "/api/device/manage":
                if (state is not STATE or not self.can_manage_devices()
                        or self.headers.get("Origin") != "http://" + self.headers.get("Host", "")):
                    return self.send_json({"error": "서버 PC 기본 계정에서만 관리할 수 있습니다."}, 403)
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if self.headers.get_content_type() != "application/json" or not 0 < length <= 65536:
                        raise ValueError
                    data = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError
                except ValueError:
                    raise DashboardError("기기 관리 요청을 확인하세요.")
                manager = self.server.device_access
                if data.get("action") not in ("list", "approve", "revoke"):
                    return self.send_json(manager.admin(data))
                return self.send_json(manager.manage(data))
            if p.path == "/api/presence-timeline/recording":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if self.headers.get_content_type() != "application/json" or not 0 < length <= 1024:
                        raise ValueError("invalid request")
                    obj = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(obj, dict):
                        raise ValueError("invalid object")
                    job_id, device_id = obj.get("jobId"), obj.get("deviceId", "")
                    if not isinstance(job_id, str) or not isinstance(device_id, str):
                        raise ValueError("invalid identifiers")
                    device_ids = obj.get("deviceIds")
                    if "deviceIds" in obj and (not isinstance(device_ids, list)
                            or not all(isinstance(item, str) and item for item in device_ids)):
                        raise ValueError("invalid device list")
                except ValueError as e:
                    raise DashboardError("실시간 측정 요청 형식이 올바르지 않습니다.") from e
                return self.send_json(state.start_timeline_recording(job_id, device_id, device_ids))

            if p.path == "/api/idle-event-review":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 8192:
                        raise ValueError("invalid length")
                    obj = json.loads(self.rfile.read(length).decode("utf-8"))
                except ValueError as e:
                    raise DashboardError("오탐 판정의 저장 형식이 올바르지 않습니다.") from e
                return self.send_json(state.save_idle_event_review(obj))

            if p.path == "/api/camera-config":
                try:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    length = 0
                if length <= 0 or length > 1_000_000:
                    raise DashboardError("카메라 설정 데이터가 올바르지 않습니다.")
                raw = self.rfile.read(length)
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except Exception as e:
                    raise DashboardError("카메라 설정 JSON 형식 오류") from e
                return self.send_json(state.save_camera_config(obj))

            if p.path == "/api/report-extra":
                try:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    length = 0
                if length <= 0:
                    raise DashboardError("저장할 추가자료가 없습니다.")
                if length > 80_000_000:
                    raise DashboardError("추가자료 용량이 너무 큽니다.")
                raw = self.rfile.read(length)
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except Exception as e:
                    raise DashboardError("추가자료 JSON 형식 오류") from e
                return self.send_json(state.save_report_extra(obj))
            return self.send_json({"error": "Not Found"}, 404)
        except DashboardError as e:
            return self.send_json({"error": str(e)}, 400)
        except Exception as e:
            log_error("HTTP POST handler", e)
            return self.send_json({
                "error": f"예상하지 못한 오류: {e}",
                "log": str(ERROR_LOG),
            }, 500)


def free_port(host: str, start: int) -> int:
    import socket
    for port in range(start, start + 20):
        with socket.socket() as s:
            try:
                s.bind((host, port))
                return port
            except OSError:
                pass
    raise RuntimeError("빈 포트를 찾지 못했습니다.")


STATE = State(False)
EXTRA_ACCOUNTS: dict[int, State] = {}
EXTRA_ACCOUNTS_LOCK = threading.Lock()


def lan_server_ip() -> str:
    cfg = BASE_DIR / ".lan" / "config.json"
    if not cfg.is_file():
        return ""
    try:
        data = json.loads(cfg.read_text(encoding="utf-8-sig"))
        return str(data.get("serverIp") or "").strip()
    except Exception:
        return ""


def lan_base_url() -> str:
    cfg = BASE_DIR / ".lan" / "config.json"
    if not cfg.is_file():
        return ""
    try:
        data = json.loads(cfg.read_text(encoding="utf-8-sig"))
        ip = str(data.get("serverIp") or "").strip()
        port = int(data.get("webPort") or 0)
        if ip and 1024 <= port <= 65535:
            return f"http://{ip}:{port}"
    except Exception:
        pass
    return ""


def ensure_extra_account(
    number: int, *, start_scheduler: bool = True, delay: float = 0, storage_name: str = ""
) -> State:
    if type(number) is not int or number < 2:
        raise ValueError("Invalid additional account slot")
    with EXTRA_ACCOUNTS_LOCK:
        slot = EXTRA_ACCOUNTS.get(number)
        if slot is None:
            slot = State(demo=STATE.demo, account=number, storage_name=storage_name)
            EXTRA_ACCOUNTS[number] = slot
            if start_scheduler and not STATE.demo:
                slot.start_raw_archive_scheduler(delay=delay)
        elif storage_name and slot.storage_name != storage_name:
            slot.set_storage_name(storage_name)
        return slot


def discover_extra_accounts(device_access: DeviceAccess | None = None) -> dict[int, str]:
    slots: dict[int, str] = {2: "", 3: ""}
    accounts_dir = BASE_DIR / "accounts"
    if accounts_dir.is_dir():
        for entry in accounts_dir.iterdir():
            if entry.is_dir() and entry.name.isdecimal():
                num = int(entry.name)
                if num >= 2:
                    slots.setdefault(num, "")
    if device_access is not None:
        try:
            with closing(sqlite3.connect(device_access.path)) as db:
                for num, uid in db.execute("SELECT slot, uid FROM users WHERE slot >= 2"):
                    if isinstance(num, int) and num >= 2:
                        slots[num] = str(uid or "")
        except sqlite3.Error as exc:
            log_error("discover extra accounts", exc)
    return dict(sorted(slots.items()))


def main():
    global STATE, SERVER_PORT
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--demo", action="store_true")
    a = ap.parse_args()

    STATE = State(a.demo)
    port = a.port
    SERVER_PORT = port
    try:
        srv = ThreadingHTTPServer((a.host, port), Handler)
    except OSError as e:
        raise RuntimeError(
            f"Port {port} is already in use. "
            "Stop the existing SmartThings dashboard server before starting this one."
        ) from e
    url = f"http://{a.host}:{port}/"

    print("=" * 72)
    print(APP_TITLE, "V" + APP_VERSION)
    print("URL:", url)
    print("CLI:", STATE.cli or ("DEMO" if a.demo else "찾지 못함"))
    print("오류 로그:", ERROR_LOG)
    print("종료: Ctrl+C")
    print("=" * 72)

    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    if not a.demo and a.host in ("127.0.0.1", "localhost"):
        srv.device_access = DeviceAccess(BASE_DIR / "lan_devices.sqlite3")
    STATE.start_raw_archive_scheduler()
    if not a.demo and a.host in ("127.0.0.1", "localhost"):
        for index, (number, uid) in enumerate(discover_extra_accounts(getattr(srv, "device_access", None)).items(), start=1):
            ensure_extra_account(number, start_scheduler=True, delay=index * 10, storage_name=uid)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for slot in (STATE, *EXTRA_ACCOUNTS.values()):
            slot.raw_archive_scheduler_stop.set()
            slot.archive_wake.set()
        srv.server_close()


if __name__ == "__main__":
    main()
