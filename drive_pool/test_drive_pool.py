"""Unit and HTTP integration tests for DrivePool."""
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

from drive_pool import google_drive as gd
from drive_pool.repository import DrivePoolRepository, GB, MB
from drive_pool.server import create_server


class DrivePoolRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="drivepool_test_")
        os.environ["DRIVE_POOL_DATA_DIR"] = self.tmp_dir
        os.environ["DRIVE_POOL_QUIET_LOGS"] = "1"
        self.db_path = os.path.join(self.tmp_dir, "test.db")
        self.repo = DrivePoolRepository(self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        os.environ.pop("DRIVE_POOL_DATA_DIR", None)

    def test_pool_two_accounts_equals_30gb(self):
        self.repo.add_demo_account(email="one@gmail.com", nickname="Gmail 1", quota_gb=15)
        self.repo.add_demo_account(email="two@gmail.com", nickname="Gmail 2", quota_gb=15)
        summary = self.repo.get_pool_summary()
        self.assertEqual(summary["account_count"], 2)
        self.assertEqual(summary["total_limit"], 30 * GB)
        self.assertEqual(summary["total_free"], 30 * GB)

        # Adding a 3rd 15 GB account brings pool to 45 GB
        self.repo.add_demo_account(email="three@gmail.com", nickname="Gmail 3", quota_gb=15)
        summary3 = self.repo.get_pool_summary()
        self.assertEqual(summary3["total_limit"], 45 * GB)

    def test_routing_strategies_and_reserve_buffer(self):
        a1 = self.repo.add_demo_account(email="a1@gmail.com", nickname="A1", quota_gb=15)
        a2 = self.repo.add_demo_account(email="a2@gmail.com", nickname="A2", quota_gb=15)

        # Upload 1 MB to A1 manually so A2 has more free space
        src = os.path.join(self.tmp_dir, "sample1.bin")
        with open(src, "wb") as f:
            f.write(b"A" * (2 * MB))
        self.repo.upload_file_from_path(src, "sample1.bin", target_account_id=a1["id"])

        # most_free should choose A2
        plan_most = self.repo.plan_upload_route(1 * MB, strategy="most_free")
        self.assertEqual(plan_most["mode"], "single")
        self.assertEqual(plan_most["account"]["id"], a2["id"])

        # balanced should choose A2 (0% used vs >0%)
        plan_bal = self.repo.plan_upload_route(1 * MB, strategy="balanced")
        self.assertEqual(plan_bal["account"]["id"], a2["id"])

        # fill_first should choose A1 (still plenty of room)
        plan_fill = self.repo.plan_upload_route(1 * MB, strategy="fill_first")
        self.assertEqual(plan_fill["account"]["id"], a1["id"])

    def test_force_split_upload_reassembly_and_delete(self):
        self.repo.add_demo_account(email="s1@gmail.com", nickname="Drive One", quota_gb=15)
        self.repo.add_demo_account(email="s2@gmail.com", nickname="Drive Two", quota_gb=15)

        payload = bytes((i * 37) % 256 for i in range(150_000))
        src = os.path.join(self.tmp_dir, "big_photo.dat")
        with open(src, "wb") as f:
            f.write(payload)

        res = self.repo.upload_file_from_path(
            src,
            "big_photo.dat",
            mime_type="application/octet-stream",
            force_split=True,
        )
        self.assertEqual(res["mode"], "split")
        self.assertEqual(res["chunk_count"], 2)

        # Unified list should show 1 logical file, hiding raw chunk files
        listing = self.repo.list_files()
        self.assertEqual(listing["count"], 1)
        item = listing["files"][0]
        self.assertEqual(item["kind"], "split")
        self.assertEqual(item["name"], "big_photo.dat")
        self.assertEqual(len(item["chunks"]), 2)

        # Download should reassemble byte-for-byte
        gen, mime, fname, length = self.repo.open_download(item["file_key"])
        reassembled = b"".join(gen)
        self.assertEqual(reassembled, payload)
        self.assertEqual(fname, "big_photo.dat")
        self.assertEqual(length, len(payload))

        # Rename & delete cleans everything up
        self.repo.rename_item(item["file_key"], "renamed_photo.dat")
        self.assertEqual(self.repo.list_files()["files"][0]["name"], "renamed_photo.dat")

        del_res = self.repo.delete_item(item["file_key"], permanent=True)
        self.assertTrue(del_res["deleted"])
        self.assertEqual(self.repo.list_files()["count"], 0)
        summary = self.repo.get_pool_summary()
        self.assertEqual(summary["total_usage"], 0)

    def test_move_between_accounts_and_rebalance_tip(self):
        self.repo.seed_demo_pool()
        summary = self.repo.get_pool_summary()
        self.assertEqual(summary["total_limit"], 30 * GB)
        self.assertTrue(len(summary["rebalance_suggestions"]) >= 1)

        sugg = summary["rebalance_suggestions"][0]
        self.repo.move_file_to_account(sugg["file_key"], sugg["to_account_id"])
        after = self.repo.get_pool_summary()
        self.assertEqual(after["total_usage"], summary["total_usage"])

    def test_oauth_helpers_and_secret_redaction(self):
        verifier, challenge = gd.generate_pkce_pair()
        self.assertTrue(len(verifier) >= 43)
        self.assertTrue(len(challenge) >= 43)

        raw = json.dumps({
            "web": {
                "client_id": "12345.apps.googleusercontent.com",
                "client_secret": "super-secret-value",
                "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        })
        self.repo.import_oauth_json(raw)
        pub = self.repo.get_public_settings()
        self.assertTrue(pub["oauth_configured"])
        self.assertTrue(pub["has_oauth_secret"])
        self.assertNotIn("oauth_client_secret", pub)
        self.assertNotIn("super-secret-value", json.dumps(pub))

        auth_url = self.repo.start_oauth_flow("http://127.0.0.1:8095/api/oauth/callback", nickname="Work")
        self.assertIn("code_challenge=", auth_url)
        self.assertIn("access_type=offline", auth_url)
        self.assertIn("select_account", auth_url)


class DrivePoolHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="drivepool_http_")
        os.environ["DRIVE_POOL_DATA_DIR"] = self.tmp_dir
        os.environ["DRIVE_POOL_QUIET_LOGS"] = "1"
        self.server = create_server(host="127.0.0.1", port=0, db_path=os.path.join(self.tmp_dir, "http.db"))
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        os.environ.pop("DRIVE_POOL_DATA_DIR", None)

    def _req(self, path, method="GET", data=None, headers=None):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"{self.base}{path}", data=data, method=method, headers=headers or {})
        with opener.open(req, timeout=10) as resp:
            return resp.status, resp.read(), dict(resp.headers)

    def test_end_to_end_http_flow(self):
        # Health + static index
        status, body, _ = self._req("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

        status, html_body, _ = self._req("/")
        self.assertEqual(status, 200)
        self.assertIn(b"DrivePool", html_body)

        # Seed demo pool (15 + 15 = 30 GB)
        status, body, _ = self._req(
            "/api/demo/seed",
            method="POST",
            data=b"{}",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)

        # Upload real file via streaming endpoint
        content = b"Hello multi-drive pool!" * 500
        status, up_body, _ = self._req(
            "/api/upload?name=hello.txt&mime=text/plain&force_split=1",
            method="POST",
            data=content,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(status, 201)
        up = json.loads(up_body)
        self.assertEqual(up["mode"], "split")

        # Download back & verify exact bytes
        key = f"split:{up['logical_file_id']}"
        status, dl_body, _ = self._req(f"/api/files/download?key={urllib.parse.quote(key)}")
        self.assertEqual(status, 200)
        self.assertEqual(dl_body, content)

        # Summary confirms 30 GB pool
        status, sum_body, _ = self._req("/api/summary")
        summary = json.loads(sum_body)
        self.assertEqual(summary["total_limit"], 30 * GB)
        self.assertEqual(summary["split_files_count"], 1)

    def test_cloud_redirect_uri_and_basic_auth(self):
        import base64
        os.environ["DRIVE_POOL_PASSWORD"] = "s3cr3t-pass"
        os.environ["RENDER_EXTERNAL_URL"] = "https://drivepool-demo.onrender.com"
        try:
            # /api/health stays accessible for Render health checks
            status, body, _ = self._req("/api/health")
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["ok"])

            # Protected API rejects unauthenticated access
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._req("/api/settings")
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            # Valid Basic Auth succeeds and exposes HTTPS Render OAuth callback URI
            token = base64.b64encode(b"admin:s3cr3t-pass").decode("ascii")
            status, body, _ = self._req(
                "/api/settings",
                headers={"Authorization": f"Basic {token}"},
            )
            self.assertEqual(status, 200)
            settings = json.loads(body)
            self.assertEqual(
                settings["redirect_uri"],
                "https://drivepool-demo.onrender.com/api/oauth/callback",
            )
        finally:
            os.environ.pop("DRIVE_POOL_PASSWORD", None)
            os.environ.pop("RENDER_EXTERNAL_URL", None)


if __name__ == "__main__":
    unittest.main()
