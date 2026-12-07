#!/usr/bin/env python3
"""Tests for ensure_agent.py. Run: python3 -I test_ensure_agent.py"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.realpath(__file__)), "ensure_agent.py")
SOURCE = os.path.join(os.path.dirname(os.path.realpath(__file__)), os.pardir, "agent.md")
PIN = "claude-fable-5-2"


def run(dest, extra=()):
    proc = subprocess.run(
        [sys.executable, "-I", SCRIPT, dest, *extra],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")


class EnsureAgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ensure-agent-")
        self.addCleanup(shutil.rmtree, self.tmp)
        with open(SOURCE, encoding="utf-8") as fh:
            self.source = fh.read()

    def test_source_pins_fable_52(self):
        self.assertIn("\nmodel: " + PIN + "\n", self.source)
        self.assertIn("\nname: fablequery\n", self.source)

    def test_writes_primary_when_missing(self):
        code, out, err = run(self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual(out, "fablequery\n")
        self.assertIn("[ensure_agent] wrote ", err)
        path = os.path.join(self.tmp, "fablequery.md")
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), self.source)

    def test_leaves_pinned_file_in_place(self):
        path = os.path.join(self.tmp, "fablequery.md")
        marked = self.source.replace(
            "Follow the task.", "Follow the task. marker", 1
        )
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(marked)
        code, out, err = run(self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual(out, "fablequery\n")
        self.assertIn("left in place", err)
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), marked)

    def test_quoted_model_counts_as_pinned(self):
        path = os.path.join(self.tmp, "fablequery.md")
        text = self.source.replace("model: " + PIN, 'model: "' + PIN + '"', 1)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        code, out, err = run(self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual(out, "fablequery\n")
        self.assertIn("left in place", err)
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), text)

    def test_prints_custom_name_when_pinned(self):
        path = os.path.join(self.tmp, "fablequery.md")
        text = self.source.replace("name: fablequery", "name: custom-reviewer", 1)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        code, out, err = run(self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual(out, "custom-reviewer\n")
        self.assertIn("left in place", err)

    def test_different_model_writes_fallback_and_keeps_primary(self):
        primary = os.path.join(self.tmp, "fablequery.md")
        other = self.source.replace("model: " + PIN, "model: opus", 1)
        with open(primary, "w", encoding="utf-8") as fh:
            fh.write(other)
        code, out, err = run(self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual(out, "fablequery-52\n")
        self.assertIn("not overwriting", err)
        with open(primary, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), other)
        fallback = os.path.join(self.tmp, "fablequery-52.md")
        with open(fallback, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("\nname: fablequery-52\n", text)
        self.assertIn("\nmodel: " + PIN + "\n", text)
        self.assertNotIn("\nname: fablequery\n", text)

    def test_pinned_fallback_is_not_rewritten(self):
        primary = os.path.join(self.tmp, "fablequery.md")
        with open(primary, "w", encoding="utf-8") as fh:
            fh.write(self.source.replace("model: " + PIN, "model: opus", 1))
        fallback = os.path.join(self.tmp, "fablequery-52.md")
        marked = self.source.replace("name: fablequery", "name: fablequery-52", 1)
        marked = marked.replace("Follow the task.", "Follow the task. keep", 1)
        with open(fallback, "w", encoding="utf-8") as fh:
            fh.write(marked)
        code, out, err = run(self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual(out, "fablequery-52\n")
        self.assertIn("left in place", err)
        with open(fallback, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), marked)

    def test_refuses_to_overwrite_unpinned_fallback(self):
        primary = os.path.join(self.tmp, "fablequery.md")
        with open(primary, "w", encoding="utf-8") as fh:
            fh.write(self.source.replace("model: " + PIN, "model: opus", 1))
        fallback = os.path.join(self.tmp, "fablequery-52.md")
        other = self.source.replace("model: " + PIN, "model: sonnet", 1)
        with open(fallback, "w", encoding="utf-8") as fh:
            fh.write(other)
        code, out, err = run(self.tmp)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("refusing to overwrite", err)
        with open(fallback, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), other)
        with open(primary, encoding="utf-8") as fh:
            self.assertIn("model: opus\n", fh.read())

    def test_extra_args_exit_2(self):
        code, out, err = run(self.tmp, ("nope",))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("usage:", err)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "fablequery.md")))

    def test_missing_source_exits_1(self):
        isolated = os.path.join(self.tmp, "iso")
        os.makedirs(os.path.join(isolated, "scripts"))
        shutil.copy(SCRIPT, os.path.join(isolated, "scripts", "ensure_agent.py"))
        proc = subprocess.run(
            [sys.executable, "-I", os.path.join(isolated, "scripts", "ensure_agent.py"), self.tmp],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(b"missing source", proc.stderr)


if __name__ == "__main__":
    unittest.main()
