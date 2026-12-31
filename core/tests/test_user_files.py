"""random jobs in a folder that also has files of the user: none may be lost."""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

from udl import cli
from udl.extractors.base import extract_result, extracted_file, extractor
from udl.extractors.external.base import place_file
from udl.metadata import item_metadata
from udl.repair import apply_repair_actions
from udl.store.db import connect
from udl.store.history import delete_history

# item id: folder and name on the site
items = {
    "i0": ("", "x.mp4"),
    "i1": ("a", "x.mp4"),
    "i2": ("b", "X.mp4"),
    "i3": ("", "x (1).mp4"),
    "i4": ("a", "y.mp4"),
    "i5": ("", "y.mp4"),
}
folders = ["", "a", "b", "P", "Img", "S", "site"]
names = ["x.mp4", "x (1).mp4", "x (2).mp4", "X.mp4", "y.mp4", "y (1).mp4", "x.nfo", "y.nfo",
         "x-poster.jpg", "x [i0].mp4", "x [i1].mp4", "y [i4].mp4", "x [i0].nfo"]  # fmt: skip


class world:
    def __init__(self, seed: int, tmp_path: Path) -> None:
        self.rng = random.Random(seed)
        self.tmp, self.out = tmp_path, tmp_path / "out"
        self.out.mkdir()
        self.db = tmp_path / "t.sqlite3"
        self.mine: dict[Path, bytes] = {}
        self.jobs: list[str] = []
        self.busy: list[set[Path]] = []  # names the running jobs may replace
        self.count = 0
        self.log: list[object] = []
        for _ in range(12):
            self.put()

    def chance(self, percent: int) -> bool:
        return self.rng.random() * 100 < percent

    # --- the user ---

    def put(self, path: Path | None = None) -> None:
        path = path or self.out / self.rng.choice(folders) / self.rng.choice(names)
        if path in self.mine or (path.exists() and any(path.samefile(p) for p in self.mine)):
            return
        self.count += 1
        path.parent.mkdir(parents=True, exist_ok=True)
        # shorter than any download
        path.write_bytes(b"mine %d" % self.count)
        self.mine[path] = path.read_bytes()
        self.log.append(("put", path))

    def downloaded(self) -> list[Path]:
        files = (p for p in sorted(self.out.rglob("*.mp4")) if p.is_file())
        return [p for p in files if p.read_bytes().startswith(b"site")]

    def act(self) -> None:
        files = self.downloaded()
        what = self.rng.choice(["put", "replace", "remove", "delete", "requeue"])
        self.log.append(what)
        if what == "put":
            self.put()
        elif what == "replace" and files:
            self.put(self.rng.choice(files))
        elif what == "remove" and files:
            for path in self.rng.sample(files, self.rng.randint(1, len(files))):
                path.unlink()
        elif what in ("delete", "requeue") and self.jobs:
            conn = connect(self.db)
            job = self.rng.choice(self.jobs)
            if what == "delete":
                delete_history(conn, [job], delete_files=True)
            else:
                fixed = apply_repair_actions(conn, action="requeue", job_ids=[job])
                self.jobs += [entry["queue"]["id"] for entry in fixed["ok"]]
            conn.close()
        self.check()

    def check(self) -> None:
        for path, data in self.mine.items():
            if not any(path in names for names in self.busy):
                assert path.is_file() and path.read_bytes() == data, (path, self.log[-8:])

    # --- the downloads ---

    def listing(self, external: bool) -> extract_result:
        files = []
        for item in self.rng.sample(sorted(items), self.rng.randint(1, len(items))):
            folder, name = items[item]
            title = name[:-4]
            if external:
                folder, name = "site", f"{title} [{item}].mp4"
            self.count += 1
            data = f"site {item} {self.count:06}".ljust(40 + self.chance(10)).encode()
            f = extracted_file(url=f"http://x/{item}", name=name, relative_dir=folder)
            f.metadata = item_metadata(site="gofile", item_id=item, title=title)
            f.size = len(data) if self.chance(50) else None
            f.meta["data"] = data
            files.append(f)
        return extract_result(site="gofile", title="A", kind="folder", files=files)

    def run(self, nested: bool = False) -> None:
        rng = self.rng
        job = rng.choice(self.jobs) if self.jobs and self.chance(30) else f"j{self.count}"
        if job in self.jobs and nested:
            job = f"j{self.count}"
        external = self.chance(50)
        result = self.listing(external)
        mode = rng.choice(["skip", "rename", "overwrite"])
        conflict = rng.choice(["rename", "overwrite"])
        cfg: dict = {"name_conflict": conflict}
        args = ["--on-duplicate", mode]
        plan = "./{folder}/{name}"
        if self.chance(30):
            plan = "P/{title}.mp4"
            args += ["--name-template", "P/{title}.{ext}"]
        elif self.chance(30):
            plan = "Img/{name}"
            rule = {"extension": "mp4", "target_folder": "Img"}
            cfg["extension_rules"] = [rule]
        # what the user agreed to lose: the very names that were asked for
        replaced = [plan] if mode == "overwrite" else []
        if self.chance(30):
            args += ["--move-template", "S/{title}.{ext}"]
            if conflict == "overwrite":
                # the folder of a rule comes first
                replaced.append("Img/{title}.mp4" if "extension_rules" in cfg else "S/{title}.mp4")
        elif conflict == "overwrite":
            replaced += [plan] if plan.startswith("Img") else []
        if self.chance(40):
            args.append("--write-nfo")
        agreed = {
            self.out / t.format(folder=f.relative_dir, name=f.name, title=f.metadata.title)
            for t in replaced
            for f in result.files
        }
        # disks that ignore case: both spellings are one name
        agreed = {p for p in self.mine for a in agreed if str(p).lower() == str(a).lower()}

        self.log.append((job, external, args, cfg, [f.metadata.item_id for f in result.files]))
        self.current = (result, external, nested)
        self.busy.append(agreed)
        config = self.tmp / f"cfg{self.count}.json"
        config.write_text(json.dumps(cfg))
        code = cli.main(
            ["--db", str(self.db), "get", "http://x/f", "-o", str(self.out), "--json",
             "--config", str(config), "--job-id", job, *args]
        )  # fmt: skip
        self.busy.pop()
        self.log.append(("code", code))
        if job not in self.jobs:
            self.jobs.append(job)
        # an external tool may also have found a file of the user, and copied it
        found = {self.mine.get(self.out / f.relative_dir / f.name) for f in result.files}
        for path in agreed:
            if not any(path in names for names in self.busy) and path.is_file():
                data = path.read_bytes()
                if data.startswith(b"site") or (data in found and data != self.mine[path]):
                    del self.mine[path]
        self.check()
        if code == 0:
            conn = connect(self.db)
            rows = conn.execute(
                "select path from history_files where status = 'done' and file_id in "
                f"({','.join('?' * len(result.files))})",
                [f"{job}:{i}" for i in range(len(result.files))],
            ).fetchall()
            conn.close()
            lost = [r[0] for r in rows if not (r[0] and Path(r[0]).is_file())]
            assert not lost, (lost, self.log[-4:])

    def fetch(self, out: Path, emit, job_id: str, overrides: dict, skip: set) -> tuple[int, int]:
        result, external, nested = self.current
        stop = self.rng.randrange(len(result.files)) if self.chance(20) else None
        crash = self.rng.choice([InterruptedError, RuntimeError])
        failed = 0
        for i, f in enumerate(result.files):
            if not nested and self.chance(25):
                self.run(nested=True)  # another job, from start to end
            if i == stop:
                raise crash("stopped")
            if i in skip and not external:
                continue
            dest = overrides.get(i, out / f.relative_dir / f.name)
            if self.chance(20):
                failed += 1
                emit.error(job=job_id, file=f"{job_id}:{i}", message="boom")
                continue
            if external:
                native = out / f.relative_dir / f.name
                fetched: bool | None = not native.exists()
                if fetched:
                    native.parent.mkdir(parents=True, exist_ok=True)
                    native.write_bytes(f.meta["data"])
                elif self.chance(30):
                    fetched = None  # tools that do not say it
                dest = place_file(native, i, result, out, overrides, skip, fetched=fetched)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                part = dest.with_name(dest.name + ".part")
                part.write_bytes(f.meta["data"])
                part.replace(dest)
            emit.done(job=job_id, file=f"{job_id}:{i}", path=str(dest))
        return len(result.files) - failed, failed


@pytest.mark.parametrize("seed", range(24))
def test_no_file_of_the_user_is_ever_lost(tmp_path, monkeypatch, seed):
    state = world(seed, tmp_path)

    class fake(extractor):
        site = "gofile"

        def __init__(self):
            pass

        def resolve(self, url, *, password=None):
            return state.current[0]

        def download(self, result, output_dir, *, emit=None, job_id=None,
                     file_dest_overrides=None, skip_indexes=None, **_):  # fmt: skip
            return state.fetch(
                output_dir, emit, job_id, file_dest_overrides, set(skip_indexes or ())
            )

    monkeypatch.setattr(cli, "get_extractor", lambda _url: fake())
    monkeypatch.setattr(
        cli, "resolve", lambda _url: SimpleNamespace(supported=True, site="gofile")
    )
    for _ in range(12):
        state.run()
        state.act()
    assert list(tmp_path.rglob("*.udl-old*")) == []
