# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Vector memory kept in numpy, optionally persisted to a folder:

    <path>/meta.json      embedding model and vector size the store was built with
    <path>/items.jsonl    one item per line: id, text, metadata, created
    <path>/vectors.npy    normalized float32 vectors, one row per item, in the same order

Files are rewritten atomically on every change, which is fine up to tens of thousands of items.
"""
import glob
import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from modulus.core.documents import DocumentError, read_document
from modulus.core.resources.embedding import EmbeddingModel
from modulus.core.resources.memory.memory import MemoryItem, VectorMemory

FORMAT_VERSION = 1
CHUNK_CHARS = 1000
CHUNKING = f"headings-paragraphs-{CHUNK_CHARS}"


class LocalMemory(VectorMemory):
    type = "local"

    def __init__(self, name: str, embedder: EmbeddingModel, path: str | None = None,
                 top_k: int = 4, min_score: float = 0.3, max_items: int = 5000, read_only: bool = False):
        super().__init__(name, top_k=top_k, min_score=min_score, read_only=read_only)
        self.embedder = embedder
        self.model = getattr(embedder, "model_name", type(embedder).__name__)
        self.path = Path(path) if path else None
        self.max_items = max_items
        self.lock = threading.RLock()
        self._items: list[MemoryItem] = []
        self._vectors = np.zeros((0, 0), dtype=np.float32)
        if self.path is not None:
            self._load()

    # ----------------------------
    # Persistence
    # ----------------------------

    def _load(self) -> None:
        if self.path is None:
            return
        meta_file = self.path / "meta.json"
        if not meta_file.exists():
            return
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if meta.get("embedding") != self.model:
            raise ValueError(
                f"Memory '{self.name}' at {self.path} was built with embedding model '{meta.get('embedding')}', "
                f"but is configured with '{self.model}'. Vectors from different models can't be compared: "
                f"delete {self.path} or point `path` somewhere else."
            )
        items = []
        with open(self.path / "items.jsonl", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    d = json.loads(line)
                    items.append(MemoryItem(d["id"], d["text"], d.get("metadata", {}), d.get("created", 0.0)))
        vectors = np.load(self.path / "vectors.npy")
        if len(items) != len(vectors):
            raise ValueError(f"Memory '{self.name}' at {self.path} is corrupt: "
                             f"{len(items)} items but {len(vectors)} vectors")
        self._items, self._vectors = items, vectors.astype(np.float32)

    def _save(self) -> None:
        if self.path is None:
            return
        self.path.mkdir(parents=True, exist_ok=True)
        meta = {"version": FORMAT_VERSION, "embedding": self.model,
                "dim": int(self._vectors.shape[1]) if len(self._items) else None}
        _write_atomic(self.path / "meta.json", json.dumps(meta, indent=2).encode("utf-8"))
        lines = "".join(json.dumps({"id": i.id, "text": i.text, "metadata": i.metadata, "created": i.created}) + "\n"
                        for i in self._items)
        _write_atomic(self.path / "items.jsonl", lines.encode("utf-8"))
        tmp = self.path / "vectors.tmp.npy"
        np.save(tmp, self._vectors)
        os.replace(tmp, self.path / "vectors.npy")

    # ----------------------------
    # Vectors
    # ----------------------------

    def _embed(self, texts: list[str]) -> np.ndarray:
        vectors = np.asarray(self.embedder.embed_batch(texts), dtype=np.float32)
        if len(self._items) and vectors.shape[1] != self._vectors.shape[1]:
            raise ValueError(f"Memory '{self.name}': embedding size changed from {self._vectors.shape[1]} "
                             f"to {vectors.shape[1]}; was the embedding model swapped?")
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        return vectors / np.where(norms == 0, 1, norms)

    def _append(self, texts: list[str], metadatas: list[dict[str, Any]]) -> list[str]:
        vectors = self._embed(texts)
        now = time.time()
        new = [MemoryItem(uuid.uuid4().hex[:12], t, m, now) for t, m in zip(texts, metadatas)]
        self._items.extend(new)
        self._vectors = vectors if self._vectors.size == 0 else np.vstack([self._vectors, vectors])
        self._evict()
        self._save()
        return [i.id for i in new]

    def _evict(self) -> None:
        """Drop the oldest items over max_items. Chunks loaded from `sources` are kept."""
        overflow = len(self._items) - self.max_items
        if overflow <= 0:
            return
        drop = set()
        for index in sorted(range(len(self._items)), key=lambda i: self._items[i].created):
            if len(drop) == overflow:
                break
            if self._items[index].metadata.get("kind") != "source":
                drop.add(index)
        self._keep([i for i in range(len(self._items)) if i not in drop])

    def _keep(self, indices: list[int]) -> None:
        self._items = [self._items[i] for i in indices]
        self._vectors = self._vectors[indices] if indices else np.zeros((0, 0), dtype=np.float32)

    # ----------------------------
    # VectorMemory
    # ----------------------------

    def add(self, text: str, metadata: dict[str, Any] | None = None) -> str:
        with self.lock:
            return self._append([text], [dict(metadata or {})])[0]

    def search(self, query: str, k: int | None = None, min_score: float | None = None) -> list[MemoryItem]:
        k = self.top_k if k is None else k
        min_score = self.min_score if min_score is None else min_score
        with self.lock:
            if not self._items:
                return []
            scores = self._vectors @ self._embed([query])[0]
            order = np.argsort(-scores)[:k]
            return [MemoryItem(self._items[i].id, self._items[i].text, self._items[i].metadata,
                               self._items[i].created, float(scores[i]))
                    for i in order if scores[i] >= min_score]

    def items(self, offset: int = 0, limit: int = 50) -> tuple[list[MemoryItem], int]:
        with self.lock:
            newest = sorted(self._items, key=lambda i: i.created, reverse=True)
        return newest[offset:offset + limit], len(newest)

    def delete(self, item_id: str) -> bool:
        with self.lock:
            keep = [i for i, item in enumerate(self._items) if item.id != item_id]
            if len(keep) == len(self._items):
                return False
            self._keep(keep)
            self._save()
            return True

    def count(self) -> int:
        with self.lock:
            return len(self._items)

    def describe(self) -> dict[str, Any]:
        with self.lock:
            sources = sorted({i.metadata["source"] for i in self._items if i.metadata.get("kind") == "source"})
            return {"name": self.name, "type": self.type, "count": len(self._items), "embedding": self.model,
                    "path": str(self.path) if self.path else None, "read_only": self.read_only,
                    "max_items": self.max_items, "sources": sources}

    # ----------------------------
    # Sources
    # ----------------------------

    def sync_sources(self, patterns: list[str]) -> dict[str, int]:
        """
        Load files matching `patterns` (globs, relative to the working directory) as chunks.
        Files that haven't changed since the last sync are skipped; changed or deleted files have
        their old chunks replaced or removed. Returns counts of what happened.
        """
        files = {}
        for pattern in patterns:
            pattern = pattern[len("@file:"):] if pattern.startswith("@file:") else pattern
            for match in sorted(glob.glob(os.path.expanduser(pattern), recursive=True)):
                if os.path.isfile(match):
                    files[os.path.normpath(match)] = None

        stats = {"files": len(files), "updated": 0, "unchanged": 0, "removed": 0, "chunks": 0}
        with self.lock:
            known: dict[str, str] = {}
            for item in self._items:
                if item.metadata.get("kind") == "source":
                    known[item.metadata["source"]] = item.metadata.get("hash", "")

            for path in files:
                try:
                    text = read_document(path)   # text, or a PDF's or Word file's text
                except DocumentError as e:
                    print(f"[modulus] memory {self.name}: skipping {path}: {e}")
                    continue
                # Includes how files are chunked, so changing that re-indexes them
                digest = hashlib.sha256(f"{CHUNKING}:{text}".encode()).hexdigest()[:16]
                if known.get(path) == digest:
                    stats["unchanged"] += 1
                    continue
                self._drop_source(path)
                chunks = chunk_text(text)
                if chunks:
                    self._append(chunks, [{"kind": "source", "source": path, "chunk": i, "hash": digest}
                                          for i in range(len(chunks))])
                stats["updated"] += 1
                stats["chunks"] += len(chunks)

            for path in set(known) - set(files):
                self._drop_source(path)
                stats["removed"] += 1
            if stats["updated"] or stats["removed"]:
                self._save()
        return stats

    def _drop_source(self, path: str) -> None:
        self._keep([i for i, item in enumerate(self._items)
                    if not (item.metadata.get("kind") == "source" and item.metadata.get("source") == path)])


def chunk_text(text: str, size: int = CHUNK_CHARS) -> list[str]:
    """
    Split text into chunks of up to ~`size` characters. Markdown headings start a new chunk, so
    each section is recalled on its own; within a section, chunks break between paragraphs.
    """
    text = text.replace("\r\n", "\n")
    sections = [s.strip() for s in re.split(r"\n(?=#{1,6} )", "\n" + text) if s.strip()]
    chunks: list[str] = []
    carry = ""
    for section in sections:
        section = f"{carry}\n\n{section}" if carry else section
        carry = ""
        # A heading with nothing under it (e.g. the document title) joins the next section
        if "\n" not in section and section.startswith("#"):
            carry = section
            continue
        chunks.extend(_chunk_paragraphs(section, size))
    if carry:
        chunks.append(carry)
    return chunks


def _chunk_paragraphs(text: str, size: int) -> list[str]:
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    current = ""
    for p in paragraphs:
        while len(p) > size:
            cut = p.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            if current:
                chunks.append(current)
                current = ""
            chunks.append(p[:cut].strip())
            p = p[cut:].strip()
        if current and len(current) + len(p) + 2 > size:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{p}" if current else p
    if current:
        chunks.append(current)
    return chunks


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
