"""Tests for scripts/tenken.py. Run from the repository root: python3 -m unittest discover -s tests -v

Each test builds a throwaway git repository in a temporary directory and runs the
script as a user would. The page's own JavaScript (assets/template.html) is not
covered; these tests stop at the data the script embeds in the page.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "tenken.py"
TEMPLATE = (ROOT / "assets" / "template.html").read_text(encoding="utf-8")


def isolated_env(home):
    """An environment that ignores the caller's git setup.

    GIT_* variables (GIT_DIR, GIT_INDEX_FILE from a hook, ...) would point git at
    another repository. The user's global and system config (commit signing, hooks,
    default branch, object format, ...) would change how the throwaway repositories
    behave. HOME covers git versions older than GIT_CONFIG_GLOBAL (2.32).
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        HOME=str(home), XDG_CONFIG_HOME=str(home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.com",
        BROWSER="true",  # never open a browser
    )
    return env


class Repo:
    def __init__(self, path, env):
        self.path = Path(path)
        self.env = env

    def git(self, *args, cwd=None):
        r = subprocess.run(["git", *args], cwd=cwd or self.path, capture_output=True, text=True, env=self.env)
        if r.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed:\n{r.stderr}")
        return r.stdout

    def write(self, name, text):
        p = self.path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def add_index_entry(self, mode, content, path):
        """Stage an entry without touching the file system (symlinks, gitlinks, odd names)."""
        if mode == "160000":
            oid = content
        else:
            r = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.path, input=content.encode(), capture_output=True, env=self.env, check=True)
            oid = r.stdout.decode().strip()
        self.git("update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}")

    def object_id(self, digit):
        """A fake object ID of the repository's hash length (SHA-1 or SHA-256)."""
        return digit * len(self.git("rev-parse", "HEAD").strip())

    def tenken(self, *args, cwd=None):
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd or self.path, capture_output=True, text=True, encoding="utf-8", env=self.env)

    def tenken_ok(self, *args, cwd=None):
        r = self.tenken(*args, cwd=cwd)
        if r.returncode != 0:
            raise AssertionError(f"tenken {' '.join(args)} failed:\n{r.stderr}")
        return r.stdout

    def work(self, name):
        return self.path / ".git" / "tenken" / name

    def hunks_txt(self, name):
        return (self.work(name) / "hunks.txt").read_text(encoding="utf-8")

    def ids(self, name):
        return [l.split(" ")[1] for l in self.hunks_txt(name).splitlines() if l.startswith("### ")]

    def page_data(self, name):
        html = (self.work(name) / "tenken.html").read_text(encoding="utf-8")
        before, after = TEMPLATE.split("/*__DATA__*/null")
        return json.loads(html[len(before):len(html) - len(after)])


class TenkenTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "home").mkdir()
        self.env = isolated_env(self.tmp / "home")

    def new_repo(self, name="r"):
        r = Repo(self.tmp / name, self.env)
        r.path.mkdir()
        # Neither `init -b` nor `git switch` is used: they need git 2.28 and 2.23, and the script supports older git.
        r.git("init", "-q")
        r.git("symbolic-ref", "HEAD", "refs/heads/main")
        return r

    def two_commits(self, before, after):
        """A repo whose last commit applies `after` (a callable) on top of `before`."""
        r = self.new_repo()
        before(r)
        r.commit("base")
        after(r)
        r.commit("change")
        r.tenken_ok("hunks", "--base", "HEAD~1", "--head", "HEAD")
        return r

    def write_checklist(self, r, name, checks):
        (r.work(name) / "checklist.json").write_text(json.dumps({"checklist": checks}), encoding="utf-8")

    def check(self, cid, hunks, question=None):
        return {"id": cid, "short": cid, "check": question or f"question {cid}?", "hunks": hunks}


class ExtractsEveryChange(TenkenTestCase):
    def test_rename_shows_as_a_file_change(self):
        def after(r):
            r.git("mv", "a.txt", "b.txt")
        r = self.two_commits(lambda r: r.write("a.txt", "one\ntwo\nthree\n"), after)
        self.assertIn("renamed: a.txt → b.txt", r.hunks_txt("main"))

    def test_mode_change_shows_as_a_file_change(self):
        r = self.new_repo()
        r.write("run.sh", "echo\n")
        r.commit("base")
        # Set the mode in the index only: commit() would stage the file system's mode back.
        r.git("update-index", "--chmod=+x", "run.sh")
        r.git("commit", "-q", "-m", "change")
        r.tenken_ok("hunks", "--base", "HEAD~1", "--head", "HEAD")
        self.assertIn("mode changed: 100644 → 100755", r.hunks_txt("main"))

    def test_binary_change_shows_as_a_file_change(self):
        r = self.two_commits(lambda r: (r.path / "b.bin").write_bytes(b"\0\1"), lambda r: (r.path / "b.bin").write_bytes(b"\0\2"))
        self.assertIn("binary file changed", r.hunks_txt("main"))

    def test_file_to_symlink_shows_type_change_and_both_hunks(self):
        def after(r):
            r.git("rm", "-q", "--cached", "link")
            (r.path / "link").unlink()
            r.add_index_entry("120000", "target", "link")
        r = self.new_repo()
        r.write("link", "hello\n")
        r.commit("base")
        after(r)
        r.git("commit", "-q", "-m", "change")
        r.tenken_ok("hunks", "--base", "HEAD~1", "--head", "HEAD")
        text = r.hunks_txt("main")
        self.assertIn("type changed: 100644 → 120000", text)
        self.assertIn("-hello", text)
        self.assertIn("+target", text)

    def test_text_file_marked_binary_by_attributes_still_shows_its_lines(self):
        def after(r):
            r.write("a.txt", "two\n")
            (r.path / ".git" / "info").mkdir(exist_ok=True)
            (r.path / ".git" / "info" / "attributes").write_text("a.txt -diff\n", encoding="utf-8")
        r = self.two_commits(lambda r: r.write("a.txt", "one\n"), after)
        self.assertIn("+two", r.hunks_txt("main"))

    def _submodule_bump(self, ignore_in_gitmodules):
        r = self.new_repo()
        if ignore_in_gitmodules:
            r.write(".gitmodules", '[submodule "lib"]\n\tpath = lib\n\turl = ./lib\n\tignore = all\n')
            r.git("add", ".gitmodules")
        r.write("keep.txt", "x\n")
        r.git("add", "keep.txt")
        r.git("commit", "-q", "-m", "init")
        r.add_index_entry("160000", r.object_id("1"), "lib")
        r.git("commit", "-q", "-m", "base")
        r.add_index_entry("160000", r.object_id("2"), "lib")
        r.git("commit", "-q", "-m", "bump")
        return r

    def test_submodule_change_shows_despite_gitmodules_ignore(self):
        r = self._submodule_bump(ignore_in_gitmodules=True)
        r.tenken_ok("hunks", "--base", "HEAD~1", "--head", "HEAD")
        self.assertIn("+Subproject commit " + r.object_id("2"), r.hunks_txt("main"))

    def test_submodule_change_shows_despite_ignore_config(self):
        r = self._submodule_bump(ignore_in_gitmodules=False)
        r.git("config", "diff.ignoreSubmodules", "all")
        r.tenken_ok("hunks", "--base", "HEAD~1", "--head", "HEAD")
        self.assertIn("+Subproject commit " + r.object_id("2"), r.hunks_txt("main"))

    def test_non_utf8_path_shows(self):
        r = self.new_repo()
        r.write("keep.txt", "x\n")
        r.commit("base")
        r.add_index_entry("100644", "a\n", os.fsdecode(b"\xff\xfename.txt"))
        r.git("commit", "-q", "-m", "change")
        r.tenken_ok("hunks", "--base", "HEAD~1", "--head", "HEAD")
        self.assertIn("��name.txt", r.hunks_txt("main"))

    def test_newline_in_path_keeps_the_header_on_one_line(self):
        r = self.new_repo()
        r.write("keep.txt", "x\n")
        r.commit("base")
        r.add_index_entry("100644", "a\n", "new\nline.txt")
        r.git("commit", "-q", "-m", "change")
        r.tenken_ok("hunks", "--base", "HEAD~1", "--head", "HEAD")
        headers = [l for l in r.hunks_txt("main").splitlines() if l.startswith("### ")]
        self.assertEqual(len(headers), 1)
        self.assertIn("new\\nline.txt", headers[0])

    def test_nearby_changes_stay_separate_hunks_whatever_the_config(self):
        def after(r):
            r.write("a.txt", "".join(f"X{i}\n" if i in (5, 8) else f"n{i}\n" for i in range(1, 21)))
            r.git("config", "diff.interHunkContext", "5")
        r = self.two_commits(lambda r: r.write("a.txt", "".join(f"n{i}\n" for i in range(1, 21))), after)
        self.assertEqual(len(r.ids("main")), 2)


class HunkIds(TenkenTestCase):
    def test_same_change_gives_the_same_id(self):
        r = self.two_commits(lambda r: r.write("a.txt", "one\n"), lambda r: r.write("a.txt", "two\n"))
        # Pinned: if this changes, every tick users have made is lost.
        self.assertEqual(r.ids("main"), ["9e06590a"])

    def test_rebase_onto_lines_added_above_keeps_the_id(self):
        r = self.new_repo()
        r.write("a.txt", "".join(f"line{i}\n" for i in range(1, 21)))
        r.commit("base")
        r.git("checkout", "-q", "-b", "topic")
        r.write("a.txt", r.path.joinpath("a.txt").read_text().replace("line15\n", "changed\n"))
        r.commit("change")
        r.tenken_ok("hunks", "--base", "main")
        before = r.ids("topic")
        r.git("checkout", "-q", "main")
        r.write("a.txt", "new1\nnew2\n" + r.path.joinpath("a.txt").read_text())
        r.commit("lines above")
        r.git("checkout", "-q", "topic")
        r.git("rebase", "-q", "main")
        r.tenken_ok("hunks", "--base", "main")
        self.assertEqual(r.ids("topic"), before)


    def test_replacing_a_binary_file_again_changes_its_id(self):
        r = self.new_repo()
        for content in (b"\0\1", b"\0\2", b"\0\3"):
            (r.path / "b.bin").write_bytes(content)
            r.commit("bin")
        r.tenken_ok("hunks", "--base", "HEAD~2", "--head", "HEAD~1")
        first = r.ids("HEAD-1")
        r.tenken_ok("hunks", "--base", "HEAD~2", "--head", "HEAD")
        self.assertNotEqual(r.ids("main"), first)

    def test_identical_changes_in_one_file_get_different_ids(self):
        before = "old\n" + "".join(f"pad{i}\n" for i in range(10)) + "old\n"
        r = self.two_commits(lambda r: r.write("a.txt", before), lambda r: r.write("a.txt", before.replace("old", "new")))
        ids = r.ids("main")
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])


class Context(TenkenTestCase):
    def test_context_stops_short_of_a_neighbouring_hunk(self):
        r = self.two_commits(lambda r: r.write("a.txt", "a\nb\nc\nd\ne\nf\ng\n"), lambda r: r.write("a.txt", "a\nB\nc\ne\nf\ng\n"))
        self.write_checklist(r, "main", [self.check("c1", r.ids("main"))])
        r.tenken_ok("render", "main")
        context = [[row["t"] for row in h["rows"] if row["kind"] == "ctx"] for h in r.page_data("main")["hunks"]]
        # b -> B, then the deletion of d, one line apart: neither shows the other's lines as context.
        self.assertEqual(context, [["a", "c"], ["c", "e", "f", "g"]])


class NumstatCheck(TenkenTestCase):
    def test_a_dropped_line_stops_the_script(self):
        r = self.two_commits(lambda r: r.write("a.txt", "one\n"), lambda r: r.write("a.txt", "two\n"))
        spec = importlib.util.spec_from_file_location("tenken", SCRIPT)
        tenken = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tenken)
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch("sys.stderr") as err:
            base, head = r.git("rev-parse", "HEAD~1").strip(), r.git("rev-parse", "HEAD").strip()
            hunks = tenken.collect(str(r.path), base, head, [])
            hunks[0]["lines"] = [l for l in hunks[0]["lines"] if not l.startswith("+")]
            with self.assertRaises(SystemExit):
                tenken.verify_against_numstat(str(r.path), base, head, [], hunks)
        self.assertIn("line counts differ", "".join(c.args[0] for c in err.write.call_args_list))


class Checklist(TenkenTestCase):
    def setUp(self):
        super().setUp()
        self.r = self.two_commits(lambda r: r.write("a.txt", "one\n"), lambda r: r.write("a.txt", "two\n"))
        self.id = self.r.ids("main")[0]

    def render_with(self, raw):
        (self.r.work("main") / "checklist.json").write_text(raw, encoding="utf-8")
        return self.r.tenken("render", "main")

    def test_check_without_id_stops(self):
        res = self.render_with(json.dumps({"checklist": [{"short": "s", "check": "q?", "hunks": [self.id]}]}))
        self.assertEqual(res.returncode, 1)
        self.assertIn("check without a string id", res.stderr)

    def test_two_checks_with_the_same_question_stop(self):
        res = self.render_with(json.dumps({"checklist": [self.check("c1", [self.id], "q?"), self.check("c2", [], "q?")]}))
        self.assertEqual(res.returncode, 1)
        self.assertIn("two checks ask the same question", res.stderr)

    def test_reserved_none_as_id_or_question_stops(self):
        res = self.render_with(json.dumps({"checklist": [self.check("__none__", [self.id]), self.check("c2", [], "__none__")]}))
        self.assertEqual(res.returncode, 1)
        self.assertIn("reserved check id", res.stderr)
        self.assertIn("reserved question text", res.stderr)

    def test_nan_stops(self):
        res = self.render_with('{"checklist": [{"id": "c1", "short": "s", "check": "q?", "hunks": [], "x": NaN}]}')
        self.assertEqual(res.returncode, 1)
        self.assertIn("not a JSON value: NaN", res.stderr)

    def test_unknown_hunk_id_is_reported_without_stopping(self):
        res = self.render_with(json.dumps({"checklist": [self.check("c1", [self.id, "deadbeef"])]}))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("hunk IDs not in the diff (removed by a fix, or mistyped): 1", res.stdout)


class EverydayFlow(TenkenTestCase):
    def clone_with_topic(self):
        up = self.new_repo("upstream")
        up.write("src/a.txt", "a\n")
        up.write("test/t.txt", "t\n")
        up.commit("init")
        up.git("clone", "-q", str(up.path), str(self.tmp / "work"))
        w = Repo(self.tmp / "work", self.env)
        w.git("checkout", "-q", "-b", "topic")
        w.write("src/a.txt", "a\nb\n")
        w.write("test/t.txt", "t\nu\n")
        w.commit("change")
        return w

    def test_no_arguments_compare_the_branch_with_origin_head(self):
        w = self.clone_with_topic()
        w.tenken_ok("hunks")
        rng = json.loads((w.work("topic") / "range.json").read_text(encoding="utf-8"))
        self.assertEqual((rng["base"], rng["head"]), ("origin/HEAD", "topic"))

    def test_changes_on_the_base_after_the_fork_are_left_out(self):
        r = self.new_repo()
        r.write("a.txt", "a\n")
        r.commit("base")
        r.git("checkout", "-q", "-b", "topic")
        r.write("a.txt", "a\nmine\n")
        r.commit("mine")
        r.git("checkout", "-q", "main")
        r.write("other.txt", "theirs\n")
        r.commit("theirs")
        r.git("checkout", "-q", "topic")
        r.tenken_ok("hunks", "--base", "main")
        text = r.hunks_txt("topic")
        self.assertIn("+mine", text)
        self.assertNotIn("other.txt", text)

    def test_head_given_as_head_is_saved_as_the_branch(self):
        w = self.clone_with_topic()
        w.tenken_ok("hunks", "--head", "HEAD")
        rng = json.loads((w.work("topic") / "range.json").read_text(encoding="utf-8"))
        self.assertEqual(rng["head"], "topic")

    def test_uncommitted_changes_print_a_note(self):
        w = self.clone_with_topic()
        w.write("src/a.txt", "a\nb\nlocal\n")
        self.assertIn("uncommitted changes", w.tenken_ok("hunks"))

    def test_missing_origin_head_asks_for_base(self):
        w = self.clone_with_topic()
        w.git("remote", "set-head", "origin", "-d")
        res = w.tenken("hunks")
        self.assertEqual(res.returncode, 1)
        self.assertIn("Pass --base", res.stderr)

    def test_pathspec_from_a_subdirectory_is_relative_to_the_root(self):
        w = self.clone_with_topic()
        out = w.tenken_ok("hunks", "--", "src/", cwd=w.path / "src")
        self.assertIn("hunks: 1", out)
        self.assertIn("src/a.txt", w.hunks_txt("topic"))

    def test_render_after_a_fix_commit_shows_the_new_head(self):
        w = self.clone_with_topic()
        w.tenken_ok("hunks", "--", "src/")
        old = w.ids("topic")[0]
        self.write_checklist(w, "topic", [self.check("c1", [old])])
        w.write("src/a.txt", "a\nc\n")
        w.commit("fix")
        out = w.tenken_ok("render")
        self.assertIn("not in checklist: 1", out)
        self.assertNotIn(old, w.ids("topic"))  # hunks.txt was rewritten for the new head

    def test_similar_branch_names_get_separate_directories(self):
        r = self.new_repo()
        r.write("a.txt", "a\n")
        r.commit("base")
        for branch in ("feature/foo", "feature-foo"):
            r.git("checkout", "-q", "-b", branch, "main")
            r.write(f"{branch.replace('/', '_')}.txt", "x\n")
            r.commit(branch)
            r.tenken_ok("hunks", "--base", "main")
        self.assertTrue((r.work("feature/foo") / "range.json").exists())
        self.assertTrue((r.work("feature-foo") / "range.json").exists())

    def test_render_with_a_climbing_name_is_cut_to_stay_inside(self):
        r = self.new_repo()
        r.write("a.txt", "a\n")
        r.commit("base")
        res = r.tenken("render", "../../escape")
        self.assertEqual(res.returncode, 1)
        self.assertIn("no range for escape", res.stderr)

    def test_broken_range_file_stops_with_a_message(self):
        r = self.two_commits(lambda r: r.write("a.txt", "one\n"), lambda r: r.write("a.txt", "two\n"))
        (r.work("main") / "range.json").write_text("{broken", encoding="utf-8")
        res = r.tenken("render", "main")
        self.assertEqual(res.returncode, 1)
        self.assertIn("cannot read range.json", res.stderr)
        self.assertNotIn("Traceback", res.stderr)


class TicksSurvive(TenkenTestCase):
    def test_adding_a_check_keeps_the_keys_of_existing_checks(self):
        r = self.new_repo()
        r.write("a.txt", "one\n")
        r.write("b.txt", "one\n")
        r.commit("base")
        r.write("a.txt", "two\n")
        r.write("b.txt", "two\n")
        r.commit("change")
        r.tenken_ok("hunks", "--base", "HEAD~1", "--head", "HEAD")
        a, b = r.ids("main")
        # Ticks are keyed by (question text, hunk ID), so these must not change.
        self.write_checklist(r, "main", [self.check("c1", [a])])
        r.tenken_ok("render", "main")
        first = r.page_data("main")["checklist"][0]
        self.write_checklist(r, "main", [self.check("c0", [b], "a new question?"), self.check("c1", [a])])
        r.tenken_ok("render", "main")
        again = [c for c in r.page_data("main")["checklist"] if c["id"] == "c1"][0]
        self.assertEqual((again["check"], again["hunks"]), (first["check"], first["hunks"]))


if __name__ == "__main__":
    unittest.main()
