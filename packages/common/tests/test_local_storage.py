"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import pytest
from microsoft_teams.common.storage import LocalStorage, LocalStorageOptions


def test_get_undefined() -> None:
    storage: LocalStorage[int] = LocalStorage()
    assert storage.get("test") is None


def test_set_get_delete() -> None:
    storage: LocalStorage[str] = LocalStorage()
    storage.set("testing", "123")
    assert storage.get("testing") == "123"
    storage.delete("testing")
    assert storage.get("testing") is None


def test_max_size() -> None:
    storage: LocalStorage[int] = LocalStorage(options=LocalStorageOptions(max=3))

    storage.set("a", 1)
    storage.set("b", 2)
    storage.set("c", 3)

    assert storage.get("a") == 1
    assert storage.get("b") == 2
    assert storage.get("c") == 3
    assert storage.keys == ["a", "b", "c"]
    assert storage.size == 3

    storage.set("d", 4)

    assert storage.get("a") is None
    assert storage.get("b") == 2
    assert storage.get("c") == 3
    assert storage.get("d") == 4
    assert storage.keys == ["b", "c", "d"]
    assert storage.size == 3


def test_initial_data_over_max_keeps_most_recent_items() -> None:
    storage = LocalStorage[int]({"a": 1, "b": 2, "c": 3}, LocalStorageOptions(max=2))

    assert storage.size == 2
    assert storage.keys == ["b", "c"]


def test_set_after_initial_data_over_max_stays_within_max() -> None:
    storage = LocalStorage[int]({"a": 1, "b": 2, "c": 3}, LocalStorageOptions(max=2))

    storage.set("d", 4)

    assert storage.size == 2
    assert storage.keys == ["c", "d"]


def test_max_zero_means_no_limit() -> None:
    storage = LocalStorage[int]({"a": 1, "b": 2}, LocalStorageOptions(max=0))

    storage.set("c", 3)

    assert storage.size == 3


def test_initial_data_far_over_max_evicts_every_excess_item() -> None:
    storage = LocalStorage[int]({"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}, LocalStorageOptions(max=2))

    assert storage.keys == ["d", "e"]


def test_set_evicts_every_excess_item_when_store_is_over_max() -> None:
    storage = LocalStorage[int](options=LocalStorageOptions(max=3))
    for key in ["a", "b", "c"]:
        storage.set(key, 0)
    storage.store["d"] = 0
    storage.store["e"] = 0

    storage.set("f", 6)

    assert storage.keys == ["d", "e", "f"]


def test_negative_max_is_rejected() -> None:
    with pytest.raises(ValueError, match="max"):
        LocalStorage[int]({"a": 1}, LocalStorageOptions(max=-1))


def test_overwriting_existing_key_while_over_max_evicts_nothing() -> None:
    storage = LocalStorage[int](options=LocalStorageOptions(max=2))
    storage.set("a", 1)
    storage.set("b", 2)
    storage.store["c"] = 3

    storage.set("a", 10)

    assert storage.keys == ["b", "c", "a"]
    assert storage.get("a") == 10
