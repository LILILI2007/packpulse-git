import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import packpulse as pp


class PackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "empty tree 文"
        self.git("init", "-q", "--template=", self.repo)
        self.pack = self.repo / ".git/objects/pack"
        self.file = self.pack / "tmp_pack_abc"

    def git(self, *args):
        subprocess.run(["git", *args], check=True)

    def cli(self, *args, status=0):
        result = subprocess.run([sys.executable, pp.__file__, *args], cwd=self.repo,
                                capture_output=True)
        self.assertEqual(result.returncode, status, result.stderr)
        return result.stdout

    def test_unborn(self):
        self.assertEqual(json.loads(self.cli("--json"))["bytes"], 0)

    def test_filter(self):
        self.file.write_bytes(b"a")
        for name in ["x.pack.temp", "x.pack", "tmp_idx_x", "x.idx", "tmp_pack"]:
            (self.pack / name).write_bytes(b"abc")
        row = pp.measure([self.repo])["stores"][0]
        self.assertEqual(row["bytes"], 4)
        self.assertEqual([f["name"] for f in row["files"]], ["x.pack.temp", self.file.name])

    def test_directory(self):
        self.file.mkdir()
        (self.file / "data").write_bytes(b"hello")
        row = pp.measure([self.repo])["stores"][0]
        self.assertEqual(row["skipped"], 1)
        self.assertEqual(row["bytes"], 0)

    def test_hardlinks(self):
        self.file.write_bytes(b"one")
        os.link(self.file, self.pack / "tmp_pack_two")
        self.assertEqual(pp.measure([self.repo])["bytes"], 6)

    def test_linked(self):
        self.git("-C", self.repo, "-c", "user.name=test", "-c", "user.email=t@example.invalid",
                 "commit", "--no-gpg-sign", "--allow-empty", "-qm", "start")
        other = self.root / "linked"
        self.git("-C", self.repo, "worktree", "add", "-q", "--detach", other)
        self.file.write_bytes(b"12345")
        report = pp.measure([other, self.repo, other])
        self.assertEqual(report["bytes"], 5)
        self.assertEqual(len(report["stores"]), 1)

    def test_bare(self):
        other = self.root / "test.git"
        self.git("init", "-q", "--bare", other)
        (other / "objects/pack/tmp_pack_x").write_bytes(b"x")
        self.file.write_bytes(b"abc")
        self.assertEqual(pp.measure([other, self.repo])["bytes"], 4)

    def test_hook_environment(self):
        with patch.object(pp.os, 'environ', dict(os.environ, GIT_DIR=str(self.root / "missing"), GIT_OBJECT_DIRECTORY='.')):
            self.assertEqual(pp.pack_directory(self.repo).resolve(), self.pack.resolve())

    def test_limit(self):
        self.file.write_bytes(b"1234")
        self.assertIn(b"met", self.cli("--limit", "4"))
        self.assertIn(b"exceeded", self.cli("--limit", "3", status=1))
        self.assertEqual(self.file.read_bytes(), b"1234")

    def test_invalid_args(self):
        for arg in ("-1", "nan", "inf"):
            self.cli("--interval", arg, status=2)
        self.cli("--limit", "-2", status=2)

    def test_nonrepo(self):
        self.cli(self.root, status=2)

    def test_identity(self):
        with self.assertRaises(ValueError):
            pp.sample(self.pack, (-1, -1))

    def test_no_reads(self):
        self.file.write_bytes(b"check")
        with patch("builtins.open", side_effect=AssertionError):
            r = pp.sample(self.pack, pp.directory_id(self.pack))
        self.assertEqual(r[0][self.file.name][2], 5)

    def test_delta(self):
        self.file.write_bytes(b"xx")
        with patch.object(pp.time, "sleep", side_effect=lambda _: self.file.write_bytes(b"almost")):
            report = pp.measure([self.repo], 1, 4)
        self.assertTrue(report["over_limit"])
        self.assertEqual(report["net_bytes"], 4)
        self.assertEqual(report["stores"][0]["files"][0]["state"], "grew")

    def test_transitions(self):
        initial = ({"x": (1, 3, 5, 99), "gone": (1, 4, 2, 100)}, 0, 1)
        for data, state in [((1, 5, 5, 99), "replaced"), ((1, 3, 3, 99), "shrank"),
                            ((1, 3, 5, 100), "mtime-changed"), ((1, 3, 5, 99), "unchanged")]:
            now = ({"x": data, "other": (1, 4, 0, 100)}, 1, 0)
            r = pp.summarize(initial, now, 50)
            self.assertEqual(r["gone"], ["gone"])
            self.assertEqual(r["initial_vanished_during_scan"], 1)
            self.assertEqual([f["state"] for f in r["files"]], [state, "new"])
            self.assertLess(r["files"][0]["age_seconds"], 0)

    def test_empty_first(self):
        r = pp.summarize(({}, 0, 0), ({"x": (1, 2, 3, 4)}, 0, 0), 10)
        self.assertEqual(r["net_bytes"], 3)
        self.assertEqual(r["files"][0]["state"], "new")

    def test_real_index_pack(self):
        source = self.root / "source"
        self.git("init", "-q", "--template=", source)
        (source / ".gitattributes").write_bytes(b"*.bin -text\n")
        (source / "data.bin").write_bytes(os.urandom(512000))
        self.git("-C", source, "add", "-f", "data.bin", ".gitattributes")
        self.git("-C", source, "-c", "user.name=test", "-c", "user.email=t@example.invalid",
                 "commit", "--no-gpg-sign", "-qm", "sample")
        data = subprocess.check_output(["git", "-C", source, "pack-objects", "--stdout", "--all"])
        with subprocess.Popen(["git", "-C", self.repo, "index-pack", "--stdin"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                proc.stdin.write(data[:256000])
                proc.stdin.flush()
                during = pp.measure([self.repo])
                proc.communicate(data[256000:], timeout=20)
                self.assertEqual(proc.returncode, 0)
                self.assertGreater(during["bytes"], 0)
                self.assertEqual(pp.measure([self.repo])["bytes"], 0)
                self.assertEqual(len(list(self.pack.glob("*.pack"))), 1)
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_untracked_ignored_and_staged(self):
        (self.repo / ".gitignore").write_bytes(b"*.cache\n")
        (self.repo / ".gitattributes").write_bytes(b"*.db* filter=lfs\n")
        self.git("-C", self.repo, "add", ".gitignore", ".gitattributes")
        (self.repo / "x.cache").write_bytes(b"123")
        (self.repo / "space 文.db.bak").write_bytes(b"1234")
        (self.repo / "source").write_bytes(b"12")
        r = json.loads(self.cli("--json", "--untracked", "--largest", "1", "--limit", "5", status=1))
        row, = r["worktrees"]
        self.assertEqual((row["bytes"], row["files"], row["lfs_bytes"]), (6, 2, 4))
        self.assertEqual(row["largest"], [dict(path="space 文.db.bak", bytes=4, lfs=True)])

    def test_untracked_roots(self):
        self.git("-C", self.repo, "-c", "user.name=test", "-c", "user.email=t@example.invalid",
                 "commit", "--no-gpg-sign", "--allow-empty", "-qm", "start")
        other = self.root / "linked"
        self.git("-C", self.repo, "worktree", "add", "-q", "--detach", other)
        (self.repo / "src").mkdir()
        (self.repo / "untracked.dat").write_bytes(b"123")
        (other / "untracked.dat").write_bytes(b"123")
        r = pp.preflight([self.repo, self.repo / "src", other], 0, 6)
        self.assertEqual(r["bytes"], 6)
        self.assertFalse(r["over_limit"])
        self.assertEqual(len(r["worktrees"]), 2)
        self.assertEqual(r["worktrees"][0]["largest"], [])

    def test_empty_preflight(self):
        self.assertIn(b"Total untracked bytes: 0", self.cli("--untracked"))

    def test_preflight_options(self):
        self.cli("--untracked", "--interval", "2", status=2)
        self.cli("--largest", "1", status=2)
        self.cli("--untracked", "--largest", "-1", status=2)

    def test_preflight_bare(self):
        bare = self.root / "bare"
        self.git("init", "-q", "--bare", bare)
        self.cli("--untracked", bare, status=2)

    def test_preflight_nested(self):
        child = self.repo / "inner"
        self.git("init", "-q", child)
        (child / "file").write_bytes(b"123")
        self.assertEqual(pp.preflight([self.repo], 10, None)["bytes"], 0)

    def test_bad_attributes(self):
        for value in (b"", b"a\0filter\0lfs\0"):
            with patch.object(pp, "git", side_effect=[b"b\0", value]), self.assertRaises(ValueError):
                pp.candidates(self.repo, 10)

    def test_lfs_default_missing(self):
        self.cli("--lfs-tmp", status=2)
        self.assertFalse((self.repo / ".git/lfs/tmp").exists())

    def test_lfs_relative(self):
        self.git("-C", self.repo, "config", "lfs.storage", "custom store")
        tmp = self.repo / ".git/custom store/tmp"
        tmp.mkdir(parents=True)
        for name in ("one", "two", "three"):
            (tmp / name).write_bytes(b"xyz")
        (tmp / "dir").mkdir()
        r = json.loads(self.cli("--lfs-tmp", "--json", "--limit", "8", status=1))
        row, = r["stores"]
        self.assertEqual(row["bytes"], 9)
        self.assertEqual(row["skipped"], 1)
        self.assertEqual(row["repeated_sizes"], [{"bytes": 3, "count": 3}])
        self.assertIn(b"Repeated size:", self.cli("--lfs-tmp"))

    def test_lfs_shared(self):
        shared = self.root / "shared"
        other = self.root / "other"
        self.git("init", "-q", other)
        for repo in (self.repo, other):
            self.git("-C", repo, "config", "lfs.storage", str(shared))
        (shared / "tmp").mkdir(parents=True)
        (shared / "tmp/a").write_bytes(b"content")
        r = pp.measure([self.repo, other], lfs_tmp=True)
        self.assertEqual(len(r["stores"]), 1)
        self.assertEqual(r["bytes"], 7)

    def test_lfs_interval(self):
        tmp = self.repo / ".git/lfs/tmp"
        tmp.mkdir(parents=True)
        with patch.object(pp.time, "sleep", side_effect=lambda _: (tmp / "a").write_bytes(b"xyz")):
            r = pp.measure([self.repo], 1, lfs_tmp=True)
        self.assertEqual(r["net_bytes"], 3)
        self.assertEqual(r["stores"][0]["files"][0]["state"], "new")

    def test_lfs_exclusive(self):
        self.cli("--untracked", "--lfs-tmp", status=2)

    def test_lfs_invalid(self):
        self.git("-C", self.repo, "config", "lfs.storage", "~/custom")
        with self.assertRaises(ValueError):
            pp.lfs_directory(self.repo)
