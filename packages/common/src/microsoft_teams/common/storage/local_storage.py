"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from collections import OrderedDict
from dataclasses import dataclass
from typing import Dict, List, Optional, TypeVar

from .storage import Storage

V = TypeVar("V")


@dataclass(frozen=True)
class LocalStorageOptions:
    max: Optional[int] = None
    """Maximum number of items in the storage"""


class LocalStorage(Storage[str, V]):
    """
    A key-value storage with optional size limit and LRU behavior.
    """

    @property
    def store(self) -> OrderedDict[str, V]:
        return self._store

    @property
    def options(self) -> LocalStorageOptions:
        return self._options

    @property
    def keys(self) -> List[str]:
        return list(self._store.keys())

    @property
    def size(self) -> int:
        return len(self._store)

    def __init__(
        self,
        data: Optional[Dict[str, V]] = None,
        options: Optional[LocalStorageOptions] = None,
    ):
        """
        Create a key-value store, optionally seeded with ``data``.

        Args:
            data: Initial entries. Their order is treated as least to most recently used.
            options: ``options.max`` caps the number of entries. ``None`` or ``0`` means no limit.
                When ``data`` has more entries than ``max``, the least recently used ones (the
                first in ``data``) are dropped so the store starts within the limit. ``set()``
                with a new key evicts least recently used entries to make room.

        Raises:
            ValueError: If ``options.max`` is negative.
        """
        self._store = OrderedDict(data or {})
        self._options = options or LocalStorageOptions()
        if self._options.max is not None and self._options.max < 0:
            raise ValueError(f"LocalStorageOptions.max must be None or >= 0, got {self._options.max}")
        if self._options.max:
            self._evict_to(self._options.max)

    def get(self, key: str) -> Optional[V]:
        if key not in self._store:
            return None

        value = self._store.pop(key)
        self._store[key] = value
        return value

    async def async_get(self, key: str) -> Optional[V]:
        return self.get(key)

    def set(self, key: str, value: V) -> None:
        if key in self._store:
            del self._store[key]
        elif self._options.max:
            self._evict_to(self._options.max - 1)

        self._store[key] = value

    def _evict_to(self, limit: int) -> None:
        """Drop least recently used items until at most ``limit`` remain."""
        while len(self._store) > limit:
            self._store.popitem(last=False)

    async def async_set(self, key: str, value: V) -> None:
        return self.set(key, value)

    def delete(self, key: str) -> None:
        if key in self._store:
            del self._store[key]

    async def async_delete(self, key: str) -> None:
        return self.delete(key)
