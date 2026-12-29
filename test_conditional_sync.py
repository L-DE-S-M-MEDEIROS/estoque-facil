from __future__ import annotations

import copy
from datetime import date
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse

import app
from cloud_sync import CloudSync, CloudSyncError, RevisionConflict
from database_utils import has_pending_sync
from test_cloud_consumption import FirebaseResponse


class ConditionalFirebase:
    """In-memory REST server; no requests can escape to the real workspace."""

    def __init__(self):
        self.snapshot = None
        self.generation = 0
        self.calls = []
        self.before_put = None
        self.reject_all = False
        self.lose_reply = False
        self.no_etag = False

    @property
    def etag(self):
        return f'"generation-{self.generation}"'

    def open(self, request, **kwargs):
        assert "/workspaces/conditional-sync-test.json" in request.full_url
        headers = {key.lower(): value for key, value in request.header_items()}
        self.calls.append((request.method, headers, json.loads(request.data) if request.data else None))
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        if ("if-match" in headers or "if-none-match" in headers) and any(key != "auth" for key in query):
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error":"Mixing shallow, querying parameters or print=silent and if-match or if-none-match requests is not supported"}'))
        if request.method == "PUT":
            callback, self.before_put = self.before_put, None
            if callback:
                callback()
            if self.reject_all or headers.get("if-match") != self.etag:
                raise urllib.error.HTTPError(request.full_url, 412, "Precondition Failed", {}, io.BytesIO(b'{}'))
            self.snapshot = json.loads(request.data)
            self.generation += 1
            if self.lose_reply:
                self.lose_reply = False
                raise urllib.error.URLError("reply lost after commit")
        body = b"" if "print=silent" in request.full_url else json.dumps(self.snapshot).encode()
        return FirebaseResponse(body, {} if self.no_etag else {"ETag": self.etag})


class ConditionalSyncTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.server = ConditionalFirebase()
        self.addCleanup(patch.stopall)
        patch("cloud_sync.SHARED_WORKSPACE_KEY", "conditional-sync-test").start()
        patch("cloud_sync.urllib.request.urlopen", side_effect=self.server.open).start()
        self.clients = []
        for number in range(2):
            folder = Path(self.temporary.name) / str(number)
            folder.mkdir()
            db = app.Database(folder / "test.db")
            self.addCleanup(db.db.close)
            cloud = CloudSync(folder, {"cloud_provider": "firebase", "cloud_user_id": "same-test-user", "cloud_access_token": "fake-token"})
            self.clients.append((db, cloud))
        self.a, self.ca = self.clients[0]
        self.b, self.cb = self.clients[1]
        self.a.save_product({"name": "Teste real de regra", "group_name": "", "variant": "", "category": "", "unit": "un", "minimum": 0, "photo": "", "notes": ""})
        self.pid = int(self.a.products()[0]["id"])
        self.a.add_movement(self.pid, "entrada", 20, date.today().isoformat(), "Inicial", "Teste")
        self.ca.synchronize(self.a.db)
        self.cb.synchronize(self.b.db)

    def sale(self, db, quantity=3):
        db.add_movement(self.pid, "saida", quantity, date.today().isoformat(), "Venda", "Teste")

    def note(self, db, text):
        with db.db:
            db.db.execute("UPDATE products SET notes=? WHERE id=?", (text, self.pid))

    def test_snapshot_carries_etag_and_normal_write_updates_revision_and_cache(self):
        remote = self.ca.remote_snapshot()
        self.assertEqual(remote.etag, self.server.etag)
        self.sale(self.a)
        old_revision = remote["revision"]
        self.ca.synchronize(self.a.db)
        put = self.server.calls[-1]
        self.assertEqual(put[1]["if-match"], remote.etag)
        self.assertEqual(put[2]["revision"], old_revision + 1)
        self.assertEqual(self.ca._remote_cache_etag, self.server.etag)
        self.assertFalse(has_pending_sync(self.a.db))

    def test_firebase_rejects_silent_conditional_put_without_acknowledging(self):
        self.sale(self.a)
        remote = self.ca.remote_snapshot()
        before = copy.deepcopy(self.server.snapshot)
        with self.assertRaisesRegex(CloudSyncError, "Mixing"):
            self.ca._request("/workspaces/conditional-sync-test.json?print=silent", method="PUT", body=before, authenticated=True, headers={"If-Match": remote.etag})
        self.assertTrue(has_pending_sync(self.a.db))
        self.assertEqual(self.server.snapshot, before)
        self.ca.synchronize(self.a.db)
        self.assertFalse(has_pending_sync(self.a.db))
        self.assertEqual(self.a.stock(self.pid), 17)

    def test_two_clients_same_revision_rebase_after_412(self):
        self.sale(self.a)
        self.note(self.b, "Outra máquina")
        self.server.before_put = lambda: self.cb.synchronize(self.b.db)
        self.ca.synchronize(self.a.db)
        self.assertEqual(self.a.stock(self.pid), 17)
        self.assertEqual(self.a.product(self.pid)["notes"], "Outra máquina")
        self.assertFalse(has_pending_sync(self.a.db))
        writes = [call for call in self.server.calls if call[0] == "PUT"]
        self.assertNotEqual(writes[-1][1]["if-match"], writes[-2][1]["if-match"])
        self.assertEqual(self.server.snapshot["revision"], 3)

    def test_offline_change_merges_after_restart(self):
        self.sale(self.a)
        self.note(self.b, "Remoto preservado")
        self.cb.synchronize(self.b.db)
        restarted = CloudSync(self.ca.folder, dict(self.ca.settings))
        restarted.synchronize(self.a.db)
        self.assertEqual(self.a.stock(self.pid), 17)
        self.assertEqual(self.a.product(self.pid)["notes"], "Remoto preservado")

    def test_manual_upload_and_prefer_local_cannot_overwrite_remote(self):
        for manual in (True, False):
            with self.subTest(manual=manual):
                self.note(self.a, "Local")
                self.note(self.b, "Remoto")
                self.cb.synchronize(self.b.db)
                remote = copy.deepcopy(self.server.snapshot)
                with self.assertRaisesRegex(CloudSyncError, "Conflito"):
                    if manual:
                        self.ca.upload(self.a.db)
                    else:
                        self.ca.synchronize(self.a.db, prefer_local=True)
                self.assertEqual(self.server.snapshot, remote)
                self.assertTrue(has_pending_sync(self.a.db))
                self.assertEqual(self.a.product(self.pid)["notes"], "Local")

    def test_manual_upload_is_conditional(self):
        remote = self.ca.remote_snapshot()
        self.sale(self.a)
        snapshot = self.ca.upload(self.a.db)
        self.assertEqual(self.server.calls[-1][1]["if-match"], remote.etag)
        self.assertEqual(snapshot["revision"], remote["revision"] + 1)

    def test_412_has_bounded_retries_and_never_acknowledges(self):
        self.sale(self.a)
        before = copy.deepcopy(self.server.snapshot)
        self.server.calls.clear()
        self.server.reject_all = True
        with self.assertRaisesRegex(CloudSyncError, "três tentativas"):
            self.ca.synchronize(self.a.db)
        methods = [c[0] for c in self.server.calls]
        self.assertEqual(methods.count("PUT"), 3)
        self.assertEqual(methods[-4:], ["GET", "PUT", "GET", "PUT"])
        self.assertEqual(self.server.snapshot, before)
        self.assertTrue(has_pending_sync(self.a.db))

    def test_missing_etag_blocks_even_manual_upload(self):
        self.sale(self.a)
        self.server.no_etag = True
        with self.assertRaisesRegex(CloudSyncError, "ETag"):
            self.ca.upload(self.a.db)
        self.assertTrue(has_pending_sync(self.a.db))

    def test_colliding_offline_ids_preserve_both_copies(self):
        self.sale(self.a, 3)
        self.sale(self.b, 5)
        self.cb.synchronize(self.b.db)
        remote = copy.deepcopy(self.server.snapshot)
        with self.assertRaisesRegex(CloudSyncError, "mesmo ID"):
            self.ca.synchronize(self.a.db)
        self.assertEqual(self.server.snapshot, remote)
        self.assertEqual(self.a.stock(self.pid), 17)
        self.assertTrue(has_pending_sync(self.a.db))

    def test_reply_lost_after_accepted_put_does_not_duplicate_sale(self):
        self.sale(self.a)
        self.server.lose_reply = True
        with self.assertRaises(CloudSyncError):
            self.ca.synchronize(self.a.db)
        self.assertTrue(has_pending_sync(self.a.db))
        self.ca.synchronize(self.a.db)
        self.assertEqual(len(self.server.snapshot["payload"]["tables"]["movements"]), 2)
        self.assertEqual(self.a.stock(self.pid), 17)
        self.assertFalse(has_pending_sync(self.a.db))

    def test_identical_concurrent_inserts_are_not_mistaken_for_accepted_write(self):
        self.sale(self.a, 3)
        self.sale(self.b, 3)
        # Force matching timestamps as can happen with second-resolution dates.
        for table in ("movements", "movement_batches"):
            row = self.a.db.execute(f"SELECT created_at FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
            with self.b.db:
                self.b.db.execute(f"UPDATE {table} SET created_at=? WHERE id=(SELECT MAX(id) FROM {table})", (row[0],))
        self.cb.synchronize(self.b.db)
        with self.assertRaisesRegex(CloudSyncError, "mesmo ID"):
            self.ca.synchronize(self.a.db)
        self.assertTrue(has_pending_sync(self.a.db))


if __name__ == "__main__":
    unittest.main()
