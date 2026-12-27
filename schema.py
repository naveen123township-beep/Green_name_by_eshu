# schema.py — minimal compatibility shim for cli.py
from dataclasses import dataclass, field
from typing import Any, Dict, List


@dataclass
class AccountConfig:
    uid: str = ""
    password: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LaunchConfig:
    map_code: str = ""
    rejoin_delay: float = 3.0
    max_matches: int = 600
    lifetime: float = 0.0
    selected_uids: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)


def validate_payload(data: Any) -> Any:
    return data


def normalize_schema(data: Any) -> Any:
    return data
