"""Local DNSHE dashboard and the single owner of the update schedule."""

import copy
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie, CookieError
from urllib.parse import urlsplit

from auth import AuthError, AuthManager, COOKIE_NAME

MIN_INTERVAL = 300
WEB_DIR = Path(__file__).parent / "web"
DNSHE_URL = "https://api005.dnshe.com/index.php?m=domain_hub&endpoint=ddns&action=update"
DEFAULT_CONFIG = {
    "enabled": False, "intervalMinutes": 5, "domain": "", "recordType": "AAAA",
    "addressSource": "host", "manualIp": "", "hostInterfaceIndex": 0, "hostSuffixOrigin": "Dhcp",
}


class ApiError(Exception):
    def __init__(self, status, message, retry_after=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


class Controller:
    def __init__(self, data_dir, host_dir, token_file=None, runner=None, clock=time.time):
        self.data_dir = Path(data_dir)
        self.host_dir = Path(host_dir)
        self.legacy_token_file = Path(token_file) if token_file else None
        self.clock = clock
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.worker = None
        self.scheduler = None
        self.running = False
        self._active_ip = None
        self._active_config = None
        self._known_tokens = set()
        self.csrf_token = secrets.token_urlsafe(32)
        self.runner = runner or self._invoke_script
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.data_dir / "state.json"
        self.credentials_file = self.data_dir / "credentials.json"
        self.data = {
            "version": 2,
            "config": dict(DEFAULT_CONFIG),
            "logs": [],
            "total": 0, "successes": 0, "failures": 0,
            "lastRequestAt": None, "lastAttempt": None, "lastSuccess": None,
            "nextRunAt": None,
        }
        if self.state_file.exists():
            stored = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(stored, dict) or stored.get("version") not in (1, 2) or not isinstance(stored.get("logs"), list):
                raise ValueError("Invalid dashboard state; restore state.json from a backup.")
            if stored["version"] == 1:
                legacy = stored.get("config", {})
                if set(legacy) != {"enabled", "intervalMinutes"}:
                    raise ValueError("Invalid legacy dashboard configuration.")
                config = {**DEFAULT_CONFIG, **legacy,
                          "domain": os.environ.get("DNSHE_LEGACY_DOMAIN", "")}
                try:
                    host_state = json.loads((self.host_dir / "ipv6.json").read_text(encoding="utf-8-sig"))
                    if type(host_state.get("interfaceIndex")) is int and host_state["interfaceIndex"] >= 0:
                        config["hostInterfaceIndex"] = host_state["interfaceIndex"]
                    if host_state.get("suffixOrigin") in ("Dhcp", "Link"):
                        config["hostSuffixOrigin"] = host_state["suffixOrigin"]
                except (OSError, ValueError, AttributeError):
                    pass
                config = self._validate_config(config, complete=True)
                if not config["domain"]:
                    config["enabled"] = False
                    stored["nextRunAt"] = None
                stored["config"] = config
                stored["version"] = 2
                if not self.credentials_file.exists() and self.legacy_token_file:
                    token = self._read_legacy_token()
                    if token and config["domain"]:
                        self._write_credentials(token, config)
                for key in ("lastAttempt", "lastSuccess"):
                    if isinstance(stored.get(key), dict):
                        stored[key] = {"domain": config["domain"], "recordType": "AAAA", **stored[key]}
                stored["logs"] = [{"domain": config["domain"], "recordType": "AAAA", **entry}
                                  for entry in stored["logs"] if isinstance(entry, dict)]
            else:
                stored["config"] = self._validate_config(stored.get("config"), complete=True)
            for key in ("lastRequestAt", "nextRunAt"):
                value = stored.get(key)
                if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                    raise ValueError("Invalid dashboard timestamp in state.json.")
            for key in ("total", "successes", "failures"):
                if key in stored and (type(stored[key]) is not int or stored[key] < 0):
                    raise ValueError("Invalid dashboard counters in state.json.")
            if any(not isinstance(entry, dict) for entry in stored["logs"]):
                raise ValueError("Invalid dashboard history in state.json.")
            self.data.update(stored)
        self._token()
        self.data["logs"] = self._redact_tree(self.data["logs"][:500])
        for key in ("lastAttempt", "lastSuccess"):
            self.data[key] = self._redact_tree(self.data[key])
        self._save()

    @staticmethod
    def _validate_config(payload, complete=False):
        if not isinstance(payload, dict) or set(payload) - set(DEFAULT_CONFIG):
            raise ApiError(400, "配置包含未知字段。")
        if complete and set(payload) != set(DEFAULT_CONFIG):
            raise ApiError(400, "配置文件缺少必要字段。")
        result = dict(payload)
        if "enabled" in payload and type(payload["enabled"]) is not bool:
            raise ApiError(400, "自动更新开关必须为布尔值。")
        if "intervalMinutes" in payload:
            value = payload["intervalMinutes"]
            if type(value) is not int or not 5 <= value <= 1440:
                raise ApiError(400, "更新间隔必须是 5 到 1440 之间的整数分钟。")
        if "domain" in result:
            value = result["domain"]
            if not isinstance(value, str):
                raise ApiError(400, "域名必须为字符串。")
            if value:
                try:
                    value = value.rstrip(".").encode("idna").decode("ascii").lower()
                    labels = value.split(".")
                    if len(value) > 253 or len(labels) < 2 or any(
                            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
                        raise ValueError()
                    for label in labels:
                        if label.startswith("xn--") and label.encode("ascii").decode("idna").encode("idna").decode("ascii") != label:
                            raise ValueError()
                    try:
                        ipaddress.ip_address(value)
                    except ValueError:
                        pass
                    else:
                        raise ValueError()
                except (UnicodeError, ValueError):
                    raise ApiError(400, "请输入有效的完整域名，不包含协议、路径或通配符。") from None
            result["domain"] = value
        if "recordType" in result and result["recordType"] not in ("A", "AAAA"):
            raise ApiError(400, "记录类型必须为 A 或 AAAA。")
        if "addressSource" in result and result["addressSource"] not in ("host", "public", "manual"):
            raise ApiError(400, "地址来源必须为 host、public 或 manual。")
        if "hostInterfaceIndex" in result and (type(result["hostInterfaceIndex"]) is not int or
                                               not 0 <= result["hostInterfaceIndex"] <= 2147483647):
            raise ApiError(400, "网卡索引必须为 0 到 2147483647 之间的整数。")
        if "hostSuffixOrigin" in result and result["hostSuffixOrigin"] not in ("Dhcp", "Link"):
            raise ApiError(400, "宿主机地址类型必须为 Dhcp 或 Link。")
        if "manualIp" in result:
            if not isinstance(result["manualIp"], str):
                raise ApiError(400, "手动地址必须为字符串。")
            if result["manualIp"]:
                result["manualIp"] = Controller._public_ip(result["manualIp"])
        if complete:
            if result["addressSource"] == "host" and result["recordType"] != "AAAA":
                raise ApiError(400, "宿主机地址采集仅支持 AAAA，A 记录请选择公网检测或手动地址。")
            if result["addressSource"] == "manual" and result["manualIp"]:
                Controller._public_ip(result["manualIp"], result["recordType"])
        return result

    @staticmethod
    def _public_ip(value, record_type=None):
        try:
            if not isinstance(value, str) or "%" in value or value != value.strip():
                raise ValueError()
            address = ipaddress.ip_address(value)
            if not address.is_global or address.is_multicast or address.is_unspecified or address.is_loopback:
                raise ValueError()
            if address.version == 6 and (address not in ipaddress.IPv6Network("2000::/3") or address.ipv4_mapped):
                raise ValueError()
            if record_type and address.version != (4 if record_type == "A" else 6):
                raise ValueError()
            return str(address)
        except ValueError:
            raise ApiError(400, "地址必须是与记录类型一致的公网 IP。") from None

    @staticmethod
    def _valid_token(token):
        return (isinstance(token, str) and 0 < len(token) <= 4096 and token.isascii()
                and all(33 <= ord(char) <= 126 for char in token))

    @staticmethod
    def _atomic_json(path, value):
        descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(value, file, ensure_ascii=False, allow_nan=False)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def _save(self, data=None):
        self._atomic_json(self.state_file, self.data if data is None else data)

    def _read_legacy_token(self):
        try:
            token = self.legacy_token_file.read_text(encoding="utf-8").strip("\r\n")
            return token if self._valid_token(token) else ""
        except (OSError, UnicodeError):
            return ""

    def _write_credentials(self, token, config):
        if token:
            self._known_tokens.add(token)
        self._atomic_json(self.credentials_file,
                          {"token": token, "domain": config["domain"], "recordType": config["recordType"]})

    def _token(self, config=None):
        try:
            credential = json.loads(self.credentials_file.read_text(encoding="utf-8"))
            token = credential.get("token", "")
            if not self._valid_token(token):
                return ""
            self._known_tokens.add(token)
            config = config or self.data["config"]
            if (credential.get("domain"), credential.get("recordType")) != (config["domain"], config["recordType"]):
                return ""
            return token
        except (OSError, ValueError, TypeError, AttributeError):
            return ""

    def _redact(self, value):
        self._token()
        text = str(value)
        for token in sorted(self._known_tokens, key=len, reverse=True):
            text = text.replace(token, "[REDACTED]")
        return text[:1200]

    def _redact_tree(self, value):
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, list):
            return [self._redact_tree(item) for item in value]
        if isinstance(value, dict):
            return {key: self._redact_tree(item) for key, item in value.items()}
        return value

    def _host(self, config=None):
        config = config or self.data["config"]
        source = config["addressSource"]
        result = {"ip": None, "updatedAt": None, "ageSeconds": None,
                  "fresh": False, "ready": False, "source": source,
                  "staleAfterSeconds": 180 if source == "host" else None,
                  "interfaceIndex": None, "suffixOrigin": None, "error": None}
        if source == "public":
            result.update(fresh=True, ready=True)
            return result
        if source == "manual":
            try:
                result.update(ip=self._public_ip(config["manualIp"], config["recordType"]), fresh=True, ready=True)
            except ApiError:
                result["error"] = "请在配置中填写与记录类型一致的公网 IP。"
            return result
        try:
            state = json.loads((self.host_dir / "ipv6.json").read_text(encoding="utf-8-sig"))
            ip = self._public_ip(state["ip"], "AAAA")
            stamp = state["updatedAt"]
            if type(stamp) not in (int, float) or not math.isfinite(stamp):
                raise ValueError("Invalid timestamp")
            interface = state.get("interfaceIndex")
            if (type(interface) is not int or interface < 0 or
                    (config["hostInterfaceIndex"] and interface != config["hostInterfaceIndex"])):
                raise ValueError("Host interface does not match configuration")
            if state.get("suffixOrigin") != config["hostSuffixOrigin"]:
                raise ValueError("Host suffix origin does not match configuration")
            age = self.clock() - stamp
            result.update(ip=ip, updatedAt=stamp, ageSeconds=max(0, int(age)),
                          interfaceIndex=state.get("interfaceIndex"),
                          suffixOrigin=state.get("suffixOrigin"), fresh=-30 <= age <= 180, ready=-30 <= age <= 180)
            if not result["fresh"]:
                result["error"] = "宿主机地址已过期或时间异常，请检查 Windows 地址采集任务。"
        except (OSError, ValueError, KeyError, TypeError, ApiError):
            result["error"] = "无法读取匹配所选网卡和地址类型的宿主机公网 IPv6，请检查地址采集任务。"
        error_file = self.host_dir / "last-error.txt"
        if error_file.exists():
            try:
                result["error"] = self._redact(error_file.read_text(encoding="utf-8-sig"))
                result["fresh"] = False
                result["ready"] = False
            except (OSError, UnicodeError):
                result["error"] = "宿主机地址采集失败。"
                result["fresh"] = False
                result["ready"] = False
        return result

    def status(self):
        with self.lock:
            last_request = self.data["lastRequestAt"]
            return copy.deepcopy({
                "domain": self.data["config"]["domain"], "recordType": self.data["config"]["recordType"],
                "serverTime": self.clock(), "csrfToken": self.csrf_token,
                "config": self.data["config"], "host": self._host(),
                "tokenConfigured": bool(self._token()),
                "scheduler": {"running": self.running,
                              "nextRunAt": self.data["nextRunAt"] if self.data["config"]["enabled"] else None,
                              "cooldownUntil": last_request + MIN_INTERVAL if last_request is not None else None},
                "summary": {key: self.data[key] for key in
                            ("lastAttempt", "lastSuccess", "total", "successes", "failures")},
                "logs": self.data["logs"],
            })

    def save_config(self, payload):
        if not isinstance(payload, dict) or set(payload) - (set(DEFAULT_CONFIG) | {"token", "clearToken"}):
            raise ApiError(400, "配置包含未知字段。")
        if "token" in payload and not isinstance(payload["token"], str):
            raise ApiError(400, "专用令牌必须为字符串。")
        if "clearToken" in payload and type(payload["clearToken"]) is not bool:
            raise ApiError(400, "清除令牌标志必须为布尔值。")
        if "token" in payload and "clearToken" in payload:
            raise ApiError(400, "替换令牌与清除令牌不能同时提交。")
        replacement = payload.get("token", "")
        if replacement and not self._valid_token(replacement):
            raise ApiError(400, "专用令牌必须为不含空白的有效 ASCII 字符串。")
        fields = {key: value for key, value in payload.items() if key in DEFAULT_CONFIG}
        fields = self._validate_config(fields)
        with self.lock:
            config = self._validate_config({**self.data["config"], **fields}, complete=True)
            protected = set(DEFAULT_CONFIG) - {"enabled", "intervalMinutes"}
            if self.running and (replacement or payload.get("clearToken") or any(
                    config[key] != self.data["config"][key] for key in protected)):
                raise ApiError(409, "更新正在执行，请完成后再修改域名、令牌或地址来源。")
            current_token = self._token()
            identity_changed = any(config[key] != self.data["config"][key] for key in ("domain", "recordType"))
            if identity_changed and current_token and not replacement and not payload.get("clearToken"):
                raise ApiError(400, "修改域名或记录类型时，请同时填写对应记录的新专用令牌。")
            token = "" if payload.get("clearToken") else replacement or current_token
            if token and not config["domain"]:
                raise ApiError(400, "保存专用令牌前请先填写完整域名。")
            if config["enabled"]:
                self._require_complete(config, token)
            candidate = copy.deepcopy(self.data)
            candidate["config"] = config
            baseline = self.data["lastRequestAt"]
            if baseline is None:
                baseline = self.clock()
            candidate["nextRunAt"] = (max(self.clock() + 1, baseline + config["intervalMinutes"] * 60)
                                      if config["enabled"] else None)
            credential_changed = bool(replacement or payload.get("clearToken"))
            previous_credential = self.credentials_file.read_bytes() if self.credentials_file.exists() else None
            if credential_changed:
                self._write_credentials(token, config)
            try:
                self._save(candidate)
            except Exception:
                if credential_changed:
                    if previous_credential is None:
                        self.credentials_file.unlink(missing_ok=True)
                    else:
                        self._atomic_json(self.credentials_file, json.loads(previous_credential))
                raise
            self.data = candidate
            self.wake.set()
            return self.status()

    @staticmethod
    def _require_complete(config, token):
        if not config["domain"]:
            raise ApiError(400, "请先填写要更新的完整域名。")
        if not token:
            raise ApiError(400, "请先配置对应记录的 DNSHE DDNS 专用令牌。")
        if config["addressSource"] == "manual" and not config["manualIp"]:
            raise ApiError(400, "请先填写手动公网 IP。")

    def request_update(self, trigger="manual"):
        with self.lock:
            if self.stopping.is_set():
                raise ApiError(503, "服务正在停止，请稍后重试。")
            if trigger == "scheduled":
                due = self.data["nextRunAt"]
                if not self.data["config"]["enabled"] or due is None or self.clock() < due:
                    raise ApiError(409, "自动更新已暂停或尚未到执行时间。")
            if self.running:
                raise ApiError(409, "更新正在执行，请等待结果。")
            self._require_complete(self.data["config"], self._token())
            previous = self.data["lastRequestAt"]
            if previous is not None and self.clock() < previous + MIN_INTERVAL:
                remaining = max(1, math.ceil(previous + MIN_INTERVAL - self.clock()))
                raise ApiError(429, f"请在 {remaining} 秒后重试，避免频繁请求 DNSHE。", remaining)
            self.running = True
            self.worker = threading.Thread(target=self._execute, args=(trigger,), daemon=True)
            self.worker.start()

    def _execute(self, trigger):
        started = self.clock()
        request_at = None
        with self.lock:
            config = copy.deepcopy(self.data["config"])
        result = {"success": False, "status": "error", "ip": None, "durationMs": 0}
        try:
            host = self._host(config)
            result["ip"] = host["ip"]
            if not host["ready"]:
                result["message"] = host["error"]
            elif not self._token(config):
                result["message"] = "未配置有效的 DNSHE DDNS 专用令牌，请检查宿主机令牌文件。"
            else:
                ip = (self._public_ip(self._fetch_public_ip(config["recordType"]), config["recordType"])
                      if config["addressSource"] == "public" else host["ip"])
                result["ip"] = ip
                self._active_config, self._active_ip = config, ip
                with self.lock:
                    # Persist before network I/O so restarts cannot bypass the cooldown.
                    request_at = self.clock()
                    self.data["lastRequestAt"] = request_at
                    config = self.data["config"]
                    self.data["nextRunAt"] = (request_at + config["intervalMinutes"] * 60
                                              if config["enabled"] else None)
                    self._save()
                output = self.runner()
                confirmed_ip = self._public_ip(output.get("ip", ""), config["recordType"]) if output.get("success") is True else None
                result.update(message=self._redact(output.get("message", "")))
                result["status"] = output.get("status") if output.get("status") in ("good", "nochg") else "error"
                result["success"] = (output.get("success") is True and output.get("status") in ("good", "nochg")
                                     and confirmed_ip == ip)
                if not result["success"] and not result.get("message"):
                    result["message"] = "DNSHE 未确认更新成功。"
        except Exception as error:
            result.update(success=False, status="error", message=self._redact(error))
        result["message"] = self._redact(result.get("message", "更新成功。"))
        entry = {**result, "id": secrets.token_hex(8), "at": started, "trigger": trigger,
                 "domain": config["domain"], "recordType": config["recordType"],
                 "durationMs": max(0, round((self.clock() - started) * 1000))}
        with self.lock:
            self.data["logs"].insert(0, entry)
            del self.data["logs"][500:]
            self.data["lastAttempt"] = entry
            self.data["total"] += 1
            self.data["successes" if entry["success"] else "failures"] += 1
            if entry["success"]:
                self.data["lastSuccess"] = entry
            config = self.data["config"]
            baseline = request_at if request_at is not None else started
            self.data["nextRunAt"] = (max(baseline + config["intervalMinutes"] * 60, self.clock() + 1)
                                      if config["enabled"] else None)
            try:
                self._save()
            finally:
                self.running = False
                self._active_config = self._active_ip = None
                self.wake.set()
        print(json.dumps(entry, ensure_ascii=False), flush=True)

    def _invoke_script(self):
        """Compatibility adapter: submit directly, without the former cron shell script."""
        config = self._active_config or self.data["config"]
        token = self._token(config)
        self._require_complete(config, token)
        ip = self._active_ip
        if ip is None:
            host = self._host(config)
            if not host["ready"]:
                raise ApiError(400, host["error"])
            ip = (self._public_ip(self._fetch_public_ip(config["recordType"]), config["recordType"])
                  if config["addressSource"] == "public" else host["ip"])
        with tempfile.TemporaryDirectory(prefix="dnshe-") as directory:
            header = Path(directory) / "headers"
            descriptor = os.open(header, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="ascii") as file:
                file.write("X-DDNS-Token: " + token + "\n")
            command = self._curl_base() + [
                "-4", "--max-time", "30", "--max-filesize", "65536", "--request", "POST",
                "--header", "@" + str(header), "--header", "Content-Type: application/json",
                "--data-binary", json.dumps({"ip": ip}), DNSHE_URL,
            ]
            process = subprocess.run(command, capture_output=True, text=True, timeout=35)
        if process.returncode != 0:
            return {"success": False, "status": "error", "ip": ip,
                    "message": self._redact(process.stderr.strip() or "DNSHE HTTP 请求失败。")}
        try:
            response = json.loads(process.stdout)
            returned_ip = self._public_ip(response.get("ip", ""), config["recordType"])
            success = (response.get("success") is True and response.get("status") in ("good", "nochg")
                       and returned_ip == ip)
        except (ValueError, TypeError, AttributeError, ApiError):
            response, success = {}, False
        return {"success": success, "status": response.get("status") if success else "error", "ip": ip,
                "message": ("地址已更新。" if response.get("status") == "good" else "地址一致，无需变更。")
                if success else "DNSHE 未确认所提交地址更新成功。"}

    @staticmethod
    def _curl_base():
        return [shutil.which("curl.exe") or shutil.which("curl") or "curl", "--disable", "--noproxy", "*",
                "--proxy", "", "--proto", "=https", "--fail-with-body", "--silent", "--show-error",
                "--connect-timeout", "10"]

    def _fetch_public_ip(self, record_type=None):
        record_type = record_type or self.data["config"]["recordType"]
        family = "4" if record_type == "A" else "6"
        command = self._curl_base() + ["-" + family, "--max-time", "20", "--max-filesize", "1024",
                                       "https://api" + family + ".ipify.org"]
        process = subprocess.run(command, capture_output=True, text=True, timeout=25)
        if process.returncode:
            raise ApiError(502, "无法获取公网 IP，请检查对应 IP 协议的网络连接。")
        return self._public_ip(process.stdout.strip(), record_type)

    def start(self):
        if self.scheduler and self.scheduler.is_alive():
            return
        self.scheduler = threading.Thread(target=self._schedule, daemon=True)
        self.scheduler.start()

    def _schedule(self):
        while not self.stopping.is_set():
            with self.lock:
                due = self.data["nextRunAt"]
                enabled = self.data["config"]["enabled"]
                running = self.running
            if enabled and due is not None and self.clock() >= due and not running:
                try:
                    self.request_update("scheduled")
                except ApiError:
                    pass
            self.wake.wait(1)
            self.wake.clear()

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.scheduler:
            self.scheduler.join(timeout=2)
        if self.worker:
            self.worker.join(timeout=65)


def _proxy_policy(public_origin, proxy_secret):
    if public_origin is None and proxy_secret is None:
        return None, None, None
    if (not isinstance(public_origin, str) or not public_origin.isascii() or
            not isinstance(proxy_secret, str) or not 32 <= len(proxy_secret) <= 4096 or
            not proxy_secret.isascii() or not all(33 <= ord(char) <= 126 for char in proxy_secret)):
        raise ValueError("Public HTTPS access requires an origin and a printable proxy secret of at least 32 characters.")
    try:
        origin = urlsplit(public_origin)
        hostname, port = origin.hostname, origin.port
        if (origin.scheme != "https" or not hostname or origin.username is not None or
                origin.password is not None or origin.path or origin.query or origin.fragment or
                "%" in hostname or (port is not None and not 1 <= port <= 65535)):
            raise ValueError()
        if ":" in hostname:
            canonical_host = "[" + str(ipaddress.IPv6Address(hostname)) + "]"
        else:
            if len(hostname) > 253 or any(not re.fullmatch(
                    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in hostname.split(".")):
                raise ValueError()
            canonical_host = hostname
        authority = canonical_host + (":" + str(port) if port not in (None, 443) else "")
        canonical_origin = "https://" + authority
        accepted = (canonical_origin, canonical_origin + ":443") if port == 443 else (canonical_origin,)
        if public_origin not in accepted:
            raise ValueError()
    except ValueError:
        raise ValueError("DNSHE_PUBLIC_ORIGIN must be a canonical HTTPS origin without a path.") from None
    return canonical_origin, authority, proxy_secret


def _public_path(value):
    if not isinstance(value, str) or len(value) > 256 or not re.fullmatch(r"/(?:[A-Za-z0-9_-]{1,64}/)*", value):
        raise ValueError("DNSHE_PUBLIC_PATH must be a slash-delimited path ending in '/', such as /ddns/.")
    return value


def create_server(controller, host="127.0.0.1", port=6789, public_origin=None, proxy_secret=None,
                  auth=None, public_path="/"):
    public_origin, public_authority, proxy_secret = _proxy_policy(public_origin, proxy_secret)
    public_path = _public_path(public_path)
    page_routes = ("/", "/overview", "/configuration", "/logs", "/account")

    class Handler(BaseHTTPRequestHandler):
        server_version = "DNSHE-Dashboard"
        sys_version = ""

        def log_message(self, format, *args):
            # No request bodies, cookies or authentication values in access logs.
            pass

        def _cookie_token(self):
            raw = self.headers.get("Cookie", "")
            if len(raw) > 8192 or len(self.headers.get_all("Cookie", [])) > 1:
                return None
            if sum(part.strip().split("=", 1)[0] == COOKIE_NAME for part in raw.split(";")) != 1:
                return None
            try:
                cookie = SimpleCookie()
                cookie.load(raw)
                value = cookie.get(COOKIE_NAME)
                return value.value if value and re.fullmatch(r"[A-Za-z0-9_-]{43}", value.value) else None
            except CookieError:
                return None

        def _session_cookie(self, session):
            cookie = SimpleCookie()
            cookie[COOKIE_NAME] = session["token"]
            value = cookie[COOKIE_NAME]
            value["path"] = public_path if self.public_access else "/"
            value["httponly"] = True
            value["samesite"] = "Strict"
            value["max-age"] = max(0, math.ceil(session["expiresAt"] - auth.clock()))
            if self.public_access:
                value["secure"] = True
            return {"Set-Cookie": value.OutputString()}

        def _require_login(self):
            if auth is not None and (not self.auth_session or not self.auth_session["authenticated"]):
                raise ApiError(401, "请先登录管理后台。")

        def _reply(self, code, body, content_type="application/json; charset=utf-8", extra=None):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self'; style-src 'self'; "
                             "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            for key, value in (extra or {}).items():
                self.send_header(key, str(value))
            self.end_headers()
            self.wfile.write(body)

        def _guard(self, mutation=False):
            host_header = self.headers.get("Host", "")
            try:
                authority = urlsplit("http://" + host_header)
                valid_host = (len(self.headers.get_all("Host", [])) == 1
                              and authority.hostname in ("localhost", "127.0.0.1", "::1")
                              and authority.port == self.server.server_port
                              and not authority.username and not authority.password
                              and not authority.path and not authority.query and not authority.fragment)
            except ValueError:
                valid_host = False
            public_access = (not valid_host and public_origin is not None and
                             len(self.headers.get_all("Host", [])) == 1 and host_header == public_authority)
            if public_access:
                supplied_proxy = self.headers.get("X-DDNS-Proxy-Secret", "")
                if (len(self.headers.get_all("X-DDNS-Proxy-Secret", [])) != 1 or
                        not supplied_proxy.isascii() or not secrets.compare_digest(supplied_proxy, proxy_secret)):
                    raise ApiError(403, "请通过受信任的反向代理访问此后台。")
            elif not valid_host:
                raise ApiError(403, "拒绝访问此后台，请使用本机地址或已配置的 HTTPS 入口。")
            self.public_access = public_access
            self.auth_session = auth.get_session(self._cookie_token()) if auth is not None else None
            if mutation:
                if auth is not None and self.path != "/api/auth/login":
                    self._require_login()
                origins = self.headers.get_all("Origin", [])
                allowed_origins = ((public_origin,) if public_access else
                                   ("http://" + host_header,) if auth is not None else (None, "http://" + host_header))
                if len(origins) > 1 or self.headers.get("Origin") not in allowed_origins:
                    raise ApiError(403, "拒绝跨站操作。")
                supplied = self.headers.get("X-CSRF-Token", "")
                expected_csrf = (self.auth_session["csrfToken"] if self.auth_session else "") if auth is not None else controller.csrf_token
                if (len(self.headers.get_all("X-CSRF-Token", [])) != 1 or not expected_csrf or
                        not supplied.isascii() or not secrets.compare_digest(supplied, expected_csrf)):
                    raise ApiError(403, "操作凭据已过期，请刷新页面。")

        def do_GET(self):
            try:
                self._guard()
                path = urlsplit(self.path).path
                if path == "/api/health":
                    self._reply(200, {"ok": True})
                    return
                if path == "/api/auth/session" and auth is not None:
                    session = auth.get_session(self._cookie_token(), create=True)
                    self._reply(200, auth.describe(session), extra=self._session_cookie(session))
                    return
                if path.startswith("/api/"):
                    self._require_login()
                if path == "/api/status":
                    status = controller.status()
                    if auth is not None:
                        status["csrfToken"] = self.auth_session["csrfToken"]
                    self._reply(200, status)
                    return
                if path.endswith("/") and path[:-1] in page_routes[1:]:
                    prefix = public_path if self.public_access else "/"
                    self._reply(308, b"", "text/plain; charset=utf-8",
                                {"Location": prefix + path.strip("/")})
                    return
                index = "login.html" if auth is not None and not (self.auth_session and self.auth_session["authenticated"]) else "index.html"
                assets = {route: (index, "text/html; charset=utf-8") for route in page_routes}
                assets.update({"/app.js": ("app.js", "text/javascript; charset=utf-8"),
                          "/login.js": ("login.js", "text/javascript; charset=utf-8"),
                          "/auth.css": ("auth.css", "text/css; charset=utf-8"),
                          "/styles.css": ("styles.css", "text/css; charset=utf-8"),
                          "/favicon.svg": ("favicon.svg", "image/svg+xml")})
                if path not in assets:
                    raise ApiError(404, "页面不存在。")
                name, content_type = assets[path]
                self._reply(200, (WEB_DIR / name).read_bytes(), content_type)
            except (ApiError, AuthError) as error:
                self._reply(error.status, {"error": error.message})
            except Exception:
                self._reply(500, {"error": "读取后台状态失败，请检查容器日志。"})

        def do_POST(self):
            try:
                self._guard(mutation=True)
                if self.headers.get_content_type() != "application/json":
                    raise ApiError(415, "请使用 JSON 请求。")
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    raise ApiError(400, "请求长度无效。") from None
                if not 0 < size <= 16384 or self.headers.get("Transfer-Encoding"):
                    raise ApiError(413, "请求大小无效。")
                try:
                    payload = json.loads(self.rfile.read(size))
                except (ValueError, UnicodeError):
                    raise ApiError(400, "JSON 格式无效。") from None
                if not isinstance(payload, dict):
                    raise ApiError(400, "请求必须是 JSON 对象。")
                if self.path == "/api/auth/login" and auth is not None:
                    if (set(payload) != {"username", "password"} or
                            any(not isinstance(payload[key], str) or not 1 <= len(payload[key]) <= 1024
                                for key in ("username", "password"))):
                        raise ApiError(400, "请输入用户名和密码。")
                    session = auth.login(self.auth_session["token"], payload["username"], payload["password"],
                                         source=self.client_address[0])
                    self._reply(200, auth.describe(session), extra=self._session_cookie(session))
                    return
                self._require_login()
                if self.path == "/api/auth/logout" and auth is not None:
                    if payload:
                        raise ApiError(400, "退出登录无需其他参数。")
                    session = auth.logout(self.auth_session["token"])
                    self._reply(200, auth.describe(session), extra=self._session_cookie(session))
                    return
                if self.path == "/api/auth/account" and auth is not None:
                    if (set(payload) != {"currentPassword", "username", "newPassword"} or
                            any(not isinstance(payload[key], str) for key in payload) or
                            not 1 <= len(payload["currentPassword"]) <= 1024):
                        raise ApiError(400, "账户信息格式无效。")
                    session = auth.change_account(self.auth_session["token"], payload["currentPassword"],
                                                  payload["username"], payload["newPassword"],
                                                  source=self.client_address[0])
                    self._reply(200, {"reauthenticate": True}, extra=self._session_cookie(session))
                    return
                if self.path == "/api/config":
                    status = controller.save_config(payload)
                    if auth is not None:
                        status["csrfToken"] = self.auth_session["csrfToken"]
                    self._reply(200, status)
                elif self.path == "/api/update":
                    if payload:
                        raise ApiError(400, "手动更新无需提供地址或令牌。")
                    controller.request_update()
                    self._reply(202, {"accepted": True})
                else:
                    raise ApiError(404, "接口不存在。")
            except (ApiError, AuthError) as error:
                body = {"error": error.message}
                extra = {}
                if error.retry_after is not None:
                    body["retryAfter"] = error.retry_after
                    extra["Retry-After"] = error.retry_after
                self._reply(error.status, body, extra=extra)
            except Exception:
                self._reply(500, {"error": "操作失败，请检查容器日志。"})

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    return server


def main():
    os.umask(0o077)
    controller = Controller(os.environ.get("DNSHE_DATA_DIR", str(Path(__file__).parent / "data")),
                            os.environ.get("DNSHE_HOST_DIR", str(Path(__file__).parent / "state")),
                            os.environ.get("DNSHE_LEGACY_TOKEN_FILE", "/run/secrets/dnshe_ddns_token"))
    bind = os.environ.get("DNSHE_BIND", "127.0.0.1")
    port = int(os.environ.get("DNSHE_PORT", "6789"))
    public_origin = os.environ.get("DNSHE_PUBLIC_ORIGIN") or None
    proxy_secret_file = os.environ.get("DNSHE_PROXY_SECRET_FILE") or None
    if bool(public_origin) != bool(proxy_secret_file):
        raise ValueError("DNSHE_PUBLIC_ORIGIN and DNSHE_PROXY_SECRET_FILE must be configured together.")
    proxy_secret = (Path(proxy_secret_file).read_text(encoding="ascii").strip("\r\n")
                    if proxy_secret_file else None)
    auth = AuthManager(controller.data_dir)
    server = create_server(controller, bind, port, public_origin=public_origin, proxy_secret=proxy_secret,
                           auth=auth, public_path=os.environ.get("DNSHE_PUBLIC_PATH", "/"))

    def stop(signum, frame):
        controller.stopping.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    controller.start()
    print(f"DNSHE dashboard listening on {bind}:{port}; the dashboard owns the update schedule.", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        controller.close()
        server.server_close()


if __name__ == "__main__":
    main()
