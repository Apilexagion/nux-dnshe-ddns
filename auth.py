"""Local administrator credentials, expiring sessions and account reset CLI."""

import argparse
from collections import OrderedDict, deque
import getpass
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time

PASSWORD_ITERATIONS = 600_000
SESSION_TTL = 8 * 60 * 60
MAX_SESSIONS = 1024
RATE_WINDOW = 300
SOURCE_LIMIT = 10
GLOBAL_LIMIT = 60
MAX_SOURCES = 256
COOKIE_NAME = "dnshe_session"


class AuthError(Exception):
    def __init__(self, status, message, retry_after=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


class AuthManager:
    def __init__(self, data_dir, clock=time.time, repair=False):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.auth_file = self.data_dir / "auth.json"
        self.clock = clock
        self.lock = threading.RLock()
        self.sessions = OrderedDict()
        self.attempts = deque()
        self.sources = OrderedDict()
        self._record = None
        self._signature = None
        self._dummy_salt = secrets.token_bytes(16)
        self._dummy_hash = secrets.token_bytes(32)
        try:
            self._refresh()
        except AuthError:
            if not repair:
                raise

    @staticmethod
    def _username(value):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", value):
            raise AuthError(400, "用户名须为 3–64 个英文字母、数字、点、下划线或连字符。")
        return value

    @staticmethod
    def _new_password(value):
        if not isinstance(value, str) or not 12 <= len(value) <= 128 or any(char in value for char in "\x00\r\n"):
            raise AuthError(400, "新密码须为 12–128 个字符，不能包含换行或空字符。")
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise AuthError(400, "新密码包含无效字符。") from None
        return value

    def _refresh(self):
        try:
            if not self.auth_file.exists():
                signature, record = None, None
            else:
                if self.auth_file.stat().st_size > 8192:
                    raise ValueError()
                raw = self.auth_file.read_bytes()
                signature = hashlib.sha256(raw).digest()
                if signature == self._signature:
                    return
                record = json.loads(raw)
                if (not isinstance(record, dict) or record.get("version") != 1 or
                        record.get("algorithm") != "pbkdf2-sha256" or
                        type(record.get("iterations")) is not int or
                        not PASSWORD_ITERATIONS <= record["iterations"] <= 2_000_000 or
                        not isinstance(record.get("salt"), str) or not re.fullmatch(r"[0-9a-f]{32}", record["salt"]) or
                        not isinstance(record.get("passwordHash"), str) or not re.fullmatch(r"[0-9a-f]{64}", record["passwordHash"])):
                    raise ValueError()
                self._username(record.get("username"))
            if signature != self._signature:
                self.sessions.clear()
            self._signature, self._record = signature, record
        except (OSError, ValueError, TypeError, AuthError):
            self._record = self._signature = None
            self.sessions.clear()
            raise AuthError(503, "账户配置无法读取，请在本机重新设置管理员账户。") from None

    def _prune(self):
        now = self.clock()
        for token, session in list(self.sessions.items()):
            if session["expiresAt"] <= now:
                del self.sessions[token]
        return now

    def _new_session(self, authenticated=False):
        self._prune()
        while len(self.sessions) >= MAX_SESSIONS:
            self.sessions.popitem(last=False)
        token = secrets.token_urlsafe(32)
        session = {"token": token, "csrfToken": secrets.token_urlsafe(32),
                   "authenticated": bool(authenticated),
                   "username": self._record["username"] if authenticated else None,
                   "expiresAt": self.clock() + SESSION_TTL}
        self.sessions[token] = session
        return dict(session)

    def get_session(self, token=None, create=False):
        with self.lock:
            self._refresh()
            self._prune()
            session = self.sessions.get(token) if isinstance(token, str) else None
            return dict(session) if session else self._new_session() if create else None

    def describe(self, session):
        with self.lock:
            self._refresh()
            current = self.get_session(session.get("token")) if session else None
            return {"authenticated": bool(current and current["authenticated"]),
                    "username": current["username"] if current else None,
                    "csrfToken": current["csrfToken"] if current else None,
                    "configured": self._record is not None}

    def _consume_attempt(self, source):
        now = self.clock()
        cutoff = now - RATE_WINDOW
        while self.attempts and self.attempts[0] <= cutoff:
            self.attempts.popleft()
        for key, attempts in list(self.sources.items()):
            while attempts and attempts[0] <= cutoff:
                attempts.popleft()
            if not attempts:
                del self.sources[key]
        source = str(source)[:128]
        attempts = self.sources.get(source)
        limited = self.attempts if len(self.attempts) >= GLOBAL_LIMIT else attempts if attempts and len(attempts) >= SOURCE_LIMIT else None
        if limited is not None:
            retry_after = max(1, math.ceil(limited[0] + RATE_WINDOW - now))
            raise AuthError(429, "尝试过于频繁，请稍后再试。", retry_after)
        if attempts is None:
            while len(self.sources) >= MAX_SOURCES:
                self.sources.popitem(last=False)
            attempts = self.sources[source] = deque()
        self.attempts.append(now)
        attempts.append(now)

    def _verify(self, username, password):
        valid_input = isinstance(username, str) and isinstance(password, str) and len(username) <= 1024 and len(password) <= 1024
        try:
            encoded_password = password.encode("utf-8") if valid_input else b"invalid-password"
            encoded_username = username.encode("utf-8") if valid_input else b"invalid-username"
        except UnicodeError:
            valid_input = False
            encoded_password, encoded_username = b"invalid-password", b"invalid-username"
        record = self._record
        salt = bytes.fromhex(record["salt"]) if record else self._dummy_salt
        expected = bytes.fromhex(record["passwordHash"]) if record else self._dummy_hash
        iterations = record["iterations"] if record else PASSWORD_ITERATIONS
        actual = hashlib.pbkdf2_hmac("sha256", encoded_password, salt, iterations, dklen=32)
        correct_password = hmac.compare_digest(actual, expected)
        correct_username = hmac.compare_digest(encoded_username,
                                               record["username"].encode("utf-8") if record else b"unconfigured-account")
        return bool(valid_input and record and correct_password and correct_username)

    def login(self, token, username, password, source):
        with self.lock:
            self._refresh()
            if not self.get_session(token):
                raise AuthError(403, "操作凭据已过期，请刷新页面。")
            self._consume_attempt(source)
            if not self._verify(username, password):
                raise AuthError(401, "用户名或密码不正确。")
            self.sessions.pop(token, None)
            return self._new_session(authenticated=True)

    def logout(self, token):
        with self.lock:
            self._refresh()
            self.sessions.pop(token, None)
            return self._new_session()

    def _write_account(self, username, password):
        username = self._username(username)
        password = self._new_password(password)
        salt = secrets.token_bytes(16)
        password_hash = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS, dklen=32)
        record = {"version": 1, "username": username, "algorithm": "pbkdf2-sha256",
                  "iterations": PASSWORD_ITERATIONS, "salt": salt.hex(), "passwordHash": password_hash.hex()}
        descriptor, temporary = tempfile.mkstemp(prefix="auth.", suffix=".tmp", dir=self.data_dir)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(record, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.auth_file)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
        self._refresh()

    def set_admin(self, username, password):
        with self.lock:
            self._write_account(username, password)

    def change_account(self, token, current_password, username, new_password, source):
        with self.lock:
            self._refresh()
            session = self.get_session(token)
            if not session or not session["authenticated"]:
                raise AuthError(401, "请先登录管理后台。")
            self._consume_attempt(source)
            if not self._verify(session["username"], current_password):
                raise AuthError(403, "账户验证失败，请检查当前密码。")
            self._username(username)
            if not isinstance(new_password, str):
                raise AuthError(400, "新密码格式无效。")
            if new_password:
                self._write_account(username, new_password)
            else:
                self._write_account(username, current_password)
            return self._new_session()


def main():
    parser = argparse.ArgumentParser(description="Initialize or reset the local DDNS administrator account.")
    commands = parser.add_subparsers(dest="command", required=True)
    set_admin = commands.add_parser("set-admin")
    set_admin.add_argument("--data-dir", default=str(Path(__file__).parent / "data"))
    set_admin.add_argument("--username", required=True)
    set_admin.add_argument("--password-stdin", action="store_true")
    args = parser.parse_args()
    if args.password_stdin:
        password = sys.stdin.read(4097)
        if password.endswith("\n"):
            password = password[:-1]
            if password.endswith("\r"):
                password = password[:-1]
    else:
        password = getpass.getpass("New administrator password: ")
        if password != getpass.getpass("Confirm administrator password: "):
            parser.error("Passwords do not match.")
    try:
        # This explicit local reset command can also repair a damaged account file.
        AuthManager(args.data_dir, repair=True).set_admin(args.username, password)
    except AuthError as error:
        parser.error(error.message)
    print("Administrator account saved. Existing sessions have been revoked.")


if __name__ == "__main__":
    main()
