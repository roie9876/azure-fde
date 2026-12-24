"""Source configuration and local quarantine for the single-tenant knowledge wizard."""

import hashlib
import sqlite3
from contextlib import closing, contextmanager
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import ingestion
from .gateway import Input
from .identity import check_access, current_user, permissions, require_action
from .runtime import now, public_question


UPLOAD = "folder-upload"
GROUPS = {"platform": "Platform engineering", "operations": "Cloud operations"}
PROVIDERS = {
    "folder": dict(title="Files or folder", audiences=("group", "personal"), refresh=("manual",),
                   access="Selected files only. Local folder permissions are not copied.",
                   copies="A snapshot of the originals, extracted content and a search index. No folder watcher.",
                   cost="File storage, document or image analysis, embeddings and search capacity.",
                   locations={"folder-standards": "Cloud standards", "folder-guides": "Operations / Guides",
                              "folder-empty": "Empty folder", UPLOAD: "From this device"}),
    "sharepoint": dict(title="SharePoint", audiences=("group",), refresh=("manual", "daily", "weekly"),
                       access="Site grant required. Limit indexing to the selected library and preserve item access.",
                       copies="Library text, permissions and embeddings in the search index.",
                       cost="Indexing, embeddings, search capacity and permission refresh.",
                       locations={"sp-design": "Engineering / Designs", "sp-runbooks": "Operations / Runbooks"}),
    "github": dict(title="GitHub", audiences=("group",), refresh=("manual", "daily", "weekly"),
                   access="Read-only GitHub App access to the selected repository. Repository access still applies.",
                   copies="Text and commit references from the selected branch and path in the search index.",
                   cost="Repository sync, embeddings and search capacity.",
                   locations={"gh-docs": "example/platform / main / docs", "gh-infra": "example/cloud / main / infra"}),
    "onedrive": dict(title="OneDrive for Business", audiences=("personal",), refresh=("manual", "daily", "weekly"),
                     access="Owner only. Read access must be limited to the selected folder.",
                     copies="Indexed text and embeddings from this folder, separate from SharePoint.",
                     cost="Folder sync, embeddings and search capacity.",
                     locations={"od-notes": "My files / Azure notes", "od-plans": "My files / Project plans"}),
}
SAMPLE_ITEMS = {"folder-standards": 4, "folder-guides": 6, "folder-empty": 0, "sp-design": 8, "sp-runbooks": 12,
                "gh-docs": 3, "gh-infra": 5, "od-notes": 2, "od-plans": 4}
OWNER_ACTIONS = {
    "Draft": ("submit",), "Awaiting approval": ("withdraw",),
    "Configuring": ("check", "pause"), "Validating": ("check", "pause"), "Ready": ("pause",),
    "Paused": ("resume", "revise"), "Failed": ("retry", "revise"),
}
UPLOAD_ACTIONS = {
    "Awaiting upload": ("pause",), "Quarantined": ("pause",), "Paused": ("resume", "revise"),
    "Rejected": ("revise",), "Scan complete": ("pause",), "Ready to process": ("pause",),
    "Analyzing": ("pause",), "Indexing": ("pause",), "Verifying": ("pause",),
    "Processing failed": ("revise",), "Ready": ("pause",),
}


def audiences(provider, actions):
    required = {"group": "publish_shared", "personal": "add_personal"}
    return [kind for kind in PROVIDERS[provider]["audiences"] if required[kind] in actions]


class ConnectorPolicy(Input):
    revision: int = Field(ge=0, strict=True)
    personal_sources: bool = Field(strict=True)


class Authorization(Input):
    provider: Literal["folder", "sharepoint", "github", "onedrive"]
    authorize_sample: bool = Field(strict=True)


class ManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    size: int
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    image_kind: Literal["document", "photo"] = "document"


class SourceEdit(Input):
    revision: int = Field(ge=1, strict=True)
    name: str = Field(max_length=72, pattern=r"^[\p{L}\p{M}\p{N} ._()&+-]*$")
    scope: str | None = None
    audience: Literal["group", "personal"]
    group_id: str | None = None
    refresh: Literal["manual", "daily", "weekly"]
    files: list[ManifestEntry] | None = Field(default=None, max_length=ingestion.MAX_FOLDER_FILES)
    synthetic: bool = Field(default=False, strict=True)


class SourceCommand(Input):
    revision: int = Field(ge=1, strict=True)
    reviewed: bool = Field(default=False, strict=True)
    snapshot: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


def complete(source):
    provider = PROVIDERS[source["provider"]]
    return (any(character.isalnum() for character in source["name"])
            and source["scope"] in provider["locations"] and source["refresh"] in provider["refresh"]
            and source["audience"] in provider["audiences"]
            and (source["group_id"] in GROUPS if source["audience"] == "group" else source["group_id"] is None))


def check_sample(source):
    if not complete(source) or source["approved_scope"] != source["scope"]:
        return "Failed"
    if source["audience"] == "group" and source["approved_by"] in (None, source["owner"]):
        return "Failed"
    if source["status"] == "Configuring":
        return "Validating"
    return "Ready" if SAMPLE_ITEMS.get(source["approved_scope"], 0) > 0 else "Failed"


def owner_actions(source):
    if source["scope"] == UPLOAD and source["status"] not in ("Draft", "Awaiting approval"):
        return UPLOAD_ACTIONS[source["status"]]
    return OWNER_ACTIONS[source["status"]]


def folder_status(files):
    states = {item["state"] for item in files}
    if "Pending" in states:
        return "Awaiting upload"
    if "Quarantined" in states:
        return "Quarantined"
    if states == {"Uploaded"}:
        return "Ready to process"
    return "Scan complete" if states == {"Cleared"} else "Rejected"


def validate_manifest(edit):
    if edit.scope != UPLOAD:
        if edit.files is not None or edit.synthetic:
            raise HTTPException(422, "Only a local folder accepts a file manifest.")
        return
    if not edit.synthetic or not edit.files:
        raise HTTPException(422, "Confirm a nonempty folder of synthetic files.")
    errors = ingestion.folder_errors([(entry.path, entry.size) for entry in edit.files])
    for index, entry in enumerate(edit.files):
        if entry.image_kind == "photo" and not entry.path.lower().endswith(tuple(ingestion.IMAGES)):
            errors.append(dict(index=index, reason="invalid_image_kind"))
    if errors:
        raise HTTPException(422, errors)


class SourceCatalog:
    def __init__(self, path, tenant, audience, *, group_ids=None):
        self.path = path
        self.installation = f"{tenant}:{audience}"
        self.groups = {name: str(UUID(value)) for name, value in (group_ids or {}).items() if name in GROUPS}
        if len(set(self.groups.values())) != len(self.groups) or str(UUID(int=0)) in self.groups.values():
            raise ValueError('Expected distinct, nonempty group IDs.')
        with self.transaction() as database:
            database.execute("""CREATE TABLE IF NOT EXISTS policy (
                installation TEXT PRIMARY KEY, revision INTEGER NOT NULL, personal_sources INTEGER NOT NULL)""")
            database.execute("""CREATE TABLE IF NOT EXISTS sources (
                installation TEXT NOT NULL, id TEXT NOT NULL, owner TEXT NOT NULL, provider TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '', scope TEXT, audience TEXT NOT NULL, group_id TEXT,
                refresh TEXT NOT NULL DEFAULT 'manual', revision INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'Draft', approved_scope TEXT, approved_by TEXT, last_success TEXT,
                PRIMARY KEY (installation, id))""")
            database.execute("""CREATE TABLE IF NOT EXISTS library_files (
                installation TEXT NOT NULL, source_id TEXT NOT NULL, version INTEGER NOT NULL, position INTEGER NOT NULL,
                path TEXT NOT NULL, size INTEGER NOT NULL, digest TEXT NOT NULL, image_kind TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'Pending', reason TEXT, original BLOB,
                PRIMARY KEY (installation, source_id, position),
                FOREIGN KEY (installation, source_id) REFERENCES sources (installation, id) ON DELETE CASCADE)""")
            database.execute("""CREATE TABLE IF NOT EXISTS analyses (
                installation TEXT NOT NULL, source_id TEXT NOT NULL, position INTEGER NOT NULL, scope TEXT NOT NULL,
                digest TEXT NOT NULL, evidence TEXT NOT NULL, PRIMARY KEY (installation, source_id, position),
                FOREIGN KEY (installation, source_id, position) REFERENCES library_files ON DELETE CASCADE)""")
            database.execute("""CREATE TABLE IF NOT EXISTS chunks (
                number INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, installation TEXT NOT NULL, source_id TEXT NOT NULL,
                position INTEGER NOT NULL, scope TEXT NOT NULL, acl TEXT NOT NULL, record TEXT NOT NULL,
                FOREIGN KEY (installation, source_id, position) REFERENCES analyses ON DELETE CASCADE)""")
            database.execute("CREATE INDEX IF NOT EXISTS by_scope ON chunks(installation, source_id, scope)")
            database.execute("CREATE VIRTUAL TABLE IF NOT EXISTS library_text USING fts5(content)")
            database.execute("""CREATE TRIGGER IF NOT EXISTS remove_text AFTER DELETE ON chunks
                BEGIN DELETE FROM library_text WHERE rowid=OLD.number; END""")
            database.execute("""CREATE TRIGGER IF NOT EXISTS unpublish AFTER UPDATE OF status ON sources
                WHEN NEW.status IN ('Paused', 'Draft', 'Processing failed') BEGIN
                DELETE FROM chunks WHERE installation=NEW.installation AND source_id=NEW.id;
                DELETE FROM analyses WHERE installation=NEW.installation AND source_id=NEW.id AND NEW.status='Draft'; END""")
            self.path.chmod(0o600)

    @contextmanager
    def transaction(self, *, write=False):
        with closing(sqlite3.connect(self.path)) as database, database:
            database.row_factory = sqlite3.Row
            database.execute("PRAGMA secure_delete=ON")
            database.execute("PRAGMA foreign_keys=ON")
            database.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield database

    def policy(self, database):
        row = database.execute("SELECT revision, personal_sources FROM policy WHERE installation=?",
                               (self.installation,)).fetchone()
        if not row:
            return ConnectorPolicy(revision=0, personal_sources=False)
        return ConnectorPolicy(revision=row["revision"], personal_sources=bool(row["personal_sources"]))

    def set_policy(self, change):
        with self.transaction(write=True) as database:
            if self.policy(database).revision != change.revision:
                raise HTTPException(409, "The connector policy changed. Refresh before saving.")
            database.execute("""INSERT INTO policy (installation, revision, personal_sources) VALUES (?, ?, ?)
                ON CONFLICT(installation) DO UPDATE SET revision=excluded.revision, personal_sources=excluded.personal_sources""",
                (self.installation, change.revision + 1, change.personal_sources))
            if not change.personal_sources:
                database.execute("""UPDATE sources SET status='Paused', revision=revision+1
                    WHERE installation=? AND audience='personal' AND status NOT IN ('Draft', 'Paused')""", (self.installation,))
                database.execute("""DELETE FROM analyses WHERE installation=? AND source_id IN
                    (SELECT id FROM sources WHERE installation=? AND audience='personal')""", (self.installation, self.installation))
            return self.policy(database)

    def access(self, database):
        check_access()
        user = current_user.get()
        policy = self.policy(database)
        return user.owner, permissions(user, personal_sources=policy.personal_sources)

    def manifest(self, database, source):
        return database.execute("""SELECT position, version, path, size, digest, image_kind, state, reason FROM library_files
            WHERE installation=? AND source_id=? ORDER BY position""", (self.installation, source["id"])).fetchall()

    def folder_grant(self, source, version):
        group = self.groups.get(source["group_id"]) if source["audience"] == "group" else None
        return f"{UPLOAD}:{version}" + (f":{group}" if group else "")

    def approval_scope(self, database, source):
        if source["scope"] != UPLOAD:
            return source["scope"]
        files = self.manifest(database, source)
        if not files:
            raise HTTPException(409, "A folder manifest is required.")
        return self.folder_grant(source, files[0]["version"])

    def approved_folder(self, database, source_id, revision, status):
        row = self.source(database, source_id, revision)
        if (row["provider"] != "folder" or row["scope"] != UPLOAD or row["status"] != status or not complete(row)
                or row["approved_scope"] != self.approval_scope(database, row)
                or row["audience"] == "group" and row["approved_by"] in (None, row["owner"])):
            raise HTTPException(409, "An approved folder in the expected state is required.")
        return row

    def pending_file(self, database, source_id, revision, position):
        row = self.approved_folder(database, source_id, revision, "Awaiting upload")
        entry = database.execute("""SELECT version, path, size, digest FROM library_files
            WHERE installation=? AND source_id=? AND position=? AND state='Pending' AND original IS NULL""",
            (self.installation, source_id, position)).fetchone()
        if not entry or row["approved_scope"] != self.folder_grant(row, entry["version"]):
            raise HTTPException(409, "The file is not pending for this folder version.")
        return entry

    def upload_size(self, source_id, revision, position):
        with self.transaction() as database:
            return self.pending_file(database, source_id, revision, position)["size"]

    def quarantine(self, source_id, revision, position, data):
        digest = hashlib.sha256(data).hexdigest()
        with self.transaction(write=True) as database:
            entry = self.pending_file(database, source_id, revision, position)
            if len(data) != entry["size"] or digest != entry["digest"]:
                raise HTTPException(422, [dict(index=position, reason="content_mismatch")])
            try:
                suffix = ingestion.validate_input(entry["path"], data)
                ingestion.check_signature(suffix, data)
            except ingestion.IngestionError as error:
                raise HTTPException(422, [dict(index=position, reason=str(error))]) from None
            database.execute("""UPDATE library_files SET original=?, state='Quarantined'
                WHERE installation=? AND source_id=? AND position=?""", (data, self.installation, source_id, position))
            return self.update_folder(database, source_id)

    def update_folder(self, database, source_id):
        files = self.manifest(database, self.source(database, source_id))
        database.execute("UPDATE sources SET status=?, revision=revision+1 WHERE installation=? AND id=?",
                         (folder_status(files), self.installation, source_id))
        return self.view(database, self.source(database, source_id))

    def quarantined_file(self, source_id, revision, position):
        with self.transaction() as database:
            row = self.approved_folder(database, source_id, revision, "Quarantined")
            entry = database.execute("""SELECT version, path, digest, size, image_kind, original FROM library_files
                WHERE installation=? AND source_id=? AND position=? AND state='Quarantined' AND original IS NOT NULL""",
                (self.installation, source_id, position)).fetchone()
            if not entry or row["approved_scope"] != self.folder_grant(row, entry["version"]):
                raise HTTPException(409, "File is not awaiting a scan.")
            return entry

    def record_scan(self, source_id, revision, position, reason):
        with self.transaction(write=True) as database:
            self.approved_folder(database, source_id, revision, "Quarantined")
            state = "Cleared" if reason is None else "Quarantined" if reason == "scan_failed" else "Rejected"
            result = database.execute("""UPDATE library_files SET state=?, reason=?,
                original=CASE WHEN ?='Rejected' THEN NULL ELSE original END
                WHERE installation=? AND source_id=? AND position=? AND state='Quarantined'""",
                (state, reason, state, self.installation, source_id, position))
            if result.rowcount != 1:
                raise HTTPException(409, "The file changed while scanning.")
            return self.update_folder(database, source_id)

    def view(self, database, source, *, review=False):
        data = {key: source[key] for key in ("id", "provider", "revision", "status", "name", "scope", "audience",
                                             "group_id", "refresh", "approved_scope", "last_success")}
        locations = PROVIDERS[source["provider"]]["locations"]
        if source["scope"] == UPLOAD:
            files = self.manifest(database, source)
            data["folder"] = dict(root=files[0]["path"].split("/", 1)[0], version=files[0]["version"],
                                  count=len(files), size=sum(item["size"] for item in files))
            if source["audience"] == "group":
                data["folder"]["group"] = self.groups.get(source["group_id"])
            if not review:
                data["files"] = [dict(item) for item in files]
        if review:
            data["requester"] = source["owner"].rsplit(":", 1)[-1]
            locations = {source["scope"]: locations.get(source["scope"], "Unavailable")}
        actions = ("approve", "return") if review else (*owner_actions(source), "disconnect")
        ready = source["scope"] == UPLOAD and source["status"] == "Ready"
        return dict(data, locations=locations, actions=actions, searchable=ready, sync_status="Verified" if ready else "Not synced",
                    sample_items=SAMPLE_ITEMS.get(source["scope"], 0))

    def listing(self):
        with self.transaction() as database:
            owner, actions = self.access(database)
            providers = {key: dict(title=info["title"], access=info["access"], copies=info["copies"],
                                   cost=info["cost"], refresh=info["refresh"], audiences=audiences(key, actions))
                         for key, info in PROVIDERS.items()}
            rows = database.execute("SELECT * FROM sources WHERE installation=? AND owner=? ORDER BY rowid DESC",
                                    (self.installation, owner))
            sources = [self.view(database, row) for row in rows if row["audience"] in providers[row["provider"]]["audiences"]]
            approvals = []
            if "configure_connectors" in actions:
                pending = database.execute("""SELECT * FROM sources WHERE installation=? AND owner<>?
                    AND status='Awaiting approval' AND audience='group' ORDER BY rowid""", (self.installation, owner))
                approvals = [self.view(database, row, review=True) for row in pending]
            return dict(offline=True, providers=providers, sources=sources, approvals=approvals,
                        upload_limits=dict(files=ingestion.MAX_FOLDER_FILES, per_file=ingestion.MAX_UPLOAD_BYTES,
                                           total=ingestion.MAX_FOLDER_BYTES),
                        groups=GROUPS if actions & {"publish_shared", "configure_connectors"} else {})

    def source(self, database, source_id, revision=None):
        owner, actions = self.access(database)
        row = database.execute("SELECT * FROM sources WHERE installation=? AND id=? AND owner=?",
                               (self.installation, source_id, owner)).fetchone()
        if not row or row["audience"] not in audiences(row["provider"], actions):
            raise HTTPException(404, "Source unavailable.")
        if revision is not None and revision != row["revision"]:
            raise HTTPException(409, "The source changed. Refresh before continuing.")
        return row

    def authorize(self, request):
        with self.transaction(write=True) as database:
            owner, actions = self.access(database)
            choices = audiences(request.provider, actions)
            if not choices or not request.authorize_sample:
                raise HTTPException(403, "Sample authorization and a permitted audience are required.")
            source_id = uuid4().hex
            database.execute("INSERT INTO sources (installation, id, owner, provider, audience) VALUES (?, ?, ?, ?, ?)",
                             (self.installation, source_id, owner, request.provider, choices[0]))
            return self.view(database, self.source(database, source_id))

    def save(self, source_id, edit):
        with self.transaction(write=True) as database:
            row = self.source(database, source_id, edit.revision)
            if row["status"] != "Draft":
                raise HTTPException(409, "Only drafts can be edited.")
            owner, actions = self.access(database)
            provider = PROVIDERS[row["provider"]]
            if edit.audience not in audiences(row["provider"], actions):
                raise HTTPException(403, "This audience is not available.")
            if (edit.scope is not None and edit.scope not in provider["locations"]
                    or edit.refresh not in provider["refresh"]
                    or edit.group_id is not None and (edit.audience != "group" or edit.group_id not in GROUPS)):
                raise HTTPException(422, "Choose a listed location, audience and refresh interval.")
            public_question(edit.name)
            validate_manifest(edit)
            database.execute("DELETE FROM library_files WHERE installation=? AND source_id=?", (self.installation, source_id))
            if edit.files:
                database.executemany("""INSERT INTO library_files
                    (installation, source_id, version, position, path, size, digest, image_kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    [(self.installation, source_id, edit.revision + 1, index, entry.path, entry.size, entry.digest, entry.image_kind)
                     for index, entry in enumerate(edit.files)])
            database.execute("""UPDATE sources SET name=?, scope=?, audience=?, group_id=?, refresh=?, revision=revision+1
                WHERE installation=? AND id=? AND owner=?""",
                (edit.name, edit.scope, edit.audience, edit.group_id, edit.refresh, self.installation, source_id, owner))
            return self.view(database, self.source(database, source_id))

    def review(self, database, source_id, command, action):
        admin = require_action("configure_connectors")
        row = database.execute("""SELECT * FROM sources WHERE installation=? AND id=? AND owner<>?
            AND status='Awaiting approval' AND audience='group'""", (self.installation, source_id, admin.owner)).fetchone()
        if not row:
            raise HTTPException(404, "Approval request unavailable.")
        if command.revision != row["revision"]:
            raise HTTPException(409, "The request changed. Review its latest revision.")
        approved = action == "approve"
        if approved and (not command.reviewed or not complete(row)):
            raise HTTPException(422, "Review the complete source request before approving.")
        status = ("Awaiting upload" if row["scope"] == UPLOAD else "Configuring") if approved else "Draft"
        scope = self.approval_scope(database, row) if approved else None
        database.execute("""UPDATE sources SET status=?, approved_scope=?, approved_by=?, revision=revision+1
            WHERE installation=? AND id=?""", (status, scope, admin.owner if approved else None, self.installation, source_id))
        return dict(id=source_id, status=status, revision=command.revision + 1)

    def change(self, source_id, action, command):
        with self.transaction(write=True) as database:
            if action in ("approve", "return"):
                return self.review(database, source_id, command, action)
            row = self.source(database, source_id, command.revision)
            if action == "disconnect":
                database.execute("DELETE FROM sources WHERE installation=? AND id=?", (self.installation, source_id))
                return dict(id=source_id, status="Disconnected")
            if action not in owner_actions(row):
                raise HTTPException(409, "This action is not available in the current source state.")
            scope, approver, success = row["approved_scope"], row["approved_by"], row["last_success"]
            if action == "submit":
                if not complete(row) or not command.reviewed:
                    raise HTTPException(422, "Complete and review the source before submitting.")
                if row["audience"] == "group":
                    status = "Awaiting approval"
                else:
                    status = "Awaiting upload" if row["scope"] == UPLOAD else "Configuring"
                    scope = self.approval_scope(database, row)
            elif action in ("withdraw", "revise"):
                status = "Draft"
                scope = approver = success = None
                if row["scope"] == UPLOAD:
                    database.execute("""UPDATE library_files SET original=NULL, state='Pending', reason=NULL, version=?
                        WHERE installation=? AND source_id=?""", (row["revision"] + 1, self.installation, source_id))
            elif action == "resume" and row["scope"] == UPLOAD:
                status = folder_status(self.manifest(database, row))
            elif action == "check":
                status = check_sample(row)
                if status == "Ready":
                    success = now()
            else:
                status = {"pause": "Paused", "resume": "Configuring", "retry": "Configuring"}[action]
            database.execute("""UPDATE sources SET status=?, approved_scope=?, approved_by=?, last_success=?,
                revision=revision+1 WHERE installation=? AND id=?""",
                (status, scope, approver, success, self.installation, source_id))
            return self.view(database, self.source(database, source_id))