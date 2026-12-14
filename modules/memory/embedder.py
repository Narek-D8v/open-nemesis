"""Эмбеддинги модуля памяти.

По умолчанию — локальная модель fastembed (ONNX, без torch). Если её нет или
она не скачалась, модуль не падает: включается детерминированный hash-эмбеддер
(слова + символьные триграммы). Векторный поиск тогда слабее, но FTS и сами
факты продолжают работать.
"""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
from typing import Any

from nemus.utils.logger import logger

DIM = 384
_WORD_RE = re.compile(r"[\w\-]+", re.UNICODE)


class HashEmbedder:
    """Signed feature hashing: без зависимостей и без сети."""

    name = "hash"
    dim = DIM

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(text) for text in texts]

    def _one(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for token in _tokens(text):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            value = int.from_bytes(digest, "little")
            index = value % self.dim
            sign = 1.0 if (value >> 63) & 1 else -1.0
            vector[index] += sign
        norm = math.sqrt(sum(item * item for item in vector))
        if norm <= 0:
            return vector
        return [item / norm for item in vector]


class LocalEmbedder:
    """fastembed TextEmbedding; инициализация ленивая (первый вызов)."""

    name = "local"

    def __init__(self, model: str, cache_dir: str | Path) -> None:
        self.model = model
        self.cache_dir = Path(cache_dir)
        self._model: Any = None
        self.dim = 0

    def _ensure(self) -> Any:
        if self._model is not None:
            return self._model
        from fastembed import TextEmbedding

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._model = TextEmbedding(
            model_name=self.model, cache_dir=str(self.cache_dir)
        )
        return self._model

    def embed(self, texts: list[str]) -> list[list[float]]:
        model = self._ensure()
        vectors = [list(map(float, item)) for item in model.embed(texts)]
        if vectors:
            self.dim = len(vectors[0])
        return vectors


class Embedder:
    """Обёртка с откатом на hash, чтобы сбой модели не ронял модуль."""

    def __init__(self, config: dict[str, Any], cache_dir: str | Path) -> None:
        requested = str(config.get("embedder") or "local").strip().lower()
        model = str(
            config.get("model") or "intfloat/multilingual-e5-small"
        ).strip()
        self.name = "hash"
        self.dim = DIM
        self._impl: Any = HashEmbedder()
        if requested in ("local", "auto", "fastembed"):
            try:
                candidate = LocalEmbedder(model, cache_dir)
                candidate._ensure()
                self._impl = candidate
                self.name = "local"
                self.dim = candidate.dim or 0
                logger.info(f"Память: локальный эмбеддер {model}")
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"Память: fastembed недоступен ({type(exc).__name__}: {exc}); "
                    "использую hash-эмбеддер"
                )
        elif requested not in ("hash", ""):
            logger.warning(
                f"Память: неизвестный эмбеддер {requested!r}, использую hash"
            )

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            vectors = self._impl.embed(texts)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Память: эмбеддер упал ({type(exc).__name__}: {exc}); "
                "переключаюсь на hash"
            )
            self._impl = HashEmbedder()
            self.name = "hash"
            self.dim = DIM
            vectors = self._impl.embed(texts)
        if vectors and not self.dim:
            self.dim = len(vectors[0])
        return vectors


def _tokens(text: str) -> list[str]:
    words = [word.lower() for word in _WORD_RE.findall(str(text or ""))]
    tokens: list[str] = []
    for word in words:
        tokens.append(word)
        if len(word) >= 3:
            padded = f" {word} "
            tokens.extend(
                padded[index : index + 3]
                for index in range(len(padded) - 2)
            )
    return tokens


__all__ = ["DIM", "Embedder", "HashEmbedder", "LocalEmbedder"]
