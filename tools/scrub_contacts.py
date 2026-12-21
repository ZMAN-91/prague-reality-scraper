"""Remove contact details of people from the raw archive - now and in history.

Until 2026-12-21 the raw archive kept sreality's payloads verbatim, which
include the broker behind an advert ("user": name, e-mail, phones, photo),
a private seller ("rus": name, surname, e-mail, phones) and the broker's
account number ("user_id"). The project never meant to collect contacts;
common/storage.py now drops them before writing (CONTACT_KEYS). This tool
removes what was written before that:

  python -m tools.scrub_contacts files --data-dir data [--apply]
      Rewrite the archive files under data/raw/ that hold a contact.
      Without --apply it only counts them.

  python -m tools.scrub_contacts history --repo scratch.git
      Rewrite every branch and tag of a BARE repository so that no commit
      holds a raw archive file with a contact. Only those files change:
      every other file, every author, committer, date and message stays as
      it was, and a commit whose files did not change keeps its id. It
      refuses a repository with a working tree, so it cannot rewrite a
      checkout by mistake; tools/compact_history.sh runs it on a scratch
      copy before bundling the history it keeps.

Both use the same bytes for a cleaned file (gzip without a timestamp), so a
file cleaned by `files` and committed is left alone by `history`.
"""

from __future__ import annotations

import argparse
import gzip
import json
import subprocess
import sys
from pathlib import Path
from typing import Optional

from common import storage

RAW_PREFIX = "data/raw/"


def scrub_bytes(data: bytes) -> Optional[bytes]:
    """The cleaned archive file, or None when `data` holds no contact (or
    is not a gzipped JSON archive at all, which is then left alone)."""
    if data[:2] != b"\x1f\x8b":
        return None
    try:
        payload = json.loads(gzip.decompress(data))
    except (OSError, EOFError, ValueError):
        return None
    if not storage.has_keys(payload, storage.CONTACT_KEYS):
        return None
    body = json.dumps(storage.strip_keys(payload, storage.CONTACT_KEYS), ensure_ascii=False)
    return gzip.compress(body.encode("utf-8"), mtime=0)


# --- files ---------------------------------------------------------------------


def scrub_files(data_dir: Path, apply: bool) -> list[Path]:
    """The archive files under data_dir/raw that hold a contact; with
    `apply`, each is replaced (atomically) by its cleaned version."""
    found = []
    for path in sorted((data_dir / "raw").rglob("*.json.gz")):
        cleaned = scrub_bytes(path.read_bytes())
        if cleaned is None:
            continue
        found.append(path)
        if apply:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(cleaned)
            tmp.replace(path)
    return found


# --- history -------------------------------------------------------------------


class Repo:
    """Just enough plumbing to read and write objects of one repository."""

    def __init__(self, path: Path):
        self.path = path
        self.cat = subprocess.Popen(
            ["git", "-C", str(path), "cat-file", "--batch"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        fmt = self.git("rev-parse", "--show-object-format").strip()
        self.oid_bytes = 32 if fmt == "sha256" else 20

    def git(self, *args: str, data: Optional[bytes] = None) -> str:
        return subprocess.run(["git", "-C", str(self.path), *args], input=data,
                              capture_output=True, check=True).stdout.decode()

    def read(self, oid: str) -> tuple[str, bytes]:
        self.cat.stdin.write(oid.encode() + b"\n")
        self.cat.stdin.flush()
        header = self.cat.stdout.readline().split()
        if len(header) != 3:
            raise RuntimeError(f"cannot read object {oid}: {header!r}")
        size = int(header[2])
        body = self.cat.stdout.read(size)
        self.cat.stdout.read(1)  # the newline after every object
        return header[1].decode(), body

    def write(self, kind: str, body: bytes) -> str:
        return self.git("hash-object", "-t", kind, "-w", "--stdin", data=body).strip()

    def close(self):
        self.cat.stdin.close()
        self.cat.wait()


def parse_tree(body: bytes, oid_bytes: int) -> list[tuple[bytes, bytes, bytes]]:
    """(mode, name, raw oid) for every entry, in the tree's own order."""
    entries, i = [], 0
    while i < len(body):
        space = body.index(b" ", i)
        nul = body.index(b"\0", space)
        oid = body[nul + 1:nul + 1 + oid_bytes]
        entries.append((body[i:space], body[space + 1:nul], oid))
        i = nul + 1 + oid_bytes
    return entries


def join_tree(entries) -> bytes:
    return b"".join(mode + b" " + name + b"\0" + oid for mode, name, oid in entries)


def drop_signature_headers(header_lines: list[bytes]) -> list[bytes]:
    """A rewritten commit's signature would no longer verify: drop it
    (gpgsig, gpgsig-sha256, mergetag, with their continuation lines)."""
    out, skipping = [], False
    for line in header_lines:
        if line.startswith(b" ") and skipping:
            continue
        skipping = line.split(b" ", 1)[0] in (b"gpgsig", b"gpgsig-sha256", b"mergetag")
        if not skipping:
            out.append(line)
    return out


class HistoryScrubber:
    def __init__(self, repo: Repo):
        self.repo = repo
        self.blobs: dict[str, str] = {}      # old blob -> cleaned blob (same if clean)
        self.trees: dict[tuple[str, str], str] = {}
        self.commits: dict[str, str] = {}
        self.scrubbed_blobs = 0

    def blob(self, oid: str) -> str:
        if oid not in self.blobs:
            _, body = self.repo.read(oid)
            cleaned = scrub_bytes(body)
            if cleaned is None:
                self.blobs[oid] = oid
            else:
                self.blobs[oid] = self.repo.write("blob", cleaned)
                self.scrubbed_blobs += 1
        return self.blobs[oid]

    def tree(self, oid: str, path: str) -> str:
        """The tree at `path` ("" for the root) with its archive files
        cleaned. Only trees on the way to or under data/raw/ are opened."""
        key = (oid, path)
        if key in self.trees:
            return self.trees[key]
        _, body = self.repo.read(oid)
        entries, changed = [], False
        for mode, name, raw in parse_tree(body, self.repo.oid_bytes):
            child = raw.hex()
            child_path = path + name.decode("utf-8", "surrogateescape")
            new = child
            if mode == b"40000":
                sub = child_path + "/"
                if sub.startswith(RAW_PREFIX) or RAW_PREFIX.startswith(sub):
                    new = self.tree(child, sub)
            elif child_path.startswith(RAW_PREFIX) and child_path.endswith(".json.gz") \
                    and mode.startswith(b"100"):
                new = self.blob(child)
            if new != child:
                changed = True
            entries.append((mode, name, bytes.fromhex(new)))
        result = self.repo.write("tree", join_tree(entries)) if changed else oid
        self.trees[key] = result
        return result

    def commit(self, oid: str) -> str:
        _, body = self.repo.read(oid)
        head, _, message = body.partition(b"\n\n")
        lines = head.split(b"\n")
        new_lines, changed = [], False
        for line in lines:
            if line.startswith(b"tree "):
                old = line[5:].decode()
                new = self.tree(old, "")
                changed |= new != old
                line = b"tree " + new.encode()
            elif line.startswith(b"parent "):
                old = line[7:].decode()
                new = self.commits.get(old, old)
                changed |= new != old
                line = b"parent " + new.encode()
            new_lines.append(line)
        if not changed:
            return oid
        new_body = b"\n".join(drop_signature_headers(new_lines)) + b"\n\n" + message
        return self.repo.write("commit", new_body)

    def tag(self, oid: str) -> str:
        """An annotated tag, pointed at the rewritten object, unsigned."""
        _, body = self.repo.read(oid)
        head, _, message = body.partition(b"\n\n")
        lines = head.split(b"\n")
        target = lines[0][7:].decode()
        new_target = self.commits.get(target, target)
        if new_target == target:
            return oid
        lines[0] = b"object " + new_target.encode()
        signature = message.find(b"-----BEGIN PGP SIGNATURE-----")
        if signature >= 0:
            message = message[:signature]
        return self.repo.write("tag", b"\n".join(lines) + b"\n\n" + message)

    def run(self) -> dict:
        refs = [line.split() for line in self.repo.git(
            "for-each-ref", "--format=%(refname) %(objectname) %(objecttype)",
            "refs/heads", "refs/tags").splitlines()]
        tips = [oid for _, oid, _ in refs]
        order = self.repo.git("rev-list", "--reverse", "--topo-order", *tips).split() if tips else []
        for oid in order:
            self.commits[oid] = self.commit(oid)
        moved = 0
        for ref, oid, kind in refs:
            new = self.tag(oid) if kind == "tag" else self.commits.get(oid, oid)
            if new != oid:
                self.repo.git("update-ref", ref, new, oid)
                moved += 1
        return {"commits": len(order),
                "commits_rewritten": sum(1 for o, n in self.commits.items() if o != n),
                "files_scrubbed": self.scrubbed_blobs, "refs_moved": moved}


def remaining_contacts(repo: Repo) -> list[str]:
    """Archive files reachable from any branch or tag that still hold a
    contact, as "<commit>:<path>" - empty after a successful rewrite."""
    found, seen_trees, seen_blobs = [], set(), set()

    def walk(oid: str, path: str, commit: str):
        if (oid, path) in seen_trees:
            return
        seen_trees.add((oid, path))
        _, body = repo.read(oid)
        for mode, name, raw in parse_tree(body, repo.oid_bytes):
            child, child_path = raw.hex(), path + name.decode("utf-8", "surrogateescape")
            if mode == b"40000":
                sub = child_path + "/"
                if sub.startswith(RAW_PREFIX) or RAW_PREFIX.startswith(sub):
                    walk(child, sub, commit)
            elif child_path.startswith(RAW_PREFIX) and child_path.endswith(".json.gz") \
                    and mode.startswith(b"100") and child not in seen_blobs:
                seen_blobs.add(child)
                if scrub_bytes(repo.read(child)[1]) is not None:
                    found.append(f"{commit}:{child_path}")

    tips = repo.git("for-each-ref", "--format=%(objectname)", "refs/heads", "refs/tags").split()
    for commit in (repo.git("rev-list", *tips).split() if tips else []):
        tree_line = repo.read(commit)[1].split(b"\n", 1)[0]
        walk(tree_line[5:].decode(), "", commit)
    return found


def scrub_history(path: Path) -> dict:
    repo = Repo(path)
    try:
        if repo.git("rev-parse", "--is-bare-repository").strip() != "true":
            raise SystemExit(f"{path} is not a bare repository; run this on a scratch copy.")
        stats = HistoryScrubber(repo).run()
        left = remaining_contacts(repo)
        if left:
            raise SystemExit(f"contacts still reachable after the rewrite: {left[:5]}")
        return stats
    finally:
        repo.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    files = sub.add_parser("files", help="clean the archive files under <data-dir>/raw")
    files.add_argument("--data-dir", type=Path, default=Path("data"))
    files.add_argument("--apply", action="store_true")
    history = sub.add_parser("history", help="rewrite the history of a bare repository")
    history.add_argument("--repo", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "files":
        found = scrub_files(args.data_dir, args.apply)
        print(f"{len(found)} archive files hold contact details"
              + ("; cleaned." if args.apply and found else "." if args.apply
                 else "; dry run, pass --apply to clean them."))
        return 0
    stats = scrub_history(args.repo)
    print(f"{stats['commits']} commits, {stats['commits_rewritten']} rewritten; "
          f"{stats['files_scrubbed']} archive files cleaned; {stats['refs_moved']} refs moved. "
          "No contact is reachable.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
