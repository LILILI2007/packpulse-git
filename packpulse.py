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


def pack_directory(repo):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    p = subprocess.run(["git", "-C", repo, "rev-parse", "--path-format=absolute",
                        "--git-path", "objects/pack"], env=env, capture_output=True)
    if p.returncode or p.stderr:
        raise ValueError(p.stderr.decode("utf8", "replace") or "Git failed")
    raw = p.stdout.removesuffix(b"\n")
    path = Path(raw.decode("utf8") if os.name == "nt" else os.fsdecode(raw))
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


def stores(repos):
    grouped = {}
    for repo in repos:
        path = pack_directory(repo)
        row = grouped.setdefault(directory_id(path), (path, []))
        row[1].append(str(repo))
    return grouped


def sample(path, identity):
    if directory_id(path) != identity:
        raise ValueError("Pack directory changed")
    files = {}
    skipped = 0
    vanished = 0
    with os.scandir(path) as entries:
        for entry in entries:
            if not (entry.name.startswith("tmp_pack_") or entry.name.endswith(".pack.temp")):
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
        raise ValueError("Pack directory changed during scan")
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


def measure(repos, interval=0, limit=None):
    if not math.isfinite(interval) or interval < 0 or (limit is not None and limit < 0):
        raise ValueError("Use a finite nonnegative interval and nonnegative limit")
    groups = stores(repos)
    prior = {}
    if interval:
        prior = {key: sample(path, key) for key, (path, _) in groups.items()}
        time.sleep(interval)
    rows = []
    for key, (path, inputs) in groups.items():
        current = sample(path, key)
        row = summarize(prior.get(key), current, time.time_ns())
        rows.append(dict(pack_dir=str(path), inputs=inputs, **row))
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
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        report = measure(args.repos, args.interval, args.limit)
    except (ValueError, OSError, OverflowError) as exc:
        print(ascii(str(exc)), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for row in report["stores"]:
            print(ascii(row["pack_dir"]), row["bytes"], "bytes", "skipped", row["skipped"],
                  "vanished during scan", row["vanished_during_scan"])
            for f in row["files"]:
                print(" ", f["bytes"], f["state"], f["age_seconds"], "s old", ascii(f["name"]))
            if args.interval:
                print("  Net bytes:", row["net_bytes"], "Gone:", ascii(row["gone"]))
        print("Total temporary pack bytes:", report["bytes"])
        if args.limit is not None:
            print("Limit:", args.limit, "exceeded" if report["over_limit"] else "met")
        print("Age and size cannot establish that a file is safe to remove.")
    return int(report["over_limit"])


if __name__ == "__main__":
    sys.exit(main())
