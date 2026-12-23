import unittest
from types import SimpleNamespace

from app.services.remote_commands import RemoteCommandResult
from app.services.transfer_capabilities import probe_direct_transfer_readiness


class RecordingRunner:
    def __init__(self, results):
        self.results = {
            server_id: list(server_results)
            for server_id, server_results in results.items()
        }
        self.calls = []

    def run(self, session, server_id, command, *, timeout):
        self.calls.append((server_id, command, timeout))
        return self.results[server_id].pop(0)


class FakeSession:
    def get_record(self, server_id):
        server = SimpleNamespace(
            host="10.0.0.20",
            port=2222,
            user="receiver",
        )
        return SimpleNamespace(server=server)


OK = RemoteCommandResult(0)
FAILED = RemoteCommandResult(1)


class TransferCapabilityTests(unittest.TestCase):
    def test_all_checks_passing_makes_direct_transfer_ready(self) -> None:
        runner = RecordingRunner(
            {
                "source": [OK, OK],
                "target": [OK],
            }
        )

        readiness = probe_direct_transfer_readiness(
            FakeSession(),
            "source",
            "target",
            runner=runner,
        )

        self.assertTrue(readiness.source_has_rsync)
        self.assertTrue(readiness.target_has_rsync)
        self.assertTrue(readiness.source_can_reach_target)
        self.assertTrue(readiness.credentials_ready)

    def test_missing_rsync_is_reported_without_hiding_other_facts(self) -> None:
        runner = RecordingRunner(
            {
                "source": [FAILED, OK],
                "target": [OK],
            }
        )

        readiness = probe_direct_transfer_readiness(
            FakeSession(),
            "source",
            "target",
            runner=runner,
        )

        self.assertFalse(readiness.source_has_rsync)
        self.assertTrue(readiness.target_has_rsync)
        self.assertTrue(readiness.source_can_reach_target)
        self.assertTrue(readiness.credentials_ready)


    def test_missing_target_rsync_is_reported(self) -> None:
        runner = RecordingRunner(
            {
                "source": [OK, OK],
                "target": [FAILED],
            }
        )

        readiness = probe_direct_transfer_readiness(
            FakeSession(),
            "source",
            "target",
            runner=runner,
        )

        self.assertTrue(readiness.source_has_rsync)
        self.assertFalse(readiness.target_has_rsync)
        self.assertTrue(readiness.source_can_reach_target)
        self.assertTrue(readiness.credentials_ready)

    def test_failed_direct_ssh_requires_strict_noninteractive_access(self) -> None:
        runner = RecordingRunner(
            {
                "source": [OK, FAILED],
                "target": [OK],
            }
        )

        readiness = probe_direct_transfer_readiness(
            FakeSession(),
            "source",
            "target",
            runner=runner,
            )

        self.assertFalse(readiness.source_can_reach_target)
        self.assertFalse(readiness.credentials_ready)
        ssh_command = runner.calls[-1][1]
        self.assertIn("BatchMode=yes", ssh_command)
        self.assertIn("StrictHostKeyChecking=yes", ssh_command)
        self.assertIn("IdentitiesOnly=yes", ssh_command)
        self.assertIn(".ssh/opsdeck_direct_ed25519", ssh_command)
        self.assertIn("-p 2222", ssh_command)
        self.assertIn("receiver@10.0.0.20", ssh_command)

    def test_timeout_is_not_treated_as_success(self) -> None:
        timed_out = RemoteCommandResult(None, stderr="timed out")
        runner = RecordingRunner(
            {
                "source": [OK, timed_out],
                "target": [OK],
            }
        )

        readiness = probe_direct_transfer_readiness(
            FakeSession(),
            "source",
            "target",
            runner=runner,
        )

        self.assertFalse(readiness.source_can_reach_target)
        self.assertFalse(readiness.credentials_ready)
