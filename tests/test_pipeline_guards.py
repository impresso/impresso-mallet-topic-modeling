"""Offline tests for stale-input guards and failure exit codes."""

import bz2
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import copy_uri  # noqa: E402
import uri_freshness  # noqa: E402

ROW = "GDL-1900-01-01-a-i0001\tDUMMY\talpha beta\n"


def run_script(name, *args):
    return subprocess.run(
        [sys.executable, str(REPO / "lib" / name), *map(str, args)],
        capture_output=True,
        text=True,
    )


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name, content="x", mtime=1000):
        path = self.dir / name
        path.write_text(content, encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path


class UriFreshnessTest(TempDirTestCase):
    def check(self, target, source):
        return run_script("uri_freshness.py", target, source).returncode

    def test_exit_codes(self):
        old = self.write("old", mtime=1000)
        new = self.write("new", mtime=2000)
        missing = self.dir / "missing"
        self.assertEqual(self.check(new, old), 0)
        self.assertEqual(self.check(old, old), 0)
        self.assertEqual(self.check(old, new), 3)
        self.assertEqual(self.check(missing, old), 3)
        self.assertEqual(self.check(old, missing), 2)

    def test_s3_last_modified_is_compared_with_local_mtime(self):
        local = self.write("local", mtime=1000)
        base = datetime.fromtimestamp(1000, tz=timezone.utc)
        client = mock.Mock()
        with mock.patch.object(uri_freshness, "get_s3_client", return_value=client):
            client.head_object.return_value = {"LastModified": base - timedelta(hours=1)}
            self.assertTrue(uri_freshness.is_fresh(str(local), "s3://bucket/a/b"))
            client.head_object.return_value = {"LastModified": base + timedelta(hours=1)}
            self.assertFalse(uri_freshness.is_fresh(str(local), "s3://bucket/a/b"))
        client.head_object.assert_called_with(Bucket="bucket", Key="a/b")


class StratifiedSampleTest(TempDirTestCase):
    def sample(self, *extra):
        return run_script(
            "stratified_sample.py",
            "--input", self.dir / "a.eligible.tsv",
            "--sample-size", 10,
            "--output", self.dir / "sample.tsv",
            "--manifest-output", self.dir / "manifest.json",
            "--run-id", "test",
            "--language", "fr",
            *extra,
        )

    def test_rejects_eligible_texts_older_than_vocab(self):
        self.write("a.eligible.tsv", ROW, mtime=1000)
        vocab = self.write("vocab.tsv", mtime=2000)
        result = self.sample("--vocab", vocab)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((self.dir / "sample.tsv").exists())

    def test_accepts_eligible_texts_newer_than_vocab(self):
        self.write("a.eligible.tsv", ROW, mtime=2000)
        vocab = self.write("vocab.tsv", mtime=1000)
        result = self.sample("--vocab", vocab)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dir / "sample.tsv").read_text(encoding="utf-8"), ROW)


class TopicAssignmentTest(TempDirTestCase):
    def test_missing_input_exits_nonzero(self):
        result = run_script("mallet2topic_assignment_jsonl.py", self.dir / "missing")
        self.assertEqual(result.returncode, 1)

    def test_valid_input_exits_zero(self):
        doctopics = self.write("doctopics", "0\tGDL-1900-01-01-a-i0001\t0.9\t0.1\n")
        result = run_script("mallet2topic_assignment_jsonl.py", doctopics)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("GDL-1900-01-01-a-i0001", result.stdout)


class CopyUriTest(TempDirTestCase):
    """Treat paths containing /s3/ as S3 so that the overwrite guard applies."""

    def setUp(self):
        super().setUp()
        (self.dir / "s3").mkdir()
        exists = lambda path: Path(path).exists()  # noqa: E731
        is_s3 = lambda path: "/s3/" in str(path)  # noqa: E731
        for target, replacement in [
            ("copy_uri.is_s3_uri", is_s3),
            ("copy_uri.s3_uri_exists", exists),
            ("s3_overwrite.is_s3_uri", is_s3),
            ("s3_overwrite.s3_uri_exists", exists),
        ]:
            patcher = mock.patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def copy(self, *args):
        with mock.patch.object(sys, "argv", ["copy_uri.py", *map(str, args)]):
            return copy_uri.main()

    def test_identical_is_skipped_and_missing_is_copied(self):
        a, b = self.write("a", "same"), self.write("b", "new")
        same = self.write("s3/a", "same", mtime=1234)
        self.copy("--skip-identical", a, same, b, self.dir / "s3/b")
        self.assertEqual(same.stat().st_mtime, 1234)
        self.assertEqual((self.dir / "s3/b").read_text(), "new")

    def test_different_destination_is_refused_before_any_copy(self):
        a, b = self.write("a", "one"), self.write("b", "two")
        changed = self.write("s3/b", "old")
        with self.assertRaises(FileExistsError):
            self.copy("--skip-identical", a, self.dir / "s3/a", b, changed)
        self.assertFalse((self.dir / "s3/a").exists())
        self.assertEqual(changed.read_text(), "old")

    def test_force_replaces_different_destination(self):
        a, changed = self.write("a", "one"), self.write("s3/a", "old")
        self.copy("--skip-identical", "--force-s3-overwrite", "TRUE", a, changed)
        self.assertEqual(changed.read_text(), "one")

    def test_compressed_copy_is_byte_identical_and_suffix_change_decompresses(self):
        src = self.dir / "a.tsv.bz2"
        src.write_bytes(bz2.compress(b"text", 1))
        self.copy(src, self.dir / "b.tsv.bz2", src, self.dir / "b.tsv")
        self.assertEqual((self.dir / "b.tsv.bz2").read_bytes(), src.read_bytes())
        self.assertEqual((self.dir / "b.tsv").read_bytes(), b"text")


class TopicVocabTest(TempDirTestCase):
    def build(self, exclude):
        freqs = self.write("freqs.json", '{"freqs": {"alpha": 5, "beta": 6}}')
        return run_script(
            "topic_vocab.py",
            "--lemmafreq", freqs,
            "--language", "fr",
            "--min-frequency", 1,
            "--max-frequency", 10,
            "--exclude-vocab", exclude,
            "--output", self.dir / "vocab.tsv",
            "--metadata-output", self.dir / "vocab.json",
            "--run-id", "test",
        )

    def test_missing_exclusion_file_fails(self):
        result = self.build(self.dir / "missing.txt")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("word list not found", result.stderr)
        self.assertFalse((self.dir / "vocab.tsv").exists())

    def test_existing_exclusion_files_are_applied(self):
        self.assertEqual(self.build(self.write("empty.txt", "")).returncode, 0)
        self.assertEqual(self.build(self.write("ex.txt", "beta\n")).returncode, 0)
        self.assertEqual((self.dir / "vocab.tsv").read_text(), "alpha\t5\n")


class EligiblePrefixTest(unittest.TestCase):
    def test_newspaper_prefix_ends_with_slash(self):
        makefile = REPO / "cookbook-repo-addons" / "topic_training.mk"
        prefixes = re.findall(
            r"--s3-prefix (\S*\$\(NEWSPAPER\)\S*)", makefile.read_text(encoding="utf-8")
        )
        self.assertEqual(len(prefixes), 1)
        self.assertTrue(prefixes[0].endswith("$(NEWSPAPER)/"))


if __name__ == "__main__":
    unittest.main()
