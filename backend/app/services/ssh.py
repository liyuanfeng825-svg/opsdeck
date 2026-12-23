import errno
import socket
from dataclasses import dataclass
from io import StringIO
from typing import Literal, Optional

import paramiko

from app.core.errors import ApiError, ErrorCode
from app.schemas import LoginReq
from app.services.host_keys import (
    HostKeyMismatchError,
    PinnedHostKeyPolicy,
    host_key_store,
)


CONNECT_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class SSHCredentials:
    auth_type: Literal["password", "key"]
    password: Optional[str] = None
    private_key: Optional[str] = None

    @classmethod
    def from_login(cls, req: LoginReq) -> "SSHCredentials":
        return cls(
            auth_type=req.auth_type,
            password=req.password,
            private_key=req.private_key,
        )

    @classmethod
    def from_values(
        cls,
        password: str | None,
        private_key: str | None,
    ) -> "SSHCredentials":
        if password:
            return cls(auth_type="password", password=password)
        if private_key:
            return cls(auth_type="key", private_key=private_key)
        raise ValueError("password or private_key is required")


def _load_private_key(private_key: str) -> paramiko.PKey:
    key_classes = (
        paramiko.RSAKey,
        paramiko.ECDSAKey,
        paramiko.Ed25519Key,
    )
    for key_class in key_classes:
        try:
            return key_class.from_private_key(StringIO(private_key))
        except (paramiko.SSHException, ValueError):
            continue
    raise paramiko.SSHException("Unsupported or invalid private key")


def connect_ssh_credentials(
    host: str,
    port: int,
    user: str,
    credentials: SSHCredentials,
) -> paramiko.SSHClient:
    """Open an SSH connection after pinning or verifying the host key."""
    client = paramiko.SSHClient()
    # 只信任 OpsDeck 自己持久化的指纹。首次加入时固定，此后变化即拒绝。
    client.set_missing_host_key_policy(
        PinnedHostKeyPolicy(host_key_store, host, port)
    )

    connect_options = {
        "hostname": host,
        "port": port,
        "username": user,
        "timeout": CONNECT_TIMEOUT_SECONDS,
        "banner_timeout": CONNECT_TIMEOUT_SECONDS,
        "auth_timeout": CONNECT_TIMEOUT_SECONDS,
        "look_for_keys": False,
        "allow_agent": False,
    }

    try:
        if credentials.auth_type == "password":
            connect_options["password"] = credentials.password
        else:
            connect_options["pkey"] = _load_private_key(
                credentials.private_key or ""
            )

        client.connect(**connect_options)
        return client
    except (TimeoutError, socket.timeout):
        client.close()
        raise ApiError(ErrorCode.SSH_TIMEOUT) from None
    except paramiko.AuthenticationException:
        client.close()
        raise ApiError(ErrorCode.AUTH_FAILED) from None
    except (paramiko.BadHostKeyException, HostKeyMismatchError) as exc:
        client.close()
        raise ApiError(
            ErrorCode.AUTH_FAILED,
            str(exc) if isinstance(exc, HostKeyMismatchError)
            else "服务器主机指纹校验失败",
        ) from None
    except paramiko.ssh_exception.NoValidConnectionsError as exc:
        client.close()
        errors = tuple(exc.errors.values())
        if any(
            isinstance(error, (TimeoutError, socket.timeout))
            or getattr(error, "errno", None) == errno.ETIMEDOUT
            for error in errors
        ):
            raise ApiError(ErrorCode.SSH_TIMEOUT) from None
        raise ApiError(ErrorCode.SSH_REFUSED) from None
    except ConnectionRefusedError:
        client.close()
        raise ApiError(ErrorCode.SSH_REFUSED) from None
    except OSError as exc:
        client.close()
        if exc.errno == errno.ETIMEDOUT:
            raise ApiError(ErrorCode.SSH_TIMEOUT) from None
        raise ApiError(ErrorCode.SSH_REFUSED) from None
    except paramiko.SSHException:
        client.close()
        raise ApiError(ErrorCode.AUTH_FAILED) from None
    except Exception:
        client.close()
        raise ApiError(ErrorCode.INTERNAL_ERROR) from None


def connect_ssh(req: LoginReq) -> paramiko.SSHClient:
    """Open and authenticate a main-server SSH connection."""
    return connect_ssh_credentials(
        req.host,
        req.port,
        req.user,
        SSHCredentials.from_login(req),
    )
