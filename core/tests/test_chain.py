"""move and exec after a download must not lose files the job has just produced."""

from __future__ import annotations

import shlex
import sys
import unicodedata
import zipfile

import pytest

from udl.checksum import expected_checksum
from udl.extractors.base import extract_result, extracted_file
from udl.metadata import item_metadata
from udl.postprocess.chain import chain_options, exec_options, run_postprocessor_chain
from udl.postprocess.hook import hook_options
from udl.postprocess.zip_extract import extract_options
from udl.store.db import connect
from udl.store.history import record_file_done, record_job_started


def run(out, names, title="T", emit=None, conn=None, skip=None, **opts):
    files = [extracted_file(name=n, url=f"http://127.0.0.1/{n}") for n in names]
    result = extract_result(
        site="direct",
        title=title,
        files=files,
        url="http://127.0.0.1/",
        metadata=item_metadata(site="direct", title=title),
    )
    return run_postprocessor_chain(
        result,
        out,
        chain_options(**opts),
        job_id="j",
        emit=emit,
        conn=conn,
        skip_indexes=skip,
    )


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


@pytest.mark.parametrize(("job", "kept"), [("j", {"a", "b"}), ("another", {"b"})])
def test_overwrite_on_a_retry_keeps_what_the_job_finished_before(tmp_path, job, kept):
    done = tmp_path / "done/T.mp4"
    done.parent.mkdir()
    done.write_text("a")
    (tmp_path / "b.mp4").write_text("b")
    conn = connect(tmp_path.parent / f"{tmp_path.name}.sqlite3")
    record_job_started(conn, job_id=job, site="direct", source_url="u", output_dir=tmp_path)
    record_file_done(
        conn, job_id=job, site="direct", file_id=f"{job}:0", name="a.mp4", path=done
    )
    res = run(
        tmp_path,
        ["a.mp4", "b.mp4"],
        conn=conn,
        skip={0},
        move_template="done/{title}.{ext}",
        name_conflict="overwrite",
    )
    conn.close()
    assert res.file_failures == {}
    assert {p.read_text() for p in tmp_path.rglob("*.mp4")} == kept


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


def test_overwrite_knows_both_encodings_of_an_accent(tmp_path):
    names = [f"{form}/{unicodedata.normalize(form, 'が')}.jpg" for form in ("NFC", "NFD")]
    make_zip(tmp_path / "a.zip", *names)
    run(
        tmp_path,
        ["a.zip"],
        extract=unzip,
        move_template="M/{name}.{ext}",
        name_conflict="overwrite",
    )
    assert len({p.read_text() for p in tmp_path.rglob("*.jpg")}) == 2


class events:
    def __init__(self):
        self.messages = []

    def postprocess(self, **kwargs):
        self.messages.append((kwargs["step"], kwargs.get("message")))

    def __getattr__(self, _name):
        return lambda *_args, **_kwargs: None


def test_checks_after_extraction_say_that_the_archive_is_gone(tmp_path):
    make_zip(tmp_path / "p.zip", "1.jpg")
    emit = events()
    res = run(
        tmp_path,
        ["p.zip"],
        emit=emit,
        order=["extract", "checksum", "av"],
        extract=unzip_delete,
        cli_checksum=expected_checksum(algo="sha256", hex="0" * 64, source="cli"),
        hook=hook_options(enabled=True, command="no-such-program"),
    )
    assert res.file_failures == {}
    gone = "ZIP already deleted after extraction"
    assert ("checksum", f"not verified: {gone}") in emit.messages
    assert ("av", f"not scanned: {gone}") in emit.messages
