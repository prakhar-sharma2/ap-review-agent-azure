"""Simulated identity provider: users, groups and roles (the service injects identity; models never choose it)."""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache

from .config import get_settings


@dataclass(frozen=True)
class User:
    user_id: str
    display_name: str
    groups: tuple[str, ...]
    roles: tuple[str, ...]

    def can_approve(self) -> bool:
        return "ap_approver" in self.roles


SYSTEM_EVAL_USER = User("system-eval", "Evaluation harness (all entities)", ("ap-us", "ap-eu"), ("ap_clerk",))


@lru_cache
def directory() -> dict[str, User]:
    data = json.loads((get_settings().data_dir / "labels" / "users.json").read_text(encoding="utf-8"))
    return {u["user_id"]: User(u["user_id"], u["display_name"], tuple(u["groups"]), tuple(u["roles"])) for u in data["users"]}


def get_user(user_id: str) -> User:
    if user_id == SYSTEM_EVAL_USER.user_id:
        return SYSTEM_EVAL_USER
    try:
        return directory()[user_id]
    except KeyError as exc:
        raise PermissionError(f"unknown user {user_id}") from exc
