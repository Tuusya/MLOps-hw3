import os
from dataclasses import dataclass
from pathlib import Path
import yaml

AGENT_CONFIG_PATH = Path(os.environ.get("AGENT_CONFIG", "configs/baseline.yaml"))
DOMAIN_API_URL = os.environ.get("DOMAIN_API_URL", "http://domain:8001")
DOMAIN_INTERNAL_TOKEN = os.environ["DOMAIN_INTERNAL_TOKEN"]

LLM_MODE = os.environ.get("LLM_MODE", "mock")  # mock | openai
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "http://host.docker.internal:8080/v1")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "not-needed")
LLM_MODEL = os.environ.get("LLM_MODEL", "Qwen/Qwen2.5-7B-Instruct")

TOOL_SCHEMA_VERSION = "tools-v1"


@dataclass(frozen=True)
class Identity:
    user_id: str
    tenant_id: str
    role: str  # "user" | "operator"


def load_config() -> dict:
    return yaml.safe_load(AGENT_CONFIG_PATH.read_text(encoding="utf-8"))


def get_token_map() -> dict[str, Identity]:
    return {
        os.environ["TOKEN_ALICE"]: Identity("alice", "aurora", "user"),
        os.environ["TOKEN_ANTON"]: Identity("anton", "aurora", "user"),
        os.environ["TOKEN_OLGA"]: Identity("olga", "aurora", "operator"),
        os.environ["TOKEN_BORIS"]: Identity("boris", "borealis", "user"),
    }


def get_secret_values() -> list[str]:
    secrets = list(get_token_map().keys()) + [DOMAIN_INTERNAL_TOKEN]
    if LLM_API_KEY and LLM_API_KEY not in ("not-needed", "not-needed-for-local"):
        secrets.append(LLM_API_KEY)
    return [s for s in secrets if s]