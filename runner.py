# runner.py — compatibility runner manager for cli.py & ui_server.py
from __future__ import annotations

from typing import Any, Dict, List, Set


class RunnerManager:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        self._active_users: Set[int] = set()
        self._counts: Dict[int, Dict[str, int]] = {}
        self._handles: Dict[int, List[Any]] = {}

    def is_running(self, user_id: int) -> bool:
        return int(user_id) in self._active_users

    def start(self, *args: Any, **kwargs: Any) -> bool:
        user_id = kwargs.get("user_id")
        if user_id is not None:
            uid = int(user_id)
            self._active_users.add(uid)
            self._handles.setdefault(uid, [])
        return True

    def stop(self, user_id: int, wait: float = 4, *args: Any, **kwargs: Any) -> bool:
        uid = int(user_id)
        self._active_users.discard(uid)
        self._handles.pop(uid, None)
        return True

    def status(self, user_id: int | None = None) -> Dict[str, Any]:
        if user_id is not None:
            return {"running": self.is_running(int(user_id))}
        return {"running": bool(self._active_users)}

    def activity_counts(self, user_id: int) -> Dict[str, int]:
        return self._counts.setdefault(int(user_id), {"likes": 0, "joins": 0, "errors": 0})

    def handles_for(self, user_id: int, *args: Any, **kwargs: Any) -> List[Any]:
        return self._handles.setdefault(int(user_id), [])
