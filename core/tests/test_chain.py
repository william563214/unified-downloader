"""move and exec after a download must not lose files the job has just produced."""

from __future__ import annotations

import shlex
import sys
import zipfile

import pytest

from udl.extractors.base import extract_result, extracted_file
from udl.metadata import item_metadata
from udl.postprocess.chain import chain_options, exec_options, run_postprocessor_chain
from udl.postprocess.zip_extract import extract_options


def run(out, names, title="T", **opts):
    files = [extracted_file(name=n, url=f"http://127.0.0.1/{n}") for n in names]
    result = extract_result(
        site="direct",
        title=title,
        files=files,
        url="http://127.0.0.1/",
        metadata=item_metadata(site="direct", title=title),
    )
    return run_postprocessor_chain(result, out, chain_options(**opts), job_id="j")


def files_under(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def make_zip(path, *names):
    with zipfile.ZipFile(path, "w") as zf:
        for name in names:
            zf.writestr(name, f"{path.name}:{name}")


unzip = extract_options(enabled=True, use_secret_password=False)
unzip_delete = extract_options(enabled=True, use_secret_password=False, delete_zip=True)


def test_overwrite_keeps_every_file_of_the_job(tmp_path):
    old = tmp_path / "M/T.jpg"
    old.parent.mkdir()
    old.write_text("from an earlier job")
    make_zip(tmp_path / "a.zip", "1.jpg", "2.jpg", "3.jpg")
    make_zip(tmp_path / "b.zip", "1.jpg", "2.jpg")
    (tmp_path / "c.jpg").write_text("c")
    res = run(
        tmp_path,
        ["a.zip", "b.zip", "c.jpg"],
        extract=unzip,
        move_template="../M/{title}.{ext}",
        name_conflict="overwrite",
    )
    assert res.file_failures == {}
    images = [p for p in tmp_path.rglob("*.jpg")]
    assert len(images) == len({p.read_text() for p in images}) == 6
    # the one that was there before the job is what "overwrite" is for
    assert "from an earlier job" not in {p.read_text() for p in images}


def test_overwrite_spares_a_download_of_the_job_that_has_not_moved_yet(tmp_path):
    (tmp_path / "a.mp4").write_text("a")
    (tmp_path / "T.mp4").write_text("t")
    res = run(
        tmp_path, ["a.mp4", "T.mp4"], move_template="{title}.{ext}", name_conflict="overwrite"
    )
    assert res.file_failures == {}
    assert {p.read_text() for p in tmp_path.iterdir()} == {"a", "t"}


@pytest.mark.parametrize("conflict", ["overwrite", "rename", "error"])
def test_new_name_differing_only_in_case(tmp_path, conflict):
    (tmp_path / "my clip.mp4").write_text("only copy")
    res = run(
        tmp_path,
        ["my clip.mp4"],
        title="My Clip",
        move_template="{title}.{ext}",
        name_conflict=conflict,
    )
    assert res.file_failures == {}
    assert files_under(tmp_path) == ["My Clip.mp4"]
    assert (tmp_path / "My Clip.mp4").read_text() == "only copy"


@pytest.mark.parametrize("template", ["", "Moved/{name}.{ext}"])
def test_deleted_archive_is_not_moved_or_passed_to_exec(tmp_path, template):
    make_zip(tmp_path / "pack.zip", "1.jpg")
    (tmp_path / "clip.mp4").touch()
    log = tmp_path.parent / f"{tmp_path.name}.log"
    code = f"import sys;open({str(log)!r},'a').write(sys.argv[1]+chr(10))"
    res = run(
        tmp_path,
        ["pack.zip", "clip.mp4"],
        extract=unzip_delete,
        move_template=template,
        exec_opts=exec_options(enabled=True, command=shlex.join([sys.executable, "-c", code])),
    )
    assert res.file_failures == {}
    assert [line.rsplit("/", 1)[-1] for line in log.read_text().splitlines()] == ["clip.mp4"]
    assert sorted(f.rsplit("/", 1)[-1] for f in files_under(tmp_path)) == ["1.jpg", "clip.mp4"]
