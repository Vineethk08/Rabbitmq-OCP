"""Settings from environment variables, and credentials from mounted secret files.

Passwords are read from files (an OpenShift Secret mounted as a volume), never from environment
variables, so they don't show up in `oc describe`, in crash dumps or in child processes.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Collection, Optional


class ConfigError(ValueError):
    """A setting is missing or invalid. The service should exit instead of guessing."""


def env_str(name: str, default: Optional[str] = None, pattern: Optional[str] = None) -> str:
    value = os.environ.get(name, "").strip() or default
    if value is None:
        raise ConfigError(f"{name} is required")
    if pattern and not re.fullmatch(pattern, value):
        raise ConfigError(f"{name} has an invalid value")
    return value


def env_choice(name: str, choices: Collection[str], default: Optional[str] = None) -> str:
    value = env_str(name, default)
    if value not in choices:
        raise ConfigError(f"{name} must be one of: {', '.join(sorted(choices))}")
    return value


def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        raise ConfigError(f"{name} must be a whole number") from None
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return value


def env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return value


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    raise ConfigError(f"{name} must be true or false")


def read_secret(path: Path) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(f"cannot read secret file {path}: {exc.strerror}") from None
    if not value:
        raise ConfigError(f"secret file {path} is empty")
    return value


@dataclass(frozen=True)
class AmqpSettings:
    host: str
    port: int
    vhost: str
    username: str
    password: str = field(repr=False)  # never printed, even by accident
    tls: bool
    ca_file: Optional[str]
    heartbeat: int
    connection_name: str

    @classmethod
    def from_env(cls, connection_name: str) -> "AmqpSettings":
        creds = Path(env_str("AMQP_CREDENTIALS_DIR", "/var/run/secrets/amqp"))
        tls = env_bool("AMQP_TLS", True)
        ca_file = env_str("AMQP_CA_FILE", "/var/run/secrets/rabbitmq-ca/service-ca.crt") if tls else None
        if ca_file and not Path(ca_file).is_file():
            raise ConfigError(f"CA file {ca_file} not found")
        return cls(
            host=env_str("AMQP_HOST", pattern=r"[A-Za-z0-9.-]{1,253}"),
            port=env_int("AMQP_PORT", 5671 if tls else 5672, 1, 65535),
            vhost=env_str("AMQP_VHOST", "signals"),
            username=read_secret(creds / "username"),
            password=read_secret(creds / "password"),
            tls=tls,
            ca_file=ca_file,
            heartbeat=env_int("AMQP_HEARTBEAT_S", 30, 5, 600),
            connection_name=connection_name,
        )
