import shlex
import unittest
from threading import Event

from app.core.errors import ApiError, ErrorCode
from app.services.direct_rsync import (
    DirectRsyncExecutor,
    build_direct_copy_command,
    build_extract_directory_command,
    build_local_stage_copy_command,
    build_pack_directory_command,
    build_pack_items_command,
)


class FakeChannel:
    def __init__(self, exit_code):
        self.exit_code = exit_code

    def recv_exit_status(self):
        return self.exit_code


class BufferedChannel:
    def __init__(self, chunks=None, exit_code=0):
        self.chunks = list(chunks or [])
        self.exit_code = exit_code
        self.closed = False

    def exit_status_ready(self):
        return not self.chunks

    def recv_ready(self):
        return bool(self.chunks)

    def recv(self, size):
        return self.chunks.pop(0)

    def close(self):
        self.closed = True

    def recv_exit_status(self):
        return self.exit_code


class FakeOutput:
    def __init__(self, data, exit_code, channel=None):
        self.data = data
        self.channel = channel or FakeChannel(exit_code)

    def read(self):
        return self.data


class FakeStdin:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, data=b"", exit_code=0, channel=None):
        self.stdin = FakeStdin()
        self.stdout = FakeOutput(data, exit_code, channel)
        self.commands = []

    def exec_command(self, command):
        self.commands.append(command)
        return self.stdin, self.stdout, None


class FakeSession:
    def __init__(self, connection):
        self.connection = connection

    def get_connection(self, server_id):
        if self.connection is None:
            raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
        return self.connection


class DirectRsyncCommandTests(unittest.TestCase):
    def test_builds_a_direct_copy_command(self) -> None:
        command = build_direct_copy_command(
            "/srv/source/report.txt",
            "/srv/target/report.txt",
            "10.0.0.20",
            2222,
            "receiver",
        )

        arguments = shlex.split(command)
        self.assertEqual(arguments[0], "rsync")
        self.assertIn("--archive", arguments)
        self.assertIn("--ignore-existing", arguments)
        self.assertIn("--protect-args", arguments)
        self.assertIn("--info=progress2", arguments)
        self.assertIn("receiver@10.0.0.20:/srv/target/report.txt", arguments)
        self.assertIn("BatchMode=yes", command)
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertIn("IdentitiesOnly=yes", command)
        self.assertIn(".ssh/opsdeck_direct_ed25519", command)
        self.assertIn("-p 2222", command)

    def test_preserves_spaces_quotes_and_shell_characters_in_paths(self) -> None:
        source_path = "/srv/source/- report 'final'; copy.txt"
        target_path = "/srv/target/a folder & $HOME/report.txt"

        command = build_direct_copy_command(
            source_path,
            target_path,
            "10.0.0.20",
            22,
            "receiver",
        )

        arguments = shlex.split(command)
        self.assertEqual(arguments[-2], source_path)
        self.assertEqual(
            arguments[-1],
            f"receiver@10.0.0.20:{target_path}",
        )

    def test_rejects_relative_paths(self) -> None:
        with self.assertRaises(ValueError):
            build_direct_copy_command(
                "report.txt",
                "/srv/target/report.txt",
                "10.0.0.20",
                22,
                "receiver",
            )

    def test_rejects_null_characters(self) -> None:
        with self.assertRaises(ValueError):
            build_direct_copy_command(
                "/srv/source/\x00report.txt",
                "/srv/target/report.txt",
                "10.0.0.20",
                22,
                "receiver",
            )

    def test_builds_directory_pack_command(self) -> None:
        command = build_pack_directory_command(
            "/home/dataset",
            "course",
            "/tmp/opsdeck-transfer-task-1.tar.gz",
        )

        arguments = shlex.split(command)
        self.assertEqual(arguments[0], "tar")
        self.assertIn("--use-compress-program=gzip -1", arguments)
        self.assertIn("-C", arguments)
        self.assertIn("/tmp/opsdeck-transfer-task-1.tar.gz", arguments)
        self.assertEqual(arguments[-2:], ["--", "course"])

    def test_builds_directory_extract_command(self) -> None:
        command = build_extract_directory_command(
            "/tmp/opsdeck-transfer-task-1.tar.gz",
            "/home/dataset/.opsdeck-transfer-task-1",
        )

        arguments = shlex.split(command)
        self.assertEqual(arguments[0], "tar")
        self.assertIn("--extract", arguments)
        self.assertIn("--gzip", arguments)
        self.assertEqual(
            arguments[arguments.index("--file") + 1],
            "/tmp/opsdeck-transfer-task-1.tar.gz",
        )
        self.assertEqual(
            arguments[arguments.index("--directory") + 1],
            "/home/dataset/.opsdeck-transfer-task-1",
        )

    def test_packs_multiple_items_into_one_archive(self) -> None:
        command = build_pack_items_command(
            "/home/source dir",
            ["one file.txt", "reports", "-odd"],
            "/tmp/opsdeck-transfer-task-2.tar.gz",
        )

        arguments = shlex.split(command)
        self.assertEqual(arguments[0], "tar")
        self.assertEqual(
            arguments[arguments.index("--") + 1 :],
            ["one file.txt", "reports", "-odd"],
        )

    def test_builds_progress_aware_pack_command(self) -> None:
        command = build_pack_items_command(
            "/home/source dir",
            ["one file.txt", "reports", "-odd"],
            "/tmp/opsdeck-transfer-task-2.tar.gz",
            progress=True,
        )

        arguments = shlex.split(command)
        self.assertIn("--checkpoint=1024", arguments)
        self.assertTrue(
            any(
                argument.startswith("--checkpoint-action=")
                and "OPSDECK_PACK" in argument
                and "/proc/$PPID/io" in argument
                for argument in arguments
            )
        )

    def test_builds_progress_aware_extract_command(self) -> None:
        command = build_extract_directory_command(
            "/tmp/opsdeck-transfer-task-2.tar.gz",
            "/srv/target/.opsdeck-transfer-task-2",
            progress=True,
        )

        arguments = shlex.split(command)
        self.assertIn("--checkpoint=1024", arguments)
        self.assertTrue(
            any(
                argument.startswith("--checkpoint-action=")
                and "OPSDECK_UNPACK" in argument
                and "/proc/$PPID/io" in argument
                for argument in arguments
            )
        )

    def test_rejects_unsafe_pack_items(self) -> None:
        with self.assertRaises(ValueError):
            build_pack_items_command(
                "/home/source",
                ["../secret"],
                "/tmp/opsdeck-transfer-task-2.tar.gz",
            )

    def test_builds_local_same_server_copy_without_ssh(self) -> None:
        command = build_local_stage_copy_command(
            ["/srv/one file.txt", "/srv/course"],
            "/srv/target/.opsdeck-transfer-task-1",
        )
        arguments = shlex.split(command)
        self.assertEqual(arguments[0], "rsync")
        self.assertNotIn("--rsh", command)
        self.assertEqual(
            arguments[-1],
            "/srv/target/.opsdeck-transfer-task-1/",
        )

    def test_executor_waits_for_completion_and_returns_exit_code(self) -> None:
        connection = FakeConnection(b"copied\n", exit_code=0)
        session = FakeSession(connection)

        result = DirectRsyncExecutor().run(
            session,
            "source",
            "rsync source target",
        )

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.stdout, "copied\n")
        self.assertTrue(connection.stdin.closed)
        self.assertEqual(
            connection.commands,
            ["rsync source target 2>&1"],
        )

    def test_executor_returns_a_failed_exit_code_without_raising(self) -> None:
        connection = FakeConnection(b"permission denied\n", exit_code=23)

        result = DirectRsyncExecutor().run(
            FakeSession(connection),
            "source",
            "rsync source target",
        )

        self.assertEqual(result.exit_code, 23)
        self.assertEqual(result.stdout, "permission denied\n")

    def test_executor_treats_a_lost_connection_as_unknown_result(self) -> None:
        result = DirectRsyncExecutor().run(
            FakeSession(None),
            "source",
            "rsync source target",
        )

        self.assertIsNone(result.exit_code)
        self.assertTrue(result.stderr)

    def test_executor_closes_the_channel_when_cancelled(self) -> None:
        channel = BufferedChannel([b"still running"])
        connection = FakeConnection(channel=channel)
        cancel_event = Event()
        cancel_event.set()

        result = DirectRsyncExecutor().run(
            FakeSession(connection),
            "source",
            "rsync source target",
            cancel_event=cancel_event,
        )

        self.assertIsNone(result.exit_code)
        self.assertEqual(result.stderr, "传输已取消")
        self.assertTrue(channel.closed)

    def test_cancellable_executor_still_collects_successful_output(self) -> None:
        channel = BufferedChannel([b"copied\n"], exit_code=0)
        connection = FakeConnection(channel=channel)

        result = DirectRsyncExecutor().run(
            FakeSession(connection),
            "source",
            "rsync source target",
            cancel_event=Event(),
        )

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.stdout, "copied\n")

    def test_streams_rsync_progress_split_across_output_chunks(self) -> None:
        channel = BufferedChannel(
            [
                b"\r         32,",
                b"768   0%    0.00kB/s    0:00:00  ",
                b"\r      4,194,304 100%   48.40MB/s    0:00:00\r\n",
            ],
            exit_code=0,
        )
        connection = FakeConnection(channel=channel)
        progress: list[int] = []

        result = DirectRsyncExecutor().run(
            FakeSession(connection),
            "source",
            "rsync source target",
            cancel_event=Event(),
            on_progress=progress.append,
        )

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(progress, [32768, 4194304])

    def test_parses_pack_and_unpack_progress_split_across_chunks(self) -> None:
        cases = (
            ("pack", "OPSDECK_PACK"),
            ("unpack", "OPSDECK_UNPACK"),
        )
        for progress_kind, marker in cases:
            with self.subTest(progress_kind=progress_kind):
                split_at = len(marker) - 2
                channel = BufferedChannel(
                    [
                        marker[:split_at].encode(),
                        (
                            f"{marker[split_at:]} 1048576\n"
                            f"{marker} 2097152\r\n"
                        ).encode(),
                    ],
                    exit_code=0,
                )
                connection = FakeConnection(channel=channel)
                progress: list[int] = []

                result = DirectRsyncExecutor().run(
                    FakeSession(connection),
                    "source",
                    "tar --checkpoint=1024 --checkpoint-action=exec=...",
                    cancel_event=Event(),
                    on_progress=progress.append,
                    progress_kind=progress_kind,
                )

                self.assertEqual(result.exit_code, 0)
                self.assertEqual(progress, [1048576, 2097152])
