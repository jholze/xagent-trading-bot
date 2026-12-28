"""In-process cortex store: demo, mongo load, incremental add, cap + curation."""

from __future__ import annotations

import json
import logging
import os
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from tools.memory_viz.demo_cortex import build_demo_cortex
from tools.memory_viz.lobes import lobe_legend
from tools.memory_viz.ranking import top_k_cosine

log = logging.getLogger(__name__)

# Explicit denylist — never query these
LEDGER_COLLECTIONS = frozenset(
    {
        "orders",
        "positions",
        "trade_history",
        "compound_orders",
        "compound_positions",
        "compound_trade_history",
    }
)

DEFAULT_MAX_NODES = 3000


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_max_nodes(explicit: int | None = None) -> int:
    """Resolve hard in-memory node cap from explicit arg or MEMORY_VIZ_MAX_CHUNKS."""
    if explicit is not None:
        return max(1, int(explicit))
    raw = (os.environ.get("MEMORY_VIZ_MAX_CHUNKS") or "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return DEFAULT_MAX_NODES


def content_signature(node: dict[str, Any], text: str = "") -> tuple[str, str, str, str]:
    """Canonical key for duplicate content detection across memory chunks."""
    body = (text or str(node.get("preview") or "")).strip()
    return (
        str(node.get("type") or "").strip(),
        str(node.get("symbol") or "").strip(),
        str(node.get("title") or "").strip(),
        body,
    )


class CortexStore:
    """Thread-safe cortex + vector matrix with bounded memory and curation."""

    def __init__(self, *, max_nodes: int | None = None) -> None:
        self._lock = threading.RLock()
        self._max_nodes = resolve_max_nodes(max_nodes)
        self._cortex: dict[str, Any] = {}
        self._vectors: list[list[float]] = []
        self._texts: list[str] = []
        self._by_id: dict[str, int] = {}
        self._by_content: dict[tuple[str, str, str, str], int] = {}
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._source = "empty"
        self._revision = 0
        self._evicted_total = 0
        self._deduped_total = 0
        self._curations_total = 0
        self._last_curated_at: str | None = None
        self._evicted_floor_ts = ""
        self._evicted_floor_ids: set[str] = set()
        self._retired_ids: OrderedDict[str, None] = OrderedDict()
        self._blocked_ids_by_ts: dict[str, set[str]] = {}

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._listeners.append(fn)

    def _emit(self, event: dict[str, Any]) -> None:
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:
                continue

    @property
    def max_nodes(self) -> int:
        with self._lock:
            return self._max_nodes

    @property
    def node_count(self) -> int:
        with self._lock:
            return len(self._cortex.get("nodes") or [])

    @property
    def is_demo(self) -> bool:
        with self._lock:
            return bool(self._cortex.get("demo"))

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    @property
    def evicted_floor_ts(self) -> str:
        with self._lock:
            return self._evicted_floor_ts

    @property
    def evicted_floor_ids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._evicted_floor_ids)

    @property
    def retired_ids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._retired_ids)

    def is_retired_id(self, cid: str) -> bool:
        if not cid:
            return False
        with self._lock:
            return cid in self._retired_ids

    def is_blocked_id(self, cid: str) -> bool:
        """True when cid is retired or still blocked for the live window / floor second."""
        if not cid:
            return False
        with self._lock:
            if cid in self._retired_ids:
                return True
            return self._is_second_blocked_locked(cid)

    @property
    def oldest_created_at(self) -> str:
        with self._lock:
            nodes = self._cortex.get("nodes") or []
            times = [str(n.get("created_at") or "") for n in nodes if n.get("created_at")]
            return min(times) if times else ""

    def load_demo(self, *, variants_per_seed: int = 8) -> None:
        cortex, vectors = build_demo_cortex(variants_per_seed=variants_per_seed)
        self._install(cortex, vectors, source="demo")

    def load_json(self, path: str | Path) -> None:
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8"))
        nodes = list(data.get("nodes") or [])
        vectors = list(data.get("vectors") or [])
        texts = list(data.get("texts") or [])
        if vectors and len(vectors) != len(nodes):
            raise ValueError("vectors length must match nodes")
        if not vectors:
            from tools.memory_viz.hash_embed import resolve_embed_for_rag

            embed = resolve_embed_for_rag()
            vectors = []
            for i, n in enumerate(nodes):
                t = texts[i] if i < len(texts) else str(n.get("preview") or n.get("title") or "")
                vectors.append(list(embed(t)))
        data = dict(data)
        data["nodes"] = nodes
        data["texts"] = texts or [str(n.get("preview") or "") for n in nodes]
        data["node_count"] = len(nodes)
        data["demo"] = bool(data.get("demo", False))
        self._install(data, vectors, source=str(data.get("source") or "json"))

    def load_from_mongo(self, *, max_chunks: int | None = None) -> bool:
        from tools.memory_viz.mongo_source import load_cortex_from_mongo

        with self._lock:
            if max_chunks is not None:
                self._max_nodes = max(1, int(max_chunks))
            lim = self._max_nodes
        cortex, vectors = load_cortex_from_mongo(max_chunks=lim)
        if not cortex or not cortex.get("nodes"):
            return False
        self._install(cortex, vectors, source="mongo")
        return True

    def _install(self, cortex: dict[str, Any], vectors: list[list[float]], *, source: str) -> None:
        nodes = [dict(n) for n in (cortex.get("nodes") or [])]
        vecs = [list(v) for v in vectors]
        texts = list(cortex.get("texts") or [])
        while len(texts) < len(nodes):
            texts.append(str(nodes[len(texts)].get("preview") or ""))
        if len(texts) > len(nodes):
            texts = texts[: len(nodes)]
        while len(vecs) < len(nodes):
            vecs.append([])
        if len(vecs) > len(nodes):
            vecs = vecs[: len(nodes)]
        for i, n in enumerate(nodes):
            n["i"] = i
            n["repeat_count"] = max(1, int(n.get("repeat_count") or 1))
        with self._lock:
            self._cortex = dict(cortex)
            self._cortex["nodes"] = nodes
            self._cortex["texts"] = texts
            self._vectors = vecs
            self._texts = texts
            self._source = source
            self._evicted_floor_ts = ""
            self._evicted_floor_ids = set()
            self._retired_ids = OrderedDict()
            self._blocked_ids_by_ts = {}
            self._reindex_locked(nodes, vecs, texts)
            self._curate_locked(record_curation=False)
            self._revision += 1
            self._cortex["node_count"] = len(self._cortex.get("nodes") or [])
            self._cortex["source"] = source

    def _align_sidecars_locked(self) -> None:
        """Keep vectors/texts aligned with nodes so curation cannot fail open."""
        nodes = self._cortex.get("nodes") or []
        n = len(nodes)
        if len(self._texts) < n:
            for i in range(len(self._texts), n):
                self._texts.append(str(nodes[i].get("preview") or ""))
        elif len(self._texts) > n:
            self._texts = self._texts[:n]
        if len(self._vectors) < n:
            self._vectors.extend([] for _ in range(n - len(self._vectors)))
        elif len(self._vectors) > n:
            self._vectors = self._vectors[:n]
        self._cortex["texts"] = self._texts

    def _blocked_horizon_locked(self) -> str:
        if self._evicted_floor_ts:
            return self._evicted_floor_ts
        nodes = self._cortex.get("nodes") or []
        times = [str(n.get("created_at") or "") for n in nodes if n.get("created_at")]
        return min(times) if times else ""

    def _prune_blocked_ids_locked(self) -> None:
        """Drop per-second id memory once that second is older than the live window/floor."""
        horizon = self._blocked_horizon_locked()
        if not horizon:
            return
        for ts in list(self._blocked_ids_by_ts):
            if ts < horizon:
                del self._blocked_ids_by_ts[ts]

    def _is_second_blocked_locked(self, cid: str) -> bool:
        if not cid:
            return False
        for ids in self._blocked_ids_by_ts.values():
            if cid in ids:
                return True
        return False

    def _note_blocked_id_locked(self, cid: str, created_at: str) -> None:
        if not cid or not created_at:
            return
        self._blocked_ids_by_ts.setdefault(created_at, set()).add(cid)
        if created_at == self._evicted_floor_ts:
            self._evicted_floor_ids.add(cid)
        self._prune_blocked_ids_locked()

    def _note_evicted_locked(self, eid: str, created_at: str) -> None:
        if created_at > self._evicted_floor_ts:
            self._evicted_floor_ts = created_at
            self._evicted_floor_ids = set()
            self._prune_blocked_ids_locked()
        if created_at and created_at == self._evicted_floor_ts and eid:
            self._evicted_floor_ids.add(eid)
        self._retire_id_locked(eid, created_at)

    def _retire_id_locked(self, cid: str, created_at: str = "") -> None:
        """Remember collapsed or replaced ids so they cannot resurrect after _known rotation."""
        if not cid:
            return
        self._note_blocked_id_locked(cid, created_at)
        if cid in self._retired_ids:
            self._retired_ids.move_to_end(cid)
            return
        self._retired_ids[cid] = None
        cap = max(self._max_nodes * 4, 1000)
        while len(self._retired_ids) > cap:
            self._retired_ids.popitem(last=False)

    def _force_cap_locked(self) -> dict[str, Any]:
        """Fail-closed oldest-first trim so node_count cannot stay above max_nodes."""
        self._align_sidecars_locked()
        nodes: list[dict[str, Any]] = list(self._cortex.get("nodes") or [])
        evicted_ids: list[str] = []
        if len(nodes) > self._max_nodes:
            ranked_oldest = sorted(
                range(len(nodes)),
                key=lambda idx: (str(nodes[idx].get("created_at") or ""), idx),
            )
            drop_n = len(nodes) - self._max_nodes
            drop_set = set(ranked_oldest[:drop_n])
            for idx in ranked_oldest[:drop_n]:
                eid = str(nodes[idx].get("id") or "")
                if eid:
                    evicted_ids.append(eid)
                self._note_evicted_locked(eid, str(nodes[idx].get("created_at") or ""))
            kept_indices = [idx for idx in range(len(nodes)) if idx not in drop_set]
            old_to_new = {old_i: new_i for new_i, old_i in enumerate(kept_indices)}
            new_nodes = [nodes[i] for i in kept_indices]
            new_vectors = [self._vectors[i] for i in kept_indices]
            new_texts = [self._texts[i] for i in kept_indices]
            self._reindex_locked(new_nodes, new_vectors, new_texts, old_to_new=old_to_new)
            self._evicted_total += len(evicted_ids)
            self._revision += 1
            self._cortex["built_at"] = _utc_now()
        elif nodes:
            self._reindex_locked(nodes, self._vectors, self._texts)
        self._cortex["node_count"] = len(self._cortex.get("nodes") or [])
        return {
            "evicted_ids": evicted_ids,
            "deduped_ids": [],
            "node_count": len(self._cortex.get("nodes") or []),
            "max_nodes": self._max_nodes,
        }

    def _reindex_locked(
        self,
        nodes: list[dict[str, Any]],
        vectors: list[list[float]],
        texts: list[str],
        old_to_new: dict[int, int] | None = None,
    ) -> None:
        by_id: dict[str, int] = {}
        by_content: dict[tuple[str, str, str, str], int] = {}
        for new_i, n in enumerate(nodes):
            n["i"] = new_i
            n["repeat_count"] = max(1, int(n.get("repeat_count") or 1))
            if old_to_new is not None:
                raw_nbs = n.get("nbs") or []
                n["nbs"] = [
                    old_to_new[j]
                    for j in raw_nbs
                    if j in old_to_new and old_to_new[j] != new_i
                ]
            cid = str(n.get("id") or "")
            if cid:
                by_id[cid] = new_i
            text = texts[new_i] if new_i < len(texts) else str(n.get("preview") or "")
            by_content[content_signature(n, text)] = new_i
        self._cortex["nodes"] = nodes
        self._cortex["texts"] = texts
        self._cortex["node_count"] = len(nodes)
        self._vectors = vectors
        self._texts = texts
        self._by_id = by_id
        self._by_content = by_content

    def _curate_locked(self, *, record_curation: bool = True) -> dict[str, Any]:
        try:
            self._align_sidecars_locked()
            nodes: list[dict[str, Any]] = self._cortex.get("nodes") or []
            vectors = self._vectors
            texts = self._texts
            deduped_ids: list[str] = []
            evicted_ids: list[str] = []

            # 1. Deduplicate identical content signatures, keeping the newest entry.
            best_by_sig: dict[tuple[str, str, str, str], int] = {}
            count_by_sig: dict[tuple[str, str, str, str], int] = {}
            for i, n in enumerate(nodes):
                sig = content_signature(n, texts[i] if i < len(texts) else "")
                cnt = max(1, int(n.get("repeat_count") or 1))
                count_by_sig[sig] = count_by_sig.get(sig, 0) + cnt
                prev_i = best_by_sig.get(sig)
                if prev_i is None:
                    best_by_sig[sig] = i
                else:
                    prev_key = (str(nodes[prev_i].get("created_at") or ""), prev_i)
                    curr_key = (str(n.get("created_at") or ""), i)
                    if curr_key >= prev_key:
                        old_id = str(nodes[prev_i].get("id") or "")
                        if old_id:
                            deduped_ids.append(old_id)
                            self._retire_id_locked(old_id, str(nodes[prev_i].get("created_at") or ""))
                        best_by_sig[sig] = i
                    else:
                        old_id = str(n.get("id") or "")
                        if old_id:
                            deduped_ids.append(old_id)
                            self._retire_id_locked(old_id, str(n.get("created_at") or ""))

            kept_indices = sorted(best_by_sig.values())
            for sig, keep_i in best_by_sig.items():
                nodes[keep_i]["repeat_count"] = count_by_sig[sig]

            # 2. Enforce hard cap by evicting the oldest entries first.
            if len(kept_indices) > self._max_nodes:
                ranked_oldest = sorted(
                    kept_indices,
                    key=lambda idx: (str(nodes[idx].get("created_at") or ""), idx),
                )
                drop_n = len(kept_indices) - self._max_nodes
                drop_set = set(ranked_oldest[:drop_n])
                for idx in ranked_oldest[:drop_n]:
                    eid = str(nodes[idx].get("id") or "")
                    if eid:
                        evicted_ids.append(eid)
                    self._note_evicted_locked(eid, str(nodes[idx].get("created_at") or ""))
                kept_indices = [idx for idx in kept_indices if idx not in drop_set]

            if deduped_ids or evicted_ids:
                old_to_new = {old_i: new_i for new_i, old_i in enumerate(kept_indices)}
                new_nodes = [nodes[i] for i in kept_indices]
                new_vectors = [vectors[i] for i in kept_indices]
                new_texts = [texts[i] for i in kept_indices]
                self._reindex_locked(new_nodes, new_vectors, new_texts, old_to_new=old_to_new)
                self._deduped_total += len(deduped_ids)
                self._evicted_total += len(evicted_ids)
                self._revision += 1
                self._cortex["built_at"] = _utc_now()

            if len(self._cortex.get("nodes") or []) > self._max_nodes:
                forced = self._force_cap_locked()
                evicted_ids.extend(forced.get("evicted_ids") or [])

            result = {
                "evicted_ids": evicted_ids,
                "deduped_ids": deduped_ids,
                "node_count": len(self._cortex.get("nodes") or []),
                "max_nodes": self._max_nodes,
            }
        except Exception:
            log.warning("cortex curation failed; forcing node cap", exc_info=True)
            result = self._force_cap_locked()

        if record_curation:
            self._curations_total += 1
            self._last_curated_at = _utc_now()

        result["node_count"] = len(self._cortex.get("nodes") or [])
        result["max_nodes"] = self._max_nodes
        return result

    def curate(self) -> dict[str, Any]:
        """Run deduplication + oldest-first eviction so in-memory size stays <= max_nodes."""
        with self._lock:
            return self._curate_locked(record_curation=True)

    def add_node(
        self,
        node: dict[str, Any],
        vector: list[float],
        text: str,
    ) -> bool:
        """Append or dedupe a node while enforcing max_nodes. Returns True if net new."""
        cid = str(node.get("id") or "")
        if not cid:
            return False
        full_text = str(text or node.get("preview") or "")
        sig = content_signature(node, full_text)
        with self._lock:
            if cid in self._by_id:
                return False
            incoming_ts = str(node.get("created_at") or "")
            if cid in self._retired_ids or self._is_second_blocked_locked(cid):
                return False
            nodes = self._cortex.get("nodes")
            if nodes is None:
                nodes = []
                self._cortex["nodes"] = nodes
            self._align_sidecars_locked()
            incoming_count = max(1, int(node.get("repeat_count") or 1))

            # Collapse duplicate content in-place. Replace the kept id only when the
            # incoming timestamp is strictly newer; equal second-resolution stamps
            # keep the current id so an older sibling cannot rewrite the window.
            existing_idx = self._by_content.get(sig)
            if existing_idx is not None and 0 <= existing_idx < len(nodes):
                existing = nodes[existing_idx]
                old_id = str(existing.get("id") or "")
                merged_count = max(1, int(existing.get("repeat_count") or 1)) + incoming_count
                existing_ts = str(existing.get("created_at") or "")
                if incoming_ts > existing_ts:
                    replacement = dict(node)
                    replacement["i"] = existing_idx
                    replacement["repeat_count"] = merged_count
                    replacement["nbs"] = list(existing.get("nbs") or [])
                    nodes[existing_idx] = replacement
                    self._vectors[existing_idx] = list(vector)
                    self._texts[existing_idx] = full_text
                    self._by_id.pop(old_id, None)
                    self._by_id[cid] = existing_idx
                    self._retire_id_locked(old_id, existing_ts)
                else:
                    existing["repeat_count"] = merged_count
                    self._retire_id_locked(cid, incoming_ts)
                self._deduped_total += 1
                self._revision += 1
                self._cortex["built_at"] = _utc_now()
                return False

            idx = len(nodes)
            n = dict(node)
            n["i"] = idx
            n["repeat_count"] = incoming_count
            nodes.append(n)
            self._vectors.append(list(vector))
            self._texts.append(full_text)
            self._by_id[cid] = idx
            self._by_content[sig] = idx
            self._cortex["texts"] = self._texts
            self._cortex["node_count"] = len(nodes)
            self._cortex["built_at"] = _utc_now()
            self._cortex["demo"] = False if self._source == "mongo" else self._cortex.get("demo", False)

            if len(nodes) > self._max_nodes:
                self._curate_locked(record_curation=False)
            else:
                self._revision += 1

            kept_idx = self._by_id.get(cid)
            if kept_idx is None:
                return False

        self._emit({"type": "node_added", "id": cid, "i": kept_idx})
        return True

    def ingest_text(
        self,
        text: str,
        *,
        metadata: dict[str, Any] | None = None,
        node_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Synthetic ingest (demo/tests/live inject) — same path as mongo watcher."""
        from tools.memory_viz.hash_embed import resolve_embed_for_rag
        from tools.memory_viz.mongo_source import chunk_doc_to_node

        meta = dict(metadata or {})
        body = (text or "").strip()
        if not body:
            return None
        cid = node_id or f"live_{int(datetime.now(timezone.utc).timestamp() * 1000)}"
        doc = {
            "_id": cid,
            "chunk_id": cid,
            "text": body,
            "metadata": meta,
            "created_at": _utc_now(),
            "embedding": list(resolve_embed_for_rag()(f"{meta.get('type', '')} {body}")),
        }
        node, vec, full = chunk_doc_to_node(doc, index=0)
        if not self.add_node(node, vec, full):
            return None
        return self.get_node(cid)

    def public_cortex(self) -> dict[str, Any]:
        with self._lock:
            nodes = []
            for n in self._cortex.get("nodes") or []:
                nodes.append(
                    {
                        "i": n.get("i"),
                        "id": n.get("id"),
                        "pos": n.get("pos"),
                        "col": n.get("col"),
                        "lobe": n.get("lobe"),
                        "symbol": n.get("symbol"),
                        "source": n.get("source"),
                        "type": n.get("type"),
                        "title": n.get("title"),
                        "preview": n.get("preview"),
                        "created_at": n.get("created_at"),
                        "repeat_count": max(1, int(n.get("repeat_count") or 1)),
                        "nbs": n.get("nbs") or [],
                    }
                )
            return {
                "version": self._cortex.get("version", 1),
                "built_at": self._cortex.get("built_at"),
                "embedding_backend": self._cortex.get("embedding_backend"),
                "embedding_dim": self._cortex.get("embedding_dim"),
                "demo": bool(self._cortex.get("demo")),
                "source": self._source,
                "revision": self._revision,
                "max_nodes": self._max_nodes,
                "node_count": len(nodes),
                "nodes": nodes,
                "lobes": lobe_legend(),
            }

    def health(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "service": "memory-cortex",
                "demo": bool(self._cortex.get("demo")),
                "source": self._source,
                "revision": self._revision,
                "node_count": len(self._cortex.get("nodes") or []),
                "max_nodes": self._max_nodes,
                "evicted_total": self._evicted_total,
                "deduped_total": self._deduped_total,
                "curations_total": self._curations_total,
                "last_curated_at": self._last_curated_at,
                "embedding_backend": self._cortex.get("embedding_backend"),
                "embedding_dim": self._cortex.get("embedding_dim"),
                "built_at": self._cortex.get("built_at"),
                "ws": True,
                "ledger_blocked": sorted(LEDGER_COLLECTIONS),
            }

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        with self._lock:
            i = self._by_id.get(str(node_id))
            if i is None:
                return None
            nodes = self._cortex.get("nodes") or []
            if i < 0 or i >= len(nodes):
                return None
            n = nodes[i]
            text = self._texts[i] if i < len(self._texts) else n.get("preview")
            return {
                "i": n.get("i"),
                "id": n.get("id"),
                "lobe": n.get("lobe"),
                "symbol": n.get("symbol"),
                "source": n.get("source"),
                "type": n.get("type"),
                "title": n.get("title"),
                "preview": n.get("preview"),
                "text": text,
                "created_at": n.get("created_at"),
                "repeat_count": max(1, int(n.get("repeat_count") or 1)),
                "pos": n.get("pos"),
                "col": n.get("col"),
                "nbs": n.get("nbs") or [],
            }

    def query(self, text: str, *, top_k: int = 40) -> dict[str, Any]:
        from tools.memory_viz.hash_embed import resolve_embed_for_rag

        q = (text or "").strip()
        if not q:
            return {"query": "", "indices": [], "scores": [], "hits": []}
        with self._lock:
            matrix = list(self._vectors)
            nodes = list(self._cortex.get("nodes") or [])
            texts = list(self._texts)
        qv = resolve_embed_for_rag()(q)
        ranked = top_k_cosine(qv, matrix, k=top_k)
        indices = [i for i, _ in ranked]
        scores = [float(s) for _, s in ranked]
        hits = []
        for i, s in ranked:
            if i < 0 or i >= len(nodes):
                continue
            n = nodes[i]
            hits.append(
                {
                    "i": i,
                    "id": n.get("id"),
                    "score": round(float(s), 6),
                    "title": n.get("title"),
                    "symbol": n.get("symbol"),
                    "lobe": n.get("lobe"),
                    "type": n.get("type"),
                    "preview": n.get("preview"),
                    "text_preview": (texts[i][:120] if i < len(texts) else n.get("preview")),
                }
            )
        return {
            "query": q,
            "top_k": top_k,
            "indices": indices,
            "scores": scores,
            "hits": hits,
        }

    def public_graph(
        self,
        *,
        knn: int = 5,
        min_sim: float = 0.12,
        max_nodes: int = 800,
    ) -> dict[str, Any]:
        """Knowledge graph snapshot for Graph mode (Mode 2)."""
        from tools.memory_viz.graph_build import build_memory_graph

        with self._lock:
            nodes = list(self._cortex.get("nodes") or [])
            vectors = list(self._vectors)
            rev = self._revision
            demo = bool(self._cortex.get("demo"))
            source = self._source
        g = build_memory_graph(
            nodes,
            vectors,
            knn=knn,
            min_sim=min_sim,
            max_nodes=max_nodes,
        )
        g["revision"] = rev
        g["demo"] = demo
        g["source"] = source
        g["mode"] = "graph"
        g["lobes"] = lobe_legend()
        return g

    def graph_links_for_id(self, node_id: str, *, knn: int = 5) -> list[dict[str, Any]]:
        from tools.memory_viz.graph_build import links_for_new_node

        with self._lock:
            i = self._by_id.get(str(node_id))
            if i is None:
                return []
            nodes = list(self._cortex.get("nodes") or [])
            vectors = list(self._vectors)
        return links_for_new_node(i, nodes, vectors, knn=knn)


_STORE: CortexStore | None = None


def get_store() -> CortexStore:
    global _STORE
    if _STORE is None:
        _STORE = CortexStore()
    return _STORE


def reset_store_for_tests(*, max_nodes: int | None = None) -> CortexStore:
    global _STORE
    _STORE = CortexStore(max_nodes=max_nodes)
    return _STORE
