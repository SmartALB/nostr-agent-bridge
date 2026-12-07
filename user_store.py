# SPDX-License-Identifier: AGPL-3.0-only
"""Private, atomic member registry; independent keys, roles and TOTP replay state."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import base64
import fcntl
import json
import math
import os
from pathlib import Path
import tempfile
import time
import uuid

import nostr_sdk as ns
from totp_util import generate_base32_secret, verify_totp

ROLES = ("chat", "operator", "general")
MAX_USERS = 100


def public_key(value: str) -> str:
    if not isinstance(value, str) or value.strip().startswith("nsec"):
        raise ValueError("Use a public npub or hex key, never a private nsec.")
    try:
        return ns.PublicKey.parse(value.strip()).to_hex()
    except Exception:
        raise ValueError("Invalid public npub/hex key.") from None


class UserStore:
    def __init__(self, path: Path, owner: str):
        self.path = Path(path)
        self.owner = public_key(owner)

    def _read(self) -> dict:
        if self.path.is_symlink():
            raise ValueError("User registry must not be a symlink.")
        if not self.path.exists():
            return {"schema_version": 1, "users": {}}
        if self.path.stat().st_mode & 0o077:
            raise ValueError("User registry must be private (chmod 600).")
        if self.path.stat().st_size > 1_000_000:
            raise ValueError("User registry is too large.")
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            users = data["users"]
            if data.get("schema_version") != 1 or not isinstance(users, dict) or len(users) > MAX_USERS:
                raise ValueError()
            for key, entry in users.items():
                if public_key(key) != key or key == self.owner or not isinstance(entry, dict):
                    raise ValueError()
                if entry["role"] not in ROLES or not isinstance(entry["revision"], str):
                    raise ValueError()
                secret = entry["totp_secret"]
                if not isinstance(secret, str) or not 16 <= len(secret) <= 128:
                    raise ValueError()
                base64.b32decode(secret + "=" * ((-len(secret)) % 8))
                if type(entry["enrolled"]) is not bool:
                    raise ValueError()
                if type(entry["period"]) is not int or not 15 <= entry["period"] <= 300:
                    raise ValueError()
                if type(entry["last_step"]) is not int or entry["last_step"] < -1 or not isinstance(entry["fails"], list):
                    raise ValueError()
                if (len(entry["fails"]) > 5 or any(
                        type(ts) not in (int, float) or not math.isfinite(ts) or ts < 0
                        for ts in entry["fails"])):
                    raise ValueError()
                if (type(entry["lockout_until"]) not in (int, float)
                        or not math.isfinite(entry["lockout_until"]) or entry["lockout_until"] < 0):
                    raise ValueError()
            return data
        except (KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
            raise ValueError("Invalid user registry; repair it locally. No member access granted.") from None

    def snapshot(self) -> dict:
        # Writers replace the complete document atomically; readers never see
        # a partial update. Never return secrets through list/status APIs.
        return copy.deepcopy(self._read()["users"])

    def get(self, key: str) -> dict | None:
        return self.snapshot().get(public_key(key))

    def list_public(self) -> list[dict]:
        return [{"npub": ns.PublicKey.parse(key).to_bech32(),
                 "role": entry["role"], "enrolled": entry["enrolled"],
                 "revision": entry["revision"]}
                for key, entry in self.snapshot().items()]

    @contextmanager
    def _update(self):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._read()
            yield data
            fd, temp = tempfile.mkstemp(prefix=".users-", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    json.dump(data, file, indent=2)
                    file.write("\n")
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temp, self.path)
                directory_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)

    def change(self, action: str, key: str, role: str | None = None,
               *, expected_revision: str | None = None) -> None:
        key = public_key(key)
        if key == self.owner:
            raise ValueError("The owner cannot be added, changed or removed through member management.")
        if action in {"add", "role"} and role not in ROLES:
            raise ValueError("Role must be chat, operator or general.")
        if action not in {"add", "role", "remove", "reset-totp"}:
            raise ValueError("Unknown user-management operation.")
        with self._update() as data:
            users = data["users"]
            current = users.get(key)
            if action == "add":
                if current is not None:
                    raise ValueError("User already exists; use role or reset-totp explicitly.")
                if len(users) >= MAX_USERS:
                    raise ValueError("User limit reached.")
                users[key] = dict(role=role, revision=uuid.uuid4().hex,
                                  totp_secret=generate_base32_secret(), period=30,
                                  enrolled=False, last_step=-1, fails=[], lockout_until=0)
            else:
                if current is None:
                    raise ValueError("User does not exist.")
                if expected_revision is not None and current["revision"] != expected_revision:
                    raise ValueError("User changed since preview. Request this operation again.")
                if action == "remove":
                    del users[key]
                else:
                    current["revision"] = uuid.uuid4().hex
                    current["enrolled"] = False
                    if action == "role":
                        current["role"] = role
                    else:
                        current.update(totp_secret=generate_base32_secret(),
                                       last_step=-1, fails=[], lockout_until=0)

    def authenticate(self, key: str, code: str, *, enroll: bool = False,
                     expected_revision: str | None = None, now: float | None = None) -> tuple[bool, str]:
        """Verify and consume atomically, with per-member persistent lockout."""
        key = public_key(key)
        now = time.time() if now is None else now
        with self._update() as data:
            entry = data["users"].get(key)
            if not entry or entry["role"] == "chat":
                return False, "No action role configured."
            if expected_revision is not None and entry["revision"] != expected_revision:
                return False, "User permissions changed; request the task again."
            if entry["lockout_until"] > now:
                return False, "TOTP is temporarily locked for this user."
            if not enroll and not entry["enrolled"]:
                return False, "Enroll your own authenticator first (enroll <code>)."
            try:
                valid, step = verify_totp(entry["totp_secret"], code,
                                          last_used_step=entry["last_step"],
                                          period=entry["period"], now=now)
            except (ValueError, TypeError):
                return False, "TOTP configuration is invalid; contact the owner."
            if not valid:
                entry["fails"] = [ts for ts in entry["fails"] if now - ts <= 600]
                entry["fails"].append(now)
                if len(entry["fails"]) >= 5:
                    entry.update(lockout_until=now + 300, fails=[])
                return False, "Invalid or already used TOTP code."
            entry.update(last_step=step, fails=[], lockout_until=0)
            if enroll:
                entry["enrolled"] = True
            return True, "Authenticator enrolled." if enroll else "Approved."
