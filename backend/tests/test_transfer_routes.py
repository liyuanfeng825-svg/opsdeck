import unittest
from dataclasses import replace

from app.services.transfer_routes import (
    DirectTransferReadiness,
    choose_transfer_mode,
)


class TransferRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ready = DirectTransferReadiness(
            source_has_rsync=True,
            target_has_rsync=True,
            source_can_reach_target=True,
            credentials_ready=True,
        )

    def test_server_copy_can_use_direct_when_everything_is_ready(
        self,
    ) -> None:
        mode = choose_transfer_mode("server_copy", "copy", self.ready)

        self.assertEqual(mode, "direct")

    def test_server_move_can_use_direct_when_everything_is_ready(self) -> None:
        mode = choose_transfer_mode("server_copy", "move", self.ready)

        self.assertEqual(mode, "direct")

    def test_other_transfer_types_use_relay(self) -> None:
        for transfer_type in ("upload", "download", "local_copy"):
            with self.subTest(transfer_type=transfer_type):
                mode = choose_transfer_mode(
                    transfer_type,
                    "copy",
                    self.ready,
                )

                self.assertEqual(mode, "relay")

    def test_missing_any_requirement_uses_relay(self) -> None:
        fields = (
            "source_has_rsync",
            "target_has_rsync",
            "source_can_reach_target",
            "credentials_ready",
        )
        for field in fields:
            with self.subTest(field=field):
                readiness = replace(self.ready, **{field: False})

                mode = choose_transfer_mode(
                    "server_copy",
                    "copy",
                    readiness,
                )

                self.assertEqual(mode, "relay")
