"""Transactional local object store.

Managed workspaces keep only control records in SQLite and one ordinary file
per asset. The raw bucket protocol retains its legacy projection journal for
direct callers and old-store compatibility. SQLite locks serialize CAS.
"""
from __future__ import annotations

import hashlib
import shutil
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime
from pathlib import Path

from aigear.common.schema.bucket_schema import BucketABC, BucketLifecycle, ObjectMetadata, ObjectNotFound
from aigear.db.storage_common import atomic_file, check_version, crc32c, storage_call, utc, version
from aigear.management.asset_errors import IntegrityError, InvalidAssetPath
from aigear.management.asset_paths import local_member, relative_path, resolve_under
from aigear.db.storage_common import file_digest, verified_target, MANIFEST_LIMIT


class _Transaction:
    def __init__(self, connection, client):
        self.connection = connection
        self.client = client
        self.created = []
        self.obsolete = []
        self.committed = False
        self.projections = {}
        self.journals = []
        self.managed_journals = []

    def execute(self, *args):
        return self.connection.execute(*args)

    def install(self, name, source, size, checksum):
        """Journal a new file before exposing it outside the private directory."""
        target = self.client._member(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise IntegrityError("Refusing to replace a local file", phase="copy")
        journal = self.client._state / (uuid.uuid4().hex + ".install")
        temp = journal.with_suffix(".part")
        record = dict(name=name, size=size, checksum=checksum)
        atomic_file(journal, json.dumps(record).encode())
        self.managed_journals.append(journal)
        with source.open("rb") as src, temp.open("xb") as dst:
            shutil.copyfileobj(src, dst, length=4 * 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        if file_digest(temp) != (size, checksum):
            raise IntegrityError("Copy checksum differs", phase="copy")
        record["inode"] = temp.stat().st_ino
        atomic_file(journal, json.dumps(record).encode())
        if target.exists():
            raise IntegrityError("Destination appeared during copy", phase="copy")
        os.rename(temp, target)

    def project(self, name, previous, row):
        journal = self.client._state / (uuid.uuid4().hex + ".pending.json")
        atomic_file(journal, json.dumps({"name": name}).encode("utf-8"))
        self.journals.append(journal)
        self.projections[name] = previous
        self.client._project(name, row)


@contextmanager
def _transactions(*clients):
    # Order locks by canonical database path, including opposite-direction copies.
    unique = {str(c._database): c for c in clients}
    transactions = {}
    with ExitStack() as stack:
        try:
            for key in sorted(unique):
                connection = stack.enter_context(closing(unique[key]._connect()))
                connection.execute("BEGIN IMMEDIATE")
                transaction = _Transaction(connection, unique[key])
                transactions[key] = transaction
                if not unique[key].readonly:
                    if unique[key].managed:
                        while True:
                            unique[key]._recover_managed(transaction)
                            if not transaction.managed_journals:
                                break
                            # Persist recovery even when the following lookup raises.
                            connection.commit()
                            for journal in transaction.managed_journals:
                                journal.unlink(missing_ok=True)
                            transaction.managed_journals.clear()
                            connection.execute("BEGIN IMMEDIATE")
                    else:
                        unique[key]._recover(transaction)
            yield transactions
            # Commit the changed destination before releasing the read-only
            # source lock. Otherwise a source writer could enter between them.
            for transaction in sorted(transactions.values(),
                                      key=lambda item: item.connection.total_changes, reverse=True):
                transaction.connection.commit()
                transaction.committed = True
        except BaseException:
            for transaction in transactions.values():
                if not transaction.committed:
                    # Restore the old readable files while the database lock is
                    # still held; only then roll back metadata and release it.
                    for name, previous in transaction.projections.items():
                        transaction.client._project(name, previous)
                    transaction.connection.rollback()
                    if transaction.managed_journals:
                        transaction.connection.execute("BEGIN IMMEDIATE")
                        transaction.client._recover_managed(transaction)
                        transaction.connection.commit()
                    for path in transaction.created:
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    for path in transaction.journals:
                        path.unlink(missing_ok=True)
            raise
        else:
            for transaction in transactions.values():
                for path in transaction.obsolete + transaction.journals + transaction.managed_journals:
                    # A failed cleanup is harmless: this payload is unreachable.
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass


class LocalGCSMock(BucketABC):
    readonly = False

    def __init__(self, project_id, bucket_name):
        from aigear.management.asset_paths import LocalAssetRoots
        managed = isinstance(bucket_name, LocalAssetRoots)
        if managed:
            bucket_name = bucket_name.bucket
        self.managed = managed
        super().__init__(project_id, bucket_name or "gcs_mock")
        self.bucket_path = Path(bucket_name or "gcs_mock")
        self._root = self.bucket_path.resolve()
        self._private_root = self._root.parent / ".aigear-local"
        # Do not let a preexisting directory link redirect control data.
        if self._private_root.resolve() != self._private_root:
            raise InvalidAssetPath("Local control root must not be a directory link")
        digest = hashlib.sha256(os.path.normcase(str(self._root)).encode()).hexdigest()
        self._state = self._private_root / ("managed-" + self._root.name if managed else digest)
        if self._state.resolve() != self._state:
            raise InvalidAssetPath("Local control store must not be a directory link")
        self._database = resolve_under(self._state, "metadata.sqlite3")
        if self.readonly:
            return
        with storage_call("connect"):
            self.bucket_path.mkdir(parents=True, exist_ok=True)
            self._state.mkdir(parents=True, exist_ok=True)
            with closing(self._connect()) as connection, connection:
                connection.executescript("""
                    CREATE TABLE IF NOT EXISTS bucket (
                        id INTEGER PRIMARY KEY CHECK(id=1), sequence INTEGER NOT NULL,
                        metageneration INTEGER NOT NULL, lifecycle TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS reservations (
                        name TEXT PRIMARY KEY, write_id TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS objects (
                        name TEXT PRIMARY KEY, generation TEXT NOT NULL,
                        metageneration TEXT NOT NULL, size INTEGER NOT NULL,
                        crc32c TEXT NOT NULL, custom_time TEXT, metadata TEXT NOT NULL,
                        content_type TEXT, payload TEXT NOT NULL);
                """)
                connection.execute("INSERT OR IGNORE INTO bucket VALUES (1, ?, 1, '[]')",
                                   (time.time_ns(),))
            if not managed:
                with _transactions(self):
                    pass  # Recover projections only for legacy raw buckets.

    def _connect(self):
        if self.readonly:
            connection = sqlite3.connect(self._database.as_uri() + "?mode=ro", uri=True, timeout=30)
        else:
            connection = sqlite3.connect(self._database, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    def close(self):
        pass  # Connections belong to individual operations.

    def _key(self, name):
        name = relative_path(name)
        resolve_under(self._root, name)
        return name

    def _row(self, transaction, name):
        row = transaction.execute("SELECT * FROM objects WHERE name=?", (name,)).fetchone()
        if row is None:
            cause = FileNotFoundError(name)
            raise ObjectNotFound("Object does not exist", phase="metadata", cause=cause) from cause
        return row

    @staticmethod
    def _metadata(row):
        custom_time = datetime.fromisoformat(row["custom_time"]) if row["custom_time"] else None
        return ObjectMetadata(row["name"], row["generation"], row["metageneration"],
                              row["size"], row["crc32c"], custom_time,
                              json.loads(row["metadata"]), row["content_type"])

    def _reserve(self, name, write_id):
        with storage_call("reserve"), _transactions(self) as transactions:
            tx = transactions[str(self._database)]
            tx.execute("INSERT OR REPLACE INTO reservations VALUES (?, ?)", (name, write_id))

    def _discard_reservation(self, name, write_id):
        with storage_call("discard"), _transactions(self) as transactions:
            tx = transactions[str(self._database)]
            if tx.execute("DELETE FROM reservations WHERE name=? AND write_id=?", (name, write_id)).rowcount:
                if not tx.execute("SELECT 1 FROM objects WHERE name=?", (name,)).fetchone():
                    self._member(name).unlink(missing_ok=True)

    @staticmethod
    def _signature(target):
        stat = target.stat()
        return json.dumps([stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns])

    def _check_query(self, name, meta):
        # POSIX ctime changes even if a writer resets mtime. Windows ctime
        # denotes creation time, so retain the checksum fallback there.
        with storage_call("query"):
            target = self._member(name)
            if not target.is_file():
                raise IntegrityError("Local artifact missing", phase="query")
            if os.name == "posix":
                with closing(self._connect()) as db:
                    row = self._row(db, name)
                    if row["generation"] == meta.generation and row["payload"] == self._signature(target):
                        return
            self._verify_file(name, meta)

    def _verify_file(self, name, meta):
        target = self._member(name)
        with storage_call("verify"):
            if not target.is_file() or file_digest(target) != (meta.size, meta.crc32c):
                raise IntegrityError("Local file differs from its registered version", phase="verify")

    def _member(self, name):
        return local_member(self._root, name) if self.managed else resolve_under(self._root, name)

    def _data(self, row):
        if self.managed:
            data = row["payload"] if isinstance(row["payload"], bytes) else self._member(row["name"]).read_bytes()
            if (len(data), crc32c(data)) != (row["size"], row["crc32c"]):
                raise IntegrityError("Local file changed", phase="read")
            return data
        data = (self._state / row["payload"]).read_bytes()
        if len(data) != row["size"] or crc32c(data) != row["crc32c"]:
            raise IntegrityError("Local payload failed checksum validation", phase="read")
        return data

    def _project(self, name, row):
        """Publish a complete, ordinary file; version metadata stays private."""
        target = resolve_under(self._root, name)
        if row is None:
            try:
                if not target.is_dir():
                    target.unlink(missing_ok=True)
            except NotADirectoryError:
                pass  # A failed write below an existing file never created it.
            parent = target.parent
            while parent != self._root:
                try:
                    parent.rmdir()  # Remove only empty projection directories.
                except OSError:
                    break
                parent = parent.parent
        else:
            data = self._data(row)
            if not target.is_file() or target.read_bytes() != data:
                if target.is_dir():
                    target.rmdir()  # Never remove untracked files to make room.
                atomic_file(target, data)

    def _recover_managed(self, tx):
        # BEGIN IMMEDIATE serializes recovery with the original writer. A committed
        # row wins. A rolled-back install may remove only its own verified file.
        for journal in self._state.glob("*.install"):
            try:
                record = json.loads(journal.read_bytes())
            except FileNotFoundError:
                continue
            name = record["name"]
            target = self._member(name)
            temp = journal.with_suffix(".part")
            if not tx.execute("SELECT 1 FROM objects WHERE name=?", (name,)).fetchone():
                if not temp.exists() and target.exists():
                    if (not record.get("inode") or target.stat().st_ino != record["inode"]
                            or file_digest(target) != (record["size"], record["checksum"])):
                        raise IntegrityError("Interrupted copy target changed", phase="recover")
                    target.unlink()
            temp.unlink(missing_ok=True)
            journal.unlink(missing_ok=True)
        for journal in self._state.glob("*.delete"):
            try:
                name, generation = json.loads(journal.read_bytes())
            except FileNotFoundError:
                continue
            if not self._member(name).exists():
                tx.execute("DELETE FROM objects WHERE name=? AND generation=?", (name, generation))
                # Keep the journal through commit so another crash is recoverable.
                tx.managed_journals.append(journal)
            else:
                journal.unlink(missing_ok=True)

    def _recover(self, transaction):
        for journal in sorted(self._state.glob("*.pending.json")):
            try:
                record = journal.read_bytes()
            except FileNotFoundError:
                continue  # The just-committed writer already cleaned its journal.
            name = self._key(json.loads(record)["name"])
            row = transaction.execute("SELECT * FROM objects WHERE name=?", (name,)).fetchone()
            self._project(name, row)
            journal.unlink(missing_ok=True)

    def get_metadata(self, name):
        name = self._key(name)
        if self.readonly and not self._database.exists():
            if self._root.exists() and any(self._root.iterdir()):
                raise IntegrityError("Local metadata unavailable", phase="metadata")
            raise ObjectNotFound("Empty workspace", phase="metadata")
        with storage_call("metadata"), _transactions(self) as transactions:
            return self._metadata(self._row(transactions[str(self._database)], name))

    def list_metadata(self, prefix=""):
        if prefix:
            self._key(prefix)
        if self.readonly and not self._database.exists():
            return []
        with storage_call("list"), _transactions(self) as transactions:
            rows = transactions[str(self._database)].execute("SELECT * FROM objects ORDER BY name")
            return [self._metadata(row) for row in rows if row["name"].startswith(prefix)]

    def read_bytes(self, name, *, generation=None):
        name = self._key(name)
        generation = version(generation)
        with storage_call("read"), _transactions(self) as transactions:
            row = self._row(transactions[str(self._database)], name)
            check_version(row["generation"], generation, fixed=True)
            return self._data(row)

    def _put(self, transaction, name, data, condition, custom_time, metadata, content_type):
        row = transaction.execute("SELECT * FROM objects WHERE name=?", (name,)).fetchone()
        check_version(row["generation"] if row else "0", condition)
        if self.managed:
            control = name.endswith("/manifest.json") or name.startswith("runtime/")
            if control:
                if not isinstance(data, bytes) or len(data) > MANIFEST_LIMIT:
                    raise IntegrityError("Invalid control record", phase="write")
                payload, size, checksum = data, len(data), crc32c(data)
            else:
                target = self._member(name)
                payload = ""
                if row is not None and data != target:
                    self._verify_file(name, self._metadata(row))
                if data == target:
                    write_id = (metadata or {}).get("aigear_write_id")
                    if not transaction.execute("DELETE FROM reservations WHERE name=? AND write_id=?",
                                               (name, write_id)).rowcount:
                        raise IntegrityError("Missing local write reservation", phase="upload")
                if data != target and row is None and target.exists():
                    raise IntegrityError("Unmanaged file occupies destination", phase="write")
                if isinstance(data, Path):
                    size, checksum = file_digest(data)
                    if target != data:
                        transaction.install(name, data, size, checksum)
                else:
                    size, checksum = len(data), crc32c(data)
                    atomic_file(target, data)
                if row is None and isinstance(data, bytes):
                    transaction.created.append(target)
                payload = self._signature(target)
            transaction.execute("UPDATE bucket SET sequence=sequence+1 WHERE id=1")
            generation = str(transaction.execute("SELECT sequence FROM bucket").fetchone()[0])
            transaction.execute("INSERT OR REPLACE INTO objects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                (name, generation, "1", size, checksum,
                                 custom_time.isoformat() if custom_time else None,
                                 json.dumps(metadata or {}), content_type, payload))
            return self._metadata(self._row(transaction, name))
        if row is None and resolve_under(self._root, name).exists():
            raise IntegrityError("Unmanaged local file occupies the object path", phase="upload")
        transaction.execute("UPDATE bucket SET sequence=sequence+1 WHERE id=1")
        generation = str(transaction.execute("SELECT sequence FROM bucket").fetchone()[0])
        payload = self._state / (uuid.uuid4().hex + ".blob")
        transaction.created.append(payload)
        atomic_file(payload, data)
        transaction.execute("INSERT OR REPLACE INTO objects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (name, generation, "1", len(data), crc32c(data),
                             custom_time.isoformat() if custom_time else None,
                             json.dumps(metadata or {}), content_type or "application/octet-stream",
                             payload.name))
        transaction.project(name, row, self._row(transaction, name))
        if row:
            transaction.obsolete.append(self._state / row["payload"])
        return self._metadata(self._row(transaction, name))

    def write_bytes(self, name, data, *, if_generation_match=None,
                    custom_time=None, metadata=None, content_type=None):
        name = self._key(name)
        condition = version(if_generation_match, zero=True)
        custom_time = utc(custom_time)
        with storage_call("upload"), _transactions(self) as transactions:
            return self._put(transactions[str(self._database)], name, data, condition,
                             custom_time, metadata, content_type)

    def download(self, bucket_blob_name, local_blob_path, *, generation=None):
        target = Path(local_blob_path).resolve()
        if target.is_relative_to(self._root) or target.is_relative_to(self._private_root):
            raise InvalidAssetPath("Download cache must be outside the bucket and control roots")
        if self.managed:
            meta = self.get_metadata(bucket_blob_name)
            check_version(meta.generation, version(generation), fixed=True)
            with verified_target(target, meta.size, meta.crc32c) as temp:
                shutil.copyfile(self._member(bucket_blob_name), temp)
            return
        data = self.read_bytes(bucket_blob_name, generation=generation)
        with storage_call("download"):
            atomic_file(target, data)

    def upload(self, local_blob_name, bucket_blob_name, *, if_generation_match=None,
               custom_time=None, metadata=None, content_type=None):
        with storage_call("upload"):
            return self.write_bytes(bucket_blob_name, Path(local_blob_name) if self.managed else Path(local_blob_name).read_bytes(),
                                    if_generation_match=if_generation_match, custom_time=custom_time,
                                    metadata=metadata, content_type=content_type)

    def copy_blob(self, source_blob_name, destination_blob_name, *, destination_bucket=None,
                  source_generation=None, if_generation_match=None, custom_time=None, metadata=None):
        destination = self if destination_bucket is None else destination_bucket
        if not isinstance(destination, LocalGCSMock):
            raise TypeError("Copy requires two local buckets")
        source_name = self._key(source_blob_name)
        target_name = destination._key(destination_blob_name)
        source_generation = version(source_generation)
        condition = version(if_generation_match, zero=True)
        custom_time = utc(custom_time)
        with storage_call("copy"), _transactions(self, destination) as transactions:
            source = self._row(transactions[str(self._database)], source_name)
            check_version(source["generation"], source_generation, fixed=True)
            data = self._member(source_name) if self.managed else self._data(source)
            if self.managed and file_digest(data) != (source["size"], source["crc32c"]):
                raise IntegrityError("Copy source changed", phase="copy")
            # Both stores remain locked until the destination pointer commits.
            return destination._put(transactions[str(destination._database)], target_name,
                                    data, condition, custom_time,
                                    json.loads(source["metadata"]) if metadata is None else metadata, source["content_type"])

    def delete(self, name, *, if_generation_match):
        name = self._key(name)
        condition = version(if_generation_match, optional=False)
        with storage_call("delete"), _transactions(self) as transactions:
            transaction = transactions[str(self._database)]
            row = self._row(transaction, name)
            check_version(row["generation"], condition)
            if self.managed and not isinstance(row["payload"], bytes):
                self._verify_file(name, self._metadata(row))
            transaction.execute("DELETE FROM objects WHERE name=?", (name,))
            if self.managed:
                if not isinstance(row["payload"], bytes):
                    journal = self._state / (uuid.uuid4().hex + ".delete")
                    atomic_file(journal, json.dumps([name, condition]).encode())
                    transaction.managed_journals.append(journal)
                    self._member(name).unlink()
                return
            transaction.project(name, row, None)
            transaction.obsolete.append(self._state / row["payload"])

    def update_metadata(self, name, *, if_generation_match, if_metageneration_match,
                        custom_time=None, metadata=None):
        name = self._key(name)
        generation = version(if_generation_match, optional=False)
        metageneration = version(if_metageneration_match, optional=False)
        custom_time = utc(custom_time)
        with storage_call("patch"), _transactions(self) as transactions:
            transaction = transactions[str(self._database)]
            row = self._row(transaction, name)
            check_version(row["generation"], generation)
            check_version(row["metageneration"], metageneration)
            previous = self._metadata(row).custom_time
            if custom_time is not None and previous is not None and custom_time < previous:
                raise ValueError("Custom-Time cannot move backwards; use rewrite")
            transaction.execute("""UPDATE objects SET metageneration=?, custom_time=?, metadata=?
                                   WHERE name=?""",
                                (str(int(row["metageneration"]) + 1),
                                 (custom_time or previous).isoformat() if custom_time or previous else None,
                                 json.dumps(metadata) if metadata is not None else row["metadata"], name))
            return self._metadata(self._row(transaction, name))

    def get_lifecycle(self):
        with storage_call("lifecycle_read"), _transactions(self) as transactions:
            row = transactions[str(self._database)].execute("SELECT * FROM bucket").fetchone()
            return BucketLifecycle(str(row["metageneration"]), json.loads(row["lifecycle"]))

    def update_lifecycle(self, rules, *, if_metageneration_match):
        condition = version(if_metageneration_match, optional=False)
        encoded = json.dumps(rules, allow_nan=False)
        with storage_call("lifecycle_update"), _transactions(self) as transactions:
            transaction = transactions[str(self._database)]
            row = transaction.execute("SELECT * FROM bucket").fetchone()
            check_version(str(row["metageneration"]), condition)
            next_version = row["metageneration"] + 1
            transaction.execute("UPDATE bucket SET metageneration=?, lifecycle=? WHERE id=1",
                                (next_version, encoded))
            return BucketLifecycle(str(next_version), json.loads(encoded))


class LocalBucketReader(LocalGCSMock):
    """Open existing metadata without initialization or journal replay."""

    readonly = True
