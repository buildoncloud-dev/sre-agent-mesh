"""Config loading. One YAML file, resolved relative to the repo root."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

DEFAULTS = {
    "namespace": "shop",
    "service": "checkout-api",
    "prometheus_url": "http://127.0.0.1:9090",
    "out_dir": "out",
    "audit_log": "out/audit.jsonl",
}


def _load_env_file() -> None:
    """Read .env without a dependency, skipping empty values and real env vars."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


_load_env_file()


def load(path: str = "config/mesh.yaml") -> dict:
    config_path = ROOT / path
    config: dict = dict(DEFAULTS)
    if config_path.exists():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        config.update(loaded)
    config["prometheus_url"] = os.getenv("PROMETHEUS_URL", config["prometheus_url"])
    config["root"] = str(ROOT)
    config["out_dir"] = str(ROOT / config["out_dir"])
    # One switch for the audit path so servers, agents and the harness agree.
    os.environ.setdefault("AUDIT_LOG", str(config["audit_log"]))
    return config


CONFIG = load()


def agent_port(key: str) -> int:
    return int(CONFIG["agents"][key]["port"])


def agent_url(key: str) -> str:
    return f"http://127.0.0.1:{agent_port(key)}"


def mcp_url(key: str) -> str:
    return CONFIG["mcp"][key]["url"]
