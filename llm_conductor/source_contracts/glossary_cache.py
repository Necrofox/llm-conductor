"""Released glossary matching cache, used exclusively by source readers."""
import re
import threading
from collections import OrderedDict
from typing import Optional

from llm_conductor.source_contracts.constants_115 import DEFAULT_GLOSSARY_CACHE_MAX_SIZE


class GlossaryPatternCache:
    """
    LRU cache of compiled glossary regex patterns.

    Uses an OrderedDict for LRU eviction, tracks hit/miss counters and is
    thread-safe through a single non-reentrant threading.Lock.

    Thread-safety contract: get_stats() takes self._lock for a consistent
    snapshot. __len__() and __repr__() are deliberately lock-free instead -
    debug output has no reason to risk a deadlock (self._lock is not
    reentrant, so calling them from code that already holds it would hang
    forever) or to block on it; they may rarely race with a concurrent
    mutation and read a size or counters a moment out of sync, which is
    acceptable for a size check or a repr(). Code that needs the same
    fields while already holding the lock calls the private
    _stats_unlocked() directly, the same way __repr__() does.
    """

    def __init__(self, max_size: int = DEFAULT_GLOSSARY_CACHE_MAX_SIZE):
        """
        Args:
            max_size: Maximum number of compiled patterns to keep.
        """
        if max_size <= 0:
            raise ValueError(f"max_size must be positive, got {max_size}")

        self._cache: OrderedDict[str, re.Pattern] = OrderedDict()
        self._max_size: int = max_size
        self._lock: threading.Lock = threading.Lock()

        self._hits: int = 0
        self._misses: int = 0
        self._evictions: int = 0

    def get(self, term: str, use_word_boundaries: bool = True) -> Optional[re.Pattern]:
        """
        Return a compiled pattern from the LRU cache, or None on a miss.

        A hit moves the entry to the most-recently-used end.

        Args:
            term: Glossary term.
            use_word_boundaries: Whether the cached pattern used word boundaries.

        Returns:
            Compiled re.Pattern, or None if the term is not cached.
        """
        cache_key = self._build_cache_key(term, use_word_boundaries)

        with self._lock:
            if cache_key in self._cache:
                self._cache.move_to_end(cache_key)
                self._hits += 1
                return self._cache[cache_key]

            self._misses += 1
            return None

    def put(self, term: str, pattern: re.Pattern, use_word_boundaries: bool = True) -> None:
        """
        Insert a compiled pattern, evicting the oldest entry when full.

        Args:
            term: Glossary term.
            pattern: Compiled regex pattern.
            use_word_boundaries: Whether the pattern is anchored to word boundaries.
        """
        if not isinstance(pattern, re.Pattern):
            raise TypeError(f"pattern must be re.Pattern, got {type(pattern).__name__}")

        cache_key = self._build_cache_key(term, use_word_boundaries)

        with self._lock:
            # Another thread may have inserted the same key between get() and put().
            if cache_key in self._cache:
                self._cache[cache_key] = pattern
                self._cache.move_to_end(cache_key)
                return

            if len(self._cache) >= self._max_size:
                self._cache.popitem(last=False)
                self._evictions += 1

            self._cache[cache_key] = pattern

    def get_or_compile(self, term: str, use_word_boundaries: bool = True) -> re.Pattern:
        """
        Get a compiled pattern from the cache, or compile and cache a new one.

        The main entry point for the cache; compilation and storage are
        handled automatically. Thread-safe.

        Args:
            term: Glossary term.
            use_word_boundaries: Whether to anchor the term to non-word
                boundaries.

        Returns:
            Compiled re.Pattern.
        """
        pattern = self.get(term, use_word_boundaries)
        if pattern is not None:
            return pattern

        if use_word_boundaries:
            # Lookaround, not \b: \b never matches next to punctuation, so a
            # term with a non-word character at either edge (C++, Dr., .NET)
            # would otherwise never be found.
            pattern = re.compile(r'(?<!\w)' + re.escape(term) + r'(?!\w)', re.IGNORECASE)
        else:
            pattern = re.compile(re.escape(term), re.IGNORECASE)

        self.put(term, pattern, use_word_boundaries)

        return pattern

    def clear(self) -> None:
        """Clear all patterns and reset hit/miss/eviction counters."""
        with self._lock:
            self._cache.clear()
            self._hits = 0
            self._misses = 0
            self._evictions = 0

    def get_stats(self) -> dict:
        """
        Return usage statistics of the cache.

        Returns:
            dict with hits, misses, hit_rate, size and evictions.
        """
        with self._lock:
            return self._stats_unlocked()

    def _stats_unlocked(self) -> dict:
        """Same as get_stats(), for callers that already hold self._lock."""
        total_requests = self._hits + self._misses
        hit_rate = (self._hits / total_requests * 100) if total_requests > 0 else 0.0

        return {
            'hits': self._hits,
            'misses': self._misses,
            'total_requests': total_requests,
            'hit_rate': hit_rate,
            'cache_size': len(self._cache),
            'max_size': self._max_size,
            'evictions': self._evictions
        }

    def resize(self, new_max_size: int) -> None:
        """
        Change the capacity, evicting oldest entries that no longer fit.

        Args:
            new_max_size: New maximum number of patterns.
        """
        if new_max_size <= 0:
            raise ValueError(f"new_max_size must be positive, got {new_max_size}")

        with self._lock:
            self._max_size = new_max_size

            while len(self._cache) > self._max_size:
                self._cache.popitem(last=False)
                self._evictions += 1

    def _build_cache_key(self, term: str, use_word_boundaries: bool) -> str:
        """
        Build the OrderedDict key from the term and the boundary flag.

        Args:
            term: Glossary term.
            use_word_boundaries: Whether the pattern uses word boundaries.

        Returns:
            Cache key string (`wb:` / `nb:` prefix + term).
        """
        # Prefix keeps the same term with and without boundaries as distinct entries.
        prefix = "wb:" if use_word_boundaries else "nb:"
        return f"{prefix}{term}"

    def __len__(self) -> int:
        """Current number of cached patterns. Lock-free - see the class docstring."""
        return len(self._cache)

    def __repr__(self) -> str:
        """Debug representation. Lock-free (_stats_unlocked()) - see the class docstring."""
        stats = self._stats_unlocked()
        return (
            f"GlossaryPatternCache(size={stats['cache_size']}/{stats['max_size']}, "
            f"hits={stats['hits']}, misses={stats['misses']}, "
            f"hit_rate={stats['hit_rate']:.1f}%)"
        )
