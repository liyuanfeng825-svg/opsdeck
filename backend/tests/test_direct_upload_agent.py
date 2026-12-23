import hashlib
import http.client
import importlib.util
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path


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

    def test_download_streams_directly_and_consumes_one_time_ticket(self) -> None:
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
            connection.request(
                "GET",
                "/v1/download",
                headers={
                    "Authorization": f"OpsDeck-Download {download['ticket']}",
                    "Origin": "https://ops.example.test",
                },
            )
            response = connection.getresponse()
            received = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(received, data)
            self.assertEqual(
                response.getheader("Content-Length"),
                str(len(data)),
            )
            self.assertEqual(
                response.getheader("Access-Control-Allow-Origin"),
                "https://ops.example.test",
            )
            self.assertIn(
                "report.bin",
                response.getheader("Content-Disposition", ""),
            )
            deadline = time.monotonic() + 1
            while source.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(source.exists())

            connection.request(
                "GET",
                "/v1/download",
                headers={
                    "Authorization": f"OpsDeck-Download {download['ticket']}",
                    "Origin": "https://ops.example.test",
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


if __name__ == "__main__":
    unittest.main()
