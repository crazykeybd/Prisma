from __future__ import annotations

import json
import re
import sqlite3
import tempfile
import threading
import unittest
from http.cookiejar import CookieJar
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import (
    HTTPCookieProcessor,
    Request,
    build_opener,
)

import api.server as server_module
from api.multiuser import AuthError, UserStore
from api.server import Handler
from project_store import ProjectStore


class UserStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="prisma-auth-")
        self.root = Path(self.temp.name)
        self.store = UserStore(self.root / "users.db")

    def tearDown(self):
        self.temp.cleanup()

    def test_bootstrap_hashes_password_and_authenticates(self):
        admin, generated = self.store.ensure_admin("admin", "AdminPass123")
        self.assertIsNone(generated)
        self.assertEqual(admin.role, "admin")

        connection = sqlite3.connect(self.store.path)
        try:
            stored = connection.execute(
                "SELECT password_hash FROM users WHERE username = 'admin'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertNotIn("AdminPass123", stored)
        self.assertTrue(stored.startswith("pbkdf2_sha256$"))

        user = self.store.authenticate("admin", "AdminPass123")
        self.assertEqual(user.id, admin.id)
        with self.assertRaises(AuthError):
            self.store.authenticate("admin", "wrong-password")

    def test_sessions_are_revoked_when_password_changes(self):
        user = self.store.create_user("alice", "AlicePass123", "Alice")
        token = self.store.create_session(user.id)
        self.assertIsNotNone(self.store.resolve_session(token))

        self.store.update_user(user.id, password="AlicePass456")
        self.assertIsNone(self.store.resolve_session(token))
        self.assertEqual(
            self.store.authenticate("alice", "AlicePass456").id, user.id
        )

    def test_project_membership_and_active_project_are_per_user(self):
        alice = self.store.create_user("alice", "AlicePass123", "Alice")
        bob = self.store.create_user("bob", "BobPass123", "Bob")
        self.store.set_member("P1", alice.id, "editor")
        self.store.set_member("P2", bob.id, "viewer")
        self.store.set_active_project(alice.id, "P1")
        self.store.set_active_project(bob.id, "P2")

        self.assertEqual(self.store.project_role("P1", alice.id), "editor")
        self.assertIsNone(self.store.project_role("P1", bob.id))
        self.assertEqual(self.store.get_active_project(alice.id), "P1")
        self.assertEqual(self.store.get_active_project(bob.id), "P2")

        self.store.remove_project("P1")
        self.assertIsNone(self.store.project_role("P1", alice.id))
        self.assertIsNone(self.store.get_active_project(alice.id))

    def test_last_admin_cannot_be_removed(self):
        admin, _ = self.store.ensure_admin("admin", "AdminPass123")
        with self.assertRaises(AuthError):
            self.store.update_user(admin.id, role="user")
        with self.assertRaises(AuthError):
            self.store.delete_user(admin.id)


class Client:
    def __init__(self, base: str, send_origin: bool = True):
        self.base = base.rstrip("/")
        self.send_origin = send_origin
        self.jar = CookieJar()
        self.opener = build_opener(HTTPCookieProcessor(self.jar))

    def request(self, method: str, path: str, payload=None, headers=None):
        data = None
        request_headers = dict(headers or {})
        if (
            method == "POST"
            and self.send_origin
            and "Origin" not in request_headers
        ):
            request_headers["Origin"] = self.base
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = Request(
            self.base + path,
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            response = self.opener.open(request, timeout=10)
            body = response.read()
            return response.status, body, dict(response.headers)
        except HTTPError as error:
            body = error.read()
            headers = dict(error.headers)
            error.close()
            return error.code, body, headers

    def json(self, method: str, path: str, payload=None, headers=None):
        status, body, response_headers = self.request(
            method, path, payload, headers=headers
        )
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = {}
        return status, data, response_headers

    def login(self, username: str, password: str):
        return self.json(
            "POST",
            "/api/auth/login",
            {"username": username, "password": password},
        )


class MultiUserHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="prisma-multiuser-")
        cls.root = Path(cls.temp.name)
        cls.original = {
            "STORE": server_module.STORE,
            "AUTH": server_module.AUTH,
            "MULTIUSER": server_module.MULTIUSER,
            "UI_ROOT": server_module.UI_ROOT,
            "SESSION_HOURS": server_module.SESSION_HOURS,
        }
        cls.store = ProjectStore(
            projects_root=cls.root / "projects",
            workspace_root=cls.root,
        )
        cls.project = cls.store.create("共享项目", "relap5", "多人共享")
        cls.auth = UserStore(cls.root / "users.db")
        cls.admin, _ = cls.auth.ensure_admin("admin", "AdminPass123")
        cls.alice = cls.auth.create_user(
            "alice", "AlicePass123", "Alice"
        )
        cls.bob = cls.auth.create_user("bob", "BobPass123", "Bob")
        cls.auth.set_member(cls.project.id, cls.alice.id, "editor")

        server_module.STORE = cls.store
        server_module.AUTH = cls.auth
        server_module.MULTIUSER = True
        server_module.SESSION_HOURS = 12
        server_module.UI_ROOT = (
            Path(server_module.__file__).resolve().parents[1]
            / "tauri-app"
            / "ui"
        )
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.httpd.daemon_threads = True
        cls.thread = threading.Thread(
            target=cls.httpd.serve_forever, daemon=True
        )
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        for name, value in cls.original.items():
            setattr(server_module, name, value)
        cls.temp.cleanup()

    def test_login_page_and_unauthenticated_api(self):
        client = Client(self.base)
        status, body, _ = client.request("GET", "/login")
        self.assertEqual(status, 200)
        self.assertIn("登录".encode("utf-8"), body)

        status, data, _ = client.json("GET", "/api/projects")
        self.assertEqual(status, 401)
        self.assertEqual(data.get("code"), "unauthorized")

        status, data, _ = client.login("admin", "wrong-password")
        self.assertEqual(status, 401)
        self.assertEqual(data.get("code"), "invalid_credentials")

    def test_admin_manages_members_and_viewer_is_read_only(self):
        admin = Client(self.base)
        status, data, headers = admin.login("admin", "AdminPass123")
        self.assertEqual(status, 200)
        self.assertIn("Set-Cookie", headers)

        status, data, _ = admin.json(
            "POST",
            "/api/projects/members/add",
            {
                "project_id": self.project.id,
                "username": "bob",
                "role": "viewer",
            },
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(
            {member["username"] for member in data["members"]},
            {"alice", "bob"},
        )

        bob = Client(self.base)
        status, data, _ = bob.login("bob", "BobPass123")
        self.assertEqual(status, 200, data)
        status, data, _ = bob.json("GET", "/api/projects")
        self.assertEqual(status, 200)
        self.assertEqual(data["current"]["id"], self.project.id)
        self.assertEqual(data["current"]["project_role"], "viewer")

        status, data, _ = bob.json(
            "GET", "/api/script?path=data%2Ftest_data.xlsx"
        )
        self.assertEqual(status, 200, data)
        self.assertIn("cases", data)

        status, data, _ = bob.json(
            "POST",
            "/api/script/save",
            {
                "path": "data/test_data.xlsx",
                "cases": [{"no": "C1", "rows": [["", "simulate", "", "", "", "", ""]]}],
            },
        )
        self.assertEqual(status, 403)
        self.assertEqual(data.get("code"), "project_forbidden")

    def test_revision_conflict_rejects_second_writer(self):
        alice = Client(self.base)
        status, data, _ = alice.login("alice", "AlicePass123")
        self.assertEqual(status, 200, data)
        status, data, _ = alice.json("GET", "/api/projects")
        self.assertEqual(status, 200, data)
        revision = data["current"]["revision"]

        payload = {
            "path": "data/test_data.xlsx",
            "cases": [
                {
                    "no": "C1",
                    "rows": [["", "simulate", "", "", "", "", ""]],
                }
            ],
            "base_revision": revision,
        }
        status, data, _ = alice.json("POST", "/api/script/save", payload)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["revision"], revision + 1)

        status, data, _ = alice.json("POST", "/api/script/save", payload)
        self.assertEqual(status, 409)
        self.assertEqual(data.get("code"), "revision_conflict")
        self.assertEqual(data.get("current_revision"), revision + 1)

    def test_users_without_projects_get_clear_error(self):
        carol = self.auth.create_user("carol", "CarolPass123", "Carol")
        client = Client(self.base)
        status, data, _ = client.login("carol", "CarolPass123")
        self.assertEqual(status, 200, data)
        status, data, _ = client.json("GET", "/api/script?path=data%2Ftest_data.xlsx")
        self.assertEqual(status, 403)
        self.assertEqual(data.get("code"), "no_project")

        status, data, _ = client.json("GET", "/api/admin/users")
        self.assertEqual(status, 403)
        self.assertEqual(data.get("code"), "admin_required")

    def test_logout_revokes_session(self):
        client = Client(self.base)
        client.login("alice", "AlicePass123")
        status, _, _ = client.json("POST", "/api/auth/logout", {})
        self.assertEqual(status, 200)
        status, data, _ = client.json("GET", "/api/projects")
        self.assertEqual(status, 401)

    def test_authenticated_index_and_cross_origin_post_guard(self):
        client = Client(self.base)
        status, data, _ = client.login("admin", "AdminPass123")
        self.assertEqual(status, 200, data)

        status, body, headers = client.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("核能软件自动化测试平台".encode("utf-8"), body)
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")

        status, data, _ = client.json("GET", "/api/auth/me")
        self.assertEqual(status, 200)
        self.assertEqual(data["user"]["username"], "admin")
        status, data, _ = client.json("GET", "/api/admin/users")
        self.assertEqual(status, 200)
        self.assertIn(
            "alice", {user["username"] for user in data["users"]}
        )
        status, data, _ = client.json(
            "GET",
            f"/api/projects/members?project_id={quote(self.project.id)}",
        )
        self.assertEqual(status, 200)
        self.assertIn("members", data)

        status, data, _ = client.json(
            "POST",
            "/api/projects/activate",
            {"project_id": self.project.id},
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(data.get("code"), "cross_origin_rejected")

    def test_plot_workbench_can_load_in_same_origin_frame(self):
        client = Client(self.base)
        status, data, _ = client.login("admin", "AdminPass123")
        self.assertEqual(status, 200, data)

        status, body, headers = client.request("GET", "/plot/index.html")
        self.assertEqual(status, 200)
        self.assertIn(b"Plot Workbench", body)
        self.assertEqual(
            headers.get("X-Frame-Options", "").upper(),
            "SAMEORIGIN",
        )

        match = re.search(rb'src="\./assets/(index-[^"]+\.js)"', body)
        self.assertIsNotNone(match)
        asset_name = match.group(1).decode("ascii")
        status, body, headers = client.request(
            "GET", "/plot/assets/" + asset_name
        )
        self.assertEqual(status, 200)
        self.assertGreater(len(body), 100000)
        self.assertEqual(
            headers.get("X-Frame-Options", "").upper(),
            "SAMEORIGIN",
        )

    def test_api_client_without_origin_can_write(self):
        client = Client(self.base, send_origin=False)
        status, data, _ = client.login("alice", "AlicePass123")
        self.assertEqual(status, 200, data)
        status, data, _ = client.json(
            "POST",
            "/api/projects/activate",
            {"project_id": self.project.id},
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(data["current"]["id"], self.project.id)


if __name__ == "__main__":
    unittest.main()
