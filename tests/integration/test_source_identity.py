"""A registered folder survives reboots; a different folder or volume is still rejected."""

import json
import os
import sys
import time
from types import SimpleNamespace

import pytest
from test_desktop_startup import desktop, tool, wait_ready

from opensubsurface.adapters import local_sources
from opensubsurface.adapters.local_sources import CONFIGURED, STATE, LocalSources, revision
from opensubsurface.errors import DomainError
from opensubsurface.persistence.store import Store

posix = pytest.mark.skipif(os.name == "nt", reason="Windows identifies volumes by their serial number")


@pytest.fixture
def volume(monkeypatch):
    """Controllable volume UUID, independent of the filesystem under the test directory."""
    current = SimpleNamespace(id="uuid:one")
    monkeypatch.setattr(local_sources, "volume_id", lambda fd: current.id)
    return current


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "model"
    path.mkdir()
    (path / "PORO.INC").write_text("PORO\n1*0.2 /\n")
    return path


def edit(store, source, drop=(), **changes):
    sources = store.get_state(STATE)
    record = dict(sources[source["id"]], **changes)
    for key in drop:
        record.pop(key, None)
    sources[source["id"]] = record
    store.set_state(STATE, sources)
    return record


def replace(folder):
    folder.rename(folder.with_name("previous"))
    folder.mkdir()
    (folder / "NEW.INC").write_text("PORO\n1*0.3 /\n")


def files(service, source):
    return service.invoke("source_scan", dict(source_id=source["id"]))["entries"]


def code(function, *args, **kwargs):
    with pytest.raises(DomainError) as error:
        function(*args, **kwargs)
    return error.value.code


@posix
def test_new_boot_device_number_changes_nothing(service, folder, volume):
    sources = LocalSources(service.store)
    source = sources.register("Model", folder)
    before = files(service, source)
    edit(service.store, source, device=source["device"] + 3)
    assert sources.register("Model", folder)["id"] == source["id"]
    assert files(service, source) == before
    assert service.invoke("source_list", {})[0]["status"] == "AVAILABLE"


def test_file_revision_ignores_device_number_and_never_equals_an_old_one(folder):
    from opensubsurface.persistence.store import digest

    info = os.stat(folder / "PORO.INC")
    fields = {k: getattr(info, k) for k in ("st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")}
    assert revision(SimpleNamespace(st_dev=1, **fields)) == revision(SimpleNamespace(st_dev=2, **fields))
    old = dict(
        device=info.st_dev,
        inode=info.st_ino,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        ctime_ns=info.st_ctime_ns,
    )
    assert revision(info) != digest(old)
    for name in fields:
        assert revision(SimpleNamespace(**dict(fields, **{name: fields[name] + 1}))) != revision(info)


def test_old_revision_is_refused_not_silently_accepted(service, folder):
    source = LocalSources(service.store).register("Model", folder)
    pid = service.invoke("project_create", dict(name="Old", vertical_datum="TEST"))["id"]
    request = dict(project_id=pid, source_id=source["id"], path="PORO.INC", file_revision="a" * 64)
    with pytest.raises(DomainError) as error:
        service.invoke("source_upload", request)
    assert error.value.code == "SOURCE_CHANGED"
    assert "0.2.0.dev7" in error.value.as_dict()["remediation"]


@posix
@pytest.mark.parametrize("first_use", ["register", "scan", "source_list"])
def test_old_record_is_completed_once_without_user_action(service, folder, volume, first_use):
    sources = LocalSources(service.store)
    source = sources.register("Model", folder)
    old = edit(service.store, source, drop=["volume_id"], device=source["device"] + 3)
    assert "volume_id" not in old
    if first_use == "register":
        assert sources.register("Model", folder)["id"] == source["id"]
        assert sources.migrated[0]["device"] == [source["device"] + 3, source["device"]]
    elif first_use == "scan":
        assert files(service, source)
    else:
        assert service.invoke("source_list", {})[0]["status"] == "AVAILABLE"
    migrated = service.store.get_state(STATE)[source["id"]]
    assert migrated["volume_id"] == "uuid:one" and migrated["volume_recorded_at"]
    # The next reboot no longer needs a migration; another volume is refused.
    edit(service.store, source, device=source["device"] + 9)
    assert files(service, source)
    volume.id = "uuid:two"
    assert code(files, service, source) == "SOURCE_CHANGED"


@posix
def test_old_record_with_another_inode_or_unprovable_volume_is_not_migrated(
    service, folder, volume, monkeypatch
):
    sources = LocalSources(service.store)
    source = sources.register("Model", folder)
    changed = dict(drop=["volume_id"], device=source["device"] + 3)
    edit(service.store, source, inode=source["inode"] + 1, **changed)
    assert code(sources.register, "Model", folder) == "SOURCE_CHANGED"
    # Every volume root has the same inode, so it proves nothing after the device changed.
    edit(service.store, source, inode=source["inode"], **changed)
    monkeypatch.setattr(local_sources.os.path, "ismount", lambda path: True)
    assert code(sources.register, "Model", folder) == "SOURCE_CHANGED"
    monkeypatch.undo()
    monkeypatch.setattr(local_sources, "volume_id", lambda fd: None)
    assert code(sources.register, "Model", folder) == "SOURCE_CHANGED"
    assert "volume_id" not in service.store.get_state(STATE)[source["id"]]


@posix
def test_same_inode_on_another_volume_is_rejected(service, folder, volume):
    sources = LocalSources(service.store)
    source = sources.register("Model", folder)
    for other in ("uuid:two", None):
        volume.id = other
        assert code(sources.register, "Model", folder) == "SOURCE_CHANGED"
        assert code(files, service, source) == "SOURCE_CHANGED"


@posix
def test_without_volume_uuid_the_device_number_stays_mandatory(service, folder, volume):
    volume.id = None
    sources = LocalSources(service.store)
    source = sources.register("Share", folder)
    assert files(service, source)
    edit(service.store, source, device=source["device"] + 3)
    assert code(sources.register, "Share", folder) == "SOURCE_CHANGED"
    assert code(files, service, source) == "SOURCE_CHANGED"


def test_owner_can_choose_a_replaced_folder_again(service, folder, monkeypatch):
    from opensubsurface.adapters import folder_dialog

    sources = LocalSources(service.store)
    source = sources.register("Model", folder)
    old = files(service, source)[0]["file_revision"]
    replace(folder)
    assert sources.configure(str(folder))["code"] == "SOURCE_CHANGED"
    row = service.invoke("source_list", {})
    assert len(row) == 1 and row[0]["status"] == "UNAVAILABLE"
    assert "Add folder" in row[0]["problem"]["remediation"]

    monkeypatch.setattr(folder_dialog, "choose_folder", lambda: folder)
    assert folder_dialog.add_folder(service.store)["source"]["id"] == source["id"]
    entries = files(service, source)
    assert [e["path"] for e in entries] == ["NEW.INC"] and entries[0]["file_revision"] != old
    assert service.invoke("source_list", {})[0]["status"] == "AVAILABLE"
    assert sources.configure(str(folder)) is None


def test_extension_setting_cleared_and_chosen_again_accepts_replacement(service, folder):
    sources = LocalSources(service.store)
    assert sources.configure(str(folder)) is None
    replace(folder)
    # A restart passes the same path and must never accept another folder by itself.
    for _ in range(2):
        assert sources.configure(str(folder))["code"] == "SOURCE_CHANGED"
    assert sources.configure("") is None
    assert sources.configure(str(folder)) is None
    assert files(service, sources.list()[0])[0]["path"] == "NEW.INC"


def test_unregistered_folder_problem_is_listed_until_it_is_added(service, tmp_path):
    from opensubsurface.ui.pages import source_problems

    sources = LocalSources(service.store)
    missing = tmp_path / "<b>unplugged"
    if os.name == "nt":
        missing = tmp_path / "unplugged"
    failed = sources.configure(str(missing))
    row = service.invoke("source_list", {})[0]
    assert row["id"] is None and row["problem"] == failed and failed["remediation"]
    assert service.invoke("diagnostics", {})["sources"][0]["problem"] == failed
    page = source_problems(service)
    assert "unplugged" in page and "<b>unplugged" not in page
    missing.mkdir()
    sources.register("Model", missing, confirmed=True)
    assert [s["status"] for s in sources.list()] == ["AVAILABLE"] and not source_problems(service)


def test_hanging_folder_does_not_block_the_list_or_other_registrations(service, folder, monkeypatch):
    sources = LocalSources(service.store)
    sources.register("Model", folder)
    original = local_sources.probe
    monkeypatch.setattr(local_sources, "PROBE_SECONDS", 0.3)
    monkeypatch.setattr(local_sources, "probe", lambda path: time.sleep(5))
    started = time.monotonic()
    row = sources.list()[0]
    assert row["problem"]["code"] == "SOURCE_TIMEOUT" and time.monotonic() - started < 3
    monkeypatch.setattr(local_sources, "probe", original)
    assert sources.list()[0]["status"] == "AVAILABLE"


def test_volume_id_is_the_identifier_stored_on_the_filesystem(folder):
    from opensubsurface.platform_io import volume_id

    fd = os.open(folder / "PORO.INC", os.O_RDONLY)
    try:
        value, info = volume_id(fd), os.fstat(fd)
    finally:
        os.close(fd)
    if sys.platform == "darwin":
        import plistlib
        import subprocess

        mount = folder.resolve()
        while not os.path.ismount(mount):
            mount = mount.parent
        name = subprocess.run(["df", str(folder)], capture_output=True, text=True, check=True)
        disk = name.stdout.splitlines()[1].split()[0]
        raw = subprocess.run(["diskutil", "info", "-plist", disk], capture_output=True, check=True).stdout
        assert value == "uuid:" + plistlib.loads(raw)["VolumeUUID"].lower()
    elif os.name == "nt":
        import ctypes

        # st_dev is the serial number written when the volume was formatted, not a mount counter.
        assert value is None
        serial = ctypes.c_uint32()
        root = os.path.splitdrive(folder.resolve())[0] + "\\"
        assert ctypes.windll.kernel32.GetVolumeInformationW(
            root, None, 0, ctypes.byref(serial), None, None, None, 0
        )
        assert info.st_dev & 0xFFFFFFFF == serial.value
    else:
        assert value is None or value.startswith(("uuid:", "disk:"))


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["replaced", "deleted", "unreadable"])
async def test_server_starts_whatever_happened_to_the_model_folder(tmp_path, folder, state):
    if state == "unreadable" and (os.name == "nt" or os.geteuid() == 0):
        pytest.skip("POSIX permission check for a non-root user")
    home = tmp_path / "home"
    other = tmp_path / "other"
    other.mkdir()
    store = Store(home)
    LocalSources(store).register("Other", other)
    assert LocalSources(store).configure(str(folder)) is None
    store.engine.dispose()
    if state == "unreadable":
        folder.chmod(0)
    elif state == "deleted":
        folder.rename(tmp_path / "gone")
    else:
        replace(folder)
    try:
        async with desktop(home, folder=folder) as session:
            await session.initialize()
            await wait_ready(session)
            assert (await tool(session, "project_list"))["result"] == []
            rows = {r["name"]: r for r in (await tool(session, "source_list"))["result"]}
            assert rows["Other"]["status"] == "AVAILABLE"
            assert rows["model"]["status"] == "UNAVAILABLE" and rows["model"]["problem"]["remediation"]
            report = (await tool(session, "diagnostics"))["result"]
            assert {s["status"] for s in report["sources"]} == {"AVAILABLE", "UNAVAILABLE"}
        status = json.loads((home / "startup-status.json").read_text(encoding="utf-8"))
        assert status["stage"] == "MCP_READY" and status["source_problem"]["folder"] == str(folder)
        assert "model_folder" in status["substage_seconds"]
    finally:
        if state == "unreadable":
            folder.chmod(0o755)


def test_hanging_model_folder_does_not_stop_startup(tmp_path, folder, monkeypatch):
    import opensubsurface.desktop as module

    monkeypatch.setenv("KANYSH_SOURCE_FOLDER", str(folder))
    monkeypatch.setattr(module, "SOURCE_FOLDER_SECONDS", 0.3)
    monkeypatch.setattr(local_sources, "probe", lambda path: time.sleep(5))
    runtime = module.DesktopRuntime(tmp_path / "home")
    runtime.service = SimpleNamespace(store=Store(tmp_path / "home"))
    try:
        runtime.enter("model_folder")
        runtime._model_folder()
        assert runtime.details["source_problem"]["code"] == "SOURCE_TIMEOUT" and runtime.error is None
        assert runtime.service.store.get_state(CONFIGURED)["problem"]["code"] == "SOURCE_TIMEOUT"
    finally:
        runtime.service.store.engine.dispose()
