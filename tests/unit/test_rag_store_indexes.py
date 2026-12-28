"""RagStore creates memory_rag_chunks indexes once per process."""

from __future__ import annotations

from intelligence.memory.rag_store import (
    COL_RAG,
    RagStore,
    reset_rag_indexes_ready_for_tests,
)


class _FakeCol:
    def __init__(self, *, fail: bool = False):
        self.created: list[str] = []
        self.fail = fail

    def create_index(self, key):
        if self.fail:
            raise RuntimeError("index create failed")
        self.created.append(key)
        return key


class _FakeDb:
    def __init__(self, col: _FakeCol):
        self.col = col

    def __getitem__(self, name):
        assert name == COL_RAG
        return self.col


def setup_function():
    reset_rag_indexes_ready_for_tests()


def teardown_function():
    reset_rag_indexes_ready_for_tests()


def test_mongo_construct_creates_watcher_indexes_once():
    col = _FakeCol()
    db = _FakeDb(col)
    RagStore(db=db)
    assert col.created == [
        "metadata.type",
        "metadata.symbol",
        "metadata.ledger_scope",
        "created_at",
    ]
    RagStore(db=db)
    RagStore(db=db)
    assert col.created == [
        "metadata.type",
        "metadata.symbol",
        "metadata.ledger_scope",
        "created_at",
    ]


def test_in_memory_construct_does_not_touch_mongo():
    store = RagStore.in_memory()
    assert store.ensure_indexes() is True


def test_index_failure_is_fail_open_and_retries_later():
    failing = _FakeCol(fail=True)
    RagStore(db=_FakeDb(failing))
    ok = _FakeCol()
    RagStore(db=_FakeDb(ok))
    assert ok.created == [
        "metadata.type",
        "metadata.symbol",
        "metadata.ledger_scope",
        "created_at",
    ]


def test_local_mongo_construct_makes_indexes_durable():
    from storage.mongo_client import get_database

    reset_rag_indexes_ready_for_tests()
    store = RagStore()
    info = get_database()[COL_RAG].index_information()
    keys = {tuple(spec["key"][0]) for spec in info.values() if spec.get("key")}
    assert ("metadata.type", 1) in keys
    assert ("metadata.symbol", 1) in keys
    assert ("metadata.ledger_scope", 1) in keys
    assert ("created_at", 1) in keys
    store.list_chunks(limit=1)
