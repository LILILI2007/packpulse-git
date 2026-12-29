"""Measure temporary Git pack files across local repositories without deleting anything."""
import argparse
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import time


def git(repo, *args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    p = subprocess.run(["git", "-C", repo, "-c", "core.fsmonitor=false", *args],
                       input=data, env=env, capture_output=True)
    if p.returncode or p.stderr:
        raise ValueError(p.stderr.decode("utf8", "replace") or "Git failed")
    return p.stdout


def decode(raw):
    return raw.decode("utf8") if os.name == "nt" else os.fsdecode(raw)


def candidates(root, largest):
    raw = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    names = [name for name in raw.split(b"\0") if name]
    if not names:
        return dict(bytes=0, files=0, lfs_bytes=0, lfs_files=0, skipped=0, largest=[])
    fields = git(root, "check-attr", "-z", "--stdin", "filter", data=raw).split(b"\0")
    if fields.pop() or len(fields) != 3 * len(names):
        raise ValueError("Incomplete filter attributes")
    rows = []
    checked = set()
    skipped = 0
    for i, raw_name in enumerate(names):
        key, attr, value = fields[3*i:3*i+3]
        if key != raw_name or attr != b"filter":
            raise ValueError("Inconsistent filter attributes")
        name = decode(raw_name)
        parts = name.removesuffix("/").split("/")
        if any(p in ("", ".", "..") or p.lower() == ".git" or
               (os.name == "nt" and (":" in p or "\\" in p)) for p in parts):
            raise ValueError("Invalid Git path")
        path = root
        for part in parts[:-1]:
            path = path / part
            if path not in checked:
                info = path.lstat()
                if (indirect(info) or not stat.S_ISDIR(info.st_mode)
                        or os.path.lexists(path / ".git")):
                    break
                checked.add(path)
        else:
            info = (path / parts[-1]).lstat()
            if not indirect(info) and stat.S_ISREG(info.st_mode):
                rows.append(dict(path=name, bytes=info.st_size, lfs=value == b"lfs"))
                continue
        skipped += 1
    rows.sort(key=lambda row: (-row["bytes"], row["path"]))
    return dict(bytes=sum(r["bytes"] for r in rows), files=len(rows), skipped=skipped,
                lfs_bytes=sum(r["bytes"] for r in rows if r["lfs"]),
                lfs_files=sum(r["lfs"] for r in rows), largest=rows[:largest])


def preflight(repos, largest, limit):
    if largest < 0 or (limit is not None and limit < 0):
        raise ValueError("Use nonnegative sizes and counts")
    seen = set()
    rows = []
    for repo in repos:
        root = Path(decode(git(repo, "rev-parse", "--show-toplevel").removesuffix(b"\n")))
        info = root.lstat()
        if not root.is_absolute() or indirect(info) or not info.st_ino:
            raise ValueError("Expected an identifiable worktree")
        identity = (info.st_dev, info.st_ino)
        if identity not in seen:
            seen.add(identity)
            rows.append(dict(root=str(root), **candidates(root, largest)))
    total = sum(r["bytes"] for r in rows)
    return dict(worktrees=rows, bytes=total, limit=limit, over_limit=limit is not None and total > limit)


def pack_directory(repo):
    raw = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects/pack")
    path = Path(decode(raw.removesuffix(b"\n")))
    if not path.is_absolute() or path.name != "pack" or path.parent.name != "objects":
        raise ValueError("Expected an absolute Git objects/pack path")
    return path


def indirect(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def directory_id(path):
    for folder in (path.parent, path):
        info = folder.lstat()
        if indirect(info) or not stat.S_ISDIR(info.st_mode) or not info.st_ino:
            raise ValueError(f"Expected a plain identifiable directory: {folder}")
    return info.st_dev, info.st_ino


def lfs_directory(repo):
    common = Path(decode(git(repo, "rev-parse", "--path-format=absolute",
                             "--git-common-dir").removesuffix(b"\n")))
    raw = git(repo, "config", "--default", "lfs", "--get", "lfs.storage")
    value = decode(raw.removesuffix(b"\n"))
    storage = Path(value)
    if (not common.is_absolute() or not value or value.startswith("~") or "\n" in value
            or "\r" in value or (storage.anchor and not storage.is_absolute())):
        raise ValueError("Unsupported lfs.storage setting")
    return Path(os.path.normpath(common / storage / "tmp"))


def stores(repos, lfs_tmp=False):
    grouped = {}
    for repo in repos:
        path = lfs_directory(repo) if lfs_tmp else pack_directory(repo)
        row = grouped.setdefault(directory_id(path), (path, []))
        row[1].append(str(repo))
    return grouped


def sample(path, identity, lfs_tmp=False):
    if directory_id(path) != identity:
        raise ValueError("Storage directory changed")
    files = {}
    skipped = 0
    vanished = 0
    with os.scandir(path) as entries:
        for entry in entries:
            if not lfs_tmp and not (entry.name.startswith("tmp_pack_") or entry.name.endswith(".pack.temp")):
                continue
            try:
                info = os.lstat(entry.path)
            except FileNotFoundError:
                vanished += 1
                continue
            if indirect(info) or not stat.S_ISREG(info.st_mode):
                skipped += 1
                continue
            if not info.st_ino:
                raise ValueError("File identity unavailable")
            files[entry.name] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    if directory_id(path) != identity:
        raise ValueError("Storage directory changed during scan")
    return files, skipped, vanished


def summarize(before, after, now):
    files, skipped, vanished = after
    old = before[0] if before else {}
    rows = []
    for name, data in files.items():
        prev = old.get(name)
        size = data[2]
        if not before:
            state = "observed"
        elif prev is None:
            state = "new"
        elif prev[:2] != data[:2]:
            state = "replaced"
        elif prev[2] < size:
            state = "grew"
        elif prev[2] > size:
            state = "shrank"
        elif prev[3] != data[3]:
            state = "mtime-changed"
        else:
            state = "unchanged"
        rows.append(dict(name=name, bytes=size, state=state, mtime_ns=data[3],
                         age_seconds=(now - data[3]) // 1_000_000_000))
    total = sum(r["bytes"] for r in rows)
    result = dict(bytes=total, files=sorted(rows, key=lambda r: (-r["bytes"], r["name"])),
                  skipped=skipped, vanished_during_scan=vanished)
    if before:
        initial = sum(data[2] for data in old.values())
        result.update(initial_bytes=initial, net_bytes=total - initial,
                      gone=sorted(old.keys() - files.keys()), initial_skipped=before[1],
                      initial_vanished_during_scan=before[2])
    return result


def measure(repos, interval=0, limit=None, lfs_tmp=False):
    if not math.isfinite(interval) or interval < 0 or (limit is not None and limit < 0):
        raise ValueError("Use a finite nonnegative interval and nonnegative limit")
    groups = stores(repos, lfs_tmp)
    prior = {}
    if interval:
        prior = {key: sample(path, key, lfs_tmp) for key, (path, _) in groups.items()}
        time.sleep(interval)
    rows = []
    for key, (path, inputs) in groups.items():
        current = sample(path, key, lfs_tmp)
        row = summarize(prior.get(key), current, time.time_ns())
        if lfs_tmp:
            counts = {}
            for item in row["files"]:
                size = item["bytes"]
                counts[size] = counts.get(size, 0) + 1
            repeated = [dict(bytes=size, count=n) for size, n in counts.items() if n > 1]
            row.update(lfs_tmp_dir=str(path), repeated_sizes=repeated)
        else:
            row["pack_dir"] = str(path)
        rows.append(dict(inputs=inputs, **row))
    total = sum(row["bytes"] for row in rows)
    report = dict(stores=rows, bytes=total, limit=limit, over_limit=limit is not None and total > limit,
                  interval=interval)
    if interval:
        report["net_bytes"] = sum(row["net_bytes"] for row in rows)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", nargs="*", default=["."], help="repositories or worktree paths")
    parser.add_argument("--interval", type=float, default=0, help="seconds between two scans")
    parser.add_argument("--limit", type=int, metavar="BYTES", help="exit 1 above this combined total")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--lfs-tmp", action="store_true",
                      help="measure all direct regular files in existing Git LFS tmp directories")
    mode.add_argument("--untracked", action="store_true",
                        help="instead measure non-ignored untracked regular files per worktree")
    parser.add_argument("--largest", type=int, metavar="N", help="show N untracked paths per root (10)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        if args.untracked:
            if args.interval:
                parser.error("--interval requires pack or LFS temporary mode")
            report = preflight(args.repos, 10 if args.largest is None else args.largest, args.limit)
        else:
            if args.largest is not None:
                parser.error("--largest requires --untracked")
            report = measure(args.repos, args.interval, args.limit, args.lfs_tmp)
    except (ValueError, OSError, OverflowError) as exc:
        print(ascii(str(exc)), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2))
    elif args.untracked:
        for row in report["worktrees"]:
            print(ascii(row["root"]), row["files"], "files", row["bytes"], "bytes",
                  "LFS bytes:", row["lfs_bytes"], "skipped:", row["skipped"])
            for f in row["largest"]:
                print(" ", f["bytes"], "LFS" if f["lfs"] else "-", ascii(f["path"]))
        print("Total untracked bytes:", report["bytes"])
        if args.limit is not None:
            print("Limit:", args.limit, "exceeded" if report["over_limit"] else "met")
    else:
        for row in report["stores"]:
            print(ascii(row["lfs_tmp_dir" if args.lfs_tmp else "pack_dir"]), row["bytes"], "bytes", "skipped", row["skipped"],
                  "vanished during scan", row["vanished_during_scan"])
            for group in row.get("repeated_sizes", []):
                print("  Repeated size:", group["bytes"], "bytes x", group["count"])
            for f in row["files"]:
                print(" ", f["bytes"], f["state"], f["age_seconds"], "s old", ascii(f["name"]))
            if args.interval:
                print("  Net bytes:", row["net_bytes"], "Gone:", ascii(row["gone"]))
        print("Total LFS tmp bytes:" if args.lfs_tmp else "Total temporary pack bytes:", report["bytes"])
        if args.limit is not None:
            print("Limit:", args.limit, "exceeded" if report["over_limit"] else "met")
        print("Age and size cannot establish that a file is safe to remove.")
    return int(report["over_limit"])


if __name__ == "__main__":
    sys.exit(main())
