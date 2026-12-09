import os
import subprocess
import sys

import pytest

from hse_lms_harvest import snapshot_storage


def test_clone_failure_preserves_fresh_output(tmp_path, monkeypatch):
    previous, current = tmp_path / "old", tmp_path / "new"
    previous.mkdir()
    current.mkdir()
    (previous / "summary.md").write_text("same")
    monkeypatch.setattr(snapshot_storage.sys, "platform", "darwin")
    monkeypatch.setattr(snapshot_storage, "clone_file", lambda *_: False)
    writer = snapshot_storage.RenderWriter(current, previous)
    writer.write(current / "summary.md", "same")
    assert writer.count == 0
    assert (current / "summary.md").read_text() == "same"
    assert not list(current.glob(".snapshot-clone-*"))


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS clonefile")
def test_clone_is_independent_and_changed_content_is_not_shared(tmp_path):
    previous, current = tmp_path / "old", tmp_path / "new"
    (previous / "pages").mkdir(parents=True)
    (current / "pages").mkdir(parents=True)
    old = previous / "pages" / "a.md"
    target = current / "pages" / "a.md"
    old.write_text("unchanged")
    os.utime(old, (1_500_000_000, 1_500_000_000))
    (previous / "pages" / "b.md").write_text("old content")
    if not snapshot_storage.clone_file(old, tmp_path / "probe-clone"):
        pytest.skip("filesystem does not support clonefile")
    writer = snapshot_storage.RenderWriter(current, previous)
    writer.write(target, "unchanged")
    assert (writer.count, writer.shared_bytes) == (1, len(b"unchanged"))
    assert target.stat().st_ino != old.stat().st_ino
    assert target.stat().st_mtime > old.stat().st_mtime
    changed = current / "pages" / "b.md"
    writer.write(changed, "new content")
    assert writer.count == 1
    assert changed.read_text() == "new content"
    target.write_text("edited")
    assert old.read_text() == "unchanged"
    old.write_text("older edited")
    assert target.read_text() == "edited"


def test_symlink_previous_snapshot_is_not_used(tmp_path, monkeypatch):
    previous, current, alias = tmp_path / "old", tmp_path / "new", tmp_path / "alias"
    previous.mkdir()
    current.mkdir()
    (previous / "summary.md").write_text("same")
    alias.symlink_to(previous, target_is_directory=True)
    monkeypatch.setattr(snapshot_storage.sys, "platform", "darwin")

    def fail_if_called(*args):
        raise AssertionError("must not clone from symlink")

    monkeypatch.setattr(snapshot_storage, "clone_file", fail_if_called)
    writer = snapshot_storage.RenderWriter(current, alias)
    writer.write(current / "summary.md", "same")
    assert writer.count == 0


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS clone metadata")
def test_concurrent_publication_does_not_replace_existing_file(tmp_path, monkeypatch):
    previous, current = tmp_path / "old", tmp_path / "new"
    previous.mkdir()
    current.mkdir()
    (previous / "summary.md").write_text("same")
    target = current / "summary.md"
    monkeypatch.setattr(snapshot_storage.sys, "platform", "darwin")
    real_link = os.link

    def concurrent_create(source, destination):
        target.write_text("external change")
        return real_link(source, destination)

    monkeypatch.setattr(snapshot_storage.os, "link", concurrent_create)
    monkeypatch.setattr(
        snapshot_storage,
        "clone_file",
        lambda source, destination: (destination.write_bytes(source.read_bytes()) or True),
    )
    writer = snapshot_storage.RenderWriter(current, previous)
    with pytest.raises(FileExistsError):
        writer.write(target, "same")
    assert target.read_text() == "external change"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS ACL")
def test_destination_inherited_acl_uses_normal_write(tmp_path):
    import pwd

    previous, current = tmp_path / "old", tmp_path / "new"
    previous.mkdir()
    current.mkdir()
    old = previous / "summary.md"
    old.write_text("same")
    if not snapshot_storage.clone_file(old, tmp_path / "probe-clone"):
        pytest.skip("filesystem does not support clonefile")
    user = pwd.getpwuid(os.getuid()).pw_name
    subprocess.run(
        [
            "/bin/chmod",
            "+a",
            f"{user} deny execute,file_inherit,limit_inherit,only_inherit",
            str(current),
        ],
        check=True,
    )
    writer = snapshot_storage.RenderWriter(current, previous)
    target = current / "summary.md"
    writer.write(target, "same")
    assert writer.count == 0
    assert snapshot_storage.has_acl(target)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS xattrs")
def test_extra_source_xattrs_fall_back(tmp_path):
    previous, current = tmp_path / "old", tmp_path / "new"
    previous.mkdir()
    current.mkdir()
    old = previous / "summary.md"
    old.write_text("same")
    subprocess.run(["xattr", "-w", "com.test.private", "old only", str(old)], check=True)
    writer = snapshot_storage.RenderWriter(current, previous)
    writer.write(current / "summary.md", "same")
    assert writer.count == 0
    assert "com.test.private" not in subprocess.check_output(
        ["xattr", str(current / "summary.md")], text=True
    )
