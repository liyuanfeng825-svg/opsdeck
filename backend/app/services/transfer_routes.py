from dataclasses import dataclass
from typing import Literal

from app.schemas.transfer import TransferOperation, TransferType


TransferMode = Literal["direct", "relay"]


@dataclass(frozen=True)
class DirectTransferReadiness:
    source_has_rsync: bool
    target_has_rsync: bool
    source_can_reach_target: bool
    credentials_ready: bool


def choose_transfer_mode(
    transfer_type: TransferType,
    operation: TransferOperation,
    readiness: DirectTransferReadiness,
) -> TransferMode:
    if (
        transfer_type == "server_copy"
        and readiness.source_has_rsync
        and readiness.target_has_rsync
        and readiness.source_can_reach_target
        and readiness.credentials_ready
    ):
        return "direct"

    return "relay"
