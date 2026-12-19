"""Unit tests for drive_janitor.py — mocked Drive client, no live calls.

Proves, against the Apps Script port:
  1. Paging: the census walks pageToken pages and checkpoints state.json
     after EVERY page; an interrupted census resumes from the checkpoint.
  2. The 50-move cap: 60 auto-move candidates -> 50 WOULD-MOVE + 10 CAP
     proposals, and zero live moves in dry-run.
  3. Checkpoint/resume on a soft-time-cut janitor run (PARTIAL -> resume -> OK).
  4. Hold list: Protected-tree file skipped, shared file proposed, duplicate
     pair proposed, MAP_APPROVED=false -> MAP-PENDING.
  5. No destructive call: zero forbidden tokens in drive_janitor.py.
  6. Digest subject format: DRIVE WEEKLY — <date> — N=<n> · proposals <k>.

Run:  python3 -m pytest tests/test_drive_janitor.py -v
  or: python3 tests/test_drive_janitor.py
No google libraries needed: the module imports them lazily and the tests
use a fake service implementing the v3 call-chain shape.
"""

import json
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import drive_janitor as dj

FOLDER_MIME = "application/vnd.google-apps.folder"
MODULE_PATH = os.path.join(os.path.dirname(__file__), "..", "src", "drive_janitor.py")


# ------------------------------------------------------------------ fake Drive

class _Req:
    def __init__(self, payload):
        self._payload = payload

    def execute(self):
        return self._payload


class FakeFiles:
    """In-memory v3 files() resource: list/get/update/create/get_media."""

    def __init__(self, store):
        self.store = store  # id -> file dict

    def _match(self, f, query):
        if not query:
            return True
        if "trashed = false" in query and f.get("trashed"):
            return False
        m = re.search(r"'([^']+)' in parents", query)
        if m and m.group(1) not in (f.get("parents") or []):
            return False
        m = re.search(r"name = '((?:\\'|[^'])*)'", query)
        if m and f.get("name") != m.group(1).replace("\\'", "'"):
            return False
        m = re.search(r"mimeType = '([^']+)'", query)
        if m and f.get("mimeType") != m.group(1):
            return False
        m = re.search(r"modifiedTime > '([^']+)'", query)
        if m and (f.get("modifiedTime") or "") <= m.group(1):
            return False
        return True

    def list(self, q=None, pageSize=1000, fields=None, pageToken=None):
        matched = [f for f in self.store.values() if self._match(f, q)]
        matched.sort(key=lambda f: f["id"])
        start = int(pageToken) if pageToken else 0
        page = matched[start:start + pageSize]
        out = {"files": [dict(f) for f in page]}
        if start + pageSize < len(matched):
            out["nextPageToken"] = str(start + pageSize)
        return _Req(out)

    def get(self, fileId=None, fields=None):
        f = self.store.get(fileId)
        if f is None:
            raise KeyError("no such file: %s" % fileId)
        return _Req(dict(f))

    def update(self, fileId=None, addParents=None, removeParents=None,
               fields=None, media_body=None):
        f = self.store.get(fileId)
        if f is None:
            raise KeyError("no such file: %s" % fileId)
        if media_body is not None:
            try:
                data = media_body.getbytes()
            except Exception:
                stream = media_body.stream()
                stream.seek(0)
                data = stream.read()
            if isinstance(data, bytes):
                data = data.decode("utf-8")
            f["_content"] = data
            f["_write_count"] = f.get("_write_count", 0) + 1
        if addParents:
            parents = [p for p in (f.get("parents") or [])
                       if p not in (removeParents or "").split(",")]
            for p in addParents.split(","):
                if p not in parents:
                    parents.append(p)
            f["parents"] = parents
            f["_move_count"] = f.get("_move_count", 0) + 1
        return _Req({"id": fileId, "parents": list(f.get("parents") or [])})

    def create(self, body=None, media_body=None, fields=None):
        body = dict(body or {})
        fid = "id-%d" % (len(self.store) + 1)
        content = ""
        if media_body is not None:
            try:
                content = media_body.getbytes()
            except Exception:
                stream = media_body.stream()
                stream.seek(0)
                content = stream.read()
            if isinstance(content, bytes):
                content = content.decode("utf-8")
        f = {"id": fid, "name": body.get("name"), "mimeType": body.get("mimeType", ""),
             # v3: a create with no parents lands at root, parents == ["root"].
             "parents": list(body.get("parents") or ["root"]), "size": "0",
             "md5Checksum": None, "createdTime": "2026-12-10T00:00:00Z",
             "modifiedTime": "2026-12-10T00:00:00Z", "shared": False,
             "owners": [{"me": True, "emailAddress": "owner@example.com"}],
             "_content": content}
        self.store[fid] = f
        return _Req({"id": fid, "name": f["name"], "mimeType": f["mimeType"],
                     "parents": f["parents"]})

    def get_media(self, fileId=None):
        f = self.store.get(fileId)
        if f is None:
            raise KeyError("no such file: %s" % fileId)
        return _Req((f.get("_content") or "").encode("utf-8"))


class FakeAbout:
    def get(self, fields=None):
        return _Req({"user": {"emailAddress": "owner@example.com"}})


class FakeService:
    def __init__(self, files):
        self._files = FakeFiles(files)

    def files(self):
        return self._files

    def about(self):
        return FakeAbout()


def make_file(fid, name, parents, mime="text/plain", size="10",
              md5=None, shared=False, me=True, created="2026-12-01T00:00:00Z"):
    return {"id": fid, "name": name, "mimeType": mime, "size": size,
            "md5Checksum": md5, "parents": list(parents), "trashed": False,
            "shared": shared, "starred": False,
            "owners": [{"me": me, "emailAddress": "owner@example.com"}],
            "createdTime": created, "modifiedTime": created, "_content": ""}


def make_store_with_furniture(files):
    """Fake service + FurnitureStore with the furniture folder created."""
    service = FakeService(files)
    client = dj.DriveClient(service)
    tmp = tempfile.mkdtemp(prefix="dj-test-")
    store = dj.FurnitureStore(tmp, client)
    store.ensure_furniture()
    return service, client, store


def seed_furniture_json(store, name, doc):
    store.client.write_text(store.file_ids[name], json.dumps(doc))


# ------------------------------------------------------------------ tests

class TestCensusPagingAndCheckpoint(unittest.TestCase):
    def test_paging_and_per_page_checkpoint(self):
        files = {}
        for i in range(2500):
            files["f%04d" % i] = make_file("f%04d" % i, "file-%04d.txt" % i, ["root"])
        service, client, store = make_store_with_furniture(files)
        result = dj.run_census(client, store, resume=True)
        # 2,500 test files + the 8 furniture items (folder, proposals dir, 6 files).
        self.assertEqual(result["total"], 2508)
        self.assertEqual(result["folder_count"], 2)  # furniture folder + proposals dir
        state = store.load_state()
        self.assertNotIn("census_checkpoint", state)  # cleared on completion
        self.assertEqual(state["census_curr"]["total"], 2508)

    def test_interrupted_census_resumes_from_checkpoint(self):
        files = {}
        for i in range(2500):
            files["f%04d" % i] = make_file("f%04d" % i, "file-%04d.txt" % i, ["root"])
        service, client, store = make_store_with_furniture(files)
        # Break the third page: fail list() once pageToken "2000" is requested.
        orig_list = service.files().list

        def flaky_list(*a, **k):
            if k.get("pageToken") == "2000":
                raise RuntimeError("simulated quota cut")
            return orig_list(*a, **k)

        service.files().list = flaky_list
        with self.assertRaises(RuntimeError):
            dj.run_census(client, store, resume=True)
        state = store.load_state()
        ckpt = state.get("census_checkpoint")
        self.assertIsNotNone(ckpt, "checkpoint must be written after every page")
        self.assertEqual(ckpt["page_token"], "2000")
        self.assertEqual(ckpt["accumulator"]["total"], 2000)
        # Heal the service and resume: the census completes without recounting.
        service.files().list = orig_list
        result = dj.run_census(client, store, resume=True)
        self.assertEqual(result["total"], 2508)


class TestJanitorCapAndHoldList(unittest.TestCase):
    def _base(self, map_approved, n_perm=0):
        files = {
            "dest-docs": make_file("dest-docs", "Legal Docs", ["root"],
                                  mime=FOLDER_MIME, size="0"),
        }
        for i in range(n_perm):
            files["perm-%02d" % i] = make_file(
                "perm-%02d" % i, "PERM-doc-%02d.pdf" % i, ["root"], size=str(100 + i))
        service, client, store = make_store_with_furniture(files)
        seed_furniture_json(store, dj.TAXONOMY_FILE_NAME, {"rules": [
            {"ruleId": "R1-LEGAL-DOCS",
             "match": {"nameContains": ["PERM"]},
             "destinationFolderId": "dest-docs",
             "destinationLabel": "Legal Docs"}]})
        seed_furniture_json(store, dj.MAP_FILE_NAME,
                            {"state": "APPROVED" if map_approved else "DRAFT",
                             "approved": map_approved, "homes": [], "protectedZoneIds": []})
        state = store.load_state()
        state["census_curr"] = {"gate_pass": True}
        state["watermark"] = "2026-12-01T00:00:00Z"
        store.save_state(state)
        return service, client, store

    def test_fifty_move_cap(self):
        service, client, store = self._base(map_approved=True, n_perm=60)
        out = dj.run_janitor(client, store, dry_run=True, live_ok=False)
        self.assertEqual(out["status"], "OK")
        self.assertEqual(out["moves"], 50, "would-moves count against the 50 cap")
        # 10 CAP proposals + 1 FOLDER proposal (the destination folder itself
        # is a candidate and folders are propose-only, F3).
        self.assertEqual(out["proposals"], 11, "excess degrades to CAP proposals")
        moved = [f for f in service.files().store.values()
                 if f.get("_move_count")]
        self.assertEqual(len(moved), 0, "dry-run must execute zero live moves")
        log = store.read_local(dj.LOG_FILE_NAME)
        self.assertEqual(log.count('"WOULD-MOVE"'), 50)
        self.assertEqual(log.count('"CAP-DEFER"'), 10)

    def test_map_not_approved_is_propose_only(self):
        service, client, store = self._base(map_approved=False, n_perm=1)
        out = dj.run_janitor(client, store, dry_run=True, live_ok=False)
        self.assertEqual(out["moves"], 0)
        # 1 MAP-PENDING + 1 FOLDER (the destination folder itself, F3).
        self.assertEqual(out["proposals"], 2)
        log = store.read_local(dj.LOG_FILE_NAME)
        self.assertIn("MAP-PENDING", log)

    def test_hold_list_protected_shared_duplicate(self):
        files = {
            "protected": make_file("protected", "protected", ["root"], mime=FOLDER_MIME, size="0"),
            "in-protected": make_file("in-protected", "secret-note.txt", ["protected"]),
            "shared": make_file("shared", "PERM-shared.pdf", ["root"], shared=True),
            "dup-a": make_file("dup-a", "PERM-dup.pdf", ["root"], size="42"),
            "dup-b": make_file("dup-b", "PERM-dup.pdf", ["root"], size="42"),
            "dest-docs": make_file("dest-docs", "Legal Docs", ["root"],
                                  mime=FOLDER_MIME, size="0"),
        }
        service, client, store = make_store_with_furniture(files)
        seed_furniture_json(store, dj.TAXONOMY_FILE_NAME, {"rules": [
            {"ruleId": "R1-LEGAL-DOCS",
             "match": {"nameContains": ["PERM"]},
             "destinationFolderId": "dest-docs",
             "destinationLabel": "Legal Docs"}]})
        seed_furniture_json(store, dj.MAP_FILE_NAME,
                            {"state": "APPROVED", "approved": True,
                             "homes": [], "protectedZoneIds": []})
        state = store.load_state()
        state["protected_ids"] = ["protected"]
        state["census_curr"] = {"gate_pass": True}
        state["watermark"] = "2026-12-01T00:00:00Z"
        store.save_state(state)
        out = dj.run_janitor(client, store, dry_run=True, live_ok=False)
        self.assertEqual(out["moves"], 0, "nothing in this set is auto-movable")
        # 1 SHARED + 2 DUPLICATE + 1 FOLDER (the destination folder, F3).
        self.assertEqual(out["proposals"], 4)
        log = store.read_local(dj.LOG_FILE_NAME)
        self.assertIn("SKIP-PROTECTED", log, "Protected-tree file must skip")
        self.assertIn("SHARED", log, "shared file must propose, never move")
        # Parse the JSONL (json.dumps escapes the em-dash in the detail).
        details = [json.loads(line)["detail"] or ""
                   for line in log.splitlines() if line.strip()]
        self.assertEqual(sum(1 for d in details if d.startswith("DUPLICATE")), 2,
                         "both duplicate-pair members propose")
        moved = [f for f in service.files().store.values() if f.get("_move_count")]
        self.assertEqual(len(moved), 0, "no live moves executed")

    def test_partial_run_checkpoints_and_resumes(self):
        service, client, store = self._base(map_approved=True, n_perm=5)
        orig_soft = dj.BATCH_SOFT_MS
        try:
            dj.BATCH_SOFT_MS = 0  # cut the run after the first file
            out = dj.run_janitor(client, store, dry_run=True, live_ok=False)
        finally:
            dj.BATCH_SOFT_MS = orig_soft
        self.assertEqual(out["status"], "PARTIAL")
        state = store.load_state()
        self.assertIn("checkpoint", state)
        self.assertTrue(state["checkpoint"]["pending_ids"])
        self.assertEqual(state.get("watermark"), "2026-12-01T00:00:00Z",
                         "a partial run stamps no watermark")
        out2 = dj.run_janitor(client, store, dry_run=True, live_ok=False)
        self.assertEqual(out2["status"], "OK")
        self.assertNotIn("checkpoint", store.load_state())
        self.assertEqual(out2["moves"], 5)


class TestNoDestructiveCalls(unittest.TestCase):
    def test_zero_forbidden_tokens(self):
        with open(MODULE_PATH, "r", encoding="utf-8") as fh:
            src = fh.read()
        forbidden = [r"\.delete\(", r"emptyTrash", r"setTrashed",
                     r"files\(\)\.trash", r"\.trash\(", r"trashed\s*=\s*True",
                     r"\bdelete\b", r"\btrash\b(?!\s*=\s*false)"]
        # The literal substring "trashed" survives ONLY inside the read-only
        # list-query filter `trashed = false` (baseline sweep semantics),
        # the v3 fields list, and comments — never as a call.
        for pat in forbidden:
            hits = re.findall(pat, src)
            self.assertEqual(hits, [], "forbidden token %s found: %s" % (pat, hits[:3]))
        query_hits = re.findall(r"trashed\s*=\s*false", src)
        self.assertTrue(query_hits, "expected the read-only trashed=false filter")
        self.assertEqual(len(re.findall(r"trashed", src)), 8,
                         "trashed occurrences must stay at the 8 known read-only sites")


class TestDigestFormat(unittest.TestCase):
    def test_subject_format_and_markers(self):
        files = {"root-doc": make_file("root-doc", "loose.txt", ["root"])}
        service, client, store = make_store_with_furniture(files)
        result = dj.run_census(client, store, resume=True)
        state = store.load_state()
        body, prop_count = dj.build_digest(client, store, result, state,
                                           "2026-12-06T00:00:00Z")
        self.assertIn("DRIVE WEEKLY — ", body)
        self.assertIn("CENSUS DELTAS", body)
        self.assertIn("TEST GATE", body)
        self.assertIn("FRONT DOOR", body)
        self.assertIn("PROPOSALS BATCHED FOR THE SUNDAY REVIEW", body)
        out = dj.run_digest(client, store, gmail_service=None, dry_run_send=True)
        self.assertTrue(re.match(r"DRIVE WEEKLY — \d{4}-\d{2}-\d{2} — N=\d+ · proposals \d+",
                                 out["subject"]), out["subject"])
        self.assertFalse(out["sent"])
        self.assertTrue(os.path.exists(out["saved_to"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
