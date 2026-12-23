import hashlib
import http.client
import importlib.util
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch


AGENT_PATH = (
    Path(__file__).resolve().parents[2]
    / "deploy"
    / "upload-agent"
    / "opsdeck_upload_agent.py"
)
SPEC = importlib.util.spec_from_file_location(
    "opsdeck_upload_agent_for_tests",
    AGENT_PATH,
)
assert SPEC is not None and SPEC.loader is not None
agent = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agent)


class DirectUploadAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.target = self.root / "target"
        self.target.mkdir()
        config_path = self.root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "publicUrl": "https://upload.example.test",
                    "allowedOrigins": ["https://ops.example.test"],
                    "proxyMode": True,
                    "stateDir": str(self.root / "state"),
                    "partBytes": 1024,
                    "checkpointBytes": 1024 * 1024,
                    "leaseSeconds": 120,
                    "ticketSeconds": 60,
                }
            ),
            encoding="utf-8",
        )
        self.config = agent.Config(config_path)
        self.state = agent.State(self.config)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _create(self, size: int = 2500) -> dict:
        return self.state.create(
            {
                "targetPath": str(self.target),
                "overwrite": False,
                "files": [{"relativePath": "nested/data.bin", "size": size}],
            }
        )

    def test_plain_http_requires_explicit_opt_in(self) -> None:
        config_path = self.root / "plain-http.json"
        payload = {
            "publicUrl": "http://192.168.10.167:18443",
            "allowedOrigins": ["http://192.168.10.167"],
            "listenHost": "0.0.0.0",
            "listenPort": 18443,
            "stateDir": str(self.root / "plain-state"),
        }
        config_path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(agent.AgentError):
            agent.Config(config_path)

        payload["allowInsecureHttp"] = True
        config_path.write_text(json.dumps(payload), encoding="utf-8")
        config = agent.Config(config_path)
        self.assertTrue(config.insecure_http)
        status = agent.control_main(config, "status", {})
        self.assertEqual(status["publicUrl"], payload["publicUrl"])
        self.assertTrue(status["insecureHttp"])
        self.assertTrue(status["downloadProgressSupported"])
        self.assertTrue(status["downloadCancellationSupported"])

    def test_download_control_actions_report_progress_and_cancel(self) -> None:
        source = self.root / "control.bin"
        source.write_bytes(b"control")
        created = self.state.create_download(
            {
                "sourcePath": str(source),
                "filename": "control.bin",
                "deleteAfter": True,
            }
        )
        status = agent.control_main(
            self.config,
            "get_download",
            {"downloadId": created["downloadId"]},
        )
        self.assertEqual(status["status"], "ready")
        self.assertEqual(status["doneBytes"], 0)

        cancelled = agent.control_main(
            self.config,
            "cancel_download",
            {"downloadId": created["downloadId"]},
        )
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertFalse(source.exists())

    def test_ticket_is_bound_expires_and_cannot_be_replayed(self) -> None:
        created = self._create()
        ticket = created["ticket"]
        consumed = self.state.consume(ticket["value"])
        digest = hashlib.sha256(b"first").hexdigest()
        state = self.state.accept_part(consumed, digest)
        self.assertEqual(state["doneBytes"], ticket["length"])
        with self.assertRaises(agent.AgentError) as replay:
            self.state.consume(ticket["value"])
        self.assertEqual(replay.exception.code, "ticket_invalid")

        next_ticket = state["ticket"]
        db = self.state.connect()
        try:
            db.execute(
                "UPDATE tickets SET expires_at=0 WHERE digest=?",
                (hashlib.sha256(next_ticket["value"].encode()).hexdigest(),),
            )
        finally:
            db.close()
        with self.assertRaises(agent.AgentError):
            self.state.consume(next_ticket["value"])

    def test_expired_lease_blocks_new_tickets_but_recover_can_renew(self) -> None:
        created = self._create()
        db = self.state.connect()
        try:
            db.execute(
                "UPDATE uploads SET lease_until=0 WHERE id=?",
                (created["uploadId"],),
            )
        finally:
            db.close()
        with self.assertRaises(agent.AgentError) as error:
            self.state.consume(created["ticket"]["value"])
        self.assertEqual(error.exception.code, "ticket_invalid")

        recovered = self.state.recover(created["uploadId"])
        self.assertTrue(recovered["ticket"]["value"])
        self.assertGreater(recovered["leaseUntil"], recovered["startedAt"])

    def test_started_part_finishes_after_lease_expires_but_gets_no_next_ticket(self) -> None:
        created = self._create()
        ticket = self.state.consume(created["ticket"]["value"])
        db = self.state.connect()
        try:
            db.execute(
                "UPDATE uploads SET lease_until=0 WHERE id=?",
                (created["uploadId"],),
            )
        finally:
            db.close()
        state = self.state.accept_part(ticket, hashlib.sha256(b"x").hexdigest())
        self.assertEqual(state["doneBytes"], ticket["length"])
        self.assertIsNone(state.get("ticket"))
        recovered = self.state.recover(created["uploadId"])
        self.assertEqual(recovered["ticket"]["offset"], ticket["length"])

    def test_restart_rolls_back_uncheckpointed_tail(self) -> None:
        created = self._create()
        ticket = self.state.consume(created["ticket"]["value"])
        self.state.accept_part(ticket, hashlib.sha256(b"x" * 1024).hexdigest())
        self.state.recover_after_restart()
        recovered = self.state.recover(created["uploadId"])
        self.assertEqual(recovered["doneBytes"], 0)
        self.assertEqual(recovered["ticket"]["offset"], 0)

    def test_http_upload_is_invisible_until_atomic_finalize(self) -> None:
        created = self._create()
        server = agent.UploadHTTPServer(
            ("127.0.0.1", 0),
            self.config,
            self.state,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        data = bytes(index % 251 for index in range(2500))
        final_path = self.target / "nested" / "data.bin"
        try:
            ticket = created["ticket"]
            offset = 0
            while ticket is not None:
                chunk = data[offset : offset + ticket["length"]]
                connection = http.client.HTTPConnection(
                    "127.0.0.1",
                    server.server_port,
                    timeout=5,
                )
                connection.request(
                    "PUT",
                    "/v1/parts",
                    body=chunk,
                    headers={
                        "Authorization": f"OpsDeck-Upload {ticket['value']}",
                        "Origin": "https://ops.example.test",
                    },
                )
                response = connection.getresponse()
                payload = json.loads(response.read())
                connection.close()
                self.assertEqual(response.status, 200, payload)
                self.assertEqual(
                    payload["partSha256"],
                    hashlib.sha256(chunk).hexdigest(),
                )
                self.assertEqual(
                    response.getheader("Access-Control-Allow-Origin"),
                    "https://ops.example.test",
                )
                offset += len(chunk)
                ticket = payload.get("ticket")
                self.assertFalse(final_path.exists())

            completed = self.state.finalize(created["uploadId"])
            self.assertEqual(completed["status"], "success")
            self.assertEqual(final_path.read_bytes(), data)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_browser_cors_preflight_has_a_valid_status_line(self) -> None:
        server = agent.UploadHTTPServer(
            ("127.0.0.1", 0),
            self.config,
            self.state,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for path, method in (
                ("/v1/parts", "PUT"),
                ("/v1/download", "GET"),
            ):
                connection = http.client.HTTPConnection(
                    "127.0.0.1",
                    server.server_port,
                    timeout=5,
                )
                connection.request(
                    "OPTIONS",
                    path,
                    headers={
                        "Origin": "https://ops.example.test",
                        "Access-Control-Request-Method": method,
                        "Access-Control-Request-Headers": (
                            "authorization,content-type"
                        ),
                    },
                )
                response = connection.getresponse()
                response.read()
                connection.close()
                self.assertEqual(response.status, 204)
                self.assertEqual(
                    response.getheader("Access-Control-Allow-Origin"),
                    "https://ops.example.test",
                )
                self.assertIn(
                    method,
                    response.getheader("Access-Control-Allow-Methods"),
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_small_files_share_one_http_part_without_losing_boundaries(self) -> None:
        contents = [
            bytes(index % 241 for index in range(350)),
            bytes(index % 233 for index in range(450)),
            bytes(index % 227 for index in range(500)),
        ]
        created = self.state.create(
            {
                "targetPath": str(self.target),
                "overwrite": False,
                "batchUploads": True,
                "files": [
                    {
                        "relativePath": f"nested/file-{index}.bin",
                        "size": len(data),
                    }
                    for index, data in enumerate(contents)
                ],
            }
        )
        first_ticket = created["ticket"]
        self.assertEqual(
            first_ticket["segments"],
            [
                {"fileIndex": 0, "offset": 0, "length": 350},
                {"fileIndex": 1, "offset": 0, "length": 450},
                {"fileIndex": 2, "offset": 0, "length": 224},
            ],
        )

        server = agent.UploadHTTPServer(
            ("127.0.0.1", 0),
            self.config,
            self.state,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        request_count = 0
        ticket = first_ticket
        try:
            while ticket is not None:
                body = b"".join(
                    contents[segment["fileIndex"]][
                        segment["offset"] :
                        segment["offset"] + segment["length"]
                    ]
                    for segment in ticket["segments"]
                )
                conn = http.client.HTTPConnection(
                    "127.0.0.1",
                    server.server_port,
                    timeout=5,
                )
                conn.request(
                    "PUT",
                    "/v1/parts",
                    body=body,
                    headers={
                        "Authorization": f"OpsDeck-Upload {ticket['value']}",
                        "Origin": "https://ops.example.test",
                    },
                )
                response = conn.getresponse()
                payload = json.loads(response.read())
                conn.close()
                self.assertEqual(response.status, 200, payload)
                self.assertEqual(
                    payload["partSha256"],
                    hashlib.sha256(body).hexdigest(),
                )
                request_count += 1
                ticket = payload.get("ticket")

            self.assertEqual(request_count, 2)
            completed = self.state.finalize(created["uploadId"])
            self.assertEqual(completed["status"], "success")
            for index, data in enumerate(contents):
                path = self.target / "nested" / f"file-{index}.bin"
                self.assertEqual(path.read_bytes(), data)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_cancel_removes_staging_and_revokes_ticket(self) -> None:
        created = self._create()
        staging = list((self.target / "nested").glob("*.part"))
        self.assertEqual(len(staging), 1)
        cancelled = self.state.cancel(created["uploadId"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertFalse(staging[0].exists())
        with self.assertRaises(agent.AgentError):
            self.state.consume(created["ticket"]["value"])

    def test_cleanup_removes_only_stale_orphan_download_archives(self) -> None:
        stale = (
            self.config.download_staging_dir
            / "opsdeck-download-orphan-old.tar.gz"
        )
        fresh = (
            self.config.download_staging_dir
            / "opsdeck-download-orphan-new.tar.gz"
        )
        stale.write_bytes(b"stale")
        fresh.write_bytes(b"fresh")
        stale_time = time.time() - self.config.retention_seconds - 10
        os.utime(stale, (stale_time, stale_time))
        db = self.state.connect()
        try:
            self.state._cleanup_downloads(db)
        finally:
            db.close()

        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_initialize_migrates_existing_download_progress_columns(self) -> None:
        state_dir = self.root / "legacy-state"
        state_dir.mkdir()
        db = sqlite3.connect(state_dir / "state.sqlite3")
        try:
            db.execute(
                "CREATE TABLE downloads ("
                "id TEXT PRIMARY KEY, filename TEXT NOT NULL, "
                "source_path TEXT NOT NULL, size INTEGER NOT NULL, "
                "source_mtime_ns INTEGER NOT NULL DEFAULT 0, "
                "delete_after INTEGER NOT NULL, created_at REAL NOT NULL, "
                "expires_at REAL NOT NULL, used_at REAL, "
                "session_digest TEXT, session_expires_at REAL, "
                "completed_at REAL)"
            )
            db.commit()
        finally:
            db.close()
        config_path = self.root / "legacy-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "publicUrl": "https://upload.example.test",
                    "allowedOrigins": ["https://ops.example.test"],
                    "proxyMode": True,
                    "stateDir": str(state_dir),
                }
            ),
            encoding="utf-8",
        )
        legacy_state = agent.State(agent.Config(config_path))
        db = legacy_state.connect()
        try:
            columns = {
                row["name"]
                for row in db.execute("PRAGMA table_info(downloads)").fetchall()
            }
        finally:
            db.close()
        self.assertIn("cancelled_at", columns)
        self.assertIn("sent_bytes", columns)

    def test_download_exchanges_ticket_for_resumable_range_session(self) -> None:
        source = self.root / "report.bin"
        data = bytes(index % 239 for index in range(2 * 1024 * 1024 + 17))
        source.write_bytes(data)
        download = self.state.create_download(
            {
                "sourcePath": str(source),
                "filename": "report.bin",
                "deleteAfter": True,
            }
        )
        initial_status = self.state.download_status(download["downloadId"])
        self.assertEqual(initial_status["status"], "ready")
        self.assertEqual(initial_status["doneBytes"], 0)
        self.assertEqual(initial_status["totalBytes"], len(data))
        server = agent.UploadHTTPServer(
            ("127.0.0.1", 0),
            self.config,
            self.state,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection(
                "127.0.0.1",
                server.server_port,
                timeout=10,
            )
            body = (
                "ticket="
                + agent.quote(download["ticket"], safe="")
                + "&downloadId="
                + agent.quote(download["downloadId"], safe="")
            )
            connection.request(
                "POST",
                "/v1/download/session",
                body=body,
                headers={
                    "Origin": "https://ops.example.test",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            exchange = connection.getresponse()
            exchange.read()
            self.assertEqual(exchange.status, 303)
            self.assertEqual(
                exchange.getheader("Location"),
                f"/v1/download/{download['downloadId']}",
            )
            cookie = exchange.getheader("Set-Cookie", "").partition(";")[0]
            self.assertIn("HttpOnly", exchange.getheader("Set-Cookie", ""))
            self.assertTrue(cookie)

            split = 700_000
            connection.request(
                "GET",
                f"/v1/download/{download['downloadId']}",
                headers={
                    "Cookie": cookie,
                    "Origin": "https://ops.example.test",
                    "Range": f"bytes=0-{split - 1}",
                },
            )
            first = connection.getresponse()
            first_body = first.read()
            self.assertEqual(first.status, 206)
            self.assertEqual(first_body, data[:split])
            self.assertIn(
                "bytes 0-",
                first.getheader("Content-Range", ""),
            )
            self.assertTrue(first.getheader("ETag"))
            self.assertTrue(source.exists())
            progress = self.state.download_status(download["downloadId"])
            self.assertEqual(progress["status"], "transferring")
            self.assertEqual(progress["doneBytes"], split)
            etag = first.getheader("ETag")
            self.assertIn(
                "Max-Age=",
                first.getheader("Set-Cookie", ""),
            )

            connection.request(
                "GET",
                f"/v1/download/{download['downloadId']}",
                headers={
                    "Cookie": cookie,
                    "Origin": "https://ops.example.test",
                    "Range": f"bytes={split}-",
                    "If-Range": etag,
                },
            )
            remainder = connection.getresponse()
            remainder_body = remainder.read()
            self.assertEqual(remainder.status, 206)
            self.assertEqual(remainder_body, data[split:])
            self.assertIn(
                "report.bin",
                remainder.getheader("Content-Disposition", ""),
            )
            progress = self.state.download_status(download["downloadId"])
            self.assertEqual(progress["status"], "transferring")
            self.assertEqual(progress["doneBytes"], len(data))
            self.assertEqual(
                remainder.getheader("Access-Control-Allow-Origin"),
                "https://ops.example.test",
            )
            # A range that merely ends at EOF does not prove that earlier
            # bytes were received; keep generated archives for a later resume.
            self.assertTrue(source.exists())
            connection.request(
                "GET",
                f"/v1/download/{download['downloadId']}",
                headers={
                    "Cookie": cookie,
                    "Origin": "https://ops.example.test",
                    "Range": "bytes=0-",
                    "If-Range": etag,
                },
            )
            complete = connection.getresponse()
            self.assertEqual(complete.status, 206)
            self.assertEqual(complete.read(), data)
            deadline = time.monotonic() + 1
            while source.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(source.exists())
            completed_status = self.state.download_status(
                download["downloadId"]
            )
            self.assertEqual(completed_status["status"], "success")
            self.assertEqual(completed_status["doneBytes"], len(data))

            connection.request(
                "POST",
                "/v1/download/session",
                body=body,
                headers={
                    "Origin": "https://ops.example.test",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            replay = connection.getresponse()
            self.assertEqual(replay.status, 401)
            replay.read()
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_download_can_be_cancelled_while_streaming(self) -> None:
        source = self.root / "streaming.bin"
        size = 64 * 1024 * 1024
        with source.open("wb") as handle:
            handle.truncate(size)
        download = self.state.create_download(
            {
                "sourcePath": str(source),
                "filename": "streaming.bin",
                "deleteAfter": True,
            }
        )
        server = agent.UploadHTTPServer(
            ("127.0.0.1", 0),
            self.config,
            self.state,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection(
            "127.0.0.1",
            server.server_port,
            timeout=10,
        )
        try:
            body = (
                "ticket="
                + agent.quote(download["ticket"], safe="")
                + "&downloadId="
                + agent.quote(download["downloadId"], safe="")
            )
            connection.request(
                "POST",
                "/v1/download/session",
                body=body,
                headers={
                    "Origin": "https://ops.example.test",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            exchange = connection.getresponse()
            exchange.read()
            cookie = exchange.getheader("Set-Cookie", "").partition(";")[0]

            with (
                patch.object(agent, "BUFFER_BYTES", 64 * 1024),
                patch.object(
                    agent,
                    "DOWNLOAD_CANCEL_CHECK_BYTES",
                    64 * 1024,
                ),
            ):
                connection.request(
                    "GET",
                    f"/v1/download/{download['downloadId']}",
                    headers={
                        "Cookie": cookie,
                        "Origin": "https://ops.example.test",
                    },
                )
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                received = len(response.read(64 * 1024))

                cancelled = self.state.cancel_download(
                    download["downloadId"]
                )
                self.assertEqual(cancelled["status"], "cancelled")

                try:
                    received += len(response.read())
                except http.client.IncompleteRead as exc:
                    received += len(exc.partial)

            self.assertLess(received, size)
            final_status = self.state.download_status(download["downloadId"])
            self.assertEqual(final_status["status"], "cancelled")
            self.assertLess(final_status["doneBytes"], size)
            self.assertFalse(source.exists())

            verify_connection = http.client.HTTPConnection(
                "127.0.0.1",
                server.server_port,
                timeout=10,
            )
            try:
                verify_connection.request(
                    "GET",
                    f"/v1/download/{download['downloadId']}",
                    headers={
                        "Cookie": cookie,
                        "Origin": "https://ops.example.test",
                    },
                )
                rejected = verify_connection.getresponse()
                rejected.read()
                self.assertEqual(rejected.status, 401)
            finally:
                verify_connection.close()
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_download_rejects_a_source_changed_after_prepare(self) -> None:
        source = self.root / "changing.bin"
        source.write_bytes(b"a" * 1024)
        original_stat = source.stat()
        download = self.state.create_download(
            {
                "sourcePath": str(source),
                "filename": "changing.bin",
                "deleteAfter": False,
            }
        )
        server = agent.UploadHTTPServer(
            ("127.0.0.1", 0),
            self.config,
            self.state,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection(
            "127.0.0.1",
            server.server_port,
            timeout=10,
        )
        try:
            body = (
                "ticket="
                + agent.quote(download["ticket"], safe="")
                + "&downloadId="
                + agent.quote(download["downloadId"], safe="")
            )
            connection.request(
                "POST",
                "/v1/download/session",
                body=body,
                headers={
                    "Origin": "https://ops.example.test",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            exchange = connection.getresponse()
            exchange.read()
            cookie = exchange.getheader("Set-Cookie", "").partition(";")[0]

            source.write_bytes(b"b" * 1024)
            os.utime(
                source,
                ns=(
                    original_stat.st_atime_ns,
                    original_stat.st_mtime_ns + 1_000_000_000,
                ),
            )
            connection.request(
                "GET",
                f"/v1/download/{download['downloadId']}",
                headers={
                    "Cookie": cookie,
                    "Origin": "https://ops.example.test",
                    "Range": "bytes=512-1023",
                },
            )
            changed = connection.getresponse()
            payload = json.loads(changed.read())

            self.assertEqual(changed.status, 409)
            self.assertEqual(payload["code"], "source_changed")
            self.assertEqual(source.read_bytes(), b"b" * 1024)
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
