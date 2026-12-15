"""File indexing and search for UFinder."""

import ctypes
import errno
import heapq
import json
import logging
import math
import os
import select
import stat
import struct
import tempfile
import threading
import time
from typing import Any

from interface import normalize


LOGGER = logging.getLogger(__name__)
CACHE_FILE = os.path.expanduser(
    os.environ.get("UFINDER_CACHE_FILE", "~/.cache/ufinder_index.json")
)
CACHE_VERSION = 1
REFRESH_INTERVAL = 10 * 60
IGNORED_DIRECTORIES = {
    ".cache", ".git", "node_modules", ".local", ".mozilla", ".npm", "snap", "venv"
}

# Linux inotify masks. Keep these local so UFinder needs no extra package.
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ISDIR = 0x40000000
WATCH_MASK = (
    IN_ATTRIB | IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE
    | IN_DELETE_SELF | IN_MOVE_SELF
)
EVENT_HEADER = struct.Struct("iIII")


class SearchEngine:
    def __init__(self, home_path: str) -> None:
        self.home = os.path.abspath(os.path.expanduser(home_path))
        self.index: list[dict[str, Any]] = self.load_cache()
        self._cache_updated_at = getattr(self, "_loaded_cache_updated_at", 0.0)
        self._stop_event = threading.Event()
        self._build_lock = threading.Lock()
        self._worker = threading.Thread(
            target=self.index_loop, name="UFinder-indexer", daemon=True
        )
        self._worker.start()

    def load_cache(self) -> list[dict[str, Any]]:
        """Load a valid cache immediately; legacy list caches are refreshed soon."""
        self._loaded_cache_updated_at = 0.0
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as cache_file:
                data = json.load(cache_file)
        except FileNotFoundError:
            return []
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            LOGGER.warning("Could not read UFinder cache: %s", error)
            return []

        if isinstance(data, list):
            # Older UFinder versions wrote a bare list without a timestamp.
            entries = data
        elif (
            isinstance(data, dict)
            and data.get("version") == CACHE_VERSION
            and data.get("home") == self.home
            and isinstance(data.get("entries"), list)
        ):
            entries = data["entries"]
            try:
                self._loaded_cache_updated_at = float(data["updated_at"])
            except (KeyError, TypeError, ValueError):
                self._loaded_cache_updated_at = 0.0
        else:
            LOGGER.info("UFinder cache is incompatible; rebuilding it")
            return []

        valid_entries = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            path = entry.get("path")
            norm = entry.get("norm")
            mtime = entry.get("mtime")
            is_dir = entry.get("is_dir")
            if (
                not isinstance(path, str)
                or not isinstance(norm, str)
                or not isinstance(is_dir, bool)
                or isinstance(mtime, bool)
                or not isinstance(mtime, (int, float))
                or not math.isfinite(mtime)
            ):
                continue
            try:
                if os.path.commonpath((self.home, os.path.abspath(path))) != self.home:
                    continue
            except (OSError, ValueError):
                continue
            valid_entries.append(
                {"norm": norm, "path": path, "is_dir": is_dir, "mtime": float(mtime)}
            )

        if len(valid_entries) != len(entries):
            LOGGER.info("Discarded invalid entries from the UFinder cache")
            self._loaded_cache_updated_at = 0.0
        return valid_entries

    def index_loop(self) -> None:
        """Watch for filesystem changes, falling back to periodic scans if needed."""
        try:
            self._watch_loop()
        except (OSError, AttributeError) as error:
            LOGGER.warning("UFinder filesystem watching is unavailable: %s", error)
            self.build_index()
            while not self._stop_event.wait(REFRESH_INTERVAL):
                self.build_index()

    def _watch_loop(self) -> None:
        """Watch the home tree with inotify and reconcile the cache on startup."""
        libc = ctypes.CDLL(None, use_errno=True)
        inotify_init = getattr(libc, "inotify_init1", None)
        inotify_add_watch = getattr(libc, "inotify_add_watch", None)
        inotify_rm_watch = getattr(libc, "inotify_rm_watch", None)
        if not inotify_init or not inotify_add_watch or not inotify_rm_watch:
            raise OSError(errno.ENOSYS, "inotify is not available")

        inotify_init.argtypes = [ctypes.c_int]
        inotify_init.restype = ctypes.c_int
        inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        inotify_add_watch.restype = ctypes.c_int
        inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        inotify_rm_watch.restype = ctypes.c_int

        fd = inotify_init(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            error_number = ctypes.get_errno()
            raise OSError(error_number, os.strerror(error_number))

        path_by_watch: dict[int, str] = {}
        watch_by_path: dict[str, int] = {}

        def add_watch(path: str) -> None:
            encoded_path = os.fsencode(path)
            watch = inotify_add_watch(fd, encoded_path, WATCH_MASK)
            if watch < 0:
                error_number = ctypes.get_errno()
                if error_number in (errno.ENOSPC, errno.EMFILE, errno.ENFILE):
                    raise OSError(error_number, os.strerror(error_number), path)
                LOGGER.debug("Could not watch directory %s: %s", path, os.strerror(error_number))
                return
            previous_path = path_by_watch.get(watch)
            if previous_path and previous_path != path:
                watch_by_path.pop(previous_path, None)
            path_by_watch[watch] = path
            watch_by_path[path] = watch

        def remove_watch_tree(path: str) -> None:
            prefix = path + os.sep
            for watched_path, watch in list(watch_by_path.items()):
                if watched_path == path or watched_path.startswith(prefix):
                    inotify_rm_watch(fd, watch)
                    watch_by_path.pop(watched_path, None)
                    path_by_watch.pop(watch, None)

        self._active_add_watch = add_watch

        def add_watch_tree(start_path: str) -> None:
            pending = [start_path]
            while pending and not self._stop_event.is_set():
                directory = pending.pop()
                add_watch(directory)
                try:
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            if entry.name.startswith(".") or entry.name in IGNORED_DIRECTORIES:
                                continue
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    pending.append(entry.path)
                            except OSError:
                                continue
                except OSError as error:
                    LOGGER.debug("Could not inspect directory %s for watches: %s", directory, error)

        try:
            add_watch_tree(self.home)
            # Keep a recent cache in service; reconcile immediately only when it is stale.
            now = time.time()
            cache_age = now - self._cache_updated_at if self._cache_updated_at else None
            reconcile_at = None
            if cache_age is None or cache_age < 0 or cache_age >= REFRESH_INTERVAL:
                self.build_index()
            else:
                reconcile_at = time.monotonic() + (REFRESH_INTERVAL - cache_age)

            pending_paths: dict[str, bool] = {}
            quiet_until = 0.0

            while not self._stop_event.is_set():
                timeout = 0.5 if pending_paths else 1.0
                if reconcile_at is not None:
                    timeout = min(timeout, max(0.0, reconcile_at - time.monotonic()))
                readable, _, _ = select.select([fd], [], [], timeout)
                if readable:
                    try:
                        event_data = os.read(fd, 65536)
                    except BlockingIOError:
                        event_data = b""

                    offset = 0
                    overflow = False
                    while offset + EVENT_HEADER.size <= len(event_data):
                        watch, mask, _cookie, name_length = EVENT_HEADER.unpack_from(event_data, offset)
                        offset += EVENT_HEADER.size
                        name_bytes = event_data[offset:offset + name_length]
                        offset += name_length

                        if mask & IN_Q_OVERFLOW:
                            overflow = True
                            continue
                        watched_path = path_by_watch.get(watch)
                        if mask & IN_IGNORED:
                            path_by_watch.pop(watch, None)
                            if watched_path:
                                watch_by_path.pop(watched_path, None)
                            continue
                        if not watched_path:
                            continue

                        name = os.fsdecode(name_bytes.split(b"\0", 1)[0]) if name_length else ""
                        path = os.path.join(watched_path, name) if name else watched_path
                        if name.startswith("."):
                            continue
                        if name in IGNORED_DIRECTORIES and mask & IN_ISDIR:
                            continue

                        relevant = mask & (
                            IN_ATTRIB | IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO
                            | IN_CREATE | IN_DELETE | IN_DELETE_SELF | IN_MOVE_SELF
                        )
                        if relevant:
                            is_directory = bool(mask & IN_ISDIR)
                            pending_paths[path] = pending_paths.get(path, False) or is_directory
                            if is_directory and mask & (IN_DELETE | IN_MOVED_FROM | IN_DELETE_SELF):
                                remove_watch_tree(path)
                            if is_directory and mask & (IN_CREATE | IN_MOVED_TO):
                                add_watch_tree(path)
                            quiet_until = time.monotonic() + 0.5

                    if overflow:
                        LOGGER.warning("UFinder inotify queue overflowed; rebuilding the index")
                        pending_paths.clear()
                        for watched_path in list(watch_by_path):
                            remove_watch_tree(watched_path)
                        add_watch_tree(self.home)
                        self.build_index()
                        reconcile_at = None
                        quiet_until = 0.0

                if pending_paths and time.monotonic() >= quiet_until:
                    self._sync_changed_paths(pending_paths)
                    pending_paths.clear()

                if reconcile_at is not None and time.monotonic() >= reconcile_at:
                    self.build_index()
                    reconcile_at = None
            if pending_paths:
                self._sync_changed_paths(pending_paths)
        finally:
            self._active_add_watch = None
            os.close(fd)

    def _sync_changed_paths(self, changed_paths: dict[str, bool]) -> None:
        """Replace only changed paths (or a changed directory subtree) in the index."""
        for path in changed_paths:
            if not changed_paths[path] and os.path.isdir(path):
                changed_paths[path] = True

        candidates = sorted(changed_paths, key=lambda path: (path.count(os.sep), path))
        roots: list[str] = []
        directory_roots: list[str] = []
        for path in candidates:
            if any(path == parent or path.startswith(parent + os.sep) for parent in directory_roots):
                continue
            roots.append(path)
            if changed_paths[path]:
                directory_roots.append(path)

        root_set = set(roots)
        old_index = self.index
        retained = [
            item for item in old_index
            if item["path"] not in root_set
            and not any(item["path"].startswith(root + os.sep) for root in directory_roots)
        ]

        replacements: dict[str, dict[str, Any]] = {}
        for root in roots:
            try:
                entries = self._index_subtree(root)
            except OSError as error:
                LOGGER.debug("Could not update changed path %s: %s", root, error)
                continue
            for item in entries:
                replacements[item["path"]] = item

        parent_paths = {os.path.dirname(path) for path in roots}
        for parent in parent_paths:
            if parent == self.home or not parent.startswith(self.home + os.sep):
                continue
            try:
                info = os.stat(parent)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                replacements[parent] = {
                    "norm": normalize(os.path.basename(parent)),
                    "path": parent,
                    "is_dir": True,
                    "mtime": info.st_mtime,
                }
        updated = retained + list(replacements.values())
        updated.sort(key=lambda item: item["mtime"], reverse=True)
        self.index = updated
        self.save_cache(updated)

    def _index_subtree(self, path: str) -> list[dict[str, Any]]:
        """Collect one changed file or directory tree, adding watches as needed."""
        results: list[dict[str, Any]] = []
        pending = [path]
        while pending:
            current = pending.pop()
            if current != self.home and os.path.basename(current).startswith("."):
                continue
            try:
                info = os.stat(current)
            except OSError:
                continue

            is_directory = stat.S_ISDIR(info.st_mode)
            if current != self.home:
                results.append(
                    {
                        "norm": normalize(os.path.basename(current)),
                        "path": current,
                        "is_dir": is_directory,
                        "mtime": info.st_mtime,
                    }
                )

            if not is_directory or os.path.islink(current):
                continue

            # Add watches through the same inotify fd as the active watcher.
            # The watcher stores this callback on the engine while it is running.
            add_watch = getattr(self, "_active_add_watch", None)
            if add_watch:
                add_watch(current)

            try:
                with os.scandir(current) as children:
                    for child in children:
                        if child.name.startswith("."):
                            continue
                        try:
                            if child.is_dir(follow_symlinks=False):
                                if child.name in IGNORED_DIRECTORIES:
                                    continue
                            pending.append(child.path)
                        except OSError:
                            continue
            except OSError as error:
                LOGGER.debug("Could not scan changed directory %s: %s", current, error)
        return results

    def build_index(self) -> bool:
        """Build and atomically publish an index; return False if one is running."""
        if not self._build_lock.acquire(blocking=False):
            return False

        try:
            new_index: list[dict[str, Any]] = []
            ignore = {".cache", ".git", "node_modules", ".local", ".mozilla", ".npm", "snap", "venv"}

            def walk_error(error: OSError) -> None:
                LOGGER.debug("Skipping inaccessible directory during indexing: %s", error)

            try:
                for root, dirs, files in os.walk(
                    self.home, topdown=True, onerror=walk_error, followlinks=False
                ):
                    dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ignore]

                    for name in dirs + files:
                        if self._stop_event.is_set():
                            return False
                        if name.startswith("."):
                            continue

                        path = os.path.join(root, name)
                        try:
                            # One metadata lookup replaces access(), stat(), and isdir().
                            info = os.stat(path)
                        except OSError as error:
                            LOGGER.debug("Skipping inaccessible path %s: %s", path, error)
                            continue

                        new_index.append(
                            {
                                "norm": normalize(name),
                                "path": path,
                                "is_dir": stat.S_ISDIR(info.st_mode),
                                "mtime": info.st_mtime,
                            }
                        )

                    if len(new_index) >= 100_000:
                        LOGGER.info("UFinder index reached its 100,000-entry limit")
                        break
            except OSError as error:
                LOGGER.warning("UFinder could not finish scanning %s: %s", self.home, error)

            new_index.sort(key=lambda item: item["mtime"], reverse=True)
            self.index = new_index
            self.save_cache(new_index)
            return True
        finally:
            self._build_lock.release()

    def save_cache(self, entries: list[dict[str, Any]]) -> None:
        """Write a versioned cache by replacing the old file atomically."""
        cache_dir = os.path.dirname(CACHE_FILE)
        temp_path = None
        try:
            os.makedirs(cache_dir, exist_ok=True)
            payload = {
                "version": CACHE_VERSION,
                "home": self.home,
                "updated_at": time.time(),
                "entries": entries,
            }
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=cache_dir,
                prefix=".ufinder_index_", suffix=".tmp", delete=False
            ) as cache_file:
                temp_path = cache_file.name
                json.dump(payload, cache_file, ensure_ascii=False, separators=(",", ":"))
                cache_file.flush()
                os.fsync(cache_file.fileno())
            os.replace(temp_path, CACHE_FILE)
        except OSError as error:
            LOGGER.warning("Could not save UFinder cache: %s", error)
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError as error:
                    LOGGER.debug("Could not remove temporary UFinder cache: %s", error)

    def close(self) -> None:
        """Ask the index worker to stop and wait briefly for an active scan."""
        self._stop_event.set()
        if self._worker.is_alive() and threading.current_thread() is not self._worker:
            self._worker.join(timeout=2.0)

    @staticmethod
    def _is_subsequence(query: str, name: str) -> bool:
        """Return whether query characters occur in order in name."""
        query_pos = 0
        for character in name:
            if character == query[query_pos]:
                query_pos += 1
                if query_pos == len(query):
                    return True
        return False

    def search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        clean_query = normalize(query)
        if not clean_query or max_results <= 0:
            return []

        # Keep only the best requested results while still considering the full index.
        def ranked_items():
            for item in self.index:
                norm_name = item["norm"]
                if norm_name.startswith(clean_query):
                    score = 0
                elif clean_query in norm_name:
                    score = 1
                elif self._is_subsequence(clean_query, norm_name):
                    score = 2
                else:
                    continue
                yield item, score

        best = heapq.nsmallest(
            max_results,
            ranked_items(),
            key=lambda result: (result[1], -result[0].get("mtime", 0)),
        )
        return [item for item, _score in best]
