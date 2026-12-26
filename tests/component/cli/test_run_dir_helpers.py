"""The helpers that open, read, list, test and size a path below a run directory (B.1): the run
directory is opened as given, no link below it is followed, and only a regular file is read."""

from __future__ import annotations

import errno
import os
import stat

import pytest

from ralphd.engine.state import (
    RunDirEntry,
    list_run_dir,
    open_in_run_dir,
    read_in_run_dir,
    run_dir_kind,
    stat_in_run_dir,
)

FILE_HELPERS = [open_in_run_dir, read_in_run_dir, stat_in_run_dir]
ALL_HELPERS = [*FILE_HELPERS, list_run_dir, run_dir_kind]


@pytest.fixture
def rdir(tmp_path):
    """A run directory with a file, a pipe and links that lead to a marker outside of it."""
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    (outside / "file").write_text("MARKER")
    (outside / "inner" / "file").write_text("MARKER")
    run = tmp_path / "run"
    (run / "sub" / "dir").mkdir(parents=True)
    (run / "sub" / "file").write_text("inside")
    (run / "sub" / "link").symlink_to(outside / "file")
    (run / "sub" / "dirlink").symlink_to(outside / "inner")
    (run / "linked").symlink_to(outside)
    os.mkfifo(run / "sub" / "pipe")
    return run


# a link as the last component, and as a directory on the way
LINKS = ["sub/link", "sub/dirlink", "linked/file", "sub/dirlink/file"]


def _refusal(helper, rdir, name) -> OSError:
    with pytest.raises(OSError) as refused:
        helper(rdir, name)
    return refused.value


@pytest.mark.parametrize("name", LINKS)
@pytest.mark.parametrize("helper", FILE_HELPERS)
def test_a_file_helper_follows_no_link(rdir, helper, name):
    assert _refusal(helper, rdir, name).errno == errno.ELOOP


@pytest.mark.parametrize("name", ["linked", "sub/dirlink", "linked/inner", "sub/link"])
def test_list_follows_no_link(rdir, name):
    assert _refusal(list_run_dir, rdir, name).errno == errno.ELOOP


@pytest.mark.parametrize("name", LINKS + ["linked", "linked/inner", "linked/none"])
def test_the_test_helper_answers_link_for_a_link_on_the_way_or_at_the_end(rdir, name):
    assert run_dir_kind(rdir, name) == "link"


@pytest.mark.parametrize("name", ["sub/pipe", "sub/pipe/file"])
@pytest.mark.parametrize("helper", [*FILE_HELPERS, list_run_dir])
def test_a_pipe_is_refused_at_once(rdir, helper, name):
    assert _refusal(helper, rdir, name).errno != errno.ELOOP


def test_the_test_helper_names_a_pipe_as_neither_file_nor_directory(rdir):
    assert run_dir_kind(rdir, "sub/pipe") == "other"
    assert run_dir_kind(rdir, "sub/pipe/file") is None


@pytest.mark.parametrize("name", ["sub/none", "none/file"])
@pytest.mark.parametrize("helper", [*FILE_HELPERS, list_run_dir])
def test_a_missing_file_is_not_found(rdir, helper, name):
    assert isinstance(_refusal(helper, rdir, name), FileNotFoundError)


@pytest.mark.parametrize("name", ["sub/none", "none/file", "sub/file/below"])
def test_the_test_helper_answers_none_for_nothing_there(rdir, name):
    assert run_dir_kind(rdir, name) is None


def test_a_normal_file_is_opened_read_tested_and_sized(rdir):
    with open_in_run_dir(rdir, "sub/file") as opened:
        assert opened.read() == b"inside"
    assert read_in_run_dir(rdir, "sub/file") == b"inside"
    assert run_dir_kind(rdir, "sub/file") == "file"
    assert run_dir_kind(rdir, "sub/dir") == "dir"
    found = stat_in_run_dir(rdir, "sub/file")
    assert found.st_size == len(b"inside") and stat.S_ISREG(found.st_mode)


def test_a_normal_file_is_no_directory_to_list(rdir):
    assert isinstance(_refusal(list_run_dir, rdir, "sub/file"), NotADirectoryError)


@pytest.mark.parametrize("helper", FILE_HELPERS)
def test_a_directory_is_no_file(rdir, helper):
    _refusal(helper, rdir, "sub/dir")


def test_list_names_each_entry_and_marks_a_link(rdir):
    assert list_run_dir(rdir, "sub") == [
        RunDirEntry("dir", "dir"), RunDirEntry("dirlink", "link"), RunDirEntry("file", "file"),
        RunDirEntry("link", "link"), RunDirEntry("pipe", "other")]
    assert list_run_dir(rdir) == [RunDirEntry("linked", "link"), RunDirEntry("sub", "dir")]


def test_an_entry_name_with_a_backslash_is_used_as_it_is(rdir):
    (rdir / "sub" / "dir" / "a\\b").write_text("x")

    assert list_run_dir(rdir, "sub/dir") == [RunDirEntry("a\\b", "file")]
    assert read_in_run_dir(rdir, "sub/dir/a\\b") == b"x"


def test_size_and_content_come_from_the_one_opened_file(rdir):
    with open_in_run_dir(rdir, "sub/file") as opened:
        (rdir / "new").write_text("a longer text than before")
        os.replace(rdir / "new", rdir / "sub" / "file")

        assert os.fstat(opened.fileno()).st_size == len(b"inside")
        assert opened.read() == b"inside"


def test_a_run_directory_reached_through_a_link_is_opened_as_given(rdir, tmp_path):
    link = tmp_path / "state-link"
    link.symlink_to(rdir)

    assert read_in_run_dir(link, "sub/file") == b"inside"
    assert run_dir_kind(link, "sub/file") == "file"
    assert stat_in_run_dir(link, "sub/file").st_size == len(b"inside")
    assert [entry.name for entry in list_run_dir(link)] == ["linked", "sub"]


@pytest.mark.parametrize("helper", ALL_HELPERS)
def test_a_missing_run_directory_holds_nothing(tmp_path, helper):
    if helper is run_dir_kind:
        assert helper(tmp_path / "gone", "file") is None
    else:
        assert isinstance(_refusal(helper, tmp_path / "gone", "file"), FileNotFoundError)


@pytest.mark.parametrize("name", ["/etc/hostname", "../outside/file", "sub/../sub/file",
                                  "sub//file", "."])
@pytest.mark.parametrize("helper", ALL_HELPERS)
def test_a_name_that_is_not_below_the_run_directory_is_refused(rdir, helper, name):
    with pytest.raises(ValueError):
        helper(rdir, name)
