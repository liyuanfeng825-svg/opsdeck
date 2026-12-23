import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from app.services.remote_archives import _REMOTE_RUNNER


def runner_command(config: dict) -> list[str]:
    payload = base64.b64encode(
        json.dumps(config, ensure_ascii=True).encode("utf-8"),
    ).decode("ascii")
    return [
        sys.executable,
        "-c",
        _REMOTE_RUNNER,
        "ignored",
        payload,
    ]


def read_events(process: subprocess.Popen[str]):
    events = []
    assert process.stdout is not None
    for line in process.stdout:
        if line.startswith("__OPSDECK_ARCHIVE__ "):
            events.append(
                json.loads(line[len("__OPSDECK_ARCHIVE__ "):])
            )
    process.stdout.close()
    return events


class RemoteArchiveRunnerTests(unittest.TestCase):
    def test_local_runner_compresses_with_progress(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            payload = os.urandom(1024 * 1024 * 2 + 19)
            (root / "large.bin").write_bytes(payload)
            config = {
                "operation": "compress",
                "path": root.as_posix(),
                "names": ["large.bin"],
                "archiveName": "complete.zip",
                "cancelPath": (root / "cancel.flag").as_posix(),
            }
            process = subprocess.Popen(
                runner_command(config),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
            )
            events = read_events(process)
            code = process.wait(timeout=10)
            self.assertEqual(code, 0)
            progress = [
                event for event in events
                if event.get("type") == "progress"
            ]
            self.assertTrue(progress)
            self.assertEqual(progress[-1]["stage"], "compressing")
            self.assertEqual(progress[-1]["done"], len(payload))
            result = next(
                event for event in events
                if event.get("type") == "result"
            )
            self.assertEqual(result["status"], "success")
            with zipfile.ZipFile(root / "complete.zip") as archive:
                self.assertEqual(archive.read("large.bin"), payload)

    def test_local_runner_cancellation_keeps_valid_partial_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            payload = os.urandom(1024 * 1024 * 16 + 31)
            (root / "large.bin").write_bytes(payload)
            cancel_path = root / "cancel.flag"
            config = {
                "operation": "compress",
                "path": root.as_posix(),
                "names": ["large.bin"],
                "archiveName": "partial.zip",
                "cancelPath": cancel_path.as_posix(),
            }
            process = subprocess.Popen(
                runner_command(config),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
            )
            events = []
            assert process.stdout is not None
            for line in process.stdout:
                if not line.startswith("__OPSDECK_ARCHIVE__ "):
                    continue
                event = json.loads(
                    line[len("__OPSDECK_ARCHIVE__ "):]
                )
                events.append(event)
                if (
                    event.get("type") == "progress"
                    and event.get("done", 0) > 0
                ):
                    cancel_path.touch()
            process.stdout.close()
            code = process.wait(timeout=10)
            self.assertEqual(code, 130)
            result = next(
                event for event in events
                if event.get("type") == "result"
            )
            self.assertEqual(result["status"], "cancelled")
            with zipfile.ZipFile(root / "partial.zip") as archive:
                self.assertIsNone(archive.testzip())
                self.assertIn("large.bin", archive.namelist())

            cancel_path.unlink()
            (root / "source.zip").unlink(missing_ok=True)
            with zipfile.ZipFile(
                root / "source.zip",
                "w",
                compression=zipfile.ZIP_STORED,
            ) as archive:
                archive.writestr("large.bin", payload)
            destination = (root / "output").as_posix()
            config = {
                "operation": "extract",
                "path": root.as_posix(),
                "name": "source.zip",
                "destination": destination,
                "outputName": "renamed",
                "cancelPath": cancel_path.as_posix(),
            }
            process = subprocess.Popen(
                runner_command(config),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
            )
            events = []
            assert process.stdout is not None
            for line in process.stdout:
                if not line.startswith("__OPSDECK_ARCHIVE__ "):
                    continue
                event = json.loads(
                    line[len("__OPSDECK_ARCHIVE__ "):]
                )
                events.append(event)
                if (
                    event.get("type") == "progress"
                    and event.get("done", 0) > 0
                ):
                    cancel_path.touch()
            process.stdout.close()
            code = process.wait(timeout=10)
            self.assertEqual(code, 130)
            partial = root / "output" / "renamed" / "large.bin"
            self.assertTrue(partial.is_file())
            self.assertGreater(partial.stat().st_size, 0)
            self.assertLess(partial.stat().st_size, len(payload))


if __name__ == "__main__":
    unittest.main()
