"""Accounts, sessions and project sharing for centralized Prisma deployments.

The desktop build keeps using the original single-user flow.  This module is
only loaded when the API server runs with ``--multiuser``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
ROLES = {"admin", "user"}
PROJECT_ROLES = {"owner", "editor", "viewer"}
PASSWORD_MIN_LENGTH = 8
PBKDF2_ITERATIONS = 260_000
SESSION_COOKIE = "prisma_session"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class AuthError(ValueError):
    """An authentication or account-management error with an HTTP status."""

    def __init__(self, message: str, status: int = 400, code: str = "auth_error"):
        super().__init__(message)
        self.status = status
        self.code = code

    def to_dict(self) -> dict:
        return {"ok": False, "error": str(self), "code": self.code}


@dataclass(frozen=True)
class User:
    id: int
    username: str
    display_name: str
    role: str
    active: bool
    created_at: str
    updated_at: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "username": self.username,
            "display_name": self.display_name or self.username,
            "role": self.role,
            "active": self.active,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _row_to_user(row: sqlite3.Row) -> User:
    return User(
        id=int(row["id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"] or ""),
        role=str(row["role"]),
        active=bool(row["active"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _hash_password(
    password: str,
    salt: bytes | None = None,
    iterations: int = PBKDF2_ITERATIONS,
) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return "pbkdf2_sha256${}${}${}".format(
        iterations,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def _verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt, digest = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt_bytes = base64.b64decode(salt.encode("ascii"))
        expected = base64.b64decode(digest.encode("ascii"))
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt_bytes,
            int(iterations),
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class _ConnectionContext:
    """Commit or roll back, then always close the SQLite connection."""

    def __init__(self, path: Path):
        self.connection = sqlite3.connect(str(path), timeout=15)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA busy_timeout = 15000")

    def __enter__(self) -> sqlite3.Connection:
        return self.connection

    def __exit__(self, exc_type, exc, traceback) -> bool:
        try:
            if exc_type is None:
                self.connection.commit()
            else:
                self.connection.rollback()
        finally:
            self.connection.close()
        return False


class UserStore:
    """SQLite-backed account store shared by every request on the server."""

    def __init__(self, db_path: str | Path, session_hours: float = 12):
        self.path = Path(db_path).expanduser().resolve()
        self.session_seconds = max(1.0, float(session_hours)) * 3600
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> _ConnectionContext:
        return _ConnectionContext(self.path)

    def _init_db(self) -> None:
        with self._lock:
            with self._connect() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                        display_name TEXT NOT NULL DEFAULT '',
                        role TEXT NOT NULL DEFAULT 'user',
                        password_hash TEXT NOT NULL,
                        active INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS sessions (
                        token_hash TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL
                            REFERENCES users(id) ON DELETE CASCADE,
                        created_at REAL NOT NULL,
                        expires_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_sessions_expiry
                        ON sessions(expires_at);
                    CREATE TABLE IF NOT EXISTS user_state (
                        user_id INTEGER PRIMARY KEY
                            REFERENCES users(id) ON DELETE CASCADE,
                        active_project_id TEXT,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS project_members (
                        project_id TEXT NOT NULL,
                        user_id INTEGER NOT NULL
                            REFERENCES users(id) ON DELETE CASCADE,
                        role TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (project_id, user_id)
                    );
                    CREATE TABLE IF NOT EXISTS audit_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                        action TEXT NOT NULL,
                        project_id TEXT NOT NULL DEFAULT '',
                        detail TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_audit_created
                        ON audit_log(created_at);
                    """
                )

    # ---------- accounts ----------

    @staticmethod
    def _validate_username(username: str) -> str:
        value = str(username or "").strip()
        if not USERNAME_RE.match(value):
            raise AuthError("用户名需为 3-32 位字母、数字、下划线、点或短横线")
        return value

    @staticmethod
    def _validate_password(password: str) -> str:
        value = str(password or "")
        if len(value) < PASSWORD_MIN_LENGTH:
            raise AuthError(f"密码至少需要 {PASSWORD_MIN_LENGTH} 个字符")
        if len(value) > 200:
            raise AuthError("密码过长")
        return value

    def ensure_admin(
        self, username: str = "admin", password: str | None = None
    ) -> tuple[User, str | None]:
        """Create the first administrator and return the generated password."""
        self._validate_username(username)
        with self._lock:
            with self._connect() as connection:
                count = int(
                    connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                )
                if count:
                    row = connection.execute(
                        "SELECT * FROM users ORDER BY id LIMIT 1"
                    ).fetchone()
                    return _row_to_user(row), None
                generated = None
                if not password:
                    generated = secrets.token_urlsafe(12)
                    password = generated
                self._validate_password(password)
                now = utc_now()
                cursor = connection.execute(
                    """
                    INSERT INTO users
                        (username, display_name, role, password_hash, active,
                         created_at, updated_at)
                    VALUES (?, ?, 'admin', ?, 1, ?, ?)
                    """,
                    (
                        username,
                        "系统管理员",
                        _hash_password(password),
                        now,
                        now,
                    ),
                )
                connection.commit()
                user = self.get_user(int(cursor.lastrowid))
                if user is None:
                    raise AuthError("创建管理员失败", 500)
                return user, generated

    def get_user(self, user_id: int) -> User | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM users WHERE id = ?", (int(user_id),)
            ).fetchone()
        return _row_to_user(row) if row else None

    def get_user_by_name(self, username: str) -> User | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM users WHERE username = ?",
                (str(username or "").strip(),),
            ).fetchone()
        return _row_to_user(row) if row else None

    def list_users(self) -> list[User]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM users ORDER BY username COLLATE NOCASE"
            ).fetchall()
        return [_row_to_user(row) for row in rows]

    def create_user(
        self,
        username: str,
        password: str,
        display_name: str = "",
        role: str = "user",
    ) -> User:
        username = self._validate_username(username)
        password = self._validate_password(password)
        role = str(role or "user")
        if role not in ROLES:
            raise AuthError("用户角色无效")
        now = utc_now()
        with self._lock:
            try:
                with self._connect() as connection:
                    cursor = connection.execute(
                        """
                        INSERT INTO users
                            (username, display_name, role, password_hash, active,
                             created_at, updated_at)
                        VALUES (?, ?, ?, ?, 1, ?, ?)
                        """,
                        (
                            username,
                            str(display_name or "").strip(),
                            role,
                            _hash_password(password),
                            now,
                            now,
                        ),
                    )
                    user_id = int(cursor.lastrowid)
            except sqlite3.IntegrityError as exc:
                raise AuthError("用户名已存在") from exc
        user = self.get_user(user_id)
        if user is None:
            raise AuthError("创建用户失败", 500)
        return user

    def update_user(
        self,
        user_id: int,
        *,
        password: str | None = None,
        display_name: str | None = None,
        role: str | None = None,
        active: bool | None = None,
    ) -> User:
        with self._lock:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT * FROM users WHERE id = ?", (int(user_id),)
                ).fetchone()
                if row is None:
                    raise AuthError("用户不存在", 404, "user_not_found")
                current = _row_to_user(row)
                fields: list[str] = []
                values: list[object] = []
                if password is not None:
                    fields.append("password_hash = ?")
                    values.append(_hash_password(self._validate_password(password)))
                if display_name is not None:
                    fields.append("display_name = ?")
                    values.append(str(display_name).strip())
                if role is not None:
                    if role not in ROLES:
                        raise AuthError("用户角色无效")
                    if current.role == "admin" and role != "admin":
                        self._assert_not_last_admin(connection, current.id)
                    fields.append("role = ?")
                    values.append(role)
                if active is not None:
                    if current.role == "admin" and not active:
                        self._assert_not_last_admin(connection, current.id)
                    fields.append("active = ?")
                    values.append(1 if active else 0)
                if fields:
                    fields.append("updated_at = ?")
                    values.append(utc_now())
                    values.append(int(user_id))
                    connection.execute(
                        f"UPDATE users SET {', '.join(fields)} WHERE id = ?",
                        values,
                    )
                if password is not None or active is False:
                    connection.execute(
                        "DELETE FROM sessions WHERE user_id = ?", (int(user_id),)
                    )
        user = self.get_user(user_id)
        if user is None:
            raise AuthError("用户不存在", 404, "user_not_found")
        return user

    @staticmethod
    def _assert_not_last_admin(
        connection: sqlite3.Connection, user_id: int
    ) -> None:
        count = int(
            connection.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = 1"
            ).fetchone()[0]
        )
        if count <= 1:
            raise AuthError("系统至少需要保留一个启用的管理员")

    def delete_user(self, user_id: int) -> None:
        with self._lock:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT * FROM users WHERE id = ?", (int(user_id),)
                ).fetchone()
                if row is None:
                    raise AuthError("用户不存在", 404, "user_not_found")
                current = _row_to_user(row)
                if current.role == "admin":
                    self._assert_not_last_admin(connection, current.id)
                connection.execute("DELETE FROM users WHERE id = ?", (int(user_id),))

    # ---------- sessions ----------

    def authenticate(self, username: str, password: str) -> User:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM users WHERE username = ?",
                (str(username or "").strip(),),
            ).fetchone()
        if row is None:
            _verify_password(str(password or ""), _hash_password("invalid"))
            raise AuthError(
                "用户名或密码错误", 401, "invalid_credentials"
            )
        user = _row_to_user(row)
        if not _verify_password(str(password or ""), str(row["password_hash"])):
            raise AuthError("用户名或密码错误", 401, "invalid_credentials")
        if not user.active:
            raise AuthError("账号已停用，请联系管理员", 403, "account_disabled")
        return user

    def create_session(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            with self._connect() as connection:
                connection.execute(
                    "DELETE FROM sessions WHERE expires_at <= ?", (now,)
                )
                connection.execute(
                    """
                    INSERT INTO sessions (token_hash, user_id, created_at, expires_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        _token_hash(token),
                        int(user_id),
                        now,
                        now + self.session_seconds,
                    ),
                )
        return token

    def resolve_session(self, token: str) -> User | None:
        value = str(token or "").strip()
        if not value:
            return None
        now = time.time()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT users.*, sessions.expires_at
                FROM sessions JOIN users ON users.id = sessions.user_id
                WHERE sessions.token_hash = ?
                """,
                (_token_hash(value),),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= now or not bool(row["active"]):
                connection.execute(
                    "DELETE FROM sessions WHERE token_hash = ?",
                    (_token_hash(value),),
                )
                return None
        return _row_to_user(row)

    def revoke_session(self, token: str) -> None:
        value = str(token or "").strip()
        if not value:
            return
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM sessions WHERE token_hash = ?",
                (_token_hash(value),),
            )

    def revoke_user_sessions(self, user_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM sessions WHERE user_id = ?", (int(user_id),)
            )

    # ---------- per-user state ----------

    def get_active_project(self, user_id: int) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT active_project_id FROM user_state WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
        if row is None:
            return None
        value = str(row["active_project_id"] or "").strip()
        return value or None

    def set_active_project(self, user_id: int, project_id: str | None) -> None:
        with self._lock:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO user_state (user_id, active_project_id, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        active_project_id = excluded.active_project_id,
                        updated_at = excluded.updated_at
                    """,
                    (int(user_id), project_id, utc_now()),
                )

    # ---------- project membership ----------

    def project_role(self, project_id: str, user_id: int) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT role FROM project_members
                WHERE project_id = ? AND user_id = ?
                """,
                (str(project_id), int(user_id)),
            ).fetchone()
        return str(row["role"]) if row else None

    def accessible_project_ids(self, user_id: int) -> set[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT project_id FROM project_members WHERE user_id = ?",
                (int(user_id),),
            ).fetchall()
        return {str(row["project_id"]) for row in rows}

    def list_members(self, project_id: str) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT users.id, users.username, users.display_name,
                       project_members.role, project_members.created_at
                FROM project_members JOIN users ON users.id = project_members.user_id
                WHERE project_members.project_id = ?
                ORDER BY project_members.role, users.username COLLATE NOCASE
                """,
                (str(project_id),),
            ).fetchall()
        return [
            {
                "user_id": int(row["id"]),
                "username": str(row["username"]),
                "display_name": str(row["display_name"] or row["username"]),
                "role": str(row["role"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    def set_member(
        self, project_id: str, user_id: int, role: str = "editor"
    ) -> None:
        role = str(role or "editor")
        if role not in PROJECT_ROLES:
            raise AuthError("项目角色必须是 owner、editor 或 viewer")
        if self.get_user(user_id) is None:
            raise AuthError("用户不存在", 404, "user_not_found")
        with self._lock:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO project_members (project_id, user_id, role, created_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(project_id, user_id) DO UPDATE SET role = excluded.role
                    """,
                    (str(project_id), int(user_id), role, utc_now()),
                )

    def remove_member(self, project_id: str, user_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                DELETE FROM project_members
                WHERE project_id = ? AND user_id = ?
                """,
                (str(project_id), int(user_id)),
            )

    def remove_project(self, project_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM project_members WHERE project_id = ?",
                (str(project_id),),
            )
            connection.execute(
                "DELETE FROM user_state WHERE active_project_id = ?",
                (str(project_id),),
            )

    # ---------- audit ----------

    def audit(
        self,
        user_id: int | None,
        action: str,
        project_id: str = "",
        detail: str = "",
    ) -> None:
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO audit_log
                        (user_id, action, project_id, detail, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        int(user_id) if user_id is not None else None,
                        str(action),
                        str(project_id or ""),
                        str(detail or "")[:1000],
                        utc_now(),
                    ),
                )
        except sqlite3.Error:
            # Auditing must never break the request it is recording.
            pass

    def recent_audit(self, limit: int = 200) -> list[dict]:
        limit = max(1, min(int(limit), 1000))
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT audit_log.*, users.username
                FROM audit_log LEFT JOIN users ON users.id = audit_log.user_id
                ORDER BY audit_log.id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "username": str(row["username"] or ""),
                "action": str(row["action"]),
                "project_id": str(row["project_id"] or ""),
                "detail": str(row["detail"] or ""),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]
