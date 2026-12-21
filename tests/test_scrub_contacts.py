"""Removing contacts from the raw archive, in files and in git history.

What has to hold: no contact of a person is left anywhere, and nothing else
changes - not another file, not an author, a date or a message, and not the
id of a commit that never held a contact.
"""

import gzip
import json
import os
import subprocess
from pathlib import Path

import pytest

from tools import scrub_contacts

ROOT = Path(__file__).resolve().parent.parent
CONTACT_STRINGS = (b"Novak", b"jan@example.cz", b"+420600000000", b"Mala", b"eva@example.cz")


def detail(n: int, contacts: bool) -> bytes:
    result = {"hash_id": n, "advert_name": "Prodej bytu 2+kk",
              "premise": {"id": 71342, "name": "RK"}}
    if contacts:
        result["user"] = {"user_name": "Jan Novak", "user_email": "jan@example.cz",
                          "user_phones": [{"phone": "+420600000000"}]}
        result["rus"] = {"name": "Eva", "surname": "Mala", "email": "eva@example.cz"}
    body = json.dumps({"pages": [{"kind": "detail", "response": {"result": result}},
                                 {"kind": "index", "response": {"results": [
                                     {"hash_id": n, "user_id": 298487}]}}]},
                      ensure_ascii=False)
    return gzip.compress(body.encode(), mtime=1700000000)


def git(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=data,
                          capture_output=True, check=True).stdout.decode().strip()


def commit(work, message, files, date):
    for rel, content in files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    git(work, "add", "-A")
    env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    subprocess.run(["git", "-C", str(work), "commit", "-qm", message], env=env, check=True)
    return git(work, "rev-parse", "HEAD")


@pytest.fixture
def history(tmp_path):
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "data", str(work)], check=True)
    git(work, "config", "user.email", "bot@example.org")
    git(work, "config", "user.name", "bot")
    clean_before = commit(work, "first run", {"data/listings.csv": b"id\n1\n"},
                          "2026-09-15T10:00:00+00:00")
    commit(work, "run 2", {
        "data/raw/sreality/2026-09-16/detail-09.json.gz": detail(1, contacts=True),
        "data/raw/bezrealitky/2026-09-16/detail-09.json.gz":
            gzip.compress(b'{"pages": [{"response": {"price": 1}}]}', mtime=0),
        "data/ruian_praha.csv.gz": gzip.compress(b"kod,ulice\n1,user\n", mtime=0),
        "data/listings.csv": b"id\n1\n2\n"}, "2026-09-16T10:00:00+00:00")
    git(work, "tag", "backup-2026-W38")
    commit(work, "run 3", {
        "data/raw/sreality/2026-09-17/detail-10.json.gz": detail(3, contacts=True),
        "data/listings.csv": b"id\n1\n2\n3\n"}, "2026-09-17T10:00:00+00:00")
    git(work, "tag", "-a", "-m", "annotated", "backup-2026-W39")
    bare = tmp_path / "scratch.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    return work, bare, clean_before


def all_blobs(repo):
    out = git(repo, "rev-list", "--objects", "--all").splitlines()
    blobs = []
    for line in out:
        oid = line.split()[0]
        if git(repo, "cat-file", "-t", oid) == "blob":
            blobs.append(subprocess.run(["git", "-C", str(repo), "cat-file", "blob", oid],
                                        capture_output=True, check=True).stdout)
    return blobs


def log(repo, ref):
    return git(repo, "log", "--format=%an|%ae|%ad|%cn|%ce|%cd|%s", ref)


def test_the_history_keeps_everything_but_the_contacts(history):
    work, bare, clean_before = history
    before_log = log(bare, "data")
    before_ruian = git(bare, "rev-parse", "data:data/ruian_praha.csv.gz")
    before_bez = git(bare, "rev-parse", "data:data/raw/bezrealitky/2026-09-16/detail-09.json.gz")

    stats = scrub_contacts.scrub_history(bare)

    assert stats["files_scrubbed"] == 2
    for blob in all_blobs(bare):
        text = gzip.decompress(blob) if blob[:2] == b"\x1f\x8b" else blob
        for needle in CONTACT_STRINGS + (b'"user_id"', b'"rus"'):
            assert needle not in text
    # Same commits, same people, same dates, same messages.
    assert log(bare, "data") == before_log
    # Files without contacts keep their exact bytes, including a gzip that
    # is not a JSON archive and happens to contain the word "user".
    assert git(bare, "rev-parse", "data:data/ruian_praha.csv.gz") == before_ruian
    assert git(bare, "rev-parse", "data:data/raw/bezrealitky/2026-09-16/detail-09.json.gz") \
        == before_bez
    assert git(bare, "show", "data:data/listings.csv") == "id\n1\n2\n3"
    # A commit from before the first contact keeps its id.
    assert git(bare, "rev-list", "--max-parents=0", "data") == clean_before
    # The agency stays, the advert stays.
    kept = json.loads(gzip.decompress(subprocess.run(
        ["git", "-C", str(bare), "show", "data:data/raw/sreality/2026-09-17/detail-10.json.gz"],
        capture_output=True, check=True).stdout))
    assert kept["pages"][0]["response"]["result"]["premise"]["id"] == 71342
    assert kept["pages"][1]["response"]["results"][0] == {"hash_id": 3}


def test_tags_follow_their_commits(history):
    work, bare, _ = history
    scrub_contacts.scrub_history(bare)
    assert git(bare, "log", "-1", "--format=%s", "backup-2026-W38") == "run 2"
    assert git(bare, "log", "-1", "--format=%s", "backup-2026-W39") == "run 3"
    assert git(bare, "cat-file", "-t", "backup-2026-W39") == "tag"
    assert git(bare, "rev-parse", "backup-2026-W39^{commit}") == git(bare, "rev-parse", "data")


def test_a_second_run_changes_nothing(history):
    work, bare, _ = history
    scrub_contacts.scrub_history(bare)
    tip = git(bare, "rev-parse", "data")
    stats = scrub_contacts.scrub_history(bare)
    assert stats["commits_rewritten"] == 0 and stats["files_scrubbed"] == 0
    assert git(bare, "rev-parse", "data") == tip


def test_a_checkout_is_never_rewritten(history):
    work, _, _ = history
    tip = git(work, "rev-parse", "HEAD")
    with pytest.raises(SystemExit):
        scrub_contacts.scrub_history(work)
    assert git(work, "rev-parse", "HEAD") == tip


def test_files_cleaned_now_match_the_rewritten_history(history, tmp_path):
    """A file cleaned in the checkout and committed must be exactly the
    rewrite's version, or the compaction's new root would differ from the
    bundled tip."""
    work, bare, _ = history
    data_dir = work / "data"
    assert len(scrub_contacts.scrub_files(data_dir, apply=False)) == 2
    unchanged = (data_dir / "ruian_praha.csv.gz").read_bytes()
    assert len(scrub_contacts.scrub_files(data_dir, apply=True)) == 2
    assert scrub_contacts.scrub_files(data_dir, apply=False) == []
    assert (data_dir / "ruian_praha.csv.gz").read_bytes() == unchanged

    scrub_contacts.scrub_history(bare)
    for rel in ("data/raw/sreality/2026-09-16/detail-09.json.gz",
                "data/raw/sreality/2026-09-17/detail-10.json.gz"):
        cleaned = git(work, "hash-object", rel)
        assert cleaned == git(bare, "rev-parse", f"data:{rel}")


def test_the_command_line(history):
    work, bare, _ = history
    run = subprocess.run(["python3", "-m", "tools.scrub_contacts", "files",
                          "--data-dir", str(work / "data")],
                         cwd=ROOT, capture_output=True, text=True, check=True)
    assert "2 archive files hold contact details; dry run" in run.stdout
    run = subprocess.run(["python3", "-m", "tools.scrub_contacts", "history", "--repo", str(bare)],
                         cwd=ROOT, capture_output=True, text=True, check=True)
    assert "No contact is reachable." in run.stdout
