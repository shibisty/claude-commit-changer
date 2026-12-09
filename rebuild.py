#!/usr/bin/env python3
"""
rebuild — batch regeneration of a branch from an untouched source branch with new messages.

Designed for very long linear or non-linear histories (tens of thousands of commits) where the
per-commit `git commit-tree` loop of rewrite_history is too slow:

  * source commits are read through one `git cat-file --batch` process;
  * commit headers are copied byte for byte (tree, author, committer, dates, time zones, encoding,
    extra headers); only `parent` lines and, where a new message is given, the message change;
    signatures (gpgsig) are dropped from recreated commits because they would be invalid;
  * new objects are written as loose objects directly (zlib + sha1), no process per commit;
  * messages are keyed by the ORIGINAL sha (full or unique prefix), so the same plan can be
    re-applied to the source any number of times, in any order of work;
  * tags pointing into the source history are recreated on the new commits; annotated tags keep
    their tagger and date, their message can be replaced;
  * the result is checked: same number of commits, and per commit the same tree, author,
    committer and dates as the source.

Usage (CLI):
  python rebuild.py REPO --source original/default --branch default \
      --messages DIR_OR_JSONL [...] [--tag-texts DIR] [--tags 'build-*'] [--apply]

Without --apply nothing is written (dry run).
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import zlib
from pathlib import Path


def _git(repo: Path, *args: str, input: bytes | None = None, check: bool = True) -> bytes:
    r = subprocess.run(["git", *args], cwd=str(repo), input=input, capture_output=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])}: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout


def _gits(repo: Path, *args: str, check: bool = True) -> str:
    return _git(repo, *args, check=check).decode("utf-8", "surrogateescape")


class CatFile:
    """One long-lived `git cat-file --batch` process."""

    def __init__(self, repo: Path):
        self.p = subprocess.Popen(["git", "cat-file", "--batch"], cwd=str(repo),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def get(self, sha: str) -> tuple[str, bytes]:
        self.p.stdin.write(sha.encode() + b"\n")
        self.p.stdin.flush()
        head = self.p.stdout.readline().split()
        if len(head) < 3:
            raise RuntimeError(f"cat-file: {sha}: {b' '.join(head).decode()}")
        size = int(head[2])
        data = self.p.stdout.read(size)
        self.p.stdout.read(1)  # trailing LF
        return head[1].decode(), data

    def close(self):
        self.p.stdin.close()
        self.p.wait()


class LooseWriter:
    def __init__(self, repo: Path, dry_run: bool):
        common = _gits(repo, "rev-parse", "--git-common-dir").strip()
        gd = Path(common) if Path(common).is_absolute() else repo / common
        self.objects = gd / "objects"
        fmt = _gits(repo, "config", "--get", "extensions.objectformat", check=False).strip()
        if fmt and fmt != "sha1":
            raise RuntimeError(f"object format {fmt} is not supported")
        self.dry_run = dry_run
        self.written = 0

    def write(self, otype: str, body: bytes) -> str:
        raw = f"{otype} {len(body)}\0".encode() + body
        sha = hashlib.sha1(raw).hexdigest()
        if self.dry_run:
            return sha
        d = self.objects / sha[:2]
        f = d / sha[2:]
        if not f.exists():
            d.mkdir(exist_ok=True)
            tmp = d / f"tmp_{sha[2:]}_{os.getpid()}"
            tmp.write_bytes(zlib.compress(raw, 1))
            os.replace(tmp, f)
            self.written += 1
        return sha


def _split_object(data: bytes) -> tuple[list[bytes], bytes]:
    """Header lines (continuation lines kept attached) and message."""
    header, sep, msg = data.partition(b"\n\n")
    lines: list[bytes] = []
    for ln in header.split(b"\n"):
        if ln.startswith(b" ") and lines:
            lines[-1] += b"\n" + ln
        else:
            lines.append(ln)
    return lines, msg


def _norm_msg(msg: str) -> bytes:
    return (msg.strip("\n") + "\n").encode("utf-8")


def load_messages(paths: list[Path]) -> dict[str, str]:
    """*.jsonl files ({"sha":..., "message":...} per line) or directories with them."""
    out: dict[str, str] = {}
    files: list[Path] = []
    for p in paths:
        files += sorted(p.glob("*.jsonl")) if p.is_dir() else [p]
    for f in files:
        for n, line in enumerate(f.read_text("utf-8").splitlines(), 1):
            if not line.strip():
                continue
            rec = json.loads(line)
            sha, msg = rec["sha"].lower(), rec["message"]
            if sha in out and out[sha] != msg:
                raise RuntimeError(f"{f.name}:{n}: {sha} has two different messages")
            out[sha] = msg
    return out


def load_tag_texts(d: Path | None) -> dict[str, str]:
    """<tag>.md files: the whole file is the new annotated tag message."""
    if not d or not d.is_dir():
        return {}
    return {f.stem: f.read_text("utf-8") for f in sorted(d.glob("*.md"))}


def rebuild(repo: str | Path, source: str, branch: str, messages: dict[str, str],
            tag_texts: dict[str, str] | None = None, tag_glob: str = "*",
            apply: bool = False, log=print) -> dict:
    repo = Path(repo).resolve()
    t0 = time.time()
    tag_texts = tag_texts or {}
    src_head = _gits(repo, "rev-parse", "--verify", f"{source}^{{commit}}").strip()
    lines = _gits(repo, "rev-list", "--reverse", "--topo-order", "--parents", src_head).splitlines()
    order = [ln.split() for ln in lines]
    all_shas = [o[0] for o in order]
    in_source = set(all_shas)

    # resolve message keys (full sha or unique prefix of a source commit)
    by_prefix: dict[str, str] = {}
    unresolved = []
    full = {k for k in messages if len(k) == 40}
    for k in full:
        if k not in in_source:
            unresolved.append(k)
    short = [k for k in messages if len(k) != 40]
    if short:
        for s in all_shas:
            for k in short:
                if s.startswith(k):
                    if k in by_prefix:
                        raise RuntimeError(f"prefix {k} is ambiguous")
                    by_prefix[k] = s
        unresolved += [k for k in short if k not in by_prefix]
    if unresolved:
        raise RuntimeError(f"{len(unresolved)} message keys are not in {source}: {unresolved[:5]}")
    plan = {(k if len(k) == 40 else by_prefix[k]): v for k, v in messages.items()}

    cat = CatFile(repo)
    w = LooseWriter(repo, dry_run=not apply)
    mapping: dict[str, str] = {}
    changed_msgs = recreated = dropped_sigs = 0
    try:
        for i, (sha, *parents) in enumerate(order):
            new_parents = [mapping.get(p, p) for p in parents]
            if sha not in plan and new_parents == parents:
                mapping[sha] = sha
                continue
            otype, data = cat.get(sha)
            hdr, msg = _split_object(data)
            out_hdr: list[bytes] = []
            pi = 0
            for h in hdr:
                if h.startswith(b"parent "):
                    out_hdr.append(b"parent " + new_parents[pi].encode())
                    pi += 1
                elif h.startswith(b"gpgsig") or h.startswith(b"gpgsig-sha256"):
                    dropped_sigs += 1
                elif h.startswith(b"encoding ") and sha in plan:
                    pass  # new message is UTF-8
                else:
                    out_hdr.append(h)
            if sha in plan:
                new_msg = _norm_msg(plan[sha])
                changed_msgs += new_msg != msg
            else:
                new_msg = msg
            mapping[sha] = w.write("commit", b"\n".join(out_hdr) + b"\n\n" + new_msg)
            recreated += 1
            if (i + 1) % 10000 == 0:
                log(f"  {i + 1}/{len(order)} commits")

        new_head = mapping[src_head]

        # Tags into the source history. Their pristine versions are kept in refs/original-tags/*
        # (recorded on the first run), so a later rebuild still finds them after refs/tags/* were
        # moved onto rebuilt commits.
        def refs_in(ns: str) -> dict[str, tuple[str, str, str]]:
            out = {}
            for ln in _gits(repo, "for-each-ref", ns, "--format=%(refname)%09%(objecttype)"
                            "%09%(objectname)%09%(*objectname)").splitlines():
                ref, otype, obj, peeled = ln.split("\t")
                out[ref.removeprefix(ns + "/")] = (otype, obj, peeled if otype == "tag" else obj)
            return out

        current_tags = refs_in("refs/tags")
        candidates = refs_in("refs/original-tags")
        to_record = []
        for name, t in current_tags.items():
            if name not in candidates and t[2] in in_source:
                candidates[name] = t
                to_record.append((name, t[1]))
        tag_ops = []
        for name, (otype, obj, target) in sorted(candidates.items()):
            ref = f"refs/tags/{name}"
            if target not in in_source or not fnmatch.fnmatch(name, tag_glob):
                continue
            new_target = mapping[target]
            if otype == "tag":
                _, tdata = cat.get(obj)
                thdr, tmsg = _split_object(tdata)
                thdr = [b"object " + new_target.encode() if h.startswith(b"object ") else h
                        for h in thdr]
                if name in tag_texts:
                    tmsg = _norm_msg(tag_texts[name])
                tmsg = re.sub(rb"-----BEGIN (PGP|SSH) SIGNATURE-----.*", b"", tmsg, flags=re.S)
                new_obj = w.write("tag", b"\n".join(thdr) + b"\n\n" + tmsg)
            else:
                if name in tag_texts:
                    raise RuntimeError(f"tag {name} is lightweight, cannot set its text")
                new_obj = new_target
            cur = current_tags.get(name, (None, None, None))[1]
            if new_obj != cur:
                tag_ops.append((ref, cur, new_obj))
    finally:
        cat.close()

    existing_tags = set(current_tags) | set(candidates)
    result = {
        "source": source, "source_head": src_head, "branch": branch, "apply": apply,
        "commits": len(order), "messages_in_plan": len(plan), "messages_changed": changed_msgs,
        "commits_recreated": recreated, "new_head": new_head, "tags_updated": len(tag_ops), "original_tags_recorded": len(to_record),
        "signatures_dropped": dropped_sigs, "seconds": round(time.time() - t0, 1),
    }
    if set(tag_texts) - existing_tags:
        result["tag_texts_without_tag"] = sorted(set(tag_texts) - existing_tags)
    if not apply:
        result["note"] = "dry run: nothing written (new_head is what --apply would produce)"
        return result

    # verification against the source
    fmt = "--format=%T%x01%an%x01%ae%x01%ad%x01%cn%x01%ce%x01%cd"
    a = _gits(repo, "log", "--date=raw", fmt, src_head).splitlines()
    b = _gits(repo, "log", "--date=raw", fmt, new_head).splitlines()
    if a != b:
        bad = next(i for i, (x, y) in enumerate(zip(a, b)) if x != y) if len(a) == len(b) else -1
        raise RuntimeError(f"verification failed (commit #{bad} from head, counts {len(a)}/{len(b)});"
                           " refs were not changed")

    ts = time.strftime("%Y%m%d-%H%M%S")
    old_branch = _gits(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).strip()
    updates = []
    if old_branch:
        updates.append(f"update refs/backup/{ts}/heads/{branch} {old_branch}")
    updates.append(f"update refs/heads/{branch} {new_head}")
    for name, obj in to_record:
        updates.append(f"update refs/original-tags/{name} {obj}")
    for ref, old, new in tag_ops:
        if old:
            updates.append(f"update refs/backup/{ts}/tags/{ref.removeprefix('refs/tags/')} {old}")
        updates.append(f"update {ref} {new}")
    _git(repo, "update-ref", "--stdin", input=("\n".join(updates) + "\n").encode())

    common = _gits(repo, "rev-parse", "--git-common-dir").strip()
    gd = Path(common) if Path(common).is_absolute() else repo / common
    (gd / f"rebuild-map-{ts}.json").write_text(
        json.dumps({k: v for k, v in mapping.items() if k != v}), "utf-8")
    result.update({"previous_branch_head": old_branch or None, "backup_prefix": f"refs/backup/{ts}/",
                   "objects_written": w.written, "verified": True,
                   "map_file": str(gd / f"rebuild-map-{ts}.json"),
                   "seconds": round(time.time() - t0, 1)})
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo")
    ap.add_argument("--source", required=True, help="untouched source branch/ref")
    ap.add_argument("--branch", required=True, help="branch to (re)create from the source")
    ap.add_argument("--messages", nargs="*", default=[], type=Path, help="*.jsonl files or dirs")
    ap.add_argument("--tag-texts", type=Path, help="dir with <tag>.md = new annotated tag message")
    ap.add_argument("--tags", default="*", help="glob of tags to move (default: all into source)")
    ap.add_argument("--apply", action="store_true", help="write objects and update refs")
    a = ap.parse_args(argv)
    res = rebuild(a.repo, a.source, a.branch, load_messages(a.messages), load_tag_texts(a.tag_texts),
                  a.tags, a.apply, log=lambda s: print(s, file=sys.stderr))
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
