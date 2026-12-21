"""Smoke checks of public release commands with disposable local fixture files."""
import hashlib
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class Entrypoints(unittest.TestCase):
    @unittest.skipUnless(shutil.which("make") and shutil.which("bash"), "make and bash are required")
    def test_make_full_reaches_full_checker(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root/"tools").mkdir()
            shutil.copyfile(ROOT/"Makefile", root/"Makefile")
            (root/"tools/verify-all.sh").write_text('printf "full:%s" "$#" > ok.log\n')
            p = subprocess.run(["make", "full"], cwd=root, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual((root/"ok.log").read_text(), "full:0")

    @unittest.skipUnless(all(shutil.which(s) for s in ("bash","tar","sha256sum")), "archive tools required")
    def test_source_archive_only_includes_manifest_and_checks_inputs(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            base = root/"project"; tools = base/"tools"; out = root/"out"
            tools.mkdir(parents=True); out.mkdir()
            script = tools/"export-for-submission.sh"
            shutil.copyfile(ROOT/"tools"/script.name, script)
            public = base/"public.txt"; public.write_text("a public fixture\n")
            (base/"private.tmp").write_text("excluded fixture")
            (base/"MANIFEST.sha256").write_text(hashlib.sha256(public.read_bytes()).hexdigest()+"  public.txt\n")
            cli = ["bash", str(script), "--out", str(out)]
            p = subprocess.run(cli, cwd=root, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            archive, = out.glob("ict-public-source-*.tar.gz")
            with tarfile.open(archive, "r:gz") as tar:
                self.assertEqual(set(tar.getnames()), {"project/MANIFEST.sha256","project/public.txt"})
            self.assertIn("源码归档", p.stdout)
            public.write_text("different fixture")
            p = subprocess.run(cli, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("MANIFEST 校验失败", p.stderr)
            self.assertEqual(list(out.glob("*.tar.gz")), [archive])
