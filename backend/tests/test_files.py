import os
import posixpath
import socket
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import paramiko
from fastapi.testclient import TestClient

from app.main import app
from app.schemas import LoginReq
from app.services import session_store
from app.services.files import (
    ARCHIVE_CHUNK_SIZE,
    ArchiveOperationCancelled,
    FileService,
)
from app.services.remote_archives import RemoteArchiveOutcome
from app.services.ssh import connect_ssh


class FakeSFTP:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.created: list[str] = []
        self.removed: list[str] = []

    def __enter__(self) -> "FakeSFTP":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def close(self) -> None:
        return None

    def listdir_attr(self, path: str) -> list[SimpleNamespace]:
        directory = self.root / path.lstrip("/")
        if not directory.is_dir():
            raise FileNotFoundError(path)
        entries: list[SimpleNamespace] = []
        for child in directory.iterdir():
            info = child.stat()
            entries.append(
                SimpleNamespace(
                    filename=child.name,
                    st_mode=info.st_mode,
                    st_size=info.st_size,
                    st_mtime=info.st_mtime,
                )
            )
        return entries

    def listdir(self, path: str) -> list[str]:
        directory = self.root / path.lstrip("/")
        if not directory.is_dir():
            raise FileNotFoundError(path)
        return [item.name for item in directory.iterdir()]

    def mkdir(self, path: str) -> None:
        self.created.append(path)
        (self.root / path.lstrip("/")).mkdir()

    def lstat(self, path: str) -> SimpleNamespace:
        target = self.root / path.lstrip("/")
        if not target.exists():
            raise FileNotFoundError(path)
        info = target.stat()
        return SimpleNamespace(st_mode=info.st_mode)

    def remove(self, path: str) -> None:
        target = self.root / path.lstrip("/")
        if target.is_dir():
            raise IsADirectoryError(path)
        if target.name == "locked.txt":
            raise PermissionError(path)
        target.unlink()
        self.removed.append(path)

    def rmdir(self, path: str) -> None:
        target = self.root / path.lstrip("/")
        target.rmdir()
        self.removed.append(path)


class FakeConnection:
    def __init__(self, sftp: FakeSFTP) -> None:
        self.sftp = sftp
        self.closed = False

    def open_sftp(self) -> FakeSFTP:
        return self.sftp

    def close(self) -> None:
        self.closed = True


class LocalSFTPHandle(paramiko.SFTPHandle):
    def __init__(self, flags: int, target: Path) -> None:
        super().__init__(flags)
        if flags & (os.O_WRONLY | os.O_RDWR):
            mode = "wb" if flags & os.O_TRUNC else "r+b"
            self.writefile = target.open(mode)
        else:
            self.readfile = target.open("rb")


class LocalSFTPInterface(paramiko.SFTPServerInterface):
    def __init__(self, server: paramiko.ServerInterface, root: str) -> None:
        self.root = Path(root)

    def _path(self, path: str) -> Path:
        normalized = posixpath.normpath("/" + path.replace("\\", "/"))
        return self.root.joinpath(
            *[part for part in normalized.split("/") if part]
        )

    def list_folder(self, path: str) -> list[paramiko.SFTPAttributes]:
        try:
            attributes: list[paramiko.SFTPAttributes] = []
            for item in self._path(path).iterdir():
                info = paramiko.SFTPAttributes.from_stat(item.stat())
                info.filename = item.name
                attributes.append(info)
            return attributes
        except FileNotFoundError:
            return paramiko.SFTP_NO_SUCH_FILE
        except PermissionError:
            return paramiko.SFTP_PERMISSION_DENIED

    def stat(self, path: str) -> paramiko.SFTPAttributes:
        try:
            return paramiko.SFTPAttributes.from_stat(self._path(path).stat())
        except FileNotFoundError:
            return paramiko.SFTP_NO_SUCH_FILE
        except PermissionError:
            return paramiko.SFTP_PERMISSION_DENIED

    def lstat(self, path: str) -> paramiko.SFTPAttributes:
        return self.stat(path)

    def open(
        self,
        path: str,
        flags: int,
        attr: paramiko.SFTPAttributes,
    ) -> LocalSFTPHandle | int:
        try:
            target = self._path(path)
            if flags & os.O_CREAT:
                target.parent.mkdir(parents=True, exist_ok=True)
            return LocalSFTPHandle(flags, target)
        except FileNotFoundError:
            return paramiko.SFTP_NO_SUCH_FILE
        except PermissionError:
            return paramiko.SFTP_PERMISSION_DENIED
        except OSError:
            return paramiko.SFTP_FAILURE

    def mkdir(
        self,
        path: str,
        attr: paramiko.SFTPAttributes,
    ) -> int:
        try:
            self._path(path).mkdir()
            return paramiko.SFTP_OK
        except PermissionError:
            return paramiko.SFTP_PERMISSION_DENIED
        except OSError:
            return paramiko.SFTP_FAILURE

    def remove(self, path: str) -> int:
        try:
            self._path(path).unlink()
            return paramiko.SFTP_OK
        except FileNotFoundError:
            return paramiko.SFTP_NO_SUCH_FILE
        except PermissionError:
            return paramiko.SFTP_PERMISSION_DENIED
        except OSError:
            return paramiko.SFTP_FAILURE

    def rmdir(self, path: str) -> int:
        try:
            self._path(path).rmdir()
            return paramiko.SFTP_OK
        except FileNotFoundError:
            return paramiko.SFTP_NO_SUCH_FILE
        except PermissionError:
            return paramiko.SFTP_PERMISSION_DENIED
        except OSError:
            return paramiko.SFTP_FAILURE


class LocalSFTPServer(paramiko.ServerInterface):
    def __init__(self, root: Path) -> None:
        self.root = root
        self.listener: socket.socket | None = None
        self.transport: paramiko.Transport | None = None
        self.thread: threading.Thread | None = None

    def check_auth_password(self, username: str, password: str) -> int:
        if username == "tester" and password == "test-password":
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def get_allowed_auths(self, username: str) -> str:
        return "password"

    def check_channel_request(self, kind: str, chanid: int) -> int:
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    @property
    def port(self) -> int:
        if self.listener is None:
            raise RuntimeError("SFTP server is not running")
        return self.listener.getsockname()[1]

    def start(self) -> "LocalSFTPServer":
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        return self

    def _serve(self) -> None:
        if self.listener is None:
            return
        connection, _ = self.listener.accept()
        transport = paramiko.Transport(connection)
        transport.add_server_key(paramiko.RSAKey.generate(2048))
        transport.set_subsystem_handler(
            "sftp",
            paramiko.SFTPServer,
            LocalSFTPInterface,
            root=str(self.root),
        )
        transport.start_server(server=self)
        self.transport = transport

    def close(self) -> None:
        if self.transport is not None:
            self.transport.close()
        if self.listener is not None:
            self.listener.close()
        if self.thread is not None:
            self.thread.join(timeout=2)


class FileServiceTests(unittest.TestCase):
    def test_local_service_lists_creates_and_deletes_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "logs").mkdir()
            (root / "app.log").write_text("test", encoding="utf-8")
            service = FileService(local_root=root)

            listing = service.list("local", "/", None)
            self.assertEqual([entry.name for entry in listing.entries], ["logs", "app.log"])
            self.assertEqual(listing.entries[0].type, "dir")
            self.assertEqual(listing.entries[1].type, "file")

            created = service.mkdir("local", "/", "backups", None)
            self.assertEqual(created.path, "/backups")
            self.assertTrue((root / "backups").is_dir())

            deleted = service.delete(
                "local",
                "/",
                ["app.log"],
                None,
            )
            self.assertEqual(deleted.deleted, ["app.log"])
            self.assertEqual(deleted.failed, [])
            self.assertFalse((root / "app.log").exists())

            nested = root / "backups" / "nested"
            nested.mkdir(parents=True)
            (nested / "data.bin").write_bytes(b"data")
            refused = service.delete(
                "local",
                "/",
                ["backups"],
                None,
                recursive=False,
            )
            self.assertEqual(refused.deleted, [])
            self.assertEqual(refused.failed[0].name, "backups")
            self.assertTrue(nested.is_dir())

            removed = service.delete(
                "local",
                "/",
                ["backups"],
                None,
                recursive=True,
            )
            self.assertEqual(removed.deleted, ["backups"])
            self.assertEqual(removed.failed, [])
            self.assertFalse((root / "backups").exists())

    def test_local_rename_compress_and_extract_zip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "logs").mkdir()
            (root / "logs" / "one.log").write_text("one", encoding="utf-8")
            service = FileService(local_root=root)

            renamed = service.rename(
                "local",
                "/",
                "logs",
                "archive",
                None,
            )
            self.assertEqual(renamed.path, "/archive")
            self.assertTrue((root / "archive" / "one.log").is_file())

            archive = service.compress(
                "local",
                "/",
                ["archive"],
                "bundle.zip",
                None,
            )
            self.assertEqual(archive.path, "/bundle.zip")
            with zipfile.ZipFile(root / "bundle.zip") as bundled:
                self.assertIn("archive/one.log", bundled.namelist())

            extracted = service.extract(
                "local",
                "/",
                "bundle.zip",
                "/restored",
                None,
                output_name="business-data",
            )
            self.assertEqual(extracted.destination, "/restored/business-data")
            self.assertTrue((root / "bundle.zip").is_file())
            self.assertEqual(
                (root / "restored" / "business-data" / "one.log").read_text(
                    encoding="utf-8",
                ),
                "one",
            )

    def test_rejects_zip_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with zipfile.ZipFile(root / "unsafe.zip", "w") as archive:
                archive.writestr("../escaped.txt", "no")
            service = FileService(local_root=root)

            with self.assertRaises(Exception) as raised:
                service.extract(
                    "local",
                    "/",
                    "unsafe.zip",
                    "/output",
                    None,
                )
            self.assertEqual(getattr(raised.exception, "message", ""), "压缩包包含不安全的路径")
            self.assertFalse((root / "escaped.txt").exists())

    def test_progress_zip_operations_preserve_partial_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            payload = os.urandom(ARCHIVE_CHUNK_SIZE * 3 + 17)
            (root / "large.bin").write_bytes(payload)
            service = FileService(local_root=root)

            stages: list[str] = []
            completed = service.compress_with_progress(
                "local",
                "/",
                ["large.bin"],
                "complete.zip",
                None,
                lambda stage, _done, _total: stages.append(stage),
                lambda: False,
            )
            self.assertEqual(completed.path, "/complete.zip")
            self.assertIn("compressing", stages)
            with zipfile.ZipFile(root / "complete.zip") as archive:
                self.assertEqual(
                    archive.read("large.bin"),
                    payload,
                )

            cancel = {"set": False}

            def cancel_after_first_chunk(
                stage: str,
                done: int,
                _total: int,
            ) -> None:
                if stage in {"compressing", "extracting"} and done > 0:
                    cancel["set"] = True

            with self.assertRaises(ArchiveOperationCancelled) as stopped:
                service.compress_with_progress(
                    "local",
                    "/",
                    ["large.bin"],
                    "partial.zip",
                    None,
                    cancel_after_first_chunk,
                    lambda: cancel["set"],
                )
            self.assertEqual(stopped.exception.output_path, "/partial.zip")
            self.assertTrue((root / "partial.zip").is_file())
            with zipfile.ZipFile(root / "partial.zip") as archive:
                self.assertIn("large.bin", archive.namelist())

            source_zip = root / "large-source.zip"
            with zipfile.ZipFile(
                source_zip,
                "w",
                compression=zipfile.ZIP_STORED,
            ) as archive:
                archive.writestr("large.bin", payload)
            cancel["set"] = False

            with self.assertRaises(ArchiveOperationCancelled):
                service.extract_with_progress(
                    "local",
                    "/",
                    "large-source.zip",
                    "/partial-output",
                    None,
                    "kept",
                    cancel_after_first_chunk,
                    lambda: cancel["set"],
                )
            partial_file = root / "partial-output" / "kept" / "large.bin"
            self.assertTrue(partial_file.is_file())
            self.assertGreater(partial_file.stat().st_size, 0)
            self.assertLess(partial_file.stat().st_size, len(payload))

    def test_local_trash_restores_and_permanently_deletes_items(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "report.txt").write_text("report", encoding="utf-8")
            (root / "logs").mkdir()
            (root / "logs" / "one.log").write_text("one", encoding="utf-8")
            service = FileService(local_root=root)

            trashed = service.trash(
                "local",
                "/",
                ["report.txt"],
                None,
            )
            self.assertEqual(trashed.trashed, ["report.txt"])
            self.assertFalse((root / "report.txt").exists())
            self.assertNotIn(
                ".opsdeck-trash",
                [entry.name for entry in service.list("local", "/", None).entries],
            )
            items = service.list_trash("local", None).entries
            self.assertEqual([item.name for item in items], ["report.txt"])

            restored = service.restore_trash("local", items[0].id, None)
            self.assertEqual(restored.path, "/report.txt")
            self.assertEqual(
                (root / "report.txt").read_text(encoding="utf-8"),
                "report",
            )

            service.trash("local", "/", ["logs"], None)
            item = service.list_trash("local", None).entries[0]
            service.delete_trash_item("local", item.id, None)
            self.assertEqual(service.list_trash("local", None).entries, [])
            self.assertFalse((root / "logs").exists())

            service.trash(
                "local",
                "/",
                ["report.txt"],
                None,
            )
            cleared = service.clear_trash("local", None)
            self.assertEqual(cleared.deleted, 1)
            self.assertEqual(service.list_trash("local", None).entries, [])


class FileApiTests(unittest.TestCase):
    def setUp(self) -> None:
        session_store.close_all()
        self.client = TestClient(app)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.remote_root = Path(self.temp_dir.name)
        (self.remote_root / "logs").mkdir()
        (self.remote_root / "logs" / "nested").mkdir()
        (self.remote_root / "logs" / "nested" / "child.txt").write_text(
            "child",
            encoding="utf-8",
        )
        (self.remote_root / "app.log").write_text("real", encoding="utf-8")
        (self.remote_root / "locked.txt").write_text("locked", encoding="utf-8")
        self.sftp = FakeSFTP(self.remote_root)
        self.connection = FakeConnection(self.sftp)
        session = session_store.create(
            LoginReq(
                host="127.0.0.1",
                user="tester",
                password="test-password",
            ),
            self.connection,  # type: ignore[arg-type]
        )
        self.headers = {"Authorization": f"Bearer {session.session_id}"}

    def tearDown(self) -> None:
        self.client.close()
        self.temp_dir.cleanup()

    def test_lists_real_server_directory(self) -> None:
        response = self.client.get(
            "/api/fs/list",
            params={"source": "srv-main", "path": "/"},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        entries = response.json()["data"]["entries"]
        self.assertEqual([entry["name"] for entry in entries], ["logs", "app.log", "locked.txt"])
        self.assertEqual(entries[0]["type"], "dir")
        self.assertEqual(entries[1]["type"], "file")

    def test_creates_directory_on_server(self) -> None:
        response = self.client.post(
            "/api/fs/mkdir",
            json={"source": "srv-main", "path": "/", "name": "backups"},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["path"], "/backups")
        self.assertTrue((self.remote_root / "backups").is_dir())

    def test_deletes_selected_files_and_reports_failures(self) -> None:
        response = self.client.post(
            "/api/fs/delete",
            json={
                "source": "srv-main",
                "path": "/",
                "names": ["app.log", "locked.txt", "logs"],
                "recursive": False,
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["deleted"], ["app.log"])
        self.assertEqual(
            [item["name"] for item in data["failed"]],
            ["locked.txt", "logs"],
        )
        self.assertFalse((self.remote_root / "app.log").exists())
        self.assertTrue((self.remote_root / "logs" / "nested").is_dir())

    def test_recursively_deletes_selected_directories(self) -> None:
        response = self.client.post(
            "/api/fs/delete",
            json={
                "source": "srv-main",
                "path": "/",
                "names": ["logs"],
                "recursive": True,
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["deleted"], ["logs"])
        self.assertEqual(data["failed"], [])
        self.assertFalse((self.remote_root / "logs").exists())

    def test_requires_login(self) -> None:
        response = self.client.get(
            "/api/fs/list",
            params={"source": "srv-main", "path": "/"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], 1002)

    def test_rejects_disconnected_or_unknown_server(self) -> None:
        response = self.client.get(
            "/api/fs/list",
            params={"source": "srv-db", "path": "/"},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], 2003)

    def test_rejects_parent_path_segments(self) -> None:
        response = self.client.get(
            "/api/fs/list",
            params={"source": "srv-main", "path": "/safe/../escape"},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], 3002)

    def test_normalizes_duplicate_separators(self) -> None:
        response = self.client.get(
            "/api/fs/list",
            params={"source": "srv-main", "path": "////"},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["path"], "/")


class RealSFTPFileApiTests(unittest.TestCase):
    def test_remote_sftp_fallback_reports_progress_and_keeps_partials(
        self,
    ) -> None:
        with (
            tempfile.TemporaryDirectory() as data_dir,
            tempfile.TemporaryDirectory() as temp_dir,
            patch.dict(os.environ, {"OPSDECK_DATA_DIR": data_dir}),
        ):
            root = Path(temp_dir)
            payload = os.urandom(ARCHIVE_CHUNK_SIZE * 3 + 23)
            (root / "large.bin").write_bytes(payload)
            server = LocalSFTPServer(root).start()
            request = LoginReq(
                host="127.0.0.1",
                port=server.port,
                user="tester",
                password="test-password",
            )
            connection = connect_ssh(request)
            session = session_store.create(request, connection)
            service = FileService()
            try:
                progress: list[tuple[str, int, int]] = []
                cancel = {"set": False}

                def stop_after_chunk(
                    stage: str,
                    done: int,
                    total: int,
                ) -> None:
                    progress.append((stage, done, total))
                    if stage in {"compressing", "extracting"} and done > 0:
                        cancel["set"] = True

                with patch(
                    "app.services.files.run_remote_archive",
                    return_value=RemoteArchiveOutcome(
                        status="failed",
                        runner_unavailable=True,
                    ),
                ):
                    with self.assertRaises(ArchiveOperationCancelled):
                        service.compress_with_progress(
                            session.server.id,
                            "/",
                            ["large.bin"],
                            "partial-remote.zip",
                            session,
                            stop_after_chunk,
                            lambda: cancel["set"],
                        )
                self.assertTrue((root / "partial-remote.zip").is_file())
                with zipfile.ZipFile(root / "partial-remote.zip") as archive:
                    self.assertIn("large.bin", archive.namelist())
                self.assertGreater(
                    max(done for _, done, _ in progress),
                    0,
                )

                with zipfile.ZipFile(
                    root / "remote-source.zip",
                    "w",
                    compression=zipfile.ZIP_STORED,
                ) as archive:
                    archive.writestr("large.bin", payload)
                cancel["set"] = False
                progress.clear()
                with patch(
                    "app.services.files.run_remote_archive",
                    return_value=RemoteArchiveOutcome(
                        status="failed",
                        runner_unavailable=True,
                    ),
                ):
                    with self.assertRaises(ArchiveOperationCancelled):
                        service.extract_with_progress(
                            session.server.id,
                            "/",
                            "remote-source.zip",
                            "/partial-output",
                            session,
                            "kept",
                            stop_after_chunk,
                            lambda: cancel["set"],
                        )
                partial_file = root / "partial-output" / "kept" / "large.bin"
                self.assertTrue(partial_file.is_file())
                self.assertGreater(partial_file.stat().st_size, 0)
                self.assertLess(partial_file.stat().st_size, len(payload))
                self.assertTrue(
                    any(stage == "extracting" for stage, _, _ in progress)
                )
            finally:
                session_store.close_all()
                server.close()

    def test_list_mkdir_and_delete_over_real_sftp(self) -> None:
        with (
            tempfile.TemporaryDirectory() as data_dir,
            tempfile.TemporaryDirectory() as temp_dir,
            patch.dict(os.environ, {"OPSDECK_DATA_DIR": data_dir}),
        ):
            root = Path(temp_dir)
            (root / "existing.log").write_text("existing", encoding="utf-8")
            server = LocalSFTPServer(root).start()
            request = LoginReq(
                host="127.0.0.1",
                port=server.port,
                user="tester",
                password="test-password",
            )
            connection = connect_ssh(request)
            session = session_store.create(request, connection)
            headers = {"Authorization": f"Bearer {session.session_id}"}
            client = TestClient(app)

            try:
                listing = client.get(
                    "/api/fs/list",
                    params={"source": "srv-main", "path": "/"},
                    headers=headers,
                )
                self.assertEqual(listing.status_code, 200, listing.text)
                self.assertEqual(
                    [entry["name"] for entry in listing.json()["data"]["entries"]],
                    ["existing.log"],
                )

                renamed = client.post(
                    "/api/fs/rename",
                    json={
                        "source": "srv-main",
                        "path": "/",
                        "name": "existing.log",
                        "newName": "renamed.log",
                    },
                    headers=headers,
                )
                self.assertEqual(renamed.status_code, 200, renamed.text)
                self.assertTrue((root / "renamed.log").is_file())

                compressed = client.post(
                    "/api/fs/compress",
                    json={
                        "source": "srv-main",
                        "path": "/",
                        "names": ["renamed.log"],
                        "archiveName": "bundle.zip",
                    },
                    headers=headers,
                )
                self.assertEqual(compressed.status_code, 200, compressed.text)
                self.assertTrue((root / "bundle.zip").is_file())

                extracted = client.post(
                    "/api/fs/extract",
                    json={
                        "source": "srv-main",
                        "path": "/",
                        "name": "bundle.zip",
                        "destination": "/restored",
                        "outputName": "business-data",
                    },
                    headers=headers,
                )
                self.assertEqual(extracted.status_code, 200, extracted.text)
                self.assertEqual(
                    extracted.json()["data"]["destination"],
                    "/restored/business-data",
                )
                self.assertTrue((root / "bundle.zip").is_file())
                self.assertFalse((root / "package.zip").exists())
                self.assertTrue(
                    (root / "restored" / "business-data" / "renamed.log").is_file(),
                )

                trashed = client.post(
                    "/api/fs/trash",
                    json={
                        "source": "srv-main",
                        "path": "/",
                        "names": ["renamed.log"],
                    },
                    headers=headers,
                )
                self.assertEqual(trashed.status_code, 200, trashed.text)
                self.assertFalse((root / "renamed.log").exists())
                trash_list = client.get(
                    "/api/fs/trash",
                    params={"source": "srv-main"},
                    headers=headers,
                )
                self.assertEqual(trash_list.status_code, 200, trash_list.text)
                trash_item = trash_list.json()["data"]["entries"][0]
                restored = client.post(
                    "/api/fs/trash/restore",
                    json={"source": "srv-main", "id": trash_item["id"]},
                    headers=headers,
                )
                self.assertEqual(restored.status_code, 200, restored.text)
                self.assertTrue((root / "renamed.log").is_file())

                second_trash = client.post(
                    "/api/fs/trash",
                    json={
                        "source": "srv-main",
                        "path": "/",
                        "names": ["bundle.zip"],
                    },
                    headers=headers,
                )
                self.assertEqual(second_trash.status_code, 200, second_trash.text)
                cleared = client.post(
                    "/api/fs/trash/clear",
                    json={"source": "srv-main"},
                    headers=headers,
                )
                self.assertEqual(cleared.status_code, 200, cleared.text)
                self.assertEqual(cleared.json()["data"]["deleted"], 1)
                self.assertFalse((root / "bundle.zip").exists())

                created = client.post(
                    "/api/fs/mkdir",
                    json={
                        "source": "srv-main",
                        "path": "/",
                        "name": "created",
                    },
                    headers=headers,
                )
                self.assertEqual(created.status_code, 200, created.text)
                self.assertTrue((root / "created").is_dir())

                (root / "created" / "nested").mkdir()
                (root / "created" / "nested" / "child.txt").write_text(
                    "child",
                    encoding="utf-8",
                )
                compressed_folder = client.post(
                    "/api/fs/compress",
                    json={
                        "source": "srv-main",
                        "path": "/",
                        "names": ["created"],
                        "archiveName": "folder.zip",
                    },
                    headers=headers,
                )
                self.assertEqual(
                    compressed_folder.status_code,
                    200,
                    compressed_folder.text,
                )
                (root / "merge" / "folder").mkdir(parents=True)
                merged = client.post(
                    "/api/fs/extract",
                    json={
                        "source": "srv-main",
                        "path": "/",
                        "name": "folder.zip",
                        "destination": "/merge",
                    },
                    headers=headers,
                )
                self.assertEqual(merged.status_code, 200, merged.text)
                self.assertEqual(
                    (root / "merge" / "folder" / "nested" / "child.txt")
                    .read_text(encoding="utf-8"),
                    "child",
                )
                recursive = client.post(
                    "/api/fs/delete",
                    json={
                        "source": "srv-main",
                        "path": "/",
                        "names": ["created"],
                        "recursive": True,
                    },
                    headers=headers,
                )
                self.assertEqual(recursive.status_code, 200, recursive.text)
                self.assertEqual(
                    recursive.json()["data"]["deleted"],
                    ["created"],
                )
                self.assertFalse((root / "created").exists())

                deleted = client.post(
                    "/api/fs/delete",
                    json={
                        "source": "srv-main",
                        "path": "/",
                        "names": ["renamed.log"],
                        "recursive": False,
                    },
                    headers=headers,
                )
                self.assertEqual(deleted.status_code, 200, deleted.text)
                self.assertEqual(deleted.json()["data"]["deleted"], ["renamed.log"])
                self.assertFalse((root / "renamed.log").exists())
            finally:
                session_store.remove(session.session_id)
                client.close()
                server.close()

