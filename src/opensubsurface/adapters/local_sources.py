"""Owner-configured read-only filesystem sources for the single-owner local profile.

POSIX openat/O_NOFOLLOW and native Windows pinned handles bind access to registered roots.
Scan is metadata-only; explicit upload creates the existing bounded immutable import snapshot.
"""

import os
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

import portalocker

from opensubsurface.errors import DomainError, require
from opensubsurface.persistence.store import digest, now, uid
from opensubsurface.platform_io import (
    is_reparse,
    normalized_path,
    scan_descriptor,
    volume_id,
    windows_opened,
)

STATE = "owner:local_sources"
# Last folder accepted from the extension settings, and why the current one could not be registered.
CONFIGURED = "owner:configured_source"
PROBE_SECONDS = 3
REPLACED_REMEDIATION = (
    "If you replaced or re-exported this folder on purpose, open the Kanysh viewer, click Add folder and "
    "choose the same folder again. Or, in the extension settings, clear Model folder and save, then choose "
    "it again and save. Nothing has to be deleted. Afterwards run folder_assess again for new file revisions."
)
UNAVAILABLE_REMEDIATION = (
    "Check that the folder exists, its disk or network share is connected and Kanysh may read it. A folder "
    "that is already registered works again as soon as it is back. If it was moved, click Add folder in the "
    "Kanysh viewer and choose the new location."
)
EXTENSIONS = {
    ".csv",
    ".las",
    ".sgy",
    ".segy",
    ".npy",
    ".json",
    ".grdecl",
    ".inc",
    ".egrid",
    ".roff",
    ".prop",
    ".data",
    ".txt",
    ".asc",
    ".dat",
    ".gri",
    ".irap",
    ".zmap",
    ".cps",
    ".fgr",
    ".well",
    ".rmswell",
    ".pol",
    ".poi",
    ".roffasc",
}
MAX_DIRECTORY_ENTRIES = 10_000
MAX_UPLOAD_BYTES = 256 * 1024**2


def revision(info):
    """Identity of one file version inside a registered folder.

    The volume is checked once, on the folder root (same_folder); its boot-time number must not
    be part of a revision that callers keep. "scheme" separates these from revisions recorded
    up to 0.2.0.dev7, which included st_dev: those never match and require a new scan.
    """
    return digest(
        dict(
            scheme=2,
            inode=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
        )
    )


def path_revision(path):
    """Revision of a file named by path, computed exactly as source reads do.

    Windows os.stat(path) and os.fstat(fd) fill volume/file IDs through different APIs,
    so a path stat can disagree with every later fstat check. Always use the descriptor.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        return revision(os.fstat(fd))
    finally:
        os.close(fd)


def parts(path):
    require(
        "\\" not in path and "\x00" not in path and ":" not in path,
        "INVALID_SOURCE_PATH",
        "Invalid relative path",
        "path",
    )
    p = PurePosixPath(path)
    require(
        not p.is_absolute()
        and all(not part.startswith(".") and not part.endswith((".", " ")) for part in p.parts),
        "INVALID_SOURCE_PATH",
        "Path must be relative to the source folder; hidden parts and '..' are not allowed",
        "path",
    )
    return p.parts


def replaced(root):
    return DomainError(
        "SOURCE_CHANGED",
        f"The folder {root} is not the one the owner allowed: it was replaced or is on another disk",
        remediation=REPLACED_REMEDIATION,
    )


def same_folder(source, info, volume):
    """Compare a registration with an open folder. volume is only needed for records that have one.

    Without a volume UUID the check stays strict: st_dev must match, so after a reboot such a
    folder may have to be chosen again. It is never accepted on the inode alone.
    """
    if info.st_ino != source["inode"]:
        return False
    if source.get("volume_id"):
        return volume == source["volume_id"]
    return info.st_dev == source["device"]


def probe(directory):
    """(root, stat, volume id) of a folder; every failure is a DomainError."""
    try:
        root = normalized_path(directory)
        if os.name == "nt":
            with windows_opened(root, (), True) as (_, info):
                require(info.st_ino != 0, "SOURCE_ACCESS_DENIED", "Filesystem must expose a stable file ID")
            return root, info, None
        require(not root.is_symlink(), "SOURCE_ACCESS_DENIED", "Source cannot be a symlink")
        root = root.resolve()
        require(root.is_dir(), "INVALID_SOURCE_PATH", "The source must be an existing folder")
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return root, os.fstat(fd), volume_id(fd)
        finally:
            os.close(fd)
    except OSError as error:
        raise DomainError(
            "SOURCE_ACCESS_DENIED",
            f"The folder {directory} cannot be opened ({type(error).__name__})",
            remediation=UNAVAILABLE_REMEDIATION,
        ) from error


def problem(error):
    if not isinstance(error, DomainError):
        error = DomainError("SOURCE_UNAVAILABLE", "Folder check failed: " + type(error).__name__)
    return dict(
        code=error.code, message=error.message, remediation=error.remediation or UNAVAILABLE_REMEDIATION
    )


def bounded(function, seconds, deadline=None):
    """Run a filesystem check that a dead share or a pending OS permission prompt could block forever."""
    box = {}

    def run():
        try:
            box["value"] = function()
        except Exception as error:
            box["error"] = error

    thread = threading.Thread(target=run, daemon=True, name="kanysh-source-check")
    thread.start()

    def result():
        thread.join(max(0, (deadline or started + seconds) - time.monotonic()))
        if "error" in box:
            raise box["error"]
        if "value" not in box:
            raise DomainError(
                "SOURCE_TIMEOUT",
                f"The folder did not answer within {seconds} s",
                remediation="A disconnected network share or a waiting system permission prompt can cause "
                "this. " + UNAVAILABLE_REMEDIATION,
            )
        return box["value"]

    started = time.monotonic()
    return result


@contextmanager
def opened_source(source, path, directory=False):
    components = parts(path)
    require(directory or bool(components), "INVALID_SOURCE_PATH", "Select a file")
    if os.name == "nt":
        try:
            with windows_opened(Path(source["root"]), components, directory) as (fd, info):
                if not same_folder(source, info, None):
                    raise replaced(source["root"])
                yield fd, source
        except OSError as error:
            raise DomainError(
                "SOURCE_ACCESS_DENIED", "Source unavailable or contains a reparse point"
            ) from error
        return
    descriptors = []
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        current = os.open(source["root"], flags)
        descriptors.append(current)
        info = os.fstat(current)
        if not same_folder(source, info, volume_id(current) if source.get("volume_id") else None):
            raise replaced(source["root"])
        for index, component in enumerate(components):
            leaf = index == len(components) - 1
            entry_flags = flags if directory or not leaf else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            current = os.open(component, entry_flags, dir_fd=current)
            descriptors.append(current)
        info = os.fstat(current)
        require(
            stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode),
            "INVALID_SOURCE_PATH",
            "A regular folder or file is required; special files are not allowed",
        )
        yield current, source
    except OSError as error:
        raise DomainError(
            "SOURCE_ACCESS_DENIED", "Source is not accessible or the path contains a symlink"
        ) from error
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


class LocalSources:
    def __init__(self, store):
        self.store = store
        self.migrated = []  # Records upgraded by this instance, for the startup log.

    def _lock(self):
        return portalocker.Lock(self.store.root / "sources.lock", mode="a", timeout=120)

    def list(self):
        """Registered folders with their live status, plus a configured folder that failed to register."""
        sources = list(self.store.get_state(STATE, {}).values())
        deadline = time.monotonic() + PROBE_SECONDS
        checks = [
            bounded(lambda source=source: probe(source["root"]), PROBE_SECONDS, deadline)
            for source in sources
        ]
        rows = []
        for source, check in zip(sources, checks):
            try:
                _, info, volume = check()
                source = self._upgrade(source, info, volume)
                if not same_folder(source, info, volume):
                    raise replaced(source["root"])
                rows.append(dict(source, status="AVAILABLE"))
            except Exception as error:
                rows.append(dict(source, status="UNAVAILABLE", problem=problem(error)))
        configured = self.store.get_state(CONFIGURED, {})
        failed = configured.get("problem")
        if failed and not any(
            os.path.normcase(s["root"]) == os.path.normcase(configured["root"]) for s in sources
        ):
            rows.append(
                dict(
                    id=None,
                    name=Path(configured["root"]).name,
                    root=configured["root"],
                    read_only=True,
                    status="UNAVAILABLE",
                    problem=failed,
                )
            )
        return rows

    def register(self, name, directory, confirmed=False):
        """confirmed: the owner chose this folder just now, so a replaced folder may be accepted."""
        require(bool(name.strip()) and len(name) <= 120, "INVALID_ARGUMENTS", "Give the source a short name")
        # Outside the lock: a hanging share must not block other registrations.
        root, info, volume = probe(directory)
        with self._lock():
            source = self._register(name, root, info, volume, confirmed)
            configured = self.store.get_state(CONFIGURED, {})
            if configured.get("problem") and configured["root"] in (
                str(root),
                str(normalized_path(directory)),
            ):
                self.store.set_state(CONFIGURED, dict(configured, problem=None))
            return source

    def _register(self, name, root, info, volume, confirmed):
        sources = self.store.get_state(STATE, {})
        existing = next(
            (s for s in sources.values() if os.path.normcase(s["root"]) == os.path.normcase(str(root))), None
        )
        identity = dict(device=info.st_dev, inode=info.st_ino, volume_id=volume)
        if existing:
            existing = self._upgraded(existing, info, volume) or existing
            if not same_folder(existing, info, volume):
                if not confirmed:
                    raise replaced(root)
                # Same source id; file revisions of the previous folder stop matching by themselves.
                existing = dict(existing, **identity, confirmed_at=now())
            if existing != sources[existing["id"]]:
                sources[existing["id"]] = existing
                self.store.set_state(STATE, sources)
            return existing
        source = dict(
            id=uid("source"), name=name, root=str(root), **identity, read_only=True, created_at=now()
        )
        sources[source["id"]] = source
        self.store.set_state(STATE, sources)
        return source

    def _upgraded(self, source, info, volume):
        """Record from 0.2.0.dev7 or older (no volume_id key) completed once, or None.

        Path and inode must match; only st_dev may differ. The root of a mounted volume is the
        exception: every volume uses the same root inode, so a different st_dev proves nothing.
        """
        if "volume_id" in source or info.st_ino != source["inode"]:
            return None
        if info.st_dev != source["device"] and (volume is None or os.path.ismount(source["root"])):
            return None
        upgraded = dict(source, device=info.st_dev, volume_id=volume, volume_recorded_at=now())
        self.migrated.append(
            dict(name=source["name"], device=[source["device"], info.st_dev], volume_id=volume)
        )
        return upgraded

    def _upgrade(self, source, info, volume):
        if "volume_id" in source:
            return source
        with self._lock():
            sources = self.store.get_state(STATE, {})
            current = sources.get(source["id"], source)
            upgraded = self._upgraded(current, info, volume)
            if upgraded and source["id"] in sources:
                sources[source["id"]] = upgraded
                self.store.set_state(STATE, sources)
            return upgraded or current

    def configure(self, folder):
        """Register the folder from the extension settings; returns a problem instead of raising.

        The settings only pass a path, so choosing the same path again looks like a restart.
        A path that differs from the last accepted one (including after clearing the setting)
        is a new owner choice and may accept a replaced folder.
        """
        state = self.store.get_state(CONFIGURED, {})
        if not folder:
            if state.get("path") != "":
                self.store.set_state(CONFIGURED, dict(path=""))
            return None
        path = os.path.expandvars(os.path.expanduser(folder))
        try:
            path = str(normalized_path(path))
            chosen = "path" in state and state["path"] != path
            self.register(Path(path).name or "Model folder", path, confirmed=chosen)
            self.store.set_state(CONFIGURED, dict(path=path))
            return None
        except Exception as error:
            # Resolved like a registered root, so both name one folder in source_list.
            return self.record_problem(os.path.realpath(path), error)

    def record_problem(self, path, error):
        failed = problem(error)
        state = self.store.get_state(CONFIGURED, {})
        self.store.set_state(CONFIGURED, dict(state, root=str(path), problem=failed))
        return failed

    def remove(self, source_id):
        with self._lock():
            return self._remove(source_id)

    def _remove(self, source_id):
        sources = self.store.get_state(STATE, {})
        require(source_id in sources, "NOT_FOUND", "Source is not registered")
        del sources[source_id]
        self.store.set_state(STATE, sources)
        return dict(source_id=source_id, removed=True)

    def get(self, source_id):
        source = self.store.get_state(STATE, {}).get(source_id)
        require(source is not None, "NOT_FOUND", "Source is not registered by the owner")
        if "volume_id" not in source:
            try:
                _, info, volume = probe(source["root"])
            except DomainError:
                return source  # Opening the source reports why it is unavailable.
            source = self._upgrade(source, info, volume)
        return source

    @contextmanager
    def opened(self, source_id, path, directory=False):
        with opened_source(self.get(source_id), path, directory) as opened:
            yield opened

    def scan(self, p):
        entries = []
        with self.opened(p["source_id"], p["path"], directory=True) as (descriptor, _):
            with scan_descriptor(descriptor) as iterator:
                for count, entry in enumerate(iterator, 1):
                    require(
                        count <= MAX_DIRECTORY_ENTRIES,
                        "SOURCE_DIRECTORY_TOO_LARGE",
                        "More than 10,000 entries; choose a narrower folder",
                    )
                    if entry.name.startswith(".") or is_reparse(entry.stat(follow_symlinks=False)):
                        continue
                    directory = entry.is_dir(follow_symlinks=False)
                    if not directory and (
                        not entry.is_file(follow_symlinks=False)
                        or Path(entry.name).suffix.lower() not in EXTENSIONS
                    ):
                        continue
                    path = str(PurePosixPath(p["path"]) / entry.name)
                    if os.name == "nt" and not directory:
                        # Windows DirEntry.stat has zero volume/file IDs. Use the
                        # same pinned, no-reparse handle as every subsequent read.
                        with self.opened(p["source_id"], path) as (fd, _):
                            info = os.fstat(fd)
                    else:
                        info = entry.stat(follow_symlinks=False)
                    entries.append(
                        dict(
                            path=path,
                            kind="directory" if directory else "file",
                            size_bytes=None if directory else info.st_size,
                            file_revision=None if directory else revision(info),
                        )
                    )
        entries.sort(key=lambda e: e["path"])
        listing = digest(entries)
        require(
            p["offset"] == 0 or p["listing_revision"] is not None,
            "INVALID_ARGUMENTS",
            "Pass listing_revision to request the next page",
        )
        require(
            p["listing_revision"] in (None, listing),
            "SOURCE_CHANGED",
            "The file listing changed; start again from the first page",
        )
        next_offset = p["offset"] + p["limit"]
        return dict(
            source_id=p["source_id"],
            path=p["path"],
            entries=entries[p["offset"] : next_offset],
            listing_revision=listing,
            total=len(entries),
            next_offset=next_offset if next_offset < len(entries) else None,
            content_read=False,
            supported_extensions=sorted(EXTENSIONS),
        )

    def upload(self, p):
        self.store.project(p["project_id"])
        require(
            Path(p["path"]).suffix.lower() in EXTENSIONS,
            "UNSUPPORTED_FORMAT",
            "A CSV/LAS/SEG-Y file is required",
        )
        with self.opened(p["source_id"], p["path"]) as (descriptor, _):
            initial = os.fstat(descriptor)
            require(
                revision(initial) == p["file_revision"],
                "SOURCE_CHANGED",
                "The file changed; run source_scan again",
            )
            require(
                initial.st_size <= MAX_UPLOAD_BYTES,
                "UPLOAD_TOO_LARGE",
                "Snapshot import is limited to 256 MiB",
            )
            with os.fdopen(os.dup(descriptor), "rb") as stream:
                owner = self

                class CheckedStream:
                    def read(self, size):
                        chunk = stream.read(size)
                        if not chunk:
                            owner.get(p["source_id"])  # Revocation checked before upload publication.
                            require(
                                revision(os.fstat(descriptor)) == p["file_revision"],
                                "SOURCE_CHANGED",
                                "The file changed while being copied; the snapshot was not published",
                            )
                        return chunk

                return self.store.upload(
                    p["project_id"],
                    Path(p["path"]).name,
                    CheckedStream(),
                    source=dict(source_id=p["source_id"], path=p["path"], file_revision=p["file_revision"]),
                )
