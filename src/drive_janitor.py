#!/usr/bin/env python3
"""Drive Janitor — census + bounded janitor for Google Drive.

One CLI, three subcommands: census / janitor / digest (+ setup).
Drive API v3 via google-api-python-client. Apps Script originals live in
apps-script/; this is the Python port of the same scheme.

Structural guarantees:
  * DRY_RUN ships TRUE. Live mode needs BOTH the --live flag and
    DRY_RUN=false in the environment, plus a passed census test gate.
  * MAP_APPROVED ships FALSE. While false, every routing candidate is a
    proposal; routing arms only when your target map is approved.
  * Blast-radius cap: MAX_AUTO_MOVES_PER_RUN = 50 per run. Would-moves
    count against the same cap in dry-run. Excess degrades to proposals.
  * No destructive call exists anywhere in this file. Destruction exists
    only as a proposal row (the test suite greps for forbidden tokens).
  * Folders are propose-only, never auto-moved. Folder depth cap 3.
  * Checkpoint / resume after every census page and janitor batch.
  * Provenance: execution-log.jsonl + proposals.md + state.json in a
    "Drive Janitor" furniture folder in Drive, mirrored locally.
  * Hold list is YOUR config (env / config examples): protected folder
    names and pinned folder IDs ship empty/generic — set them before
    any live run. Nothing personal is hardcoded.

Auth (never hardcoded): service-account JSON or OAuth user credentials
via the DRIVE_CREDENTIALS env var or --credentials. See README.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------- constants

# Optional census baseline gate. Ships unset (gate passes trivially);
# set JANITOR_BASELINE_* from your first census to arm the sanity gate
# (e.g. PRE_FLOOR = baseline items -2%, folder band = baseline folders ±2%).
BASELINE_TOTAL = int(os.environ.get("JANITOR_BASELINE_TOTAL", "0"))
BASELINE_FOLDERS = int(os.environ.get("JANITOR_BASELINE_FOLDERS", "0"))
BASELINE_INSTANT = os.environ.get("JANITOR_BASELINE_INSTANT", "9999-12-31T23:59:59Z")
PRE_FLOOR = int(os.environ.get("JANITOR_PRE_FLOOR", "0"))
FOLDER_LOW = int(os.environ.get("JANITOR_FOLDER_LOW", "0"))
FOLDER_HIGH = int(os.environ.get("JANITOR_FOLDER_HIGH", "1000000000"))
FOLDER_MIME = "application/vnd.google-apps.folder"

MAX_AUTO_MOVES_PER_RUN = 50   # blast-radius cap; excess degrades to proposals
BATCH_SIZE = 100               # candidates per log-flush batch
BATCH_SOFT_MS = 270_000        # ~4.5 min soft cap per run; rest resumes next cycle
CHECKPOINT_ID_CAP = 250        # pending IDs stored for resume
MAX_FOLDER_DEPTH = 3           # Master -> Parent -> Child (taxonomy design)

FURNITURE_FOLDER_NAME = "Drive Janitor"
LOG_FILE_NAME = "execution-log.jsonl"
PROPOSALS_FILE_NAME = "proposals.md"
TAXONOMY_FILE_NAME = "taxonomy.json"
STATE_FILE_NAME = "state.json"
SEATS_FILE_NAME = "seats-manifest.json"
MAP_FILE_NAME = "target-map.json"
PROPOSALS_DIR_NAME = "proposals"

CONVENTION_PATTERNS = ["organization_log", "organization log", "org_log", "org-log"]

# v3 fields for the census list call — mirrors the v2 field set of the
# baseline sweep (id, name, mimeType, size, md5Checksum, parents,
# createdTime, modifiedTime) plus ownership/sharing signals the janitor
# classifier needs. Content is never read.
CENSUS_FIELDS = (
    "nextPageToken,"
    "files(id,name,mimeType,size,md5Checksum,modifiedTime,createdTime,"
    "parents,trashed,shared,owners,starred)"
)
LIST_PAGE_SIZE = 1000

# ------------------------------------------------------------------ hold list
# YOUR hold list, from config — ships generic/empty. Never flagged, never
# routed, never moved. Enforced by pinned IDs at setup + the per-action
# ancestry guard, fail-closed.
#   JANITOR_PROTECTED_FOLDER_NAMES  comma-separated folder names (any parentage)
#   JANITOR_PINNED_FOLDER_IDS       comma-separated Drive folder IDs
#   JANITOR_SKETCHPAD_SEGMENT       path segment treated as a scratch area
#   JANITOR_RAW_ARCHIVE_NAME        folder name held at creation
PROTECTED_FOLDER_NAMES = {
    n.strip().lower()
    for n in os.environ.get(
        "JANITOR_PROTECTED_FOLDER_NAMES", "protected,do not touch").split(",")
    if n.strip()
}
PINNED_PROTECTED_IDS = [
    i.strip() for i in os.environ.get("JANITOR_PINNED_FOLDER_IDS", "").split(",")
    if i.strip()
]
COLAB_SKETCHPAD_SEGMENT = os.environ.get("JANITOR_SKETCHPAD_SEGMENT", "Sketchpad")
RAW_ARCHIVE_NAME = os.environ.get("JANITOR_RAW_ARCHIVE_NAME", "Raw Archive")

# Optional "front door" seat folders (shared drop folders whose README
# currency the census checks). Ships empty; set JANITOR_FRONT_DOOR_SEATS
# to a JSON list of {"seat","folderName","readmeTitle","readmeMd5"}.
FRONT_DOOR_SEATS = json.loads(os.environ.get("JANITOR_FRONT_DOOR_SEATS", "[]"))
FRONT_DOOR_CARD = {"title": os.environ.get("JANITOR_FRONT_DOOR_CARD", "Front Door — Card.md"),
                   "md5": os.environ.get("JANITOR_FRONT_DOOR_CARD_MD5", "")}

DRIVE_SCOPES_JANITOR = ["https://www.googleapis.com/auth/drive"]
DRIVE_SCOPES_CENSUS = ["https://www.googleapis.com/auth/drive.metadata.readonly"]
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.send"]

# The list query that mirrors the baseline sweep's semantics exactly:
# every non-trashed item in the default files.list corpus.
Q_NOT_TRASHED = "trashed = false"

CHICAGO = os.environ.get("JANITOR_TIMEZONE", "UTC")  # display timezone


# ------------------------------------------------------------------ helpers

def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def chicago_date_str(when: datetime | None = None) -> str:
    """YYYY-MM-DD in JANITOR_TIMEZONE (stdlib zoneinfo; no extra dep)."""
    from zoneinfo import ZoneInfo
    when = when or datetime.now(timezone.utc)
    return when.astimezone(ZoneInfo(CHICAGO)).strftime("%Y-%m-%d")


def chicago_now_iso() -> str:
    from zoneinfo import ZoneInfo
    return datetime.now(timezone.utc).astimezone(ZoneInfo(CHICAGO)).strftime("%Y-%m-%dT%H:%M")


def md5_hex(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def log_line(action: str, file: dict | None, detail: str | None = None) -> str:
    """One execution-log.jsonl row — same shape as the Apps Script logLine_."""
    return json.dumps({
        "ts": utcnow_iso(),
        "action": action,
        "file": file.get("name") if file else None,
        "fileId": file.get("id") if file else None,
        "detail": detail,
    })


# ------------------------------------------------------------------ auth
# Lazy imports: the census/janitor/digest core takes a service object, so
# unit tests run with a fake client and no google libraries installed.

def load_credentials(scopes, credentials_arg: str | None = None):
    """Resolve credentials from --credentials, DRIVE_CREDENTIALS, or a token file.

    DRIVE_CREDENTIALS holds either a path to a JSON credentials file or the
    JSON itself (service-account key, or an OAuth authorized-user token).
    Returns google.auth credentials. Raises a clear error when nothing is
    configured — credentials are never hardcoded and never invented here.
    """
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account
    from google.oauth2.credentials import Credentials as UserCredentials

    raw = credentials_arg or os.environ.get("DRIVE_CREDENTIALS")
    if not raw:
        token_path = os.environ.get("DRIVE_TOKEN_FILE", "token.json")
        if os.path.exists(token_path):
            raw = token_path
        else:
            raise RuntimeError(
                "No credentials: set DRIVE_CREDENTIALS (path to a service-account "
                "JSON or OAuth token JSON, or the JSON itself) or pass --credentials. "
                "See README.md."
            )
    if os.path.exists(raw):
        with open(raw, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    else:
        data = json.loads(raw)
    if data.get("type") == "service_account":
        return service_account.Credentials.from_service_account_info(data, scopes=scopes)
    if "refresh_token" in data or data.get("type") == "authorized_user":
        creds = UserCredentials.from_authorized_user_info(data, scopes=scopes)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        return creds
    raise RuntimeError(
        "Unrecognised credentials JSON: expected a service_account key or an "
        "authorized_user (OAuth) token."
    )


def build_drive_service(scopes, credentials_arg: str | None = None):
    from googleapiclient.discovery import build
    return build("drive", "v3", credentials=load_credentials(scopes, credentials_arg))


def build_gmail_service(credentials_arg: str | None = None):
    from googleapiclient.discovery import build
    return build("gmail", "v1", credentials=load_credentials(GMAIL_SCOPES, credentials_arg))


def _media_upload(content: str):
    """Build a media-upload body for a text write. Uses the real
    MediaIoBaseUpload when googleapiclient is installed; falls back to a
    shim exposing the same getbytes()/stream() surface so unit tests can
    run against a fake client with no google libraries installed."""
    data = content.encode("utf-8")
    try:
        from googleapiclient.http import MediaIoBaseUpload
        return MediaIoBaseUpload(io.BytesIO(data), mimetype="text/plain",
                                 resumable=False)
    except ImportError:
        return _BytesUpload(data)


class _BytesUpload:
    def __init__(self, data: bytes):
        self._data = data

    def getbytes(self) -> bytes:
        return self._data

    def stream(self):
        return io.BytesIO(self._data)


# ------------------------------------------------------------------ Drive client
# Thin wrapper over the v3 service. Every method takes/returns plain dicts
# shaped like v3 file resources, so fakes can stand in for tests.

class DriveClient:
    """Minimal v3 surface the janitor needs. Paged listing is a generator:
    callers stream pages and never hold the whole Drive in memory."""

    def __init__(self, service):
        self.service = service

    # -- listing ------------------------------------------------------
    def list_page(self, query: str, page_token: str | None = None,
                  fields: str = CENSUS_FIELDS, page_size: int = LIST_PAGE_SIZE) -> dict:
        req = self.service.files().list(
            q=query, pageSize=page_size, fields=fields, pageToken=page_token)
        return req.execute()

    def iter_pages(self, query: str, fields: str = CENSUS_FIELDS):
        """Yield (files, next_page_token) per page until exhausted."""
        token = None
        while True:
            resp = self.list_page(query, page_token=token, fields=fields)
            yield resp.get("files", []), resp.get("nextPageToken")
            token = resp.get("nextPageToken")
            if not token:
                break

    def iter_files(self, query: str, fields: str = CENSUS_FIELDS):
        for files, _ in self.iter_pages(query, fields):
            yield from files

    def list_children(self, parent_id: str) -> list:
        query = "'%s' in parents and trashed = false" % parent_id
        out = []
        for files, _ in self.iter_pages(query):
            out.extend(files)
        return out

    # -- single files ---------------------------------------------------
    def get_file(self, file_id: str, fields: str = CENSUS_FIELDS) -> dict:
        return self.service.files().get(fileId=file_id, fields=fields).execute()

    def get_about_user_email(self) -> str:
        about = self.service.about().get(fields="user").execute()
        return about.get("user", {}).get("emailAddress", "")

    def move_file(self, file_id: str, dest_folder_id: str, current_parent_ids: list) -> bool:
        """v3 move: addParents + removeParents. Verified by re-reading parents."""
        self.service.files().update(
            fileId=file_id,
            addParents=dest_folder_id,
            removeParents=",".join(current_parent_ids),
            fields="id,parents",
        ).execute()
        after = self.get_file(file_id, fields="id,parents")
        return any(p == dest_folder_id for p in after.get("parents", []))

    def create_folder(self, name: str, parent_id: str | None = None) -> dict:
        body = {"name": name, "mimeType": FOLDER_MIME}
        if parent_id:
            body["parents"] = [parent_id]
        return self.service.files().create(body=body, fields="id,name,mimeType,parents").execute()

    def create_file(self, name: str, parent_id: str, content: str,
                    mime_type: str = "text/plain") -> dict:
        media = _media_upload(content)
        body = {"name": name, "parents": [parent_id]}
        return self.service.files().create(body=body, media_body=media,
                                           fields="id,name,mimeType,parents").execute()

    def read_text(self, file_id: str) -> str:
        data = self.service.files().get_media(fileId=file_id).execute()
        if isinstance(data, bytes):
            return data.decode("utf-8")
        return str(data)

    def write_text(self, file_id: str, content: str) -> dict:
        media = _media_upload(content)
        return self.service.files().update(fileId=file_id, media_body=media,
                                           fields="id").execute()

    def find_by_name(self, name: str, mime_type: str | None = None) -> list:
        query = "name = '%s' and trashed = false" % name.replace("'", "\\'")
        if mime_type:
            query += " and mimeType = '%s'" % mime_type
        out = []
        for files, _ in self.iter_pages(query):
            out.extend(files)
        return out

# ------------------------------------------------------------------ furniture store
# The "Drive Janitor" folder in Drive is the record (log · proposals ·
# taxonomy · state · seats-manifest · target-map); the local state dir is
# its mirror for Colab / GitHub runs. Every save writes local first, then
# Drive when a client is attached, so a Drive outage never loses the run.

class FurnitureStore:
    def __init__(self, state_dir: str, client: DriveClient | None = None,
                 furniture_folder_id: str | None = None):
        self.state_dir = state_dir
        self.client = client
        self.furniture_folder_id = furniture_folder_id
        self.file_ids: dict[str, str] = {}   # furniture file name -> Drive file id
        os.makedirs(state_dir, exist_ok=True)

    # -- local mirror ---------------------------------------------------
    def _local(self, name: str) -> str:
        return os.path.join(self.state_dir, name)

    def load_state(self) -> dict:
        path = self._local(STATE_FILE_NAME)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        return {}

    def save_state(self, state: dict) -> None:
        path = self._local(STATE_FILE_NAME)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
        if self.client and self.file_ids.get(STATE_FILE_NAME):
            self.client.write_text(self.file_ids[STATE_FILE_NAME],
                                   json.dumps(state, indent=2, sort_keys=True))

    def append_local(self, name: str, lines: list[str]) -> None:
        with open(self._local(name), "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    def read_local(self, name: str, default: str = "") -> str:
        path = self._local(name)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                return fh.read()
        return default

    # -- Drive furniture --------------------------------------------------
    def ensure_furniture(self) -> str:
        """Find or create the furniture folder + files (setup act, under
        the owner's consent — the furniture is the script's own, not an
        organizing act on his files; I&A distinction, 2026-12-05)."""
        if not self.client:
            return ""
        found = self.client.find_by_name(FURNITURE_FOLDER_NAME, FOLDER_MIME)
        root = [f for f in found if "root" in (f.get("parents") or [])]
        folder = root[0] if root else (
            found[0] if found else self.client.create_folder(FURNITURE_FOLDER_NAME))
        self.furniture_folder_id = folder["id"]
        seeds = {
            LOG_FILE_NAME: "",
            PROPOSALS_FILE_NAME: "# Drive Janitor — Proposals (numbered; PENDING until the owner taps)\n",
            TAXONOMY_FILE_NAME: json.dumps({"_note": "Destination rules.", "rules": []}, indent=2),
            STATE_FILE_NAME: "{}",
            SEATS_FILE_NAME: json.dumps({"version": 1, "seats": [], "card": None}, indent=2),
            MAP_FILE_NAME: json.dumps({"state": "DRAFT", "approved": False,
                                       "homes": [], "protectedZoneIds": []}, indent=2),
        }
        children = {c["name"]: c for c in self.client.list_children(folder["id"])}
        for name, seed in seeds.items():
            if name in children:
                self.file_ids[name] = children[name]["id"]
            else:
                created = self.client.create_file(name, folder["id"], seed)
                self.file_ids[name] = created["id"]
        prop_dirs = [c for c in self.client.list_children(folder["id"])
                     if c.get("mimeType") == FOLDER_MIME and c["name"] == PROPOSALS_DIR_NAME]
        if prop_dirs:
            self.file_ids[PROPOSALS_DIR_NAME] = prop_dirs[0]["id"]
        else:
            created = self.client.create_folder(PROPOSALS_DIR_NAME, folder["id"])
            self.file_ids[PROPOSALS_DIR_NAME] = created["id"]
        return folder["id"]

    def append_log(self, lines: list[str]) -> None:
        """Per-batch flush: local append + Drive append (read tail, append,
        write back — scale is tens of lines/week, as in the Apps Script)."""
        self.append_local(LOG_FILE_NAME, lines)
        if self.client and self.file_ids.get(LOG_FILE_NAME):
            current = self.client.read_text(self.file_ids[LOG_FILE_NAME])
            self.client.write_text(self.file_ids[LOG_FILE_NAME],
                                   current + "\n".join(lines) + "\n")

    def append_proposals(self, proposals: list[dict]) -> list[dict]:
        """Append numbered PENDING rows to proposals.md; return them numbered."""
        current = self.read_local(PROPOSALS_FILE_NAME,
                                  "# Drive Janitor — Proposals (numbered; PENDING until the owner taps)\n")
        nums = [int(n) for n in re.findall(r"^## P-(\d+)", current, flags=re.M)]
        nxt = (max(nums) + 1) if nums else 1
        numbered, block = [], ""
        for p in proposals:
            n = nxt
            nxt += 1
            block += ("\n## P-%d · %s · PENDING\n- file: %s [%s]\n- reason: %s\n"
                      % (n, p["cls"], p["file"].get("name"), p["file"].get("id"), p["reason"]))
            numbered.append({"num": n, "cls": p["cls"],
                             "name": p["file"].get("name"), "reason": p["reason"]})
        self.append_local(PROPOSALS_FILE_NAME, [block.strip("\n")])
        if self.client and self.file_ids.get(PROPOSALS_FILE_NAME):
            drive_current = self.client.read_text(self.file_ids[PROPOSALS_FILE_NAME])
            self.client.write_text(self.file_ids[PROPOSALS_FILE_NAME], drive_current + block)
        if self.client and self.file_ids.get(PROPOSALS_DIR_NAME):
            for p in numbered:
                title = ("P-%d · %s · %s" % (p["num"], p["cls"], p["name"])).replace(
                    "\n", " ")[:140]
                self.client.create_file(title, self.file_ids[PROPOSALS_DIR_NAME], p["reason"] + "\n")
        return numbered

    def write_state_file(self, state: dict) -> None:
        self.save_state(state)

    def read_furniture_json(self, name: str, default: dict) -> dict:
        """Read a furniture JSON (taxonomy / seats / map): Drive first when
        attached, else the local mirror / shipped config seed."""
        if self.client and self.file_ids.get(name):
            try:
                return json.loads(self.client.read_text(self.file_ids[name]))
            except (ValueError, RuntimeError):
                pass
        path = self._local(name)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        return default


# ------------------------------------------------------------------ census
# Project One, ported. Streams pages; aggregates incrementally; checkpoints
# to state.json after EVERY page (pageToken + compact index), so an
# interrupted census resumes instead of restarting. The compact index
# holds metadata tuples only — never file content, never full resources.

def _new_census_accumulator() -> dict:
    return {
        "total": 0, "n_pre": 0, "n_new": 0, "bytes": 0,
        "mime_counts": {}, "md5_groups": {}, "prob_groups": {},
        "orphans_no_parent": [], "index": {},
    }


def _accumulate_page(acc: dict, files: list) -> None:
    for it in files:
        fid = it["id"]
        acc["total"] += 1
        created = it.get("createdTime") or ""
        if created and created <= BASELINE_INSTANT:
            acc["n_pre"] += 1
        else:
            acc["n_new"] += 1
        acc["mime_counts"][it.get("mimeType", "")] = \
            acc["mime_counts"].get(it.get("mimeType", ""), 0) + 1
        if it.get("size"):
            acc["bytes"] += int(it["size"])
        # Compact index entry: parents + the fields analysis needs.
        acc["index"][fid] = {
            "name": it.get("name", ""),
            "mime": it.get("mimeType", ""),
            "size": int(it.get("size") or 0),
            "md5": it.get("md5Checksum"),
            "parents": list(it.get("parents") or []),
            "created": created,
        }
        if it.get("mimeType") == FOLDER_MIME:
            continue
        if it.get("md5Checksum"):
            acc["md5_groups"].setdefault(it["md5Checksum"], []).append(fid)
        else:
            key = "%s|%s|%s" % (it.get("name", ""), it.get("size") or "",
                                it.get("mimeType", ""))
            acc["prob_groups"].setdefault(key, []).append(fid)
        if not it.get("parents"):
            acc["orphans_no_parent"].append(fid)


def _ancestors_from_index(fid: str, index: dict) -> set:
    """Ancestor folder-id set from the census index. Cycle-safe."""
    out, queue, seen = set(), list(index.get(fid, {}).get("parents", [])), set()
    while queue:
        pid = queue.pop()
        if pid in seen:
            continue
        seen.add(pid)
        out.add(pid)
        parent = index.get(pid)
        if parent:
            queue.extend(parent.get("parents", []))
    return out


def _folder_depth(fid: str, index: dict) -> int:
    """Depth from root: a top-level folder is depth 1. Cap is 3."""
    depth, cur, seen = 0, fid, set()
    while cur and cur not in seen:
        seen.add(cur)
        parents = index.get(cur, {}).get("parents", [])
        if not parents:
            break
        cur = parents[0]
        depth += 1
        if depth > MAX_FOLDER_DEPTH + 2:  # bound the walk; findings only
            break
    return depth


def analyze_census(acc: dict, map_state: dict | None = None) -> dict:
    """Finalize streamed aggregates into the census result (same figures
    as Script One's analyze_: totals, gate, duplicates, orphans,
    protected-tree counts, front door, flags, depth findings)."""
    index = acc["index"]
    map_state = map_state or {"state": "NOT-LANDED", "structureIds": [],
                              "protectedZoneIds": []}
    folders = {fid: e for fid, e in index.items() if e["mime"] == FOLDER_MIME}
    protected_roots = {fid: e["name"] for fid, e in folders.items()
                       if e["name"].lower() in PROTECTED_FOLDER_NAMES}
    prot_counts = {fid: 0 for fid in protected_roots}
    for fid in index:
        anc = _ancestors_from_index(fid, index)
        for pid in protected_roots:
            if pid in anc:
                prot_counts[pid] += 1
    dup_groups = {k: v for k, v in acc["md5_groups"].items() if len(v) >= 2}
    prob_groups = {k: v for k, v in acc["prob_groups"].items() if len(v) >= 2}
    dup_files = sum(len(v) for v in dup_groups.values())
    dup_bytes = 0
    for v in dup_groups.values():
        sizes = [index[fid]["size"] for fid in v]
        dup_bytes += sum(sizes) - max(sizes)  # all but one copy
    orphans_dangling = []
    for fid, e in index.items():
        # v3: parents == ["root"] is a normal root file; only a non-root
        # parent that resolves to nothing in the census is dangling.
        real_parents = [p for p in e["parents"] if p != "root"]
        if real_parents and not any(p in index for p in real_parents):
            orphans_dangling.append(fid)
    gate_pass = (acc["n_pre"] >= PRE_FLOOR and
                 FOLDER_LOW <= len(folders) <= FOLDER_HIGH)
    front_door = _front_door(index)
    flags = _flags(index, protected_roots, front_door, map_state)
    deep_folders = {fid: _folder_depth(fid, index) for fid in folders
                    if _folder_depth(fid, index) > MAX_FOLDER_DEPTH}
    return {
        "date_str": chicago_date_str(),
        "total": acc["total"], "n_pre": acc["n_pre"], "n_new": acc["n_new"],
        "folder_count": len(folders), "bytes": acc["bytes"],
        "mime_counts": acc["mime_counts"],
        "dup_groups": dup_groups, "dup_files": dup_files, "dup_bytes": dup_bytes,
        "prob_groups": prob_groups, "prob_files": sum(len(v) for v in prob_groups.values()),
        "orphans_no_parent": acc["orphans_no_parent"],
        "orphans_dangling": orphans_dangling,
        "protected_roots": protected_roots, "prot_counts": prot_counts,
        "gate_pass": gate_pass,
        "front_door": front_door, "flags": flags,
        "deep_folders": deep_folders,
    }


def _front_door(index: dict) -> dict:
    """Optional front-door check: per seat — folder present at root, drops, README
    currency by md5Checksum vs the manifest hash. Metadata only."""
    by_parent: dict[str, list] = {}
    for fid, e in index.items():
        for p in e["parents"]:
            by_parent.setdefault(p, []).append(fid)
    seats, drift, seat_folder_ids = [], [], {}
    for seat in FRONT_DOOR_SEATS:
        named = [fid for fid, e in index.items()
                 if e["mime"] == FOLDER_MIME and e["name"] == seat["folderName"]]
        # v3: a root folder's parents list is ["root"] (v2: isRoot).
        root_ones = [fid for fid in named if index[fid]["parents"] == ["root"]]
        entry = {"seat": seat["seat"], "folder_name": seat["folderName"],
                 "present": bool(root_ones), "drops": [],
                 "readme_state": "NO FOLDER", "readme_title": seat["readmeTitle"]}
        if named and not root_ones:
            drift.append("seat folder exists away from root (not the seat of record): "
                         + seat["folderName"])
        if len(root_ones) > 1:
            drift.append("duplicate seat folders at root: %s x%d"
                         % (seat["folderName"], len(root_ones)))
        if root_ones:
            folder_id = root_ones[0]
            seat_folder_ids[folder_id] = True
            readme = None
            for child in by_parent.get(folder_id, []):
                ce = index[child]
                if ce["mime"] != FOLDER_MIME and ce["name"] == seat["readmeTitle"]:
                    readme = child
                else:
                    entry["drops"].append(child)
            if readme is None:
                entry["readme_state"] = "MISSING"
                drift.append("README missing: " + seat["folderName"])
            elif not index[readme]["md5"]:
                entry["readme_state"] = "UNVERIFIABLE (no hash)"
            elif index[readme]["md5"] == seat["readmeMd5"]:
                entry["readme_state"] = "CURRENT"
            else:
                entry["readme_state"] = "STALE"
                drift.append("README stale: " + seat["folderName"])
        else:
            drift.append("seat folder missing: " + seat["folderName"])
        seats.append(entry)
    for fid, e in index.items():
        if (e["mime"] == FOLDER_MIME and e["parents"] == ["root"]
                and e["name"].startswith("Front Door — ")
                and e["name"] not in {s["folderName"] for s in FRONT_DOOR_SEATS}):
            drift.append("unexpected front-door folder at root: " + e["name"])
    card_item = None
    for fid, e in index.items():
        if (e["mime"] != FOLDER_MIME and e["name"] == FRONT_DOOR_CARD["title"]
                and e["parents"] == ["root"]):
            card_item = fid
    card = {"title": FRONT_DOOR_CARD["title"], "present": card_item is not None,
            "state": "MISSING"}
    if card_item is not None:
        md5 = index[card_item]["md5"]
        card["state"] = ("UNVERIFIABLE (no hash)" if not md5 else
                         "CURRENT" if md5 == FRONT_DOOR_CARD["md5"] else "STALE")
        if card["state"] == "STALE":
            drift.append("shared card stale: " + FRONT_DOOR_CARD["title"])
    else:
        drift.append("shared card missing: " + FRONT_DOOR_CARD["title"])
    return {"seats": seats, "card": card, "drift": drift,
            "seat_folder_ids": seat_folder_ids}


def _flags(index: dict, protected_roots: dict, front_door: dict,
           map_state: dict) -> dict:
    """Amendment 2 orphan flags. Exemption precedes flagging: an item
    inside a protected tree or a map protected zone is never flagged."""
    furniture_id = None
    for fid, e in index.items():
        if (e["mime"] == FOLDER_MIME and e["name"] == FURNITURE_FOLDER_NAME
                and e["parents"] == ["root"]):
            furniture_id = fid
    structure = set(front_door["seat_folder_ids"])
    if furniture_id:
        structure.add(furniture_id)
    structure.update(map_state.get("structureIds", []))
    zones = set(map_state.get("protectedZoneIds", []))

    def exempt(fid: str) -> bool:
        if fid in protected_roots or fid in zones:
            return True
        anc = _ancestors_from_index(fid, index)
        return bool(anc & set(protected_roots)) or bool(anc & zones)

    root_loose, outside = [], []
    for fid, e in index.items():
        if e["mime"] == FOLDER_MIME or exempt(fid):
            continue
        if e["parents"] == ["root"]:  # loose at root (v3 parent id "root")
            if e["name"] == FRONT_DOOR_CARD["title"]:
                continue  # the card is structure
            root_loose.append(fid)
            continue
        if map_state.get("structureIds"):
            anc = _ancestors_from_index(fid, index)
            if not (anc & structure):
                outside.append(fid)
    return {
        "root_loose": root_loose,
        "outside": None if not map_state.get("structureIds") else outside,
        "map_state": map_state.get("state", "NOT-LANDED"),
        "furniture_id": furniture_id,
    }


def run_census(client: DriveClient, store: FurnitureStore,
               map_state: dict | None = None, resume: bool = True) -> dict:
    """Stream the census page by page, checkpointing after every page.
    Returns the finalized census result; also stores aggregates + the
    loose list in state.json for the digest (CENSUS_CURR / PREV shape
    mirrors Script One's properties)."""
    state = store.load_state()
    acc = _new_census_accumulator()
    start_token = None
    if resume:
        ckpt = state.get("census_checkpoint")
        if ckpt and ckpt.get("page_token"):
            acc = ckpt["accumulator"]
            start_token = ckpt["page_token"]
    page_no = 0
    token = start_token
    while True:
        resp = client.list_page(Q_NOT_TRASHED, page_token=token)
        files = resp.get("files", [])
        _accumulate_page(acc, files)
        page_no += 1
        token = resp.get("nextPageToken")
        # Checkpoint after EVERY page: token + running aggregates.
        state["census_checkpoint"] = {"page_token": token, "page": page_no,
                                      "accumulator": acc,
                                      "ts": utcnow_iso()}
        store.save_state(state)
        if not token:
            break
    result = analyze_census(acc, map_state)
    aggregates = {
        "ts": utcnow_iso(), "total": result["total"],
        "folder_count": result["folder_count"], "bytes": result["bytes"],
        "dup_groups": len(result["dup_groups"]), "dup_files": result["dup_files"],
        "prob_groups": len(result["prob_groups"]),
        "orphans_no_parent": len(result["orphans_no_parent"]),
        "orphans_dangling": len(result["orphans_dangling"]),
        "gate_pass": result["gate_pass"],
        "seats_present": sum(1 for s in result["front_door"]["seats"] if s["present"]),
        "front_door_drift": len(result["front_door"]["drift"]),
        "root_loose_count": len(result["flags"]["root_loose"]),
        "outside_count": (None if result["flags"]["outside"] is None
                          else len(result["flags"]["outside"])),
        "deep_folder_count": len(result["deep_folders"]),
    }
    state["census_prev"] = state.get("census_curr")
    state["census_curr"] = aggregates
    state["census_curr_loose"] = [
        {"id": fid, "title": acc["index"][fid]["name"]}
        for fid in result["flags"]["root_loose"][:80]
    ]
    state.pop("census_checkpoint", None)
    state.pop("census_error", None)
    store.save_state(state)
    # Local census report artifact (the digest + the desk read this).
    with open(os.path.join(store.state_dir, "census-latest.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"aggregates": aggregates,
                   "dup_groups": {k: v for k, v in result["dup_groups"].items()},
                   "prob_groups": {k: v for k, v in result["prob_groups"].items()},
                   "orphans_no_parent": result["orphans_no_parent"],
                   "orphans_dangling": result["orphans_dangling"],
                   "deep_folders": result["deep_folders"]},
                  fh, indent=2, sort_keys=True)
    return result


def render_census_report(result: dict) -> str:
    """The Script One report body (renderReport_), same sections."""
    lines = []
    lines.append("DRIVE CENSUS — %s (metadata only; nothing opened, nothing written)"
                 % result["date_str"])
    lines.append("")
    lines.append("TOTALS")
    lines.append("  Live items (trashed = false): %d" % result["total"])
    lines.append("  Folders: %d   Bytes (metadata): %d"
                 % (result["folder_count"], result["bytes"]))
    lines.append("  Existed at baseline instant: %d   Created after: %d"
                 % (result["n_pre"], result["n_new"]))
    lines.append("")
    lines.append("TEST GATE vs CONFIGURED BASELINE (%s items incl. %s folders)" % (BASELINE_TOTAL, BASELINE_FOLDERS) + "")
    lines.append("  N_pre >= %d: %d -> %s"
                 % (PRE_FLOOR, result["n_pre"],
                    "OK" if result["n_pre"] >= PRE_FLOOR else "MISS"))
    lines.append("  Folders in [%d, %d]: %d -> %s"
                 % (FOLDER_LOW, FOLDER_HIGH, result["folder_count"],
                    "OK" if FOLDER_LOW <= result["folder_count"] <= FOLDER_HIGH else "MISS"))
    lines.append("  Delta account: N_total - baseline = %d  |  N_new - (baseline - N_pre) = %d"
                 % (result["total"] - BASELINE_TOTAL,
                    result["n_new"] - (BASELINE_TOTAL - result["n_pre"])))
    lines.append("  GATE: %s" % ("PASSED" if result["gate_pass"]
                                 else "NOT PASSED — write mode stays locked"))
    lines.append("")
    lines.append("DUPLICATES (md5Checksum groups): %d groups, %d files, %d bytes in extra copies"
                 % (len(result["dup_groups"]), result["dup_files"], result["dup_bytes"]))
    lines.append("PROBABLE DUPLICATES (no hash; title+size+type): %d groups, %d files"
                 % (len(result["prob_groups"]), result["prob_files"]))
    lines.append("")
    lines.append("ORPHANS")
    lines.append("  No parent: %d" % len(result["orphans_no_parent"]))
    lines.append("  Dangling parent (parent not in census): %d"
                 % len(result["orphans_dangling"]))
    lines.append("")
    lines.append("PROTECTED TREES (counted only; never touched)")
    for pid, name in result["protected_roots"].items():
        lines.append("  %s: %d items" % (name, result["prot_counts"][pid]))
    lines.append("")
    lines.append("FOLDER DEPTH (cap 3 — Master -> Parent -> Child)")
    lines.append("  Folders deeper than 3: %d (findings, never restructured)"
                 % len(result["deep_folders"]))
    lines.append("")
    lines.append("FRONT DOOR (canonical structure: the seats manifest)")
    for s in result["front_door"]["seats"]:
        lines.append("  %s: %s · README %s · drops %d"
                     % (s["folder_name"], "PRESENT" if s["present"] else "ABSENT",
                        s["readme_state"], len(s["drops"])))
    lines.append("  %s: %s" % (result["front_door"]["card"]["title"],
                               result["front_door"]["card"]["state"]
                               if result["front_door"]["card"]["present"] else "MISSING"))
    lines.append("  DRIFT: %s" % ("none" if not result["front_door"]["drift"]
                                  else "; ".join(result["front_door"]["drift"])))
    lines.append("")
    lines.append("FLAGS — NO ORPHANS (Amendment 2)")
    lines.append("  Loose at root: %d" % len(result["flags"]["root_loose"]))
    if result["flags"]["outside"] is None:
        lines.append("  Outside the target-map structure: NOT COMPUTED — map state %s "
                     "(structure not landed)" % result["flags"]["map_state"])
    else:
        lines.append("  Outside the target-map structure (map state %s): %d"
                     % (result["flags"]["map_state"], len(result["flags"]["outside"])))
    lines.append("  Exempt, never flagged, contents not listed: protected trees · "
                 "the map's protected zones.")
    lines.append("")
    lines.append("BY TYPE")
    for mime in sorted(result["mime_counts"]):
        lines.append("  %s: %d" % (mime, result["mime_counts"][mime]))
    return "\n".join(lines)

# ------------------------------------------------------------------ janitor
# Project Two, ported. Classification is the Nov 6 predicate, as amended
# (Amendments 1 + 2, desk decisions F1/F2/F3), in the Apps Script order:
# protection first, furniture, front-door structure, propose-only
# classes, then the taxonomy match that alone can make a move "obvious"
# — and even that degrades to MAP-PENDING while MAP_APPROVED is false.

class JanitorConfig:
    def __init__(self, store: FurnitureStore, client: DriveClient | None = None):
        state = store.load_state()
        self.dry_run = state.get("dry_run", True)
        self.watermark = state.get("watermark")
        self.protected_ids = list(state.get("protected_ids", []))
        self.protected_names = dict(state.get("protected_names", {}))
        taxonomy = store.read_furniture_json(TAXONOMY_FILE_NAME, {"rules": []})
        self.taxonomy = taxonomy.get("rules", [])
        self.staging_ids = {r["sourceFolderId"] for r in self.taxonomy
                            if r.get("staging") and r.get("sourceFolderId")}
        seats_doc = store.read_furniture_json(SEATS_FILE_NAME, {"seats": [], "card": None})
        self.seats = seats_doc.get("seats", [])
        self.card = seats_doc.get("card")
        self.seat_folder_names = {s["folderName"] for s in self.seats if s.get("folderName")}
        map_doc = store.read_furniture_json(MAP_FILE_NAME,
                                            {"state": "DRAFT", "approved": False,
                                             "protectedZoneIds": []})
        self.map_approved = map_doc.get("approved") is True
        self.map_state = map_doc.get("state", "DRAFT")
        self.map_protected_ids = list(map_doc.get("protectedZoneIds", []))
        self.store = store
        self.client = client
        self._dest_children_cache: dict[str, set] = {}
        self._ancestry_cache: dict[str, set | None] = {}

    # -- guards ---------------------------------------------------------
    def ancestors(self, file: dict) -> set | None:
        """Ancestor folder-id set via parents. None when unresolvable
        (fail-closed: an unresolvable ancestry is a proposal, never a move)."""
        fid = file["id"]
        if fid in self._ancestry_cache:
            return self._ancestry_cache[fid]
        out, queue, seen = set(), list(file.get("parents") or []), set()
        try:
            while queue:
                pid = queue.pop()
                if pid in seen or pid == "root":
                    continue
                seen.add(pid)
                out.add(pid)
                if self.client:
                    parent = self.client.get_file(pid, fields="id,parents")
                    queue.extend(parent.get("parents") or [])
        except Exception:
            self._ancestry_cache[fid] = None
            return None
        self._ancestry_cache[fid] = out
        return out

    def folder_depth(self, folder_id: str) -> int:
        depth, cur, seen = 0, folder_id, set()
        while cur and cur != "root" and cur not in seen:
            seen.add(cur)
            depth += 1
            if depth > MAX_FOLDER_DEPTH + 2:
                break
            if not self.client:
                break
            try:
                parent = self.client.get_file(cur, fields="id,parents")
            except Exception:
                return MAX_FOLDER_DEPTH + 1  # unresolvable: fail-closed
            parents = parent.get("parents") or []
            cur = parents[0] if parents else "root"
        return depth

    def destination_children_names(self, folder_id: str) -> set:
        """Names already living in a destination folder — a same-named
        sibling there turns a move into a DUPLICATE proposal (hold list:
        a root file's same-named sibling in its destination)."""
        if folder_id not in self._dest_children_cache:
            if not self.client:
                self._dest_children_cache[folder_id] = set()
            else:
                self._dest_children_cache[folder_id] = {
                    c.get("name") for c in self.client.list_children(folder_id)}
        return self._dest_children_cache[folder_id]

    def folder_has_convention_log(self, folder_id: str) -> bool:
        """A folder carrying its own organization log makes moves out of
        it propose-only. Unreadable folder -> treated as held (fail-closed)."""
        if not self.client:
            return False
        try:
            for child in self.client.list_children(folder_id):
                name = (child.get("name") or "").lower()
                if any(p in name for p in CONVENTION_PATTERNS):
                    return True
        except Exception:
            return True
        return False


def _rule_matches(rule: dict, file: dict) -> bool:
    match = rule.get("match") or {}
    name = file.get("name", "")
    contains = match.get("nameContains") or []
    if contains and not any(str(s).lower() in name.lower() for s in contains):
        return False
    regex = match.get("nameRegex")
    if regex:
        try:
            if not re.search(regex, name):
                return False
        except re.error:
            return False
    mime_types = match.get("mimeTypes") or []
    if mime_types and file.get("mimeType") not in mime_types:
        return False
    return True


def classify(file: dict, cfg: JanitorConfig, dup_ids: set,
             owner_email: str) -> dict:
    """The Nov 6 predicate. Returns {action: AUTO_MOVE|PROPOSE|SKIP, ...}.
    Order matters — protection first, taxonomy last."""
    anc = cfg.ancestors(file)
    if anc is None:
        return {"action": "PROPOSE", "class": "UNRESOLVED",
                "reason": "ancestry could not be resolved (fail-closed)"}
    if file["id"] in cfg.protected_ids or anc & set(cfg.protected_ids):
        return {"action": "SKIP", "class": "SKIP-PROTECTED",
                "reason": "inside a protected tree"}
    if file["id"] in cfg.map_protected_ids or anc & set(cfg.map_protected_ids):
        return {"action": "SKIP", "class": "SKIP-PROTECTED",
                "reason": "inside a target-map protected zone"}
    if file["id"] == cfg.store.furniture_folder_id:
        return {"action": "SKIP", "class": "SKIP-FURNITURE",
                "reason": "the script's own folder"}
    parents = file.get("parents") or []
    first_parent = parents[0] if parents else None
    at_root = first_parent == "root"
    # Front-door structure (Amendment 1, F2 cure): seat folders at root,
    # the shared card at root, and anything inside a seat folder are
    # structure, never move candidates.
    if (file.get("mimeType") == FOLDER_MIME
            and file.get("name") in cfg.seat_folder_names and at_root):
        return {"action": "SKIP", "class": "SKIP-FRONT-DOOR",
                "reason": "a front-door seat folder (Amendment 1 structure)"}
    if (file.get("mimeType") != FOLDER_MIME and cfg.card
            and file.get("name") == cfg.card.get("title") and at_root):
        return {"action": "SKIP", "class": "SKIP-FRONT-DOOR",
                "reason": "the front-door shared card (Amendment 1 structure)"}
    if first_parent and first_parent != "root" and cfg.client:
        try:
            parent = cfg.client.get_file(first_parent, fields="id,name,parents")
            if (parent.get("name") in cfg.seat_folder_names
                    and (parent.get("parents") or []) == ["root"]):
                return {"action": "SKIP", "class": "SKIP-FRONT-DOOR",
                        "reason": "inside a front-door seat folder (Amendment 1 structure)"}
        except Exception:
            return {"action": "PROPOSE", "class": "UNRESOLVED",
                    "reason": "parent folder could not be resolved (fail-closed)"}
    if file.get("mimeType") == FOLDER_MIME:
        # F3: folders are propose-only, never auto-moved.
        return {"action": "PROPOSE", "class": "FOLDER",
                "reason": "folder tree — propose-only (F3): a name match never auto-moves a tree"}
    owners = file.get("owners") or []
    owned_by_me = any(o.get("me") for o in owners) or any(
        o.get("emailAddress") == owner_email for o in owners)
    if not owned_by_me:
        return {"action": "PROPOSE", "class": "NOT-OWNED",
                "reason": "owned by someone else"}
    if file.get("shared"):
        return {"action": "PROPOSE", "class": "SHARED",
                "reason": "shared file (propose-only class)"}
    if file["id"] in dup_ids:
        return {"action": "PROPOSE", "class": "DUPLICATE",
                "reason": "same name+size as another candidate (propose which copy survives)"}
    if first_parent and first_parent != "root" and cfg.folder_has_convention_log(first_parent):
        return {"action": "PROPOSE", "class": "CONVENTION",
                "reason": "current folder carries its own organization log"}
    # Taxonomy: exactly one matching rule with a live, unprotected,
    # depth-legal destination that holds no same-named sibling.
    live_matches = []
    for rule in cfg.taxonomy:
        if not _rule_matches(rule, file):
            continue
        dest_id = rule.get("destinationFolderId")
        if not dest_id or not cfg.client:
            continue
        try:
            dest = cfg.client.get_file(dest_id, fields="id,name,parents")
        except Exception:
            continue
        dest_anc = cfg.ancestors(dest)
        if dest_anc is None:
            continue  # F1, fail-closed: unresolvable destination is not live
        dest_anc = set(dest_anc) | {dest_id}
        if dest_anc & set(cfg.protected_ids):
            continue
        if dest_anc & set(cfg.map_protected_ids):
            continue
        if cfg.folder_depth(dest_id) > MAX_FOLDER_DEPTH:
            continue  # depth cap 3: deeper destinations are not live matches
        if file.get("name") in cfg.destination_children_names(dest_id):
            return {"action": "PROPOSE", "class": "DUPLICATE",
                    "reason": "same-named file already in destination %s "
                              "(propose which copy survives)"
                              % (rule.get("destinationLabel") or dest_id)}
        live_matches.append({"rule": rule, "dest": dest})
    in_staging = first_parent in cfg.staging_ids
    if len(live_matches) == 1 and (at_root or in_staging):
        if not cfg.map_approved:
            # Amendment 2: before the map carries his markup, routing holds.
            return {"action": "PROPOSE", "class": "MAP-PENDING",
                    "reason": "taxonomy rule %s matches, but the target map is not "
                              "yet approved (MAP_APPROVED=false) — routing holds propose-only"
                              % live_matches[0]["rule"].get("ruleId")}
        return {"action": "AUTO_MOVE", "dest_folder": live_matches[0]["dest"],
                "dest_label": live_matches[0]["rule"].get("destinationLabel")
                              or live_matches[0]["dest"].get("name"),
                "reason": "taxonomy rule %s, exactly one match"
                          % live_matches[0]["rule"].get("ruleId")}
    if len(live_matches) > 1:
        return {"action": "PROPOSE", "class": "AMBIGUOUS",
                "reason": "%d taxonomy rules match" % len(live_matches)}
    if len(live_matches) == 1:
        return {"action": "PROPOSE", "class": "FILED",
                "reason": "already in a folder; taxonomy suggests %s (judgment call)"
                          % (live_matches[0]["rule"].get("destinationLabel") or "")}
    return {"action": "PROPOSE", "class": "NO-MATCH",
            "reason": "no taxonomy rule matches"}


def duplicate_ids(files: list) -> set:
    """Name+size duplicate keys across the work list (Script Two's
    duplicateKeys_): both members of a pair are flagged."""
    seen, dups = {}, set()
    for f in files:
        key = "%s|%s" % (f.get("name"), f.get("size") or "")
        if key in seen:
            dups.add(seen[key])
            dups.add(f["id"])
        else:
            seen[key] = f["id"]
    return dups


def upkeep_front_door(cfg: JanitorConfig, lines: list, proposals: list) -> None:
    """Amendment 1 folder upkeep. Per manifest seat: a missing seat
    folder is created at Drive root (auto act, logged) and its README
    lands in the same act from the manifest text of record. A README
    missing from a folder this act did not just create, or any README /
    card content that differs from the text of record, is a PROPOSAL —
    content changes are propose-only, always."""
    client = cfg.client
    if not client:
        return
    seats_doc = cfg.store.read_furniture_json(
        SEATS_FILE_NAME, {"seats": [], "card": None})
    for seat in seats_doc.get("seats", []):
        folder_name = seat.get("folderName")
        if not folder_name:
            continue
        if folder_name.lower() in PROTECTED_FOLDER_NAMES:
            lines.append(log_line("UPKEEP-REFUSED", None,
                                  "%s — the manifest names a protected tree; refused, printed"
                                  % folder_name))
            continue
        readme = seat.get("readme") or {}
        found = client.find_by_name(folder_name, FOLDER_MIME)
        root_folders = [f for f in found if (f.get("parents") or []) == ["root"]]
        if not root_folders:
            if cfg.dry_run:
                lines.append(log_line("WOULD-CREATE-SEAT", None,
                                      "%s at Drive root — seat ruled in (seats manifest)"
                                      % folder_name))
                lines.append(log_line("WOULD-CREATE-README", None,
                                      "%s/%s — initial README rides the seat-creation act"
                                      % (folder_name, readme.get("title", "README.md"))))
                continue
            folder = client.create_folder(folder_name)
            lines.append(log_line("CREATE-SEAT", folder,
                                  "seat ruled in (seats manifest); parent = Drive root"))
            created = client.create_file(readme.get("title", "README.md"), folder["id"],
                                         readme.get("text", ""))
            lines.append(log_line("CREATE-README", created,
                                  "initial README from the manifest text of record — "
                                  "rides the seat-creation act; md5 %s"
                                  % md5_hex(readme.get("text", ""))))
            continue
        folder = root_folders[0]
        children = {c.get("name"): c for c in client.list_children(folder["id"])}
        readme_file = children.get(readme.get("title", "README.md"))
        if readme_file is None:
            proposals.append({"file": {"name": "%s/%s" % (folder_name, readme.get("title")),
                                       "id": folder["id"]},
                              "cls": "README-MISSING",
                              "reason": "seat folder exists without its README — create it "
                                        "from the manifest text of record (propose-only: "
                                        "this folder was not created by the creation act)"})
            lines.append(log_line("PROPOSE", None, "README-MISSING — " + folder_name))
        elif readme_file.get("md5Checksum") != readme.get("md5"):
            proposals.append({"file": readme_file, "cls": "README-STALE",
                              "reason": "README content differs from the manifest text of "
                                        "record — content changes are propose-only"})
            lines.append(log_line("PROPOSE", readme_file, "README-STALE — " + folder_name))
        else:
            lines.append(log_line("UPKEEP-OK", readme_file,
                                  "%s — folder present, README current" % folder_name))
    card = seats_doc.get("card")
    if card and card.get("title"):
        found = client.find_by_name(card["title"])
        root_cards = [f for f in found if (f.get("parents") or []) == ["root"]]
        if not root_cards:
            if cfg.dry_run:
                lines.append(log_line("WOULD-CREATE-CARD", None,
                                      "%s at Drive root — initial creation rides the first "
                                      "upkeep act" % card["title"]))
            else:
                created = client.create_file(card["title"], "root", card.get("text", ""))
                lines.append(log_line("CREATE-CARD", created,
                                      "shared card, initial creation from the manifest text "
                                      "of record; md5 %s" % md5_hex(card.get("text", ""))))
        elif root_cards[0].get("md5Checksum") != card.get("md5"):
            proposals.append({"file": root_cards[0], "cls": "CARD-STALE",
                              "reason": "shared card content differs from the manifest text "
                                        "of record — content changes are propose-only"})
            lines.append(log_line("PROPOSE", root_cards[0],
                                  "CARD-STALE — " + card["title"]))
        else:
            lines.append(log_line("UPKEEP-OK", root_cards[0],
                                  "%s — present, current" % card["title"]))


def enumerate_candidates(cfg: JanitorConfig) -> list:
    """Work list: (a) loose at root; (b) delta since the watermark;
    (c) taxonomy staging folders. Protected subtrees are NOT pruned at
    enumeration here — the classify_ ancestry guard is the enforcement,
    exactly as Script Two's header states."""
    client, seen, out = cfg.client, {}, []

    def add(f):
        if f["id"] not in seen:
            seen[f["id"]] = True
            out.append(f)

    if not client:
        return out
    for f in client.iter_files("'root' in parents and trashed = false"):
        add(f)
    if cfg.watermark:
        query = "modifiedTime > '%s' and trashed = false" % cfg.watermark[:19]
        for f in client.iter_files(query):
            add(f)
    for rule in cfg.taxonomy:
        if rule.get("staging") and rule.get("sourceFolderId"):
            try:
                for f in client.list_children(rule["sourceFolderId"]):
                    add(f)
            except Exception:
                pass  # staging folder gone; surfaces via proposals on other files
    return out


def run_janitor(client: DriveClient, store: FurnitureStore,
                dry_run: bool = True, live_ok: bool = False) -> dict:
    """Trigger target (Sun 16:30 CT). A hard failure lands in the log +
    a FAILED run marker and stops — no retry loop, no direct reach for
    the owner; the weekly digest prints it."""
    try:
        return _run_janitor_main(client, store, dry_run, live_ok)
    except Exception as exc:  # noqa: BLE001 — the failure path must not mask the original
        msg = str(exc)[:200]
        try:
            store.append_log([log_line("RUN-FAILED", None, msg)])
        except Exception:
            pass
        try:
            state = store.load_state()
            state["last_run"] = {"status": "FAILED", "error": msg, "ts": utcnow_iso()}
            store.save_state(state)
            if client and store.furniture_folder_id:
                date_str = chicago_date_str()
                client.create_file("run · %s · FAILED — %s" % (date_str, msg[:80]),
                                   store.furniture_folder_id,
                                   json.dumps({"status": "FAILED", "error": msg}))
        except Exception:
            pass
        return {"status": "FAILED", "error": msg, "moves": 0, "proposals": 0}


def _run_janitor_main(client: DriveClient, store: FurnitureStore,
                      dry_run: bool, live_ok: bool) -> dict:
    state = store.load_state()
    if not dry_run and not live_ok:
        raise RuntimeError("Live mode refused: promotion requires the census test "
                           "gate passed AND the dry-run output read (both). "
                           "Run with --live only after those two conditions hold.")
    cfg = JanitorConfig(store, client)
    cfg.dry_run = dry_run
    if not dry_run and not state.get("census_curr", {}).get("gate_pass"):
        raise RuntimeError("Live mode refused: census test gate has not passed "
                           "(no passing CENSUS_CURR in state.json).")
    start_ms = time.monotonic() * 1000
    checkpoint = state.get("checkpoint")
    batch_start_iso = (checkpoint or {}).get("batch_start_iso") or utcnow_iso()
    run_id = "%s-%s" % (chicago_now_iso().replace(":", ""), int(time.time()) % 1_000_000)
    lines, proposals = [], []
    lines.append(log_line("RUN-START", None,
                          "mode=%s mapApproved=%s mapState=%s resumed=%s runId=%s"
                          % ("DRY" if dry_run else "LIVE", cfg.map_approved,
                             cfg.map_state, "yes" if checkpoint else "no", run_id)))
    # Folder upkeep first, so the structure stands before candidates
    # classify against it.
    upkeep_front_door(cfg, lines, proposals)
    _flush(store, cfg, lines, proposals)
    lines, proposals = [], []

    # Work list: checkpoint-pending files first (the staged batch
    # resumes), then this cycle's fresh enumeration.
    work, in_work = [], {}
    if checkpoint:
        for fid in checkpoint.get("pending_ids", []):
            try:
                work.append(client.get_file(fid))
                in_work[fid] = True
            except Exception:
                lines.append(log_line("RESUME-GONE", None,
                                      "checkpoint id no longer resolves: " + fid))
    owner_email = client.get_about_user_email()
    for f in enumerate_candidates(cfg):
        if f["id"] not in in_work:
            work.append(f)
            in_work[f["id"]] = True
    dup = duplicate_ids(work)

    moves, furniture_skips, total_proposals = 0, 0, 0
    idx, partial = 0, False
    while idx < len(work):
        batch_lines, batch_proposals, batch_count = [], [], 0
        while idx < len(work) and batch_count < BATCH_SIZE:
            file = work[idx]
            idx += 1
            batch_count += 1
            if _is_furniture(file, cfg):
                furniture_skips += 1
                continue
            verdict = classify(file, cfg, dup, owner_email)
            if verdict["action"] == "AUTO_MOVE":
                if moves >= MAX_AUTO_MOVES_PER_RUN:
                    batch_proposals.append(
                        {"file": file, "cls": "CAP",
                         "reason": "auto-move cap (%d) reached this run"
                                   % MAX_AUTO_MOVES_PER_RUN})
                    batch_lines.append(log_line("CAP-DEFER", file, verdict["reason"]))
                    continue
                if dry_run:
                    batch_lines.append(log_line(
                        "WOULD-MOVE", file,
                        "to %s — %s" % (verdict["dest_label"], verdict["reason"])))
                    moves += 1  # would-moves count against the cap, as in Script Two
                else:
                    ok = client.move_file(file["id"], verdict["dest_folder"]["id"],
                                          file.get("parents") or [])
                    batch_lines.append(log_line(
                        "MOVE" if ok else "MOVE-FAILED", file,
                        "to %s — %s" % (verdict["dest_label"], verdict["reason"])))
                    if ok:
                        moves += 1
            elif verdict["action"] == "PROPOSE":
                batch_proposals.append({"file": file, "cls": verdict["class"],
                                        "reason": verdict["reason"]})
                batch_lines.append(log_line("PROPOSE", file,
                                            "%s — %s" % (verdict["class"], verdict["reason"])))
            else:  # SKIP
                batch_lines.append(log_line(verdict["class"], file, verdict["reason"]))
            if time.monotonic() * 1000 - start_ms > BATCH_SOFT_MS:
                break
        _flush(store, cfg, batch_lines, batch_proposals)
        total_proposals += len(batch_proposals)
        if idx < len(work) and time.monotonic() * 1000 - start_ms > BATCH_SOFT_MS:
            partial = True
            break

    status = "PARTIAL" if partial else "OK"
    lines.append(log_line("RUN-END", None,
                          "moves=%d proposals=%d furnitureSkips=%d status=%s runId=%s"
                          % (moves, total_proposals, furniture_skips, status, run_id)))
    store.append_log(lines)
    state = store.load_state()
    if partial:
        pending = [f["id"] for f in work[idx:]]
        stored = pending[:CHECKPOINT_ID_CAP]
        state["checkpoint"] = {"pending_ids": stored, "batch_start_iso": batch_start_iso}
        if len(pending) > len(stored):
            store.append_log([log_line(
                "CHECKPOINT", None,
                "pending list capped at %d ids; the unstamped watermark "
                "re-enumerates the rest next cycle" % CHECKPOINT_ID_CAP)])
        # Watermark does NOT advance on a partial run.
    else:
        state.pop("checkpoint", None)
        state["watermark"] = batch_start_iso
    state["last_run"] = {"run_id": run_id, "mode": "DRY" if dry_run else "LIVE",
                         "moves": moves, "proposals": total_proposals,
                         "status": status, "ts": utcnow_iso()}
    store.save_state(state)
    if client and store.furniture_folder_id:
        date_str = chicago_date_str()
        title = ("run · %s · %s · moves %d · proposals %d · %s"
                 % (date_str, "DRY" if dry_run else "LIVE", moves, total_proposals, status))
        client.create_file(title, store.furniture_folder_id,
                           json.dumps({"date": date_str,
                                       "mode": "DRY" if dry_run else "LIVE",
                                       "moves": moves, "proposals": total_proposals,
                                       "status": status}))
    return {"status": status, "moves": moves, "proposals": total_proposals,
            "run_id": run_id}


def _flush(store: FurnitureStore, cfg: JanitorConfig, lines: list, proposals: list) -> None:
    """Flush one batch: log lines append, proposals append + markers."""
    if lines:
        store.append_log(lines)
    if proposals:
        store.append_proposals(proposals)


def _is_furniture(file: dict, cfg: JanitorConfig) -> bool:
    parents = file.get("parents") or []
    return bool(parents) and parents[0] == cfg.store.furniture_folder_id


# ------------------------------------------------------------------ setup

def run_setup(client: DriveClient, store: FurnitureStore) -> dict:
    """One-time setup (your staging session; your consent
    precedes it). Pins protected IDs, creates the furniture files, sets
    DRY_RUN = true, stamps the first watermark. Safe to re-run: existing
    furniture is found, not duplicated."""
    # Pin protected trees by ID: EVERY folder carrying a protected name,
    # wherever it sits. Over-pinning a same-named folder is the fail-safe
    # direction; the pinned set prints in the setup log for your eye.
    protected_ids, protected_names = [], {}
    for name in sorted(PROTECTED_FOLDER_NAMES):
        for f in client.find_by_name(name, FOLDER_MIME):
            if f["id"] not in protected_ids:
                protected_ids.append(f["id"])
                protected_names[f["id"]] = f.get("name")
    # Config-pinned folder IDs join the hold list by ID, never by name.
    for pinned_id in PINNED_PROTECTED_IDS:
        if pinned_id not in protected_ids:
            protected_ids.append(pinned_id)
            protected_names[pinned_id] = "pinned folder (hold list)"
    folder_id = store.ensure_furniture()
    state = store.load_state()
    state.setdefault("dry_run", True)
    state["protected_ids"] = protected_ids
    state["protected_names"] = protected_names
    if not state.get("watermark"):
        state["watermark"] = utcnow_iso()
    state["map_approved"] = False
    store.save_state(state)
    store.append_log([log_line(
        "SETUP", None,
        "protectedIds=%s dryRun=%s mapApproved=false (ships false)"
        % (",".join(protected_ids), state["dry_run"]))])
    return {"furniture_folder_id": folder_id, "protected_ids": protected_ids,
            "protected_names": protected_names, "dry_run": state["dry_run"]}

# ------------------------------------------------------------------ digest
# Project One's runWeeklyDigest, ported. The cycle's ONE email, composed
# from metadata-visible signals only. The Gmail send below is the
# project's one and only mail dispatch (grant term: one call site,
# recipient you configure, report content only).

def build_digest(client: DriveClient, store: FurnitureStore,
                 result: dict, state: dict, window_start: str) -> tuple[str, int]:
    """Compose the weekly email body from the fresh census + the janitor's
    furniture markers (titles and timestamps are metadata) + last cycle's
    stored aggregates. Returns (body, proposal_count)."""
    lines = []
    date_str = result["date_str"]
    lines.append("DRIVE WEEKLY — " + date_str)
    lines.append("The cycle's one email: census Sun 15:00 CT · janitor Sun 16:30 CT · "
                 "this digest after the janitor window. Proposals surface here, at the "
                 "Sunday review — never as mid-week pings.")
    lines.append("")
    prev = state.get("census_prev")
    lines.append("CENSUS DELTAS")
    if prev:
        lines.append("  Items: %s -> %d (%+d)" % (prev.get("total"), result["total"],
                                                  result["total"] - prev.get("total", 0)))
        lines.append("  Folders: %s -> %d (%+d)"
                     % (prev.get("folder_count"), result["folder_count"],
                        result["folder_count"] - prev.get("folder_count", 0)))
        lines.append("  Bytes (metadata): %s -> %d" % (prev.get("bytes"), result["bytes"]))
        lines.append("  Duplicate groups: %s -> %d · Orphans (no parent / dangling): "
                     "%s/%s -> %d/%d"
                     % (prev.get("dup_groups"), len(result["dup_groups"]),
                        prev.get("orphans_no_parent"), prev.get("orphans_dangling"),
                        len(result["orphans_no_parent"]), len(result["orphans_dangling"])))
    else:
        lines.append("  First digest cycle — no prior census stored; deltas start next week.")
    lines.append("")
    lines.append("TEST GATE: %s (N_pre %d · folders %d)"
                 % ("PASSED" if result["gate_pass"] else "NOT PASSED — write mode stays locked",
                    result["n_pre"], result["folder_count"]))
    lines.append("")
    lines.append("FRONT DOOR")
    for s in result["front_door"]["seats"]:
        lines.append("  %s: %s · README %s · drops %d"
                     % (s["folder_name"], "PRESENT" if s["present"] else "ABSENT",
                        s["readme_state"], len(s["drops"])))
    lines.append("  %s: %s" % (result["front_door"]["card"]["title"],
                               result["front_door"]["card"]["state"]
                               if result["front_door"]["card"]["present"] else "MISSING"))
    lines.append("  DRIFT: %s" % ("none" if not result["front_door"]["drift"]
                                  else "; ".join(result["front_door"]["drift"])))
    lines.append("")
    lines.append("FLAGS — NO ORPHANS (Amendment 2)")
    lines.append("  Loose at root: %d" % len(result["flags"]["root_loose"]))
    if result["flags"]["outside"] is None:
        lines.append("  Outside the target-map structure: NOT COMPUTED — map state %s "
                     "(structure not landed)" % result["flags"]["map_state"])
    else:
        lines.append("  Outside the target-map structure (map state %s): %d"
                     % (result["flags"]["map_state"], len(result["flags"]["outside"])))
    lines.append("  Exempt, never flagged, contents not listed: protected trees · "
                 "the map's protected zones.")
    lines.append("")
    # The janitor's furniture markers, enumerated by parent + title.
    fid = result["flags"]["furniture_id"]
    run_markers, prop_markers = [], []
    if client and fid:
        children = client.list_children(fid)
        prop_dir_id = None
        for it in children:
            if it.get("mimeType") == FOLDER_MIME and it.get("name") == PROPOSALS_DIR_NAME:
                prop_dir_id = it["id"]
            if (it.get("mimeType") != FOLDER_MIME
                    and (it.get("name") or "").startswith("run · ")
                    and (it.get("createdTime") or "") > window_start):
                run_markers.append(it)
        if prop_dir_id:
            for it in client.list_children(prop_dir_id):
                if (it.get("createdTime") or "") > window_start:
                    prop_markers.append(it)
        run_markers.sort(key=lambda m: m.get("createdTime") or "")
        prop_markers.sort(key=lambda m: m.get("createdTime") or "")
    lines.append("JANITOR — AS ITS MARKERS REPORT (furniture artifact titles; metadata)")
    if not fid:
        lines.append("  Drive Janitor furniture folder not found in the census — "
                     "the janitor has not been staged yet.")
    elif not run_markers:
        lines.append("  No janitor run summary observed in this cycle's window — if the run "
                     "failed or never fired, this line is its print; check the janitor's log.")
    else:
        for m in run_markers:
            lines.append("  " + m.get("name", ""))
    lines.append("")
    lines.append("JANITOR — CENSUS-OBSERVED (last cycle's loose files, re-read this cycle)")
    prev_loose = state.get("census_prev_loose") or []
    if not prev_loose:
        lines.append("  No loose-at-root files were recorded last cycle.")
    else:
        filed, still, gone = 0, 0, 0
        # The Apps Script digest re-enumerates here too; this port re-reads
        # each previously-loose file's current parents (one narrow get per
        # file, not a second full enumeration) when a client is attached.
        if client:
            for entry in prev_loose:
                try:
                    cur = client.get_file(entry["id"], fields="id,name,parents")
                except Exception:
                    gone += 1
                    lines.append("  - no longer live: " + entry["title"])
                    continue
                parents = cur.get("parents") or []
                home = None
                for p in parents:
                    if p != "root":
                        try:
                            home = client.get_file(p, fields="id,name").get("name")
                        except Exception:
                            home = None
                        break
                if home:
                    filed += 1
                    lines.append("  - filed: %s -> %s" % (entry["title"], home))
                else:
                    still += 1
        lines.append("  Of %d recorded loose: %d filed · %d still loose · %d no longer live."
                     % (len(prev_loose), filed, still, gone))
    lines.append("")
    lines.append("PROPOSALS BATCHED FOR THE SUNDAY REVIEW (%d)" % len(prop_markers))
    lines.append("Enumerated from the janitor's proposal markers (number · class · file, "
                 "from marker titles). Reasons live in proposals.md in the Drive Janitor folder.")
    for m in prop_markers:
        lines.append("  " + m.get("name", ""))
    lines.append("")
    lines.append("FAILURES & LIMITS")
    cerr = state.get("census_error")
    if cerr and cerr.get("ts", "") > window_start:
        lines.append("  Census run (15:00) errored: %s — figures above are the digest's own "
                     "fresh enumeration. No retry was attempted; the next cycle resumes."
                     % cerr.get("message"))
    lines.append("  A failed or quota-cut janitor run resumes next cycle and prints in that "
                 "week's email (its run marker carries FAILED or PARTIAL); nothing retries in "
                 "a loop and nothing reaches for the owner mid-week.")
    lines.append("  Limit, named: per-move reasons and proposal reasons are file content and "
                 "do not ride this email within the granted scopes. The artifacts of record "
                 "are execution-log.jsonl and proposals.md in the Drive Janitor folder; this "
                 "email carries their enumerable metadata only.")
    return "\n".join(lines), len(prop_markers)


def send_digest_email(gmail_service, to_email: str, subject: str, body: str) -> dict:
    """The project's one and only mail dispatch (grant term: one call site)."""
    raw = ("To: %s\r\nSubject: %s\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n%s"
           % (to_email, subject, body))
    encoded = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")
    return gmail_service.users().messages().send(
        userId="me", body={"raw": encoded}).execute()


def run_digest(client: DriveClient, store: FurnitureStore,
               gmail_service=None, to_email: str | None = None,
               dry_run_send: bool = False) -> dict:
    """Sunday 18:00 CT trigger target — after the janitor's window.
    Fresh census + digest compose; then this cycle's aggregates promote
    to PREV and the digest timestamp stamps. Sends nothing in dry-run
    mode unless a gmail service is supplied (the GitHub digest job
    passes it); with dry_run_send the email is composed and saved to
    the state dir instead of sent."""
    state = store.load_state()
    now = datetime.now(timezone.utc)
    window_start = state.get("digest_last_ts") or (
        now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    map_doc = store.read_furniture_json(MAP_FILE_NAME,
                                        {"state": "NOT-LANDED", "structureIds": [],
                                         "protectedZoneIds": []})
    # `state` above is the PRE-run state: its census_prev / census_prev_loose
    # are last cycle's figures, which is what the digest compares against
    # (Script One reads CENSUS_PREV the same way). The fresh census below
    # promotes state on disk; the save at the end reloads that fresh state.
    try:
        result = run_census(client, store, map_state=map_doc)
        body, prop_count = build_digest(client, store, result, state, window_start)
        total = result["total"]
    except Exception as exc:  # noqa: BLE001 — a failed digest still sends a failure email
        prev = state.get("census_curr")
        body_lines = ["DRIVE WEEKLY — digest enumeration FAILED",
                      "  Error: %s" % str(exc)]
        if prev:
            body_lines.append("  Last stored census (%s): items %s · folders %s · gate %s"
                              % (prev.get("ts"), prev.get("total"), prev.get("folder_count"),
                                 "PASSED" if prev.get("gate_pass") else "NOT PASSED"))
        else:
            body_lines.append("  No stored census exists yet.")
        body_lines.append("  No retry was attempted; the next cycle resumes. The janitor's "
                          "own record is execution-log.jsonl in the Drive Janitor folder.")
        body, prop_count, total = "\n".join(body_lines), 0, 0
        fresh = store.load_state()
        fresh["census_error"] = {"ts": utcnow_iso(), "message": str(exc)[:500]}
        store.save_state(fresh)
    subject = ("DRIVE WEEKLY — %s — N=%d · proposals %d"
               % (chicago_date_str(), total, prop_count))
    # Save against the FRESH state (post-census promotion), not the stale
    # pre-run dict: stamp the digest time and promote this cycle's loose
    # list for next week's census-observed section (Script One sets
    # CENSUS_PREV_LOOSE in the digest, not in the census).
    fresh = store.load_state()
    fresh["digest_last_ts"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if fresh.get("census_curr_loose") is not None:
        fresh["census_prev_loose"] = fresh["census_curr_loose"]
    store.save_state(fresh)
    if dry_run_send or gmail_service is None:
        out = os.path.join(store.state_dir, "digest-latest.txt")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("Subject: %s\n\n%s\n" % (subject, body))
        return {"subject": subject, "proposals": prop_count, "total": total,
                "sent": False, "saved_to": out}
    recipient = to_email or client.get_about_user_email()
    sent = send_digest_email(gmail_service, recipient, subject, body)
    return {"subject": subject, "proposals": prop_count, "total": total,
            "sent": True, "message_id": sent.get("id")}


# ------------------------------------------------------------------ CLI

def _seed_state_dir(state_dir: str, config_dir: str | None) -> None:
    """Copy shipped config seeds (taxonomy / seats / map) into the state
    dir on first run, so local runs have the same inputs the furniture
    folder carries in Drive."""
    if not config_dir or not os.path.isdir(config_dir):
        return
    os.makedirs(state_dir, exist_ok=True)
    for name in (TAXONOMY_FILE_NAME, SEATS_FILE_NAME, MAP_FILE_NAME):
        dest = os.path.join(state_dir, name)
        src = os.path.join(config_dir, name)
        if not os.path.exists(dest) and os.path.exists(src):
            with open(src, "r", encoding="utf-8") as fh:
                data = fh.read()
            with open(dest, "w", encoding="utf-8") as fh:
                fh.write(data)


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Drive Janitor — census + duplicate reporter + janitor (Drive API v3).")
    parser.add_argument("--state-dir", default="drive-janitor-state",
                        help="local state dir (mirror of the Drive furniture folder)")
    parser.add_argument("--config-dir", default="config",
                        help="dir holding taxonomy.json / seats-manifest.json / target-map.json seeds")
    parser.add_argument("--credentials", default=None,
                        help="path to a service-account JSON or OAuth token JSON "
                             "(or set DRIVE_CREDENTIALS)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="pin protected IDs, create furniture, DRY_RUN=true")
    p_census = sub.add_parser("census", help="full metadata census (read-only)")
    p_census.add_argument("--no-resume", action="store_true",
                          help="ignore a stored per-page checkpoint and restart")
    p_janitor = sub.add_parser("janitor", help="classify + move/propose (dry-run by default)")
    p_janitor.add_argument("--live", action="store_true",
                           help="live mode: also requires DRY_RUN=false in the environment "
                                "and a passed census test gate")
    p_digest = sub.add_parser("digest", help="compose + send the weekly digest email")
    p_digest.add_argument("--no-send", action="store_true",
                          help="compose only; save to <state-dir>/digest-latest.txt")
    p_digest.add_argument("--to", default=None, help="digest recipient (default: the account owner)")

    args = parser.parse_args(argv)
    _seed_state_dir(args.state_dir, args.config_dir)

    if args.command == "setup":
        client = DriveClient(build_drive_service(DRIVE_SCOPES_JANITOR, args.credentials))
        store = FurnitureStore(args.state_dir, client)
        out = run_setup(client, store)
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "census":
        client = DriveClient(build_drive_service(DRIVE_SCOPES_CENSUS, args.credentials))
        store = FurnitureStore(args.state_dir, client)
        # Census is read-only: it never creates furniture. The furniture
        # folder id for the flags section comes from the census index itself.
        map_doc = store.read_furniture_json(
            MAP_FILE_NAME, {"state": "NOT-LANDED", "structureIds": [], "protectedZoneIds": []})
        started = time.monotonic()
        try:
            result = run_census(client, store, map_state=map_doc,
                                resume=not args.no_resume)
        except Exception as exc:  # noqa: BLE001 — census errors are stored for the digest
            state = store.load_state()
            state["census_error"] = {"ts": utcnow_iso(), "message": str(exc)[:500]}
            store.save_state(state)
            raise
        print(render_census_report(result))
        print("\n[census runtime %.1fs]" % (time.monotonic() - started))
        return 0

    if args.command == "janitor":
        if args.live and env_flag("DRY_RUN", True):
            print("Live refused: --live also requires DRY_RUN=false in the environment "
                  "(promotion is a named act, never a bare flag).", file=sys.stderr)
            return 2
        dry_run = not args.live
        client = DriveClient(build_drive_service(DRIVE_SCOPES_JANITOR, args.credentials))
        store = FurnitureStore(args.state_dir, client)
        store.ensure_furniture()
        out = run_janitor(client, store, dry_run=dry_run, live_ok=args.live)
        print(json.dumps(out, indent=2))
        return 0 if out["status"] in ("OK", "PARTIAL") else 1

    if args.command == "digest":
        client = DriveClient(build_drive_service(DRIVE_SCOPES_CENSUS, args.credentials))
        store = FurnitureStore(args.state_dir, client)
        gmail_service = None
        if not args.no_send:
            gmail_service = build_gmail_service(args.credentials)
        out = run_digest(client, store, gmail_service=gmail_service,
                         to_email=args.to, dry_run_send=args.no_send)
        print(json.dumps(out, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
