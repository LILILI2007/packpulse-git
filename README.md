# PackPulse

Measure temporary Git pack files across local repositories without opening
their contents or deleting anything. Use it to investigate growing object
stores during a fetch, import or background checkpoint, even in a repository
with no commits.

Git's [count-objects -v](https://git-scm.com/docs/git-count-objects) reports
aggregate garbage. PackPulse isolates temporary pack name patterns, counts
a shared pack directory once across linked worktrees, and can show how
individual files changed between two observations.

## Install

Python 3.9+ and Git 2.31+ on PATH. No pip packages. Tested on Windows
with Git 2.54.0. Download and extract the source ZIP or run:

```sh
git clone https://github.com/LILILI2007/packpulse-git.git
cd packpulse-git
python packpulse.py --help
python -m unittest -q
```

Tests create disposable repositories, including an actual streamed
`git index-pack` operation.

## Run

```sh
python packpulse.py
python packpulse.py ../project ../linked-tree --interval 5
python packpulse.py ../project --json --limit 1073741824
```

The default input is the current directory. Pass one or more repository,
worktree or bare repository paths. Use `--interval SECONDS` for a second
sample after a positive delay. Zero requests a single scan. For example,
a temporary pack growing from 400000 to 1000000 bytes has state `grew`
and contributes 600000 to the net change. When Git finalizes the pack,
the temporary name may disappear while disk usage stays high.

* Exit 0 on success, 1 if the final total exceeds the optional inclusive
  byte limit, 2 for errors, including inaccessible inputs.
* JSON includes combined `bytes`, `interval`, `limit`, `over_limit` and
  `stores` grouped by pack directory identity. Each store lists inputs,
  directory, logical bytes, files, skipped nonregular entries and entries
  that vanished during the scan. Files sort by descending size then name.
* Each file has a name, bytes, modification time in Unix nanoseconds,
  age in whole seconds (negative for future timestamps), and state.
  A single scan uses `observed`. Two scans distinguish `new`, `replaced`
  (changed identity at the same name), `grew`, `shrank`, `mtime-changed`
  and `unchanged`. The second report adds per-store `gone` names, initial
  counters and `initial_bytes`, plus per-store and combined `net_bytes`.
  Keep reports private if paths are sensitive.

## Check untracked inputs before a snapshot

```sh
python packpulse.py --untracked ../project ../linked-tree --largest 5
python packpulse.py --untracked ../project --json --limit 1073741824
```

This separate mode measures regular untracked files that Git lists with
`ls-files --others --exclude-standard`. Use it before a broad staging or
snapshot operation to spot unexpected large assets. It asks
`git check-attr` which paths match `filter=lfs`, without running clean
filters or requiring Git LFS. A match does not guarantee actual filtering.

Every supplied path selects its entire worktree. Repeating a worktree
counts it once. Separate linked worktrees count separately because their
untracked files can differ. Bare repositories and positive intervals are
unsupported. Exit 1 means the combined untracked logical bytes exceeded
`--limit`. Use `--largest 0` to omit individual filenames. The default is
10 per worktree. Reports still contain root paths.

JSON returns `worktrees`, `bytes`, `limit` and `over_limit`. Each worktree
reports root, files, bytes, lfs_files, lfs_bytes, skipped and largest.
LFS matches are included in the main total. The script checks metadata
and Git rules without staging files. It skips links, reparse points,
nonregular entries and nested checkouts in Git's listing. Tracked changes,
ignored paths and files absent from that listing are excluded. Results
are independent of application-specific snapshot rules. Filtered sizes,
compression and object reuse can all change actual writes. Use stable
worktrees with enough memory for paths and attributes.


## Temporary pack scope and limits

Only immediate regular files named `tmp_pack_*` or `*.pack.temp` under
Git's resolved objects/pack directory are counted. This is a naming
heuristic. Completed packs, alternates, indexes, loose objects and other
temporary names are outside scope. Hard-linked names count separately.
Logical bytes do not measure disk allocation. A decrease does not imply
space was freed.

Use trusted local repositories with stable directory identities. Git
environment overrides are cleared for discovery. The objects and pack
directories must exist and cannot themselves be links or reparse points.
Directory enumeration is not atomic. Short-lived files, reused file IDs
and content changes that preserve size and timestamps can escape detection.

**Neither age nor unchanged metadata establishes that a pack is abandoned.**
A writer can pause. Review active Git jobs and application logs before
taking any action. PackPulse does not attribute processes or remove files.

MIT licensed. See [LICENSE](LICENSE).
