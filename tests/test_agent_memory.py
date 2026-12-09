import atexit
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(tempfile.mkdtemp(prefix="agent-memory-test-"))
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)
os.environ["AGENT_MEMORY_CONFIG_DIR"] = str(ROOT / "config")
os.environ["CLAUDE_CONFIG_DIR"] = str(ROOT / "claude")
os.environ["CODEX_HOME"] = str(ROOT / "codex")
os.environ["CURSOR_CONFIG_DIR"] = str(ROOT / "cursor")
DATA = ROOT / "data"
os.environ["AGENT_MEMORY_DATA"] = str(DATA)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agent_memory import capture, cli, frontmatter, hooks, install, select, store  # noqa: E402
from agent_memory.context import normalize_remote  # noqa: E402
from agent_memory.util import GIT_LOCAL_ENV, HOME  # noqa: E402

for name in GIT_LOCAL_ENV:  # run inside a git hook or `git rebase --exec`, the tests' own git calls must not
    os.environ.pop(name, None)  # reach the repository that git is working on


def run_hook(event, tool, payload):
    out = io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), mock.patch("sys.stdout", out):
        hooks.main(event, tool)
    return out.getvalue()


def cursor_payload(chat, event, roots, **more):
    """What Cursor sends a hook on stdin: the chat under two names, its workspace folders, and no `cwd`."""
    return {
        "conversation_id": chat,
        "generation_id": "",
        "model": "some-model-high",
        "model_id": "some-model",
        "session_id": chat,
        "hook_event_name": event,
        "cursor_version": "3.32.10",
        "workspace_roots": roots,
        "user_email": "someone@example.com",
        "transcript_path": None,
        **more,
    }


def cursor_context(out):
    return json.loads(out)["additional_context"] if out else ""


def make_repo(path, remote=None):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return os.path.realpath(path)


class FrontmatterTest(unittest.TestCase):
    def test_round_trip(self):
        meta = {
            "id": "20261014-x-abcd",
            "name": "x",
            "type": "feedback",
            "scope": "global",
            "description": "中文描述: with a colon #and hash",
            "supersedes": ["a", "b"],
            "source": {"tool": "codex", "cwd": "/Users/a b/c", "session_name": "🌟261014"},
        }
        text = frontmatter.join(meta, "Body line\n\n**Why:** because")
        back, body = frontmatter.split(text)
        self.assertEqual(back, meta)
        self.assertTrue(body.startswith("Body line"))

    def test_lenient_model_output(self):
        text = (
            "---\nname: foo\ntype: User\nscope: GLOBAL\nmetadata:\n  type: feedback\n"
            "supersedes:\n  - old-1\n  - old-2\n---\nThe fact.\n"
        )
        meta, body = frontmatter.split(text)
        m = store.normalize(meta, body, "fallback")
        self.assertEqual((m["type"], m["scope"]), ("user", "global"))
        self.assertEqual(m["supersedes"], ["old-1", "old-2"])
        self.assertEqual(m["description"], "The fact.")

    def test_no_frontmatter(self):
        meta, body = frontmatter.split("just text")
        self.assertEqual(meta, {})
        self.assertEqual(body, "just text")


class RemoteTest(unittest.TestCase):
    def test_forms(self):
        for url in [
            "git@github.com:Ki-Seki/gallery.git",
            "https://github.com/Ki-Seki/gallery",
            "https://user:tok@github.com/Ki-Seki/gallery.git",
            "ssh://git@github.com:22/Ki-Seki/gallery.git",
        ]:
            self.assertEqual(normalize_remote(url), "github.com/ki-seki/gallery", url)


class ScoreTest(unittest.TestCase):
    def test_location(self):
        shared = str(HOME / "repos" / "shared")
        child = shared + "/proj"
        ctx = {"cwd": shared, "host": "h"}
        self.assertEqual(select.location_score({"cwd": shared}, ctx), 100)
        self.assertEqual(select.location_score({"cwd": child}, ctx), 60)
        self.assertEqual(select.location_score({"cwd": shared}, {"cwd": child, "host": "h"}), 70)
        self.assertEqual(select.location_score({"cwd": str(HOME / "repos" / "other")}, ctx), 0)
        # ~/repos is too broad to pull in everything below it
        self.assertEqual(select.location_score({"cwd": child}, {"cwd": str(HOME / "repos")}), 0)
        remote = {"cwd": "/elsewhere", "git_remote": "github.com/a/b"}
        self.assertEqual(select.location_score(remote, {"cwd": "/x/y/z/w", "git_remote": "github.com/a/b"}), 80)

    def test_budget(self):
        mems = [
            {
                "id": f"m{i}",
                "name": "",
                "type": "feedback",
                "scope": "global" if i % 2 else "here",
                "description": "x" * 140,
                "created": "",
                "updated": "",
                "supersedes": [],
                "source": {"cwd": "/a/b/c/d"},
                "rel": f"2026/10/m{i}.md",
            }
            for i in range(400)
        ]
        text = select.render(
            mems, {"cwd": "/a/b/c/d", "host": "h"}, {"memories": "/m", "staging": "/s", "mem": "/bin/mem"}
        )
        self.assertLess(len(text), 10000)
        self.assertIn("more: `mem list --global`", text)
        self.assertIn("more: `mem list --here`", text)


class EndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install.init_data(DATA)
        cls.proj = make_repo(ROOT / "work" / "a" / "proj", "git@github.com:Ki-Seki/proj.git")
        cls.other = make_repo(ROOT / "work" / "a" / "other")

    def test_capture_and_scope(self):
        payload = {"session_id": "s1", "cwd": self.proj, "transcript_path": None}
        out = json.loads(run_hook("session-start", "codex", payload))
        ctx_text = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("# Shared memory index", ctx_text)
        sdir = capture.session_dir(DATA, "codex", "s1")
        self.assertIn(str(sdir), ctx_text)

        (sdir / "local-fact.md").write_text(
            "---\nname: local-fact\ntype: project\nscope: here\ndescription: proj uses a frozen manifest\n---\nFact.\n",
            "utf-8",
        )
        (sdir / "pref.md").write_text(
            "---\nname: reply-language\ntype: feedback\nscope: global\ndescription: reply in Chinese\n---\nPref.\n",
            "utf-8",
        )
        run_hook("stop", "codex", payload)

        mems = {m["name"]: m for m in store.load_all(DATA)}
        self.assertEqual(set(mems), {"local-fact", "reply-language"})
        src = mems["local-fact"]["source"]
        self.assertEqual(src["tool"], "codex")
        self.assertEqual(src["session_id"], "s1")
        self.assertEqual(src["git_remote"], "github.com/ki-seki/proj")
        self.assertEqual(src["cwd"], self.proj)
        log = subprocess.run(
            ["git", "-C", str(DATA), "log", "-1", "--format=%B"], capture_output=True, text=True
        ).stdout
        self.assertIn("memory: +2", log)
        self.assertIn("Session-Id: s1", log)

        here = json.loads(run_hook("session-start", "claude-code", {"session_id": "s2", "cwd": self.proj}))
        there = json.loads(run_hook("session-start", "claude-code", {"session_id": "s3", "cwd": self.other}))
        here = here["hookSpecificOutput"]["additionalContext"]
        there = there["hookSpecificOutput"]["additionalContext"]
        self.assertIn("frozen manifest", here)
        self.assertNotIn("frozen manifest", there)
        self.assertIn("reply in Chinese", here)
        self.assertIn("reply in Chinese", there)

        # in-place edit gets an `updated` stamp and its own commit
        path = store.memories_dir(DATA) / mems["local-fact"]["rel"]
        path.write_text(path.read_text("utf-8").replace("Fact.", "Fact, revised."), "utf-8")
        run_hook("stop", "claude-code", {"session_id": "s2", "cwd": self.proj})
        meta, body = store.read(path)
        self.assertIn("updated", meta)
        self.assertIn("revised", body)

        # supersedes retires the replaced memory, pointing at the new one
        sdir2 = capture.session_dir(DATA, "claude-code", "s2")
        (sdir2 / "new.md").write_text(
            f"---\nname: local-fact-v2\ntype: project\nscope: here\n"
            f"supersedes: [{mems['local-fact']['id']}]\ndescription: v2\n---\nNew.\n",
            "utf-8",
        )
        run_hook("session-end", "claude-code", {"session_id": "s2", "cwd": self.proj})
        names = {m["name"] for m in store.load_all(DATA)}
        self.assertIn("local-fact-v2", names)
        self.assertNotIn("local-fact", names)
        old = store.find(DATA, mems["local-fact"]["id"])
        new = store.find(DATA, "local-fact-v2")
        self.assertEqual((old["retired_reason"], old["replaced_by"]), ("superseded", new["id"]))
        self.assertTrue(old["retired"])
        self.assertFalse(sdir2.exists())

    def test_git_started_inside_git_works_on_the_data_repository(self):
        # git sets GIT_DIR and its like for the hooks, aliases and `rebase --exec` commands it runs
        decoy = Path(make_repo(ROOT / "decoy"))
        (decoy / "file.txt").write_text("theirs\n")
        look = ["git", "-C", str(decoy)]
        subprocess.run([*look, "add", "-A"], check=True)
        subprocess.run([*look, "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", "theirs"], check=True)

        def theirs():
            run = lambda *args: subprocess.run([*look, *args], capture_output=True, text=True).stdout  # noqa: E731
            return run("rev-parse", "HEAD"), run("status", "--porcelain"), (decoy / ".git" / "config").read_text()

        before = theirs()
        inside_git = {
            "GIT_DIR": str(decoy / ".git"),
            "GIT_WORK_TREE": str(decoy),
            "GIT_INDEX_FILE": str(decoy / ".git" / "index"),
        }
        payload = {"session_id": "s-git", "cwd": self.proj}
        with mock.patch.dict(os.environ, inside_git):
            text = json.loads(run_hook("session-start", "codex", payload))["hookSpecificOutput"]["additionalContext"]
            self.assertIn("remote=github.com/ki-seki/proj", text)  # the session's folder, not the decoy
            (capture.session_dir(DATA, "codex", "s-git") / "from-a-hook.md").write_text(
                "---\nname: from-a-hook\ntype: project\nscope: here\ndescription: staged inside a git hook\n---\nFact.\n",
                "utf-8",
            )
            run_hook("session-end", "codex", payload)
        self.assertEqual(theirs(), before)  # no commit, no staged file, no config written there
        m = {m["name"]: m for m in store.load_all(DATA)}["from-a-hook"]
        self.assertEqual(m["source"]["git_remote"], "github.com/ki-seki/proj")
        subject = subprocess.run(["git", "-C", str(DATA), "log", "-1", "--format=%s"], capture_output=True, text=True)
        self.assertIn("memory: +1", subject.stdout)

        (DATA / "memories" / m["rel"]).unlink()  # the class shares DATA
        subprocess.run(["git", "-C", str(DATA), "commit", "-qam", "test: drop from-a-hook"], check=True)

    def test_hook_never_raises(self):
        with mock.patch("agent_memory.hooks.session_start", side_effect=RuntimeError("boom")):
            self.assertEqual(run_hook("session-start", "codex", {"session_id": "x"}), "")

    def test_a_later_turn_moves_memories_out_of_a_throwaway_folder(self):
        from agent_memory import workdir

        home = Path(os.path.realpath(ROOT)) / "home-later"
        scratch = home / "Library/Application Support/Claude/scratch-workspaces/w/s/scratch-1"
        scratch.mkdir(parents=True, exist_ok=True)
        proj = make_repo(home / "repos" / "glyph")
        transcript = ROOT / "later.jsonl"

        def call(text):
            return json.dumps({"type": "response_item", "payload": {"type": "function_call", "arguments": text}}) + "\n"

        def source():
            return {m["name"]: m for m in store.load_all(DATA)}["eval-set"]["source"]

        transcript.write_text(call("ssh devbox ls /home/coder/glyph"))  # so far, work on another machine only
        payload = {"session_id": "s-later", "cwd": str(scratch), "transcript_path": str(transcript)}
        with mock.patch.object(workdir, "HOME", home):
            run_hook("session-start", "codex", payload)
            (capture.session_dir(DATA, "codex", "s-later") / "eval-set.md").write_text(
                "---\nname: eval-set\ntype: project\nscope: here\ndescription: the glyph eval set\n---\nFact.\n",
                "utf-8",
            )
            run_hook("stop", "codex", payload)
            self.assertEqual(source()["cwd"], str(scratch))  # no project to point at yet

            with transcript.open("a") as f:
                f.write("".join(call(f"cat {proj}/eval_{i}.py") for i in range(5)))
            run_hook("stop", "codex", payload)  # a later turn worked in the project: the memory moves there
            src = source()
            self.assertEqual((src["cwd"], src["git_root"], src["original_cwd"]), (proj, proj, str(scratch)))
            self.assertEqual((src["tool"], src["session_id"]), ("codex", "s-later"))
            self.assertEqual(list(src)[-1], "transcript")  # in the order the hook writes a source
            status = subprocess.run(
                ["git", "-C", str(DATA), "status", "--porcelain", "--", "memories"], capture_output=True, text=True
            ).stdout
            self.assertEqual(status, "")  # committed with that turn
            run_hook("stop", "codex", payload)
            self.assertEqual(source(), src)  # moved once

        (
            DATA / "memories" / {m["name"]: m for m in store.load_all(DATA)}["eval-set"]["rel"]
        ).unlink()  # the class shares DATA
        subprocess.run(["git", "-C", str(DATA), "commit", "-qam", "test: drop eval-set"], check=True)

    def test_orphans_without_session_info_get_it_from_their_folder(self):
        # an agent wrote into another session's staging folder (from an older index), so it has no .session.json
        sdir = capture.session_dir(DATA, "claude-code", "s-older")
        sdir.mkdir(parents=True)
        (sdir / "found-later.md").write_text(
            "---\nname: found-later\ntype: project\nscope: here\ndescription: written into an old folder\n---\nFact.\n",
            "utf-8",
        )
        transcript = ROOT / "claude" / "projects" / "-work" / "s-older.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(json.dumps({"type": "user", "cwd": self.proj, "sessionId": "s-older"}) + "\n")
        old = time.time() - capture.ORPHAN_AGE - 60
        os.utime(sdir, (old, old))

        self.assertTrue(capture.recover_orphans(DATA))
        m = {m["name"]: m for m in store.load_all(DATA)}["found-later"]
        src = m["source"]
        self.assertEqual((src["tool"], src["session_id"]), ("claude-code", "s-older"))
        self.assertEqual(
            (src["cwd"], src["git_remote"]), (self.proj, "github.com/ki-seki/proj")
        )  # so `here` has a place
        self.assertEqual(src["transcript"], str(transcript))
        subject = subprocess.run(["git", "-C", str(DATA), "log", "-1", "--format=%s"], capture_output=True, text=True)
        self.assertIn("(claude-code", subject.stdout)  # not "(manual)"

        (DATA / "memories" / m["rel"]).unlink()  # the class shares DATA
        subprocess.run(["git", "-C", str(DATA), "commit", "-qam", "test: drop found-later"], check=True)

    def test_a_folder_the_agent_made_again_gets_its_session_at_the_next_turn(self):
        # the session's staging folder was cleaned up after days without a turn; the agent still had its path
        # from the index and wrote a memory there, which made a folder with no .session.json
        sdir = capture.session_dir(DATA, "claude-code", "s-idle")
        sdir.mkdir(parents=True)
        (sdir / "late-note.md").write_text(
            "---\nname: late-note\ntype: project\nscope: here\ndescription: written after a long pause\n---\nFact.\n",
            "utf-8",
        )
        payload = {"session_id": "s-idle", "cwd": self.proj, "transcript_path": str(ROOT / "s-idle.jsonl")}
        run_hook("stop", "claude-code", payload)

        m = {m["name"]: m for m in store.load_all(DATA)}["late-note"]
        src = m["source"]
        self.assertEqual((src["tool"], src["session_id"]), ("claude-code", "s-idle"))
        self.assertEqual((src["cwd"], src["git_remote"]), (self.proj, "github.com/ki-seki/proj"))
        self.assertEqual(src["transcript"], payload["transcript_path"])
        subject = subprocess.run(["git", "-C", str(DATA), "log", "-1", "--format=%s"], capture_output=True, text=True)
        self.assertIn("(claude-code", subject.stdout)  # not "(manual)"

        (DATA / "memories" / m["rel"]).unlink()  # the class shares DATA
        subprocess.run(["git", "-C", str(DATA), "commit", "-qam", "test: drop late-note"], check=True)


class CursorTest(unittest.TestCase):
    """Cursor: its own payload and answer, and a digest of the protocol before the index."""

    @classmethod
    def setUpClass(cls):
        cls.proj = make_repo(ROOT / "cursor-work" / "a" / "proj", "git@github.com:Ki-Seki/proj.git")

    def setUp(self):
        from agent_memory import config

        self.data = Path(make_repo(ROOT / "cursor-data" / self._testMethodName))
        self.protocol = ROOT / "cursor-data" / "PROTOCOL.md"
        self.protocol.write_text("the full protocol")
        for patcher in (
            mock.patch.dict(os.environ, {"AGENT_MEMORY_DATA": str(self.data)}),
            mock.patch.object(config, "PROTOCOL_COPY", self.protocol),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fact(self, sdir, name, scope="here"):
        (sdir / f"{name}.md").write_text(
            f"---\nname: {name}\ntype: project\nscope: {scope}\ndescription: about {name}\n---\nFact.\n", "utf-8"
        )

    def test_a_chat_gets_the_digest_and_its_workspace_index_and_its_memories_say_cursor(self):
        from agent_memory import config

        out = json.loads(run_hook("session-start", "cursor", cursor_payload("c1", "sessionStart", [self.proj])))
        self.assertEqual(list(out), ["additional_context"])  # top level, not Claude Code's hookSpecificOutput
        text = out["additional_context"]
        self.assertTrue(text.startswith("# Shared memory\n"))
        self.assertIn(f"the full protocol is at {self.protocol}.", text)
        sdir = capture.session_dir(self.data, "cursor", "c1")
        self.assertIn(f"\n# Shared memory index\nmemories: {self.data / 'memories'}\n", text)
        self.assertIn(f"staging (write new memories here): {sdir}\n", text)
        self.assertIn(f"location: cwd={self.proj}, remote=github.com/ki-seki/proj", text)  # not ~/.cursor
        session = (sdir / capture.SESSION_FILE).read_text()
        self.assertNotIn("example.com", session)  # the user's email is in every payload and is kept nowhere

        self.fact(sdir, "build-uses-a-manifest")
        transcript = str(ROOT / "cursor" / "projects" / "-work" / "agent-transcripts" / "c1" / "c1.jsonl")
        run_hook("stop", "cursor", cursor_payload("c1", "stop", [self.proj], transcript_path=transcript))
        src = store.load_all(self.data)[0]["source"]
        self.assertEqual((src["tool"], src["session_id"], src["model"]), ("cursor", "c1", "some-model-high"))
        self.assertEqual((src["cwd"], src["git_remote"]), (self.proj, "github.com/ki-seki/proj"))
        self.assertEqual(src["transcript"], transcript)
        self.assertNotIn("session_name", src)
        subject = subprocess.run(
            ["git", "-C", str(self.data), "log", "-1", "--format=%s"], capture_output=True, text=True
        )
        self.assertEqual(subject.stdout.strip(), "memory: +1 ~0 -0 (cursor)")

        again = cursor_context(run_hook("session-start", "cursor", cursor_payload("c2", "sessionStart", [self.proj])))
        self.assertIn("about build-uses-a-manifest", again)

        with mock.patch.object(config, "PROTOCOL_COPY", self.protocol.with_name("absent.md")):
            text = cursor_context(run_hook("session-start", "cursor", cursor_payload("c3", "sessionStart", [])))
        self.assertIn(f"the full protocol is at {config.PROTOCOL}.", text)  # before `mem install` wrote the copy
        self.assertIn(f"location: cwd={os.path.realpath(HOME)}", text)  # a window with no folder open

    def test_the_digest_and_the_index_fit_what_cursor_keeps(self):
        mems = [
            {
                "id": f"m{i}",
                "name": "",
                "type": "feedback",
                "scope": "global" if i % 2 else "here",
                "description": "x" * 140,
                "created": "",
                "updated": "",
                "supersedes": [],
                "source": {"cwd": self.proj},
                "rel": f"2026/10/m{i}.md",
            }
            for i in range(400)
        ]
        with mock.patch.object(store, "load_all", return_value=mems):
            text = cursor_context(
                run_hook("session-start", "cursor", cursor_payload("c1", "sessionStart", [self.proj]))
            )
        self.assertLess(len(hooks.SWITCHED + text), 10000)  # Cursor drops a hook's context longer than that
        self.assertGreater(len(text), 8000)  # and the room there is gets used
        self.assertTrue(text.startswith("# Shared memory\n"))
        self.assertIn("more: `mem list --global`", text)
        self.assertIn("more: `mem list --here`", text)

    def test_the_ide_gives_a_chat_its_index_with_its_first_message(self):
        # Cursor's IDE makes a chat when its first message is sent, and builds the request while sessionStart
        # is still running: what that hook returns never reaches the model. beforeSubmitPrompt it waits for.
        ide = {"composer_mode": "agent", "model_id": "some-model", "model_params": []}
        start = cursor_payload("c-ide", "sessionStart", [self.proj], **ide)
        first = cursor_payload("c-ide", "beforeSubmitPrompt", [self.proj], **ide, prompt="can you see the memory?")
        sdir = capture.session_dir(self.data, "cursor", "c-ide")

        self.assertEqual(run_hook("session-start", "cursor", start), "")  # nothing to send too late
        self.assertFalse(sdir.exists())  # and no folder for a chat that may never get a message
        out = json.loads(run_hook("prompt", "cursor", first))
        self.assertEqual(list(out), ["continue", "additional_context"])
        self.assertIs(out["continue"], True)  # the message itself goes through
        text = out["additional_context"]
        self.assertTrue(text.startswith("# Shared memory\n"))
        self.assertIn(f"staging (write new memories here): {sdir}\n", text)
        self.assertIn(f"location: cwd={self.proj}, remote=github.com/ki-seki/proj", text)
        self.assertIn("do not put them in Cursor's own store or rules instead", text)  # it has a store of its own
        self.assertLess(len(text), 10000)
        self.assertEqual(run_hook("prompt", "cursor", first), "")  # once
        self.assertNotIn("example.com", (sdir / capture.SESSION_FILE).read_text())

        self.fact(sdir, "said-in-the-ide")
        run_hook("stop", "cursor", cursor_payload("c-ide", "stop", [self.proj], **ide, status="completed"))
        src = store.load_all(self.data)[0]["source"]
        self.assertEqual((src["tool"], src["session_id"], src["cwd"]), ("cursor", "c-ide", self.proj))

        # in whatever order the two hooks finish: the first message brings the index all the same
        other = {**first, "conversation_id": "c-race", "session_id": "c-race"}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(other))), mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(cli.main(["hook", "prompt", "--tool", "cursor"]), 0)  # the command Cursor runs
        self.assertIn("# Shared memory index", out.getvalue())
        self.assertEqual(
            run_hook("session-start", "cursor", {**start, "conversation_id": "c-race", "session_id": "c-race"}), ""
        )
        self.assertEqual(run_hook("prompt", "cursor", other), "")

    def test_a_compacted_chat_gets_its_index_again(self):
        # the index and the rules came with a message; when Cursor compacts the chat they are summarised away
        ide = {"composer_mode": "agent"}
        message = cursor_payload("c-long", "beforeSubmitPrompt", [self.proj], **ide, prompt="go on")
        self.assertTrue(cursor_context(run_hook("prompt", "cursor", message)).startswith("# Shared memory\n"))
        self.assertEqual(run_hook("prompt", "cursor", message), "")

        compact = cursor_payload("c-long", "preCompact", [self.proj], trigger="auto", is_first_compaction=True)
        self.assertEqual(run_hook("compact", "cursor", compact), "")
        again = cursor_context(run_hook("prompt", "cursor", message))
        self.assertTrue(again.startswith("# Shared memory\n"))  # as with a first message, and no notice of a switch
        self.assertIn(str(capture.session_dir(self.data, "cursor", "c-long")), again)
        self.assertEqual(run_hook("prompt", "cursor", message), "")  # once per compaction

        # a chat that never had a message here: nothing to forget, and nothing made
        self.assertEqual(
            run_hook("compact", "cursor", {**compact, "conversation_id": "c-none", "session_id": "c-none"}), ""
        )
        self.assertFalse(capture.session_dir(self.data, "cursor", "c-none").exists())

    def test_a_first_message_brings_the_index_whatever_session_start_did(self):
        # a chat from before `mem install`, or one that went on after its staging folder was cleaned up
        chat = cursor_payload("c-old", "beforeSubmitPrompt", [self.proj], prompt="go on")
        text = cursor_context(run_hook("prompt", "cursor", chat))
        self.assertTrue(text.startswith("# Shared memory\n"))
        self.assertIn(str(capture.session_dir(self.data, "cursor", "c-old")), text)
        self.assertEqual(run_hook("prompt", "cursor", chat), "")  # once
        # the other tools give the index when a session starts or resumes, so their prompt hook stays silent
        self.assertEqual(run_hook("prompt", "claude-code", {"session_id": "s-old", "cwd": self.proj}), "")

        # a client that sends no composer_mode, as Cursor's command-line agent: sessionStart gives the index,
        # and a prompt hook, should that client run one, gives it once more rather than trust that it arrived
        new = cursor_payload("c-new", "sessionStart", [self.proj])
        self.assertIn("# Shared memory index", cursor_context(run_hook("session-start", "cursor", new)))
        again = {**new, "hook_event_name": "beforeSubmitPrompt"}
        self.assertIn("# Shared memory index", cursor_context(run_hook("prompt", "cursor", again)))
        self.assertEqual(run_hook("prompt", "cursor", again), "")

    def test_the_end_of_a_chat_commits_what_it_staged(self):
        # Cursor's command-line agent, run with -p, fires sessionStart and sessionEnd and no stop between them
        chat = cursor_payload("c-cli", "sessionStart", [self.proj], model="auto-smart")
        run_hook("session-start", "cursor", chat)
        sdir = capture.session_dir(self.data, "cursor", "c-cli")
        self.fact(sdir, "written-in-a-run")
        end = {**chat, "hook_event_name": "sessionEnd", "reason": "completed", "transcript_path": "/t/c-cli.jsonl"}
        run_hook("session-end", "cursor", end)
        src = store.load_all(self.data)[0]["source"]
        self.assertEqual((src["tool"], src["session_id"], src["model"]), ("cursor", "c-cli", "auto-smart"))
        self.assertEqual((src["cwd"], src["transcript"]), (self.proj, "/t/c-cli.jsonl"))
        self.assertFalse(sdir.exists())  # nothing left in it

        # the same chat continued: no new sessionStart, and the agent writes into the folder its index named
        sdir.mkdir()
        self.fact(sdir, "written-after-continuing", scope="global")
        run_hook("session-end", "cursor", {**end, "model": "unknown"})  # what the IDE sends as the model there
        src = {m["name"]: m for m in store.load_all(self.data)}["written-after-continuing"]["source"]
        self.assertEqual((src["tool"], src["session_id"], src["cwd"]), ("cursor", "c-cli", self.proj))
        self.assertNotIn("model", src)

    def test_claude_codes_hooks_give_no_index_when_cursor_runs_them(self):
        # Cursor also loads the hooks in Claude Code's settings and runs them with its own payload
        chat = cursor_payload("c1", "sessionStart", [self.proj])
        self.assertEqual(run_hook("session-start", "claude-code", chat), "")
        self.assertEqual(run_hook("prompt", "claude-code", {**chat, "hook_event_name": "beforeSubmitPrompt"}), "")
        self.assertFalse(capture.session_dir(self.data, "claude-code", "c1").exists())
        self.assertNotEqual(run_hook("session-start", "claude-code", {"session_id": "s1", "cwd": self.proj}), "")

        # a chat from before Cursor had hooks of its own staged under Claude Code's name: stop still commits it
        sdir = capture.session_dir(self.data, "claude-code", "c0")
        sdir.mkdir(parents=True)
        capture.write_session(sdir, {"tool": "claude-code", "session_id": "c0"})
        self.fact(sdir, "staged-before", scope="global")
        run_hook("stop", "claude-code", cursor_payload("c0", "stop", [self.proj]))
        self.assertEqual([m["name"] for m in store.load_all(self.data)], ["staged-before"])

    def test_a_staging_folder_with_no_session_info_is_credited_to_its_cursor_chat(self):
        sdir = capture.session_dir(self.data, "cursor", "c-orphan")
        sdir.mkdir(parents=True)
        self.fact(sdir, "found-later", scope="global")
        transcript = ROOT / "cursor" / "projects" / "-work" / "agent-transcripts" / "c-orphan" / "c-orphan.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(json.dumps({"role": "user", "message": {"content": []}}) + "\n")
        old = time.time() - capture.ORPHAN_AGE - 60
        os.utime(sdir, (old, old))

        self.assertTrue(capture.recover_orphans(self.data))
        src = store.load_all(self.data)[0]["source"]
        self.assertEqual(src, {"tool": "cursor", "session_id": "c-orphan", "transcript": str(transcript)})


class RetireTest(unittest.TestCase):
    """Retired memories stay in place, out of the index and the default searches, and can come back."""

    def setUp(self):
        self.data = Path(make_repo(ROOT / "retire" / self._testMethodName))
        self.mdir = self.data / "memories" / "2026" / "11"
        self.mdir.mkdir(parents=True)
        self.write("20261101-live-fact-aaaa", "live-fact", "the build uses a frozen manifest")
        self.write(
            "20261101-old-fact-bbbb",
            "old-fact",
            "the build used the old manifest",
            retired="2026-11-09T10:00:00+08:00",
            retired_reason="project finished",
            replaced_by="20261101-live-fact-aaaa",
        )
        patcher = mock.patch.dict(os.environ, {"AGENT_MEMORY_DATA": str(self.data)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, mid, name, description, **extra):
        meta = {"id": mid, "name": name, "type": "project", "scope": "global", "description": description, **extra}
        (self.mdir / f"{mid}.md").write_text(frontmatter.join(meta, f"{description}.\n"), "utf-8")

    def cli(self, *argv):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            cli.main(list(argv))
        return out.getvalue()

    def test_retired_memories_stay_out_unless_asked_for(self):
        self.assertEqual([m["name"] for m in store.load_all(self.data)], ["live-fact"])
        both = {m["name"]: m for m in store.load_all(self.data, retired=True)}
        self.assertEqual(both["old-fact"]["retired_reason"], "project finished")
        self.assertEqual(store.find(self.data, "old-fact")["replaced_by"], "20261101-live-fact-aaaa")

        index = select.render(store.load_all(self.data), {}, {"memories": "m", "staging": "s", "mem": "x"})
        self.assertIn("live-fact", index)
        self.assertNotIn("old-fact", index)

        self.assertNotIn("old-fact", self.cli("list", "--all"))
        listed = self.cli("list", "--all", "--retired")
        self.assertIn(
            "old-fact-bbbb.md (retired 2026-11-09: project finished; replaced by 20261101-live-fact-aaaa)", listed
        )
        self.assertIn("no matches", self.cli("search", "old", "manifest", "--all"))
        self.assertIn("old-fact", self.cli("search", "old", "manifest", "--all", "--retired"))
        self.assertTrue(self.cli("show", "old-fact").startswith("# retired: no longer holds; do not rely on it"))

    def test_links_to_retired_memories_are_flagged_apart_from_broken_ones(self):
        from agent_memory import lint

        live = store.find(self.data, "live-fact")
        issues = dict(lint.check(live, "See [[old-fact]] and [[never-was]].", {"live-fact"}, {"old-fact"}))
        self.assertEqual(issues["retired-links"], "links to [[old-fact]], which is retired")
        self.assertEqual(issues["links"], "links to [[never-was]], which no memory is named")

    def test_retire_and_restore_from_the_command_line(self):
        def git(*args):
            return subprocess.run(
                ["git", "-C", str(self.data), *args], capture_output=True, text=True, check=True
            ).stdout

        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Test")
        git("add", "-A")
        git("commit", "-qm", "start")

        said = self.cli("retire", "live-fact", "--reason", "manifest dropped", "--replaced-by", "20261101-new-cccc")
        self.assertEqual(said.strip(), "retired 20261101-live-fact-aaaa")
        self.assertEqual(store.load_all(self.data), [])  # both retired now
        m = store.find(self.data, "live-fact")
        self.assertEqual((m["retired_reason"], m["replaced_by"]), ("manifest dropped", "20261101-new-cccc"))
        self.assertEqual(git("log", "-1", "--format=%s"), "memory: retire 20261101-live-fact-aaaa (cli)\n")
        self.assertIn("is already retired", self.cli("retire", "live-fact"))

        self.assertEqual(
            self.cli("restore", "live-fact", "old-fact").split(),
            ["restored", "20261101-live-fact-aaaa", "restored", "20261101-old-fact-bbbb"],
        )
        self.assertEqual(sorted(m["name"] for m in store.load_all(self.data)), ["live-fact", "old-fact"])
        self.assertNotIn("retired", (self.mdir / "20261101-old-fact-bbbb.md").read_text("utf-8"))
        self.assertEqual(git("log", "-1", "--format=%s"), "memory: restore 2 memories (cli)\n")
        self.assertIn("is not retired", self.cli("restore", "live-fact"))


class WorkdirTest(unittest.TestCase):
    def setUp(self):
        from agent_memory import workdir

        self.workdir = workdir
        self.home = ROOT / "home"
        for d in (
            "repos/shared/proj-a/src",
            "repos/shared/proj-b",
            "repos/other",
            "Documents/Codex/2026-10-14/thread-x",
            "Library/Containers/app",
        ):
            (self.home / d).mkdir(parents=True, exist_ok=True)
        (self.home / "repos/shared/proj-a/.git").mkdir(exist_ok=True)
        self.cwd = str(self.home / "Documents/Codex/2026-10-14/thread-x")

    def write(self, lines):
        path = ROOT / "transcript.jsonl"
        path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        return str(path)

    def codex_call(self, text):
        return {"type": "response_item", "payload": {"type": "function_call", "arguments": text}}

    def test_throwaway_patterns(self):
        h = str(self.home)
        self.assertTrue(self.workdir.is_throwaway(self.cwd, self.home))
        self.assertTrue(self.workdir.is_throwaway("/x/scratch-workspaces/a/b", self.home))
        self.assertFalse(self.workdir.is_throwaway(h + "/Documents/Codex", self.home))
        self.assertFalse(self.workdir.is_throwaway(h + "/repos/shared", self.home))

    def test_descends_into_dominant_project(self):
        h = str(self.home)
        lines = [self.codex_call(f"cat {h}/repos/shared/proj-a/src/f{i}.py") for i in range(8)]
        lines += [self.codex_call(f"ls {h}/repos/shared/proj-b")]
        lines += [self.codex_call(f"ls {self.cwd}")] * 20  # the thread folder itself never wins
        lines += [self.codex_call(f"ls {h}/Library/Containers/app")] * 20  # not a project root
        got = self.workdir.infer(self.write(lines), self.cwd, home=self.home)
        self.assertEqual(got, h + "/repos/shared/proj-a")

    def test_stops_at_shared_folder_when_split(self):
        h = str(self.home)
        lines = [self.codex_call(f"ls {h}/repos/shared/proj-a")] * 3
        lines += [self.codex_call(f"ls {h}/repos/shared/proj-b")] * 3
        got = self.workdir.infer(self.write(lines), self.cwd, home=self.home)
        self.assertEqual(got, h + "/repos/shared")

    def test_dated_codex_folder_is_not_a_project(self):
        h = str(self.home)
        for t in ("a", "b"):
            (self.home / "Documents/Codex/2026-08-25" / t).mkdir(parents=True, exist_ok=True)
        # a session that looked at two Codex threads of one day worked in no project
        lines = [self.codex_call(f"cat {h}/Documents/Codex/2026-08-25/{t}/notes.md") for t in "ab" * 3]
        got = self.workdir.infer(self.write(lines), "/x/scratch-workspaces/s/t", home=self.home)
        self.assertIsNone(got)

    def test_dead_end_container_gives_way(self):
        h = str(self.home)
        for t in ("a", "b"):
            (self.home / "Documents/Codex/2026-08-25" / t).mkdir(parents=True, exist_ok=True)
        # mostly talking about Codex thread folders, but the work happened in proj-a
        lines = [self.codex_call(f"ls {h}/Documents/Codex/2026-08-25/{t}") for t in "ab" * 10]
        lines += [self.codex_call(f"cat {h}/repos/shared/proj-a/src/f{i}.py") for i in range(5)]
        got = self.workdir.infer(self.write(lines), "/x/scratch-workspaces/s/t", home=self.home)
        self.assertEqual(got, h + "/repos/shared/proj-a")

    def test_ignores_injected_instructions(self):
        h = str(self.home)
        injected = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [{"text": f"memory: {h}/repos/other " * 50}],
            },
        }
        lines = [injected, self.codex_call(f"ls {h}/repos/shared/proj-a")]
        self.assertIsNone(self.workdir.infer(self.write(lines), self.cwd, home=self.home))

    def test_claude_transcript_and_excludes(self):
        h = str(self.home)
        lines = [{"type": "assistant", "message": {"content": f"edit {h}/repos/other/x.md"}}] * 5
        lines += [{"type": "attachment", "content": f"{h}/repos/shared/proj-a " * 50}]
        path = self.write(lines)
        self.assertEqual(self.workdir.infer(path, self.cwd, home=self.home), h + "/repos/other")
        self.assertIsNone(self.workdir.infer(path, self.cwd, exclude=[h + "/repos/other"], home=self.home))


def by_desc_kw(data, desc):
    return next(m for m in data["memories"] if m["description"] == desc)["keywords"]


class UiTest(unittest.TestCase):
    def setUp(self):
        from agent_memory import ui

        self.ui = ui

    def test_tokens_drop_noise_and_keep_words(self):
        words = self.ui.chinese_words(["汇报时给北京时间", "按北京时间说", "北京时间晚上"])
        self.assertIn("北京时间", words)
        self.assertNotIn("京时", words)  # a fragment of 北京时间, not a word
        toks = self.ui.tokens("Fix GPU in /Users/a/b/c.py at 3f2a9c1d, see S3 and the 北京时间 report", words)
        self.assertIn("gpu", toks)
        self.assertIn("s3", toks)
        self.assertIn("北京时间", toks)
        self.assertNotIn("3f2a9c1d", toks)
        self.assertFalse(any("users" in t or t.endswith("py") for t in toks))

    def test_similar_memories_are_closer(self):
        docs = [
            ("VPN access policy", "The staging route keeps VPN access on the gateway."),
            ("Gateway route ACL", "The billing route on the gateway uses VPN access only."),
            ("Reply language", "Write replies in Chinese for this user."),
            ("Commit rules", "Each commit does one thing; ask before push."),
        ]
        x, vocab = self.ui.vectorize(docs)
        sim = x @ x.T
        self.assertGreater(sim[0, 1], sim[0, 2])
        self.assertGreater(sim[0, 1], sim[0, 3])

    def test_build_state(self):
        data_dir = ROOT / "ui-data"
        shutil.rmtree(data_dir, ignore_errors=True)
        for i, (desc, body) in enumerate(
            [
                ("VPN access policy", "The staging route keeps VPN access."),
                ("Gateway route ACL", "The billing route uses VPN access only."),
                ("Reply language", "Write replies in Chinese."),
                ("Commit rules", "Each commit does one thing."),
                ("Push rules", "Ask before every push and commit."),
            ]
        ):
            mdir = data_dir / "memories" / "2026" / "10"
            mdir.mkdir(parents=True, exist_ok=True)
            meta = {
                "id": f"m{i}",
                "name": f"m{i}",
                "type": "feedback",
                "scope": "global",
                "description": desc,
                "created": "2026-10-01T10:00:00+08:00",
                "source": {"tool": "cli"},
            }
            (mdir / f"m{i}.md").write_text(frontmatter.join(meta, body))
        with mock.patch.object(self.ui, "model_ready", return_value=False):  # no model in tests
            data = self.ui.build(data_dir)
        self.assertFalse(data["semantic"])
        self.assertEqual(len(data["memories"]), 5)
        m = data["memories"][0]
        self.assertTrue(m["raw"].startswith("---\nid: m"))  # the full file, for the File tab
        self.assertEqual(m["meta"]["source"], {"tool": "cli"})
        self.assertEqual(m["tool"], "cli")
        self.assertIn("no **Why:** or **How to apply:**", m["issues"])  # feedback without a reason
        self.assertIn("vpn", [k["k"] for k in by_desc_kw(data, "VPN access policy")])
        by_desc = {mm["description"]: mm for mm in data["memories"]}
        first = by_desc["VPN access policy"]["similar"][0]["i"]
        self.assertEqual(data["memories"][first]["description"], "Gateway route ACL")

    def test_keywords_prefer_names(self):
        import numpy as np

        vocab = ["actually", "choose", "routes", "gpu", "检索"]
        x = np.array([[0.9, 0.6, 0.5, 0.45, 0.4]])
        forms = {"choose": "Choose", "gpu": "GPU"}
        picks = self.ui.keyword_picks(x, vocab, forms, k=3)[0]
        self.assertEqual([vocab[j] for j in picks], ["gpu", "检索", "choose"])  # "actually" is generic

    def test_closeness_is_plain_cosine(self):
        import numpy as np

        v = np.array([[1, 0], [0.6, 0.8], [0, 1], [-1, 0]], dtype=float)
        sim, typical = self.ui.closeness(v)
        self.assertAlmostEqual(float(sim[0, 1]), 0.6)  # the cosine itself: the closest pair is not made 100%
        self.assertEqual(float(sim[0, 3]), 0.0)  # opposite reads as unrelated, never below 0
        self.assertTrue((np.diag(sim) == 1).all())
        self.assertAlmostEqual(typical, float(np.median(sim[~np.eye(4, dtype=bool)])))

    def test_prose_drops_bookkeeping(self):
        body = (
            "# Task Group: Gateway\n### rollout_summary_files\n- rollout_summaries/2026-x.md (cwd=/Users/a/b)\n"
            "Keep VPN access on `staging` at /Users/a/repo/file.py, commit 3f2a9c1d."
        )
        text = self.ui.prose("Gateway policy", body)
        self.assertIn("VPN access", text)
        self.assertNotIn("rollout_summaries", text)
        self.assertNotIn("/Users", text)
        self.assertNotIn("3f2a9c1d", text)


class LintTest(unittest.TestCase):
    def setUp(self):
        from agent_memory import lint

        self.lint = lint

    def kinds(self, typ, body, desc="Short description", names=("other",)):
        m = {"type": typ, "description": desc}
        return [k for k, _ in self.lint.check(m, body, set(names))]

    def test_good_memory_passes(self):
        body = "Ask before every push.\n\n**Why:** a push once broke main.\n\n**How to apply:** ask first. See [[other]].\n"
        self.assertEqual(self.kinds("feedback", body), [])
        self.assertEqual(self.kinds("reference", "The dashboard is at example.com/d/x.\n"), [])  # Why is optional

    def test_each_rule(self):
        self.assertEqual(self.kinds("project", "# Log\n" + "x" * 1600), ["long", "heading", "reason"])
        self.assertEqual(self.kinds("user", "Fact. [[gone]]"), ["links"])
        self.assertEqual(self.kinds("user", "Fact.", desc="d" * 151), ["description"])
        self.assertEqual(self.kinds("user", "   \n"), ["empty"])
        self.assertIn(
            "no **How to apply:**",
            [
                m
                for _, m in self.lint.check(
                    {"type": "feedback", "description": "d"}, "Fact.\n\n**Why:** because.", set()
                )
            ],
        )


class UiServerTest(unittest.TestCase):
    """Drive the `mem ui` API the way the page does, without the embedding model."""

    @classmethod
    def setUpClass(cls):
        import threading

        from agent_memory import ui, ui_server

        cls.data = ROOT / "ui-server-data"
        shutil.rmtree(cls.data, ignore_errors=True)
        mdir = cls.data / "memories" / "2026" / "10"
        mdir.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(cls.data)], check=True)
        for name, desc in (("alpha", "alpha pref"), ("beta", "beta pref"), ("gamma", "gamma fact")):
            meta = {
                "id": name,
                "name": name,
                "type": "feedback",
                "scope": "global",
                "description": desc,
                "created": "2026-10-01T10:00:00+08:00",
                "source": {"tool": "cli"},
            }
            (mdir / f"{name}.md").write_text(frontmatter.join(meta, desc.upper()))
        subprocess.run(["git", "-C", str(cls.data), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(cls.data), "-c", "commit.gpgsign=false", "commit", "-qm", "seed"], check=True)
        cls.patch = mock.patch.object(ui, "model_ready", return_value=False)
        cls.patch.start()
        cls.server = ui_server.make_server(cls.data, port=0, semantic=False)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.patch.stop()

    def test_many_requests_at_once_all_get_answered(self):
        """The page loads some twenty modules at once; none may be turned away while the server is busy."""
        import socket
        import threading

        from agent_memory import ui_server

        server = ui_server.make_server(self.data, port=0, semantic=False)
        host, port = server.server_address
        socks = []
        try:
            for _ in range(40):  # all waiting before the server accepts any, as when it is busy
                sock = socket.create_connection((host, port), timeout=3)  # one turned away times out here
                sock.sendall(f"GET /app.css HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n".encode())
                socks.append(sock)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            for sock in socks:
                self.assertTrue(sock.recv(64).startswith(b"HTTP/1.0 200"))
        finally:
            for sock in socks:
                sock.close()
            server.shutdown()
            server.server_close()

    def call(self, path, body=None, token=None, host=None, origin=None):
        import urllib.error
        import urllib.request

        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=None if body is None else json.dumps(body).encode(),
            method="GET" if body is None else "POST",
        )
        req.add_header("X-Mem-Token", self.server.token if token is None else token)
        for k, v in (("Host", host), ("Origin", origin)):
            if v:
                req.add_header(k, v)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def mem(self, mid):
        status, state = self.call("/api/state")
        self.assertEqual(status, 200)
        return next((m for m in state["memories"] if m["id"] == mid), None)

    def test_guards(self):
        self.assertEqual(self.call("/api/state", token="nope")[0], 401)
        self.assertEqual(self.call("/api/state", host="evil.example")[0], 421)
        self.assertEqual(self.call("/api/edit", {"id": "alpha"}, origin="http://evil.example")[0], 403)
        self.assertEqual(self.call("/api/search?q=x")[1]["semantic"], False)

    def test_edit_conflict_undo(self):
        m = self.mem("alpha")
        status, res = self.call(
            "/api/edit",
            {"id": "alpha", "base": m["hash"], "change": {"description": "alpha pref, edited", "body": "New text."}},
        )
        self.assertEqual(status, 200, res)
        edited = self.mem("alpha")
        self.assertEqual(edited["description"], "alpha pref, edited")
        self.assertIn("updated", edited["meta"])
        self.assertEqual(list(edited["meta"])[-1], "source")  # provenance stays last
        self.assertEqual(self.call("/api/edit", {"id": "alpha", "base": m["hash"], "change": {"body": "x"}})[0], 409)
        self.assertEqual(self.call("/api/undo", {"commit": res["commit"]})[0], 200)
        self.assertEqual(self.mem("alpha")["description"], "alpha pref")

    def test_create_delete_undo(self):
        status, res = self.call(
            "/api/create",
            {"type": "project", "scope": "here", "description": "new fact", "body": "N.", "place": {"path": str(ROOT)}},
        )
        self.assertEqual(status, 200, res)
        new = self.mem(res["id"])
        self.assertEqual(new["meta"]["source"]["cwd"], os.path.realpath(ROOT))
        self.assertEqual(self.call("/api/create", {"type": "project", "scope": "here", "description": "x"})[0], 400)
        status, gone = self.call("/api/delete", {"id": res["id"], "base": new["hash"]})
        self.assertEqual(status, 200)
        self.assertIsNone(self.mem(res["id"]))
        self.call("/api/undo", {"commit": gone["commit"]})
        self.assertIsNotNone(self.mem(res["id"]))
        log = subprocess.run(
            ["git", "-C", str(self.data), "log", "--format=%s", "-3"], capture_output=True, text=True
        ).stdout
        self.assertIn("memory: undo", log)

    def test_retire_restore_and_undo_on_the_page(self):
        status, res = self.call(
            "/api/create", {"type": "project", "scope": "global", "description": "to retire", "body": "R."}
        )
        self.assertEqual(status, 200, res)
        mid, base = res["id"], self.mem(res["id"])["hash"]

        def retired(mid):
            return next((m for m in self.call("/api/state")[1]["retired"] if m["id"] == mid), None)

        status, done = self.call("/api/retire", {"id": mid, "base": base, "reason": "project finished"})
        self.assertEqual(status, 200, done)
        self.assertIsNone(self.mem(mid))  # out of the list, the index and similar memories
        r = retired(mid)
        self.assertEqual((r["retiredReason"], r["similar"], r["issues"]), ("project finished", [], []))
        self.assertTrue(r["retired"])
        self.assertEqual(self.call("/api/retire", {"id": mid, "base": r["hash"]})[0], 400)  # already retired
        self.assertEqual(self.call("/api/retire", {"id": mid, "base": base})[0], 409)  # changed since it was opened

        self.call("/api/undo", {"commit": done["commit"]})
        self.assertIsNotNone(self.mem(mid))
        self.assertIsNone(retired(mid))

        self.call("/api/retire", {"items": [{"id": mid, "base": self.mem(mid)["hash"]}]})
        status, back = self.call("/api/restore", {"id": mid, "base": retired(mid)["hash"]})
        self.assertEqual(status, 200, back)
        self.assertIsNotNone(self.mem(mid))
        self.assertEqual(self.call("/api/restore", {"id": mid, "base": self.mem(mid)["hash"]})[0], 400)
        log = subprocess.run(
            ["git", "-C", str(self.data), "log", "--format=%s", "-2"], capture_output=True, text=True
        ).stdout
        self.assertEqual(log.split("\n")[:2], [f"memory: restore {mid} (ui)", f"memory: retire {mid} (ui)"])

    def test_bulk_delete_is_one_commit(self):
        ids = []
        for desc in ("bulk one", "bulk two"):
            status, res = self.call(
                "/api/create", {"type": "project", "scope": "global", "description": desc, "body": "B."}
            )
            self.assertEqual(status, 200, res)
            ids.append(res["id"])
        items = [{"id": i, "base": self.mem(i)["hash"]} for i in ids]
        before = subprocess.run(
            ["git", "-C", str(self.data), "rev-list", "--count", "HEAD"], capture_output=True, text=True
        ).stdout
        status, res = self.call("/api/delete", {"items": items + [{"id": "missing-id"}]})
        self.assertEqual(status, 404)  # all or nothing
        self.assertIsNotNone(self.mem(ids[0]))
        status, res = self.call("/api/delete", {"items": items})
        self.assertEqual(status, 200, res)
        self.assertTrue(all(self.mem(i) is None for i in ids))
        after = subprocess.run(
            ["git", "-C", str(self.data), "rev-list", "--count", "HEAD"], capture_output=True, text=True
        ).stdout
        self.assertEqual(int(after) - int(before), 1)
        self.assertEqual(self.call("/api/undo", {"commit": res["commit"]})[0], 200)
        self.assertTrue(all(self.mem(i) is not None for i in ids))

    def test_insights_endpoints(self):
        status, res = self.call("/api/activity")
        self.assertEqual(status, 200)
        self.assertTrue(all(c["subject"].startswith("memory: ") for c in res["commits"]))
        globals_ = sum(m["scope"] == "global" for m in self.call("/api/state")[1]["memories"])
        status, res = self.call("/api/index-preview")
        self.assertEqual(status, 200, res)
        self.assertEqual((res["global"], res["here"]), (globals_, 0))
        self.assertIn(f"## Global ({globals_})", res["text"])
        self.assertEqual(res["chars"], len(res["text"]))
        self.assertEqual(self.call("/api/index-preview?place=nowhere")[0], 404)

    def test_settings_and_health(self):
        from agent_memory import config

        status, res = self.call("/api/settings", {"keyword_stopwords": [" Alpha ", "alpha", "beta"]})
        self.assertEqual(status, 200, res)
        self.assertEqual(res["keywordStopwords"], ["alpha", "beta"])
        self.assertEqual(config.load()["keyword_stopwords"], ["alpha", "beta"])
        self.assertEqual(self.call("/api/settings", {"keyword_stopwords": "alpha"})[0], 400)
        self.call("/api/settings", {"keyword_stopwords": []})
        self.assertIs(res["switchNote"], True)  # the switch dialog shows until told not to
        status, res = self.call("/api/settings", {"switch_note": False})
        self.assertIs(res["switchNote"], False)
        self.assertIs(config.load()["switch_note"], False)
        self.assertEqual(self.call("/api/settings", {"switch_note": "no"})[0], 400)
        status, res = self.call("/api/doctor")
        self.assertEqual(status, 200)
        self.assertTrue(res["checks"] and all({"ok", "text"} <= set(c) for c in res["checks"]))

    def test_page_routes_to_its_index(self):
        import urllib.error
        import urllib.request

        def get(path):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}") as r:
                    return r.status, r.headers["Content-Type"], r.read()
            except urllib.error.HTTPError as e:
                return e.code, None, e.read()

        status, ctype, page = get("/")
        self.assertEqual((status, ctype), (200, "text/html; charset=utf-8"))
        self.assertIn(b'<div id="app">', page)
        self.assertEqual(get("/insights")[2], page)  # the page routes
        self.assertEqual(get("/js/main.js")[1], "text/javascript; charset=utf-8")
        self.assertEqual(get("/app.css")[1], "text/css; charset=utf-8")
        self.assertEqual(get("/js/missing.js")[0], 404)
        self.assertEqual(get("/../ui_server.py")[2], page)  # never the file


class DemoTest(unittest.TestCase):
    def test_demo_repository_has_a_history_and_recent_dates(self):
        import datetime as dt

        from agent_memory import demo, ui_server

        data = demo.make(ROOT / "demo-data", today=dt.date(2030, 1, 10))
        memories = store.load_all(data)
        self.assertEqual(len(memories), len(list(demo.memories("work").rglob("*.md"))))
        self.assertTrue(max(m["created"] for m in memories).startswith("2030-01-09"))  # the newest is a day old
        personal = store.load_all(demo.make(ROOT / "demo-personal", today=dt.date(2030, 1, 10), profile="personal"))
        self.assertEqual(len(personal), len(list(demo.memories("personal").rglob("*.md"))))
        self.assertLess(max(m["created"] for m in personal), "2030-01-09")  # moved by the same days as Work
        commits = ui_server.UiApp(data, semantic=False).activity()["commits"]
        self.assertEqual(sum(c["added"] for c in commits), len(memories))
        self.assertEqual({c["tool"] for c in commits}, {"claude-code", "codex"})
        self.assertEqual(commits[0]["date"][:10], "2030-01-09")
        log = subprocess.run(["git", "-C", str(data), "status", "--porcelain"], capture_output=True, text=True)
        self.assertEqual(log.stdout, "")  # everything committed

    def test_demo_keeps_your_config_out_of_it(self):
        from agent_memory import config, demo, profiles

        saved = config.CONFIG_FILE.read_text() if config.CONFIG_FILE.exists() else None
        config.save({**config.load(), "keyword_stopwords": ["mine"], "embed_model_dir": "~/models/here"})
        before = dict(os.environ)
        root = None
        try:
            root = demo.prepare()
            cfg = json.loads((root / "config" / "config.json").read_text())
            self.assertEqual(cfg["embed_model_dir"], "~/models/here")
            self.assertNotIn("keyword_stopwords", cfg)
            self.assertNotIn("AGENT_MEMORY_DATA", os.environ)  # the demo's own profiles pick the folder
            self.assertEqual(os.environ["AGENT_MEMORY_CONFIG_DIR"], str(root / "config"))
            self.assertEqual(
                {k: (p["name"], p["data_dir"]) for k, p in cfg["profiles"].items()},
                {
                    "work": ("Quiet Harbor", str(root / "agent-memory-data")),
                    "personal": ("Sunny Orchard", str(root / "agent-memory-personal")),
                },
            )
            self.assertEqual((cfg["profile"], cfg["data_dir"]), ("work", str(root / "agent-memory-data")))
            # new profiles stay in the demo's folder, which goes when it stops
            with mock.patch.object(config, "CONFIG_FILE", root / "config" / "config.json"):
                with self.assertRaises(profiles.ProfileError):
                    profiles.add(ROOT / "demo-elsewhere")
                self.assertFalse((ROOT / "demo-elsewhere").exists())
                pid, _ = profiles.add(root / "agent-memory-side")
                self.assertEqual(profiles.listing()[1], pid)
        finally:
            os.environ.clear()
            os.environ.update(before)
            if root:
                shutil.rmtree(root, ignore_errors=True)
            if saved is None:
                config.CONFIG_FILE.unlink(missing_ok=True)
            else:
                config.CONFIG_FILE.write_text(saved)

    def test_demo_folder_goes_when_the_terminal_closes(self):
        import signal
        import time

        tmp = ROOT / "demo-tmp"
        tmp.mkdir(exist_ok=True)
        env = {**os.environ, "TMPDIR": str(tmp), "PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src")}
        args = [sys.executable, "-m", "agent_memory", "ui", "--demo", "--no-open", "--keywords-only", "--port", "0"]
        proc = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            for line in proc.stdout:
                if line.startswith("Memories:"):
                    break
            self.assertEqual(len(list(tmp.glob("agent-memory-demo-*"))), 1)
            proc.send_signal(signal.SIGHUP)
            proc.wait(timeout=10)
        finally:
            proc.kill()
        time.sleep(0.2)
        self.assertEqual(list(tmp.glob("agent-memory-demo-*")), [])


class SiteTest(unittest.TestCase):
    def test_pages_count_the_hooks_codex_must_trust(self):
        repo = Path(__file__).resolve().parent.parent
        n = ["zero", "one", "two", "three", "four", "five", "six"][len(install.HOOK_EVENTS)]
        for page in ("site/index.html", "site/docs.html", "README.md"):
            text = " ".join((repo / page).read_text("utf-8").split())  # the README wraps its lines
            self.assertIn(f"enable the {n} agent-memory hooks", text, page)

    def test_site_builds_with_a_demo_that_matches_the_demo_memories(self):
        from agent_memory import demo, profiles

        site = Path(__file__).resolve().parent.parent / "site"
        snapshot = json.loads((site / "demo" / "snapshot.json").read_text("utf-8"))
        # saved by `scripts/site.py snapshot`; run it again after changing the demo memories
        self.assertEqual(snapshot["fingerprint"], demo.fingerprint())
        self.assertEqual(list(snapshot["profiles"]), list(demo.PROFILES))
        self.assertEqual(snapshot["words"], [list(profiles.ADJECTIVES), list(profiles.NOUNS)])
        self.assertTrue(all(profiles.generated(p["name"]) for p in demo.PROFILES.values()))  # named as mem would
        for pid, p in snapshot["profiles"].items():
            self.assertEqual(len(p["state"]["memories"]), len(list(demo.memories(pid).rglob("*.md"))), pid)
            self.assertEqual(set(p["search"]), set(snapshot["queries"]))
            self.assertIn(f"profile: {p['name']} ", p["previews"][""]["text"])
        out = ROOT / "site-build"
        script = site.parent / "scripts" / "site.py"
        subprocess.run([sys.executable, str(script), "build", str(out)], check=True, capture_output=True)
        for page in (
            "index.html",
            "docs.html",
            "assets/site.css",
            "demo/index.html",
            "demo/js/main.js",
        ):
            self.assertTrue((out / page).is_file(), page)
        self.assertIn('src="demo.js"', (out / "demo" / "index.html").read_text("utf-8"))
        for page in ("index.html", "docs.html"):  # every local link and image is there
            text = (out / page).read_text("utf-8")
            for ref in re.findall(r'(?:href|src|srcset)="(?![a-z]+:)([^"#?]+)', text):
                target = out / ref
                self.assertTrue(target.is_file() or (target / "index.html").is_file(), f"{page} -> {ref}")


class PageTest(unittest.TestCase):
    """The page has no build step, so check here what a bundler would: imports resolve, and every action,
    input and change an element names is one main.js handles."""

    WEBUI = Path(__file__).resolve().parent.parent / "src" / "agent_memory" / "webui"

    def scripts(self):
        return {p: p.read_text("utf-8") for p in (self.WEBUI / "js").rglob("*.js")}

    def test_imports_resolve(self):
        import re

        for path, text in self.scripts().items():
            for target in re.findall(r'^import .*? from "(\.[^"]+)";$', text, re.M):
                self.assertTrue((path.parent / target).resolve().is_file(), f"{path.name} imports {target}")
            for name in re.findall(r"^import \{ ([^}]+) \} from", text, re.M):
                self.assertTrue(name.strip(), path.name)
        index = (self.WEBUI / "index.html").read_text("utf-8")
        for ref in re.findall(r'(?:src|href)="([^":]+)"', index):
            self.assertTrue((self.WEBUI / ref).is_file(), ref)

    def test_every_named_handler_exists(self):
        import re

        main = (self.WEBUI / "js" / "main.js").read_text("utf-8")
        tables = {
            "act": re.search(r"const ACTIONS = \{(.*?)\n\};", main, re.S).group(1),
            "input": re.search(r"const INPUTS = \{(.*?)\n\};", main, re.S).group(1),
            "change": re.search(r"const CHANGES = \{(.*?)\n\};", main, re.S).group(1),
        }
        handled = {kind: set(re.findall(r"^\s+(\w+):", body, re.M)) for kind, body in tables.items()}
        handled["input"] |= set(re.findall(r'name\.startsWith\("(\w+):"\)', main))  # data-input="draft:type" and such
        views = "\n".join(self.scripts().values())
        # names given straight to an element, or to the helpers in views/ui.js that pass them on
        helpers = {
            "act": [
                r'iconButton\("[^"]+", "[^"]+", "(\w+)"',
                r'toggle\([^,]+, "[^"]+", "(\w+)"\)',
                r'checkbox\([^,]+, "[^"]+", "(\w+)"',
                r'segmented\(.*?(?:\]|\)\)), "(\w+)"',
            ],
            "input": [],
            "change": [r'select\(.*?(?:\]|placeItems), "(\w+)"'],
        }
        for kind in ("act", "input", "change"):
            used = set(re.findall(rf'data-{kind}="(\w+)', views)) | set(re.findall(rf'"data-{kind}": "(\w+)"', views))
            for pattern in helpers[kind]:
                used |= set(re.findall(pattern, views))
            self.assertTrue(used, kind)
            missing = sorted(name for name in used if name not in handled[kind])
            self.assertFalse(missing, f"data-{kind} with no handler: {missing}")


class RemoteSettingTest(unittest.TestCase):
    def test_connect_change_and_disconnect_a_remote(self):
        from agent_memory import gitsync, ui_server

        data, bare = ROOT / "remote-setting-data", ROOT / "remote-setting.git"
        for path in (data, bare):
            shutil.rmtree(path, ignore_errors=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        install.init_data(data)
        app = ui_server.UiApp(data, semantic=False)
        self.assertIsNone(app.settings()["remote"])

        with self.assertRaises(ui_server.ApiError):  # never something git would read as an option
            app.set_remote({"url": "--upload-pack=touch x"})
        r = app.set_remote({"url": str(bare)})  # empty: this repository is pushed to it
        self.assertTrue(r["ok"], r["message"])
        self.assertEqual(r["settings"]["remoteUrl"], str(bare))
        self.assertEqual(gitsync.git(bare, "rev-parse", "main").stdout, gitsync.git(data, "rev-parse", "HEAD").stdout)
        self.assertEqual(app.sync_status(), {"remote": True, "ahead": 0})

        r = app.set_remote({"url": None})
        self.assertTrue(r["ok"])
        self.assertFalse(gitsync.has_remote(data))
        r = app.set_remote({"url": str(bare)})  # already has this branch: linked and synced
        self.assertTrue(r["ok"], r["message"])
        self.assertEqual(r["message"], "Connected and synced.")


class UiSyncStatusTest(unittest.TestCase):
    def test_finished_push_clears_not_pushed(self):
        from agent_memory import gitsync, ui, ui_server

        data, bare = ROOT / "ui-sync-data", ROOT / "ui-sync.git"
        for path in (data, bare):
            shutil.rmtree(path, ignore_errors=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        install.init_data(data)
        gitsync.git(data, "remote", "add", "origin", str(bare))
        gitsync.git(data, "push", "-q", "-u", "origin", "main")
        path = data / "memories" / "2026" / "10" / "fresh.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("---\nid: fresh\ntype: user\nscope: global\ndescription: fresh\n---\nfresh\n")
        gitsync.commit(data, "memory: fresh")

        with mock.patch.object(ui, "model_ready", return_value=False):
            app = ui_server.UiApp(data, semantic=False)
            self.assertEqual(app.current()["sync"], {"remote": True, "ahead": 1})
            gitsync.git(data, "push", "-q")  # what the background push does after a commit
            self.assertEqual(app.current()["sync"], {"remote": True, "ahead": 0})


class UpdateTest(unittest.TestCase):
    def setUp(self):
        from agent_memory import config, update

        self.update = update
        (config.CONFIG_DIR / update.CACHE_NAME).unlink(missing_ok=True)
        config.save({})

    def test_versions_compare_as_numbers(self):
        newer = self.update.newer
        self.assertTrue(newer("0.1.10", "0.1.9"))
        self.assertTrue(newer("0.2.0", "0.1.9"))
        self.assertTrue(newer("0.2.0", "0.2.0rc1"))
        self.assertFalse(newer("0.1.3", "0.1.3"))
        self.assertFalse(newer("0.1.2", "0.1.3"))
        self.assertFalse(newer(None, "0.1.3"))

    def test_mem_update_upgrades_like_the_settings_button(self):
        u = self.update

        def run(latest, method="uv-tool", result=None):
            out = io.StringIO()
            with (
                mock.patch.object(u, "current", return_value="0.1.3"),
                mock.patch.object(u, "how_installed", return_value=method),
                mock.patch.object(u, "fetch_latest", return_value=latest),
                mock.patch.object(u, "upgrade", return_value=result) as up,
                mock.patch("sys.stdout", out),
            ):
                try:
                    code = cli.main(["update"])
                except SystemExit as e:
                    code = e.code
            return code, out.getvalue(), up.called

        code, said, upgraded = run("0.1.3")
        self.assertEqual((code, upgraded), (0, False))  # already the latest: uv is not run
        self.assertIn("0.1.3 is the latest release", said)

        done = {"ok": True, "from": "0.1.3", "to": "0.1.4", "changed": True, "error": None, "log": ""}
        code, said, upgraded = run("0.1.4", result=done)
        self.assertEqual((code, upgraded), (0, True))
        self.assertIn("updated agent-memory 0.1.3 to 0.1.4", said)

        failed = {"ok": False, "error": "mem install failed after the upgrade.", "log": "boom"}
        code, said, _ = run("0.1.4", result=failed)
        self.assertEqual(code, "mem install failed after the upgrade.")
        self.assertIn("boom", said)

        code, _, upgraded = run("0.1.4", method="uvx")  # not a uv tool install: say how instead
        self.assertIn("not installed with `uv tool`", code)
        self.assertFalse(upgraded)

    def test_check_is_cached_and_can_be_turned_off(self):
        from agent_memory import config

        u = self.update
        with (
            mock.patch.object(u, "current", return_value="0.1.3"),
            mock.patch.object(u, "how_installed", return_value="uv-tool"),
            mock.patch.object(u, "fetch_latest", return_value="0.1.4") as fetch,
        ):
            first = u.status()
            self.assertEqual((first["latest"], first["available"], first["oneClick"]), ("0.1.4", True, True))
            u.status()
            self.assertEqual(fetch.call_count, 1)  # kept for a day
            config.save({"check_updates": False})
            (config.CONFIG_DIR / u.CACHE_NAME).unlink()
            off = u.status()
            self.assertEqual((off["latest"], off["auto"], fetch.call_count), (None, False, 1))
            self.assertEqual(u.status(force=True)["latest"], "0.1.4")  # Check now still asks
            self.assertEqual(fetch.call_count, 2)

    def test_upgrade_needs_a_uv_tool_install(self):
        with mock.patch.object(self.update, "how_installed", return_value="other"):
            self.assertFalse(self.update.upgrade()["ok"])

    def test_upgrade_runs_uv_then_mem_install(self):
        u = self.update
        done = lambda out="": subprocess.CompletedProcess([], 0, out, "")  # noqa: E731
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return done("0.1.4\n") if "-c" in cmd else done()

        with (
            mock.patch.object(u, "how_installed", return_value="uv-tool"),
            mock.patch.object(u, "current", return_value="0.1.3"),
            mock.patch.object(u.shutil, "which", return_value="/bin/uv"),
            mock.patch.object(u.subprocess, "run", side_effect=run),
        ):
            res = u.upgrade()
        self.assertEqual((res["ok"], res["from"], res["to"], res["changed"]), (True, "0.1.3", "0.1.4", True))
        self.assertEqual(calls[0], ["/bin/uv", "tool", "upgrade", u.PACKAGE])
        self.assertEqual(calls[-1][1:], ["-m", "agent_memory", "install"])

    def test_a_pinned_install_is_installed_again_without_the_pin(self):
        u = self.update
        env = ROOT / "uv-tool-env"
        env.mkdir(exist_ok=True)
        receipt = env / "uv-receipt.toml"

        def args(text=None):
            receipt.unlink(missing_ok=True)
            if text:
                receipt.write_text(text)
            with mock.patch.object(u.sys, "prefix", str(env)):
                return u.upgrade_args()

        mem = 'entrypoints = [{ name = "mem", install-path = "/bin/mem", from = "agent-memory-git" }]\n'
        plain = '[tool]\nrequirements = [{ name = "agent-memory-git", extras = ["ui"] }]\n' + mem
        pinned = (
            '[tool]\nrequirements = [{ name = "agent-memory-git", extras = ["ui"], specifier = "==0.1.3" },'
            ' { name = "extra-pkg", specifier = ">=1" }]\npython = "3.11"\n' + mem
        )
        upgrade = ["tool", "upgrade", u.PACKAGE]
        self.assertEqual(args(plain), upgrade)
        self.assertEqual(
            args(pinned),
            ["tool", "install", "--upgrade", "agent-memory-git[ui]", "--python", "3.11", "--with", "extra-pkg>=1"],
        )
        # what a plain install could lose stays with uv tool upgrade, which then reports the pin
        self.assertEqual(args(pinned + '[tool.options]\nindex-url = "https://example.org/simple"\n'), upgrade)
        self.assertEqual(args(), upgrade)

    def test_an_update_that_installs_nothing_says_so(self):
        from agent_memory import config

        u = self.update
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess([], 0, "0.1.3\n" if "-c" in cmd else "Nothing to upgrade\n", "")

        def upgrade(latest):
            (config.CONFIG_DIR / u.CACHE_NAME).write_text(json.dumps({"latest": latest}))
            with (
                mock.patch.object(u, "how_installed", return_value="uv-tool"),
                mock.patch.object(u, "current", return_value="0.1.3"),
                mock.patch.object(u.shutil, "which", return_value="/bin/uv"),
                mock.patch.object(u.subprocess, "run", side_effect=run),
            ):
                return u.upgrade()

        missed = upgrade("0.1.4")
        self.assertEqual((missed["ok"], missed["changed"], missed["to"]), (False, False, "0.1.3"))
        self.assertIn("0.1.4", missed["error"])
        self.assertIn("Nothing to upgrade", missed["log"])
        current = upgrade("0.1.3")
        self.assertEqual((current["ok"], current["changed"], current["error"]), (True, False, None))
        self.assertNotIn(["-m", "agent_memory", "install"], [c[1:] for c in calls])  # nothing to refresh

    def test_restart_keeps_the_token_and_stops_serving(self):
        import threading
        import urllib.request

        from agent_memory import ui, ui_server

        data = ROOT / "restart-data"
        install.init_data(data)
        os.environ[ui_server.RESTART_TOKEN] = "kept-token"
        with mock.patch.object(ui, "model_ready", return_value=False):
            server = ui_server.make_server(data, port=0, semantic=False)
        self.assertEqual(server.token, "kept-token")
        self.assertNotIn(ui_server.RESTART_TOKEN, os.environ)
        loop = threading.Thread(target=server.serve_forever, daemon=True)
        loop.start()
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/api/restart",
            data=b"{}",
            headers={"X-Mem-Token": "kept-token", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as r:
            self.assertEqual(json.loads(r.read()), {"restarting": True})
        loop.join(5)
        self.assertFalse(loop.is_alive())
        self.assertTrue(server.restart)
        server.server_close()


class DoctorTest(unittest.TestCase):
    def test_only_recent_hook_errors_count(self):
        import datetime as dt

        log = (
            "2026-10-01T10:00:00+08:00 ERROR in hook stop (codex):\nTraceback ...\n"
            "2026-10-14T09:00:00+08:00 flush claude-code-x: promoted=1 committed=True\n"
            "2026-10-14T10:00:00+08:00 ERROR in ui /api/state:\nConnectionResetError\n"
            "2026-10-14T11:00:00+08:00 ERROR in hook session-start (claude-code):\nTraceback ...\n"
        )
        now = dt.datetime.fromisoformat("2026-10-15T12:00:00+08:00")
        self.assertEqual(
            install.recent_hook_errors(log, now), ["2026-10-14T11:00:00+08:00 hook session-start (claude-code)"]
        )
        self.assertEqual(install.recent_hook_errors(log, now + dt.timedelta(days=30)), [])

    def test_a_data_repository_without_a_remote_is_fine(self):
        from agent_memory import config

        data = ROOT / "doctor-no-remote"
        install.init_data(data)
        with mock.patch.object(config, "data_dir", return_value=data):
            checks = dict((text, ok) for ok, text in install.doctor_checks())
        self.assertIs(checks.get("no remote: memories stay on this machine"), True)

    def test_doctor_exits_non_zero_when_a_check_fails(self):
        from agent_memory import cli

        for checks, code in (([(True, "a"), (True, "b")], 0), ([(True, "a"), (False, "b")], 1)):
            with (
                mock.patch.object(install, "doctor_checks", return_value=checks),
                mock.patch("sys.stdout", io.StringIO()),
            ):
                self.assertEqual(cli.main(["doctor"]), code)


class PackagingTest(unittest.TestCase):
    def test_hooks_run_the_package_with_python_m(self):
        from agent_memory import config

        cmd = config.mem_command()
        self.assertTrue(Path(cmd[0]).samefile(sys.executable))
        self.assertEqual(cmd[1:], ["-m", "agent_memory"])

    def test_hooks_name_the_python_beside_the_interpreter_when_it_is_the_same_file(self):
        from agent_memory import config

        venv, other, bare = (ROOT / "bins" / d for d in ("venv", "other", "bare"))
        for d in (venv, other, bare):
            d.mkdir(parents=True)
            (d / "python3.11").write_text("")
        (venv / "python").symlink_to("python3.11")  # how a venv lays them out
        (venv / "python3").symlink_to("python")
        (other / "python").write_text("")  # a different interpreter
        cases = {venv / "python3": venv / "python", venv / "python": venv / "python"}
        cases |= {other / "python3.11": other / "python3.11", bare / "python3.11": bare / "python3.11"}
        for started, expected in cases.items():
            with mock.patch.object(config.sys, "executable", str(started)):
                self.assertEqual(config.mem_command()[0], str(expected), started)

    def test_protocol_ships_inside_the_package(self):
        from agent_memory import config

        self.assertEqual(config.PROTOCOL.parent, config.PACKAGE_DIR)
        self.assertIn("# Shared memory", config.PROTOCOL.read_text())


class SyncTest(unittest.TestCase):
    def test_two_machines_converge(self):
        from agent_memory import gitsync

        bare = ROOT / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        install.init_data(DATA)
        gitsync.git(DATA, "remote", "add", "origin", str(bare))
        gitsync.git(DATA, "push", "-q", "-u", "origin", "main")
        other = ROOT / "machine-b"
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)

        for repo, name in ((DATA, "from-a"), (other, "from-b")):
            path = repo / "memories" / "2026" / "10" / f"{name}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"---\nid: {name}\ntype: user\nscope: global\n---\n{name}\n")
            gitsync.commit(repo, f"memory: {name}")

        self.assertTrue(gitsync.sync(DATA))
        self.assertTrue(gitsync.sync(other))
        self.assertTrue(gitsync.sync(DATA))
        for repo in (DATA, other):
            names = {p.stem for p in (repo / "memories").rglob("*.md")}
            self.assertTrue({"from-a", "from-b"} <= names, repo)
        gitsync.git(DATA, "remote", "remove", "origin")


CONFIG_TOML = """model = "m"

[features]
memories = true

[memories]
generate_memories = true
use_memories = true

[hooks.state]

[hooks.state."/x/hooks.json:stop:0:0"]
enabled = false

[[skills.config]]
path = "/x/SKILL.md"
"""

HOOKS_JSON = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "otter Stop"}]}]}}

SETTINGS = {
    "permissions": {"allow": ["Bash(ls:*)"]},
    "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "other"}]}]},
}

# what Cursor's command-line agent keeps, among much else, once it has run
CURSOR_CLI = {"permissions": {"allow": ["Shell(ls)"], "deny": []}, "version": 1, "editor": {"vimMode": False}}

# on one line and with no newline at its end, as another tool that keeps hooks in this file writes it
CURSOR_HOOKS = (
    '{"version":1,"hooks":{"sessionStart":[{"command":"otter sessionStart 2>/dev/null || true"}],'
    '"preToolUse":[{"command":"otter preToolUse"}]}}'
)


class InstallTest(unittest.TestCase):
    def setUp(self):
        install.init_data(DATA)
        for d in (install.CLAUDE_DIR, install.CODEX_DIR):
            d.mkdir(parents=True, exist_ok=True)
        (install.CLAUDE_DIR / "settings.json").write_text(json.dumps(SETTINGS, indent=2) + "\n")
        (install.CODEX_DIR / "config.toml").write_text(CONFIG_TOML)
        (install.CODEX_DIR / "hooks.json").write_text(json.dumps(HOOKS_JSON, indent=2) + "\n")
        (install.CODEX_DIR / "AGENTS.md").write_text("")
        install.CURSOR_DIR.mkdir(parents=True, exist_ok=True)
        (install.CURSOR_DIR / "hooks.json").write_text(CURSOR_HOOKS)
        (install.CURSOR_DIR / "cli-config.json").write_text(json.dumps(CURSOR_CLI, indent=2) + "\n")
        (install.CLAUDE_DIR / "CLAUDE.md").unlink(missing_ok=True)  # left by a test that failed before uninstalling
        install.STATE_FILE.unlink(missing_ok=True)

    def snapshot(self):
        files = [
            install.CLAUDE_DIR / "settings.json",
            install.CLAUDE_DIR / "CLAUDE.md",
            install.CODEX_DIR / "config.toml",
            install.CODEX_DIR / "hooks.json",
            install.CODEX_DIR / "AGENTS.md",
            install.CURSOR_DIR / "hooks.json",
            install.CURSOR_DIR / "cli-config.json",
        ]
        return {str(f): f.read_text() if f.exists() else None for f in files}

    def test_install_uninstall_round_trip(self):
        before = self.snapshot()
        rc = ROOT / "zshrc"
        rc.write_text("export FOO=1\n")
        rc_before = rc.read_text()
        with (
            mock.patch.object(install, "LOCAL_BIN", ROOT / "bin" / "mem"),
            mock.patch.object(install, "_login_path", return_value=["/usr/bin"]),
            mock.patch.object(install, "_rc_file", return_value=rc),
            mock.patch("sys.stdout", io.StringIO()),
        ):
            install.install()
            mid = self.snapshot()
            settings = json.loads(mid[str(install.CLAUDE_DIR / "settings.json")])
            self.assertIs(settings["autoMemoryEnabled"], False)
            self.assertEqual(len(settings["hooks"]["SessionStart"]), 2)
            import tomllib

            toml = tomllib.loads(mid[str(install.CODEX_DIR / "config.toml")])
            self.assertIs(toml["memories"]["use_memories"], False)
            self.assertIn(str(DATA), toml["sandbox_workspace_write"]["writable_roots"])
            self.assertEqual(toml["skills"]["config"][0]["path"], "/x/SKILL.md")
            self.assertIn("Shared memory", mid[str(install.CODEX_DIR / "AGENTS.md")])
            from agent_memory import config

            self.assertIn(f"@{config.PROTOCOL_COPY}", mid[str(install.CLAUDE_DIR / "CLAUDE.md")])
            self.assertEqual(config.PROTOCOL_COPY.read_text(), config.PROTOCOL.read_text())
            hook = settings["hooks"]["SessionStart"][-1]["hooks"][0]["command"]
            self.assertTrue(hook.endswith("hook session-start --tool claude-code"), hook)
            self.assertIn(" -m agent_memory hook ", hook)
            hook = settings["hooks"]["UserPromptSubmit"][-1]["hooks"][0]["command"]
            self.assertTrue(hook.endswith("hook prompt --tool claude-code || true"), hook)
            codex = json.loads(mid[str(install.CODEX_DIR / "hooks.json")])["hooks"]["UserPromptSubmit"]
            self.assertEqual(codex[-1]["hooks"][0]["additionalContextLimit"], 0)
            raw = mid[str(install.CURSOR_DIR / "hooks.json")]
            self.assertNotIn("\n", raw)  # still one line: the file is another tool's too
            cursor = json.loads(raw)["hooks"]
            ours = ["beforeSubmitPrompt", "stop", "sessionEnd", "preCompact"]
            self.assertEqual(list(cursor), ["sessionStart", "preToolUse", *ours])
            self.assertEqual(cursor["preToolUse"], [{"command": "otter preToolUse"}])
            self.assertEqual(cursor["sessionStart"][0], {"command": "otter sessionStart 2>/dev/null || true"})
            events = {"sessionStart": "session-start", "beforeSubmitPrompt": "prompt", "stop": "stop"}
            for event, name in {**events, "sessionEnd": "session-end", "preCompact": "compact"}.items():
                hook = cursor[event][-1]["command"]  # `|| true`: Cursor takes exit 2 from a hook as a refusal
                self.assertTrue(hook.endswith(f" -m agent_memory hook {name} --tool cursor || true"), hook)
            cli_config = json.loads(mid[str(install.CURSOR_DIR / "cli-config.json")])
            # its command-line agent may write memories unasked; all else in its config is as it was
            self.assertEqual(cli_config["permissions"], {"allow": ["Shell(ls)", f"Write({DATA}/**)"], "deny": []})
            self.assertEqual({**cli_config, "permissions": CURSOR_CLI["permissions"]}, CURSOR_CLI)
            with mock.patch("sys.stdin", io.StringIO("{}")):  # an event from a newer install is not refused
                self.assertEqual(cli.main(["hook", "later-event", "--tool", "codex"]), 0)
            self.assertIn(install.PATH_LINE, rc.read_text())

            install.install()  # idempotent
            self.assertEqual(self.snapshot(), mid)

            # tools keep writing their own state while we are installed
            cfg = install.CODEX_DIR / "config.toml"
            cfg.write_text(cfg.read_text() + '\n[projects."/new"]\ntrust_level = "trusted"\n')

            # an older install recorded ~/.local/bin/mem; now that uv owns it, it must survive
            live = ROOT / "bin" / "mem"
            live.parent.mkdir(parents=True, exist_ok=True)
            (ROOT / "uv-mem").write_text("#!/bin/sh\n")
            live.unlink(missing_ok=True)
            live.symlink_to(ROOT / "uv-mem")
            st = json.loads(install.STATE_FILE.read_text())
            install.STATE_FILE.write_text(json.dumps({**st, "local_bin": str(live)}))

            install.uninstall()
            self.assertTrue(live.is_symlink())
        after = self.snapshot()
        self.assertFalse(config.PROTOCOL_COPY.exists())
        self.assertEqual(rc.read_text(), rc_before)
        for path, text in before.items():
            if path.endswith("config.toml"):
                self.assertEqual(after[path], text + '\n[projects."/new"]\ntrust_level = "trusted"\n')
            else:
                self.assertEqual(after[path], text, path)

    def test_cursor_with_no_hooks_file_gets_one_and_uninstall_takes_it_away(self):
        hooks_file = install.CURSOR_DIR / "hooks.json"
        hooks_file.unlink()

        def cursor_checks():
            return {text: ok for ok, text in install.doctor_checks() if text.startswith("Cursor ")}

        cli_config = install.CURSOR_DIR / "cli-config.json"
        may_write = "Cursor's command-line agent may write memories (else run `mem install`)"

        with (
            mock.patch.object(install, "_login_path", return_value=None),
            mock.patch("sys.stdout", io.StringIO()) as said,
        ):
            install.install(cursor=False)  # mem install --no-cursor
            self.assertFalse(hooks_file.exists())
            self.assertNotIn("Cursor: ", said.getvalue())  # no note about a tool it left alone
            self.assertEqual(cursor_checks(), {})

            install.install()
            doc = json.loads(hooks_file.read_text())
            events = ["sessionStart", "beforeSubmitPrompt", "stop", "sessionEnd", "preCompact"]
            self.assertEqual((doc["version"], list(doc["hooks"])), (1, events))
            self.assertIn("Cursor: chats have the memory from their next message.", said.getvalue())
            hooks = [f"Cursor {event} hook" for event in events]
            self.assertEqual(cursor_checks(), dict.fromkeys(hooks, True))

            del doc["hooks"]["stop"]  # something rewrote the file without our hook
            hooks_file.write_text(json.dumps(doc))
            self.assertEqual(cursor_checks(), {**dict.fromkeys(hooks, True), "Cursor stop hook": False})
            install.install()
            self.assertEqual(cursor_checks(), dict.fromkeys(hooks, True))

            self.assertIs(dict((text, ok) for ok, text in install.doctor_checks())[may_write], True)
            install.uninstall()
            self.assertFalse(hooks_file.exists())  # it held nothing but ours

            # its command-line agent: permissions its config never had are made, and go again
            cli_config.write_text(json.dumps({"version": 1}))
            install.install()
            self.assertEqual(
                json.loads(cli_config.read_text())["permissions"], {"allow": [f"Write({DATA}/**)"], "deny": []}
            )
            cli_config.write_text(json.dumps({"version": 1, "permissions": {"allow": [], "deny": []}}))  # it lost them
            self.assertIs(dict((text, ok) for ok, text in install.doctor_checks())[may_write], False)
            install.install()
            install.uninstall()
            self.assertEqual(json.loads(cli_config.read_text()), {"version": 1})

            cli_config.unlink()  # the agent never ran here: no config is made for it, and there is nothing to check
            install.install()
            self.assertFalse(cli_config.exists())
            self.assertNotIn(may_write, [text for _, text in install.doctor_checks()])
            install.uninstall()

    def test_cursor_alone_still_gets_the_full_protocol_to_read(self):
        from agent_memory import config

        with mock.patch.object(install, "_login_path", return_value=None), mock.patch("sys.stdout", io.StringIO()):
            install.install(claude=False, codex=False)
            self.assertEqual(config.PROTOCOL_COPY.read_text(), config.PROTOCOL.read_text())  # its digest names it
            checks = {text: ok for ok, text in install.doctor_checks()}
            self.assertIs(checks["Cursor's PROTOCOL.md copy is current (else run `mem install`)"], True)
            self.assertEqual([text for text in checks if text.startswith(("Claude", "Codex"))], [])
            install.uninstall()
        self.assertFalse(config.PROTOCOL_COPY.exists())
        self.assertEqual((install.CURSOR_DIR / "hooks.json").read_text(), CURSOR_HOOKS)

    def test_the_preview_of_a_one_line_file_can_be_read(self):
        def shown(path, new):
            plan = install.Plan()
            plan.edit(path, new)
            with mock.patch("sys.stdout", io.StringIO()) as out:
                plan.show()
            return out.getvalue()

        hooks = ROOT / "one-line.json"  # as another tool writes it: one line, no newline at its end
        hooks.write_text('{"version":1,"hooks":{"stop":[{"command":"theirs"}]}}')
        text = shown(hooks, '{"version":1,"hooks":{"stop":[{"command":"theirs"},{"command":"ours"}]}}')
        self.assertIn("(shown indented; the file stays on one line)", text)
        self.assertIn('+        "command": "ours"\n', text)
        self.assertIn('     "stop": [\n', text)  # with enough around it to tell which hook it is
        self.assertEqual(hooks.read_text(), '{"version":1,"hooks":{"stop":[{"command":"theirs"}]}}')

        note = ROOT / "no-newline.txt"  # any other file whose last line has no newline: a line for each side
        note.write_text("old")
        self.assertIn("-old\n+new\n", shown(note, "new"))

    def test_a_json_file_keeps_its_layout(self):
        doc = {"version": 1, "hooks": {"stop": [{"command": "x"}]}}
        for text in (
            '{"version":1,"hooks":{"stop":[{"command":"x"}]}}',
            '{"version": 1, "hooks": {"stop": [{"command": "x"}]}}\n',
            json.dumps(doc, indent=4) + "\n",
            json.dumps(doc, indent="\t"),
        ):
            self.assertEqual(install._json_like(text, json.loads(text)), text)
        self.assertEqual(install._json_like(None, doc), json.dumps(doc, indent=2) + "\n")


class ProfilesTest(unittest.TestCase):
    """Profiles: several data repositories, one active; sessions use it, running ones from their next message."""

    def setUp(self):
        from agent_memory import config

        self.saved = config.CONFIG_FILE.read_text() if config.CONFIG_FILE.exists() else None
        self.root = ROOT / f"profiles-{self._testMethodName}"
        shutil.rmtree(self.root, ignore_errors=True)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_MEMORY_DATA", None)  # the tests elsewhere pin the folder; profiles need it free
        self.personal, self.work = self.root / "personal", self.root / "work"
        install.init_repo(self.personal)
        config.save({"data_dir": str(self.personal)})

    def tearDown(self):
        from agent_memory import config

        if self.saved is None:
            config.CONFIG_FILE.unlink(missing_ok=True)
        else:
            config.CONFIG_FILE.write_text(self.saved)

    def test_add_switch_and_remove(self):
        from agent_memory import config, profiles

        found, active = profiles.listing()
        self.assertEqual((list(found), active), (["default"], "default"))  # from before profiles: one, implicit
        home = found["default"]["name"]
        self.assertTrue(profiles.generated(home))
        self.assertEqual(profiles.listing()[0]["default"]["name"], home)  # its name comes from its folder
        self.assertIsNone(profiles.active_name())

        pid, note = profiles.add(self.work)
        work = profiles.listing()[0][pid]["name"]
        self.assertEqual(note, "Created a new memory repository.")
        self.assertTrue(profiles.generated(work) and work != home)
        self.assertEqual(pid, work.lower().replace(" ", "-"))
        self.assertTrue((self.work / ".git").is_dir() and (self.work / "memories").is_dir())
        self.assertEqual(config.data_dir(), self.work)
        self.assertEqual(config.load()["data_dir"], str(self.work))  # what older versions and the hooks read
        self.assertEqual(profiles.active_name(), work)
        self.assertEqual(profiles.dirs(), [self.work, self.personal])

        self.assertEqual(profiles.use(home.upper()), "default")  # by name, in any case, with a space or a dash
        self.assertEqual(config.data_dir(), self.personal)
        self.assertEqual(profiles.use(pid), pid)

        self.assertEqual(profiles.remove(pid), "default")  # removing the active one switches to another
        self.assertEqual(config.data_dir(), self.personal)
        self.assertTrue((self.work / ".git").is_dir())  # the folder is left alone
        with self.assertRaises(profiles.ProfileError):
            profiles.remove("default")  # never the last one

    def test_switching_says_what_it_means_for_running_sessions(self):
        from agent_memory import config, profiles

        def use(profile):
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                cli.main(["profile", "use", profile])
            return out.getvalue()

        pid, _ = profiles.add(self.work)
        said = use("default")
        self.assertIn("running ones switch with their next message", said)
        self.assertIn(cli.SWITCH_NOTE, said)
        config.save({**config.load(), "switch_note": False})  # what Don't show this again sets
        said = use(pid)
        self.assertIn("running ones switch with their next message", said)
        self.assertNotIn(cli.SWITCH_NOTE, said)

        def remove(profile):
            out = io.StringIO()
            with mock.patch("sys.stdout", out), mock.patch("agent_memory.install.refresh_access", return_value=[]):
                cli.main(["profile", "remove", profile])
            return out.getvalue()

        other, _ = profiles.add(self.root / "third", switch=False)
        said = remove(other)  # not the active one: nothing switches, so nothing is said about switching
        self.assertIn("is left as it is", said)
        self.assertNotIn("running ones switch", said)
        self.assertIn("running ones switch", remove(pid))  # the active one: sessions move to another

    def test_names_are_picked_not_given(self):
        from agent_memory import profiles

        taken = profiles.listing()[0]["default"]["name"]
        pid, _ = profiles.add(self.work, name=taken)  # one a profile has: another is picked
        self.assertNotEqual(profiles.listing()[0][pid]["name"], taken)
        pid, _ = profiles.add(self.root / "other", name="Mr Work")  # not one of ours either
        self.assertTrue(profiles.generated(profiles.listing()[0][pid]["name"]))
        pid, _ = profiles.add(self.root / "third", name="Quiet Harbor")
        self.assertEqual(profiles.listing()[0][pid]["name"], "Quiet Harbor")  # the one the page showed
        self.assertEqual(len({p["name"] for p in profiles.listing()[0].values()}), 4)

    def test_folders_it_takes_and_refuses(self):
        from agent_memory import config, gitsync, profiles

        bare = self.root / "work.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        work, note = profiles.add(self.work, remote=str(bare))
        self.assertIn("pushed it to the empty remote", note)
        self.assertEqual(
            gitsync.git(bare, "rev-parse", "main").stdout, gitsync.git(self.work, "rev-parse", "HEAD").stdout
        )
        laptop, note = profiles.add(self.root / "clone", remote=str(bare), switch=False)
        self.assertEqual(note, "Cloned the remote.")
        self.assertTrue((self.root / "clone" / "README.md").is_file())
        self.assertEqual(profiles.listing()[1], work)  # switch=False

        code = self.root / "code"
        make_repo(code)
        (code / "main.py").write_text("print()\n")
        (self.root / "notes").mkdir()
        (self.root / "notes" / "todo.txt").write_text("x\n")
        before = config.load()
        for name, folder, remote in [
            ("Again", self.work, None),  # a folder a profile has
            ("Rel", Path("relative/folder"), None),
            ("Code", code, None),  # a git repository that is not a memory repository
            ("Notes", self.root / "notes", None),  # files that are not a repository
            ("Opt", self.root / "opt", "--upload-pack=touch x"),
            ("Gone", self.root / "gone", str(self.root / "missing.git")),
        ]:
            with self.subTest(name), self.assertRaises(profiles.ProfileError):
                profiles.add(folder, remote=remote)
        self.assertEqual(config.load(), before)
        for folder in ("opt", "gone"):
            self.assertFalse((self.root / folder).exists(), folder)

        shutil.rmtree(self.root / "clone")
        with self.assertRaises(profiles.ProfileError):
            profiles.use(laptop)  # its folder is gone

    def test_running_sessions_follow_the_active_profile(self):
        from agent_memory import profiles

        def fact(sdir, name):
            (sdir / f"{name}.md").write_text(
                f"---\nname: {name}\ntype: project\nscope: global\ndescription: {name}\n---\nFact.\n", "utf-8"
            )

        def context(out):
            return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

        pid, _ = profiles.add(self.work)
        found = profiles.listing()[0]
        work, personal = found[pid]["name"], found["default"]["name"]
        payload = {"session_id": "s-run", "cwd": str(self.root), "prompt": "go on"}
        text = context(run_hook("session-start", "codex", payload))
        self.assertIn(f"profile: {work} ", text)
        in_work = capture.session_dir(self.work, "codex", "s-run")
        self.assertIn(str(in_work), text)
        self.assertEqual(run_hook("prompt", "codex", payload), "")  # nothing changed, nothing said
        fact(in_work, "before")  # staged under the work index, before the switch

        profiles.use("default")  # the user switches while the session runs
        text = context(run_hook("prompt", "codex", payload))
        self.assertTrue(text.startswith(hooks.SWITCHED))
        self.assertIn(f"profile: {personal} ", text)
        in_personal = capture.session_dir(self.personal, "codex", "s-run")
        self.assertIn(str(in_personal), text)
        self.assertEqual(run_hook("prompt", "codex", payload), "")  # said once
        fact(in_personal, "after")

        run_hook("stop", "codex", payload)  # each memory lands in the profile it was staged in
        self.assertEqual([m["name"] for m in store.load_all(self.work)], ["before"])
        self.assertEqual([m["name"] for m in store.load_all(self.personal)], ["after"])

        profiles.use(pid)  # and back: the work index again, though its folder was there all along
        self.assertIn(f"profile: {work} ", context(run_hook("prompt", "codex", payload)))
        text = context(run_hook("session-start", "codex", {**payload, "source": "compact"}))
        self.assertIn(f"profile: {work} ", text)  # compaction loads the active profile too

        self.assertEqual(run_hook("prompt", "codex", {"session_id": "s-new", "cwd": str(self.root)}), "")

    def test_a_cursor_chat_follows_the_active_profile(self):
        from agent_memory import profiles

        pid, _ = profiles.add(self.work)
        found = profiles.listing()[0]
        work, personal = found[pid]["name"], found["default"]["name"]
        chat = cursor_payload("c-run", "beforeSubmitPrompt", [str(self.root)], prompt="go on", composer_mode="agent")
        text = cursor_context(run_hook("prompt", "cursor", chat))  # its first message: the index, and no notice
        self.assertTrue(text.startswith("# Shared memory\n"))
        self.assertIn(f"profile: {work} ", text)
        self.assertEqual(run_hook("prompt", "cursor", chat), "")

        profiles.use("default")  # the user switches while the chat is open
        text = cursor_context(run_hook("prompt", "cursor", chat))
        self.assertTrue(text.startswith(hooks.SWITCHED + "# Shared memory\n"))
        self.assertIn(f"profile: {personal} ", text)
        self.assertIn(str(capture.session_dir(self.personal, "cursor", "c-run")), text)
        self.assertEqual(run_hook("prompt", "cursor", chat), "")  # said once

        profiles.use(pid)  # and back: the work index again, though this chat had it with its first message
        text = cursor_context(run_hook("prompt", "cursor", chat))
        self.assertTrue(text.startswith(hooks.SWITCHED + "# Shared memory\n"))
        self.assertIn(f"profile: {work} ", text)
        self.assertEqual(run_hook("prompt", "cursor", chat), "")

    def test_init_points_the_active_profile(self):
        from agent_memory import config, profiles

        profiles.add(self.work)
        with mock.patch("sys.stdout", io.StringIO()):
            install.init_data(self.personal)  # a folder a profile has: that profile becomes active
            self.assertEqual(profiles.listing()[1], "default")
            install.init_data(self.root / "moved")  # a new folder: the active profile moves there
        self.assertEqual(profiles.listing()[0]["default"]["data_dir"], str(self.root / "moved"))
        self.assertEqual(config.data_dir(), self.root / "moved")

    def test_agents_can_reach_every_profile(self):
        import tomllib

        from agent_memory import profiles

        for d in (install.CLAUDE_DIR, install.CODEX_DIR):
            d.mkdir(parents=True, exist_ok=True)
        (install.CLAUDE_DIR / "settings.json").write_text(json.dumps(SETTINGS, indent=2) + "\n")
        (install.CODEX_DIR / "config.toml").write_text(CONFIG_TOML)
        (install.CODEX_DIR / "hooks.json").write_text(json.dumps(HOOKS_JSON, indent=2) + "\n")
        (install.CODEX_DIR / "AGENTS.md").write_text("")
        install.CURSOR_DIR.mkdir(parents=True, exist_ok=True)
        (install.CURSOR_DIR / "cli-config.json").write_text(json.dumps(CURSOR_CLI, indent=2) + "\n")
        install.STATE_FILE.unlink(missing_ok=True)
        self.assertEqual(install.refresh_access(), [])  # nothing before `mem install`

        def reach():
            allow = json.loads((install.CLAUDE_DIR / "settings.json").read_text())["permissions"]["allow"]
            roots = tomllib.loads((install.CODEX_DIR / "config.toml").read_text())["sandbox_workspace_write"]
            cursor = json.loads((install.CURSOR_DIR / "cli-config.json").read_text())["permissions"]["allow"]
            return (
                {d.name for d in (self.personal, self.work) if f"Edit({install._home_rel(d)}/**)" in allow},
                {d.name for d in (self.personal, self.work) if str(d) in roots.get("writable_roots", [])},
                {d.name for d in (self.personal, self.work) if f"Write({d}/**)" in cursor},
            )

        with (
            mock.patch.object(install, "_login_path", return_value=None),
            mock.patch("sys.stdout", io.StringIO()),
        ):
            install.install()
            self.assertEqual(reach(), ({"personal"}, {"personal"}, {"personal"}))
            profiles.add(self.work)
            hooks_before = (install.CODEX_DIR / "hooks.json").read_text()
            self.assertEqual(install.refresh_access(), ["Claude Code", "Codex", "Cursor"])
            self.assertEqual(reach(), ({"personal", "work"}, {"personal", "work"}, {"personal", "work"}))
            self.assertEqual((install.CODEX_DIR / "hooks.json").read_text(), hooks_before)  # no new trust prompt
            profiles.remove("default")
            install.refresh_access()
            self.assertEqual(reach(), ({"work"}, {"work"}, {"work"}))

            state = json.loads(install.STATE_FILE.read_text())  # as an install from before profiles recorded it
            state["codex.writable_root"] = state.pop("codex.writable_roots")[0]
            install.STATE_FILE.write_text(json.dumps(state))
            install.uninstall()
        settings = json.loads((install.CLAUDE_DIR / "settings.json").read_text())
        self.assertEqual(settings.get("permissions", {}).get("allow", []), SETTINGS["permissions"]["allow"])
        codex = tomllib.loads((install.CODEX_DIR / "config.toml").read_text())
        self.assertNotIn("sandbox_workspace_write", codex)  # it had none before install
        self.assertEqual(json.loads((install.CURSOR_DIR / "cli-config.json").read_text()), CURSOR_CLI)

    def test_page_switches_with_the_profile(self):
        from agent_memory import profiles, ui_server

        pid, _ = profiles.add(self.work, switch=False)
        server = ui_server.make_server(self.personal, port=0, semantic=False)
        try:
            r = ui_server.profile_use(server, {"id": pid})
            self.assertEqual(r["active"], pid)
            self.assertEqual(server.app.data, self.work)
            self.assertEqual([p["id"] for p in r["profiles"]], ["default", pid])
            self.assertTrue(profiles.generated(r["next"]))
            with self.assertRaises(ui_server.ApiError):
                ui_server.profile_add(server, {"folder": "relative"})
            os.environ["AGENT_MEMORY_DATA"] = str(self.personal)  # the demo: one folder, no profiles
            self.assertEqual(profiles.summary()["profiles"], [])
            with self.assertRaises(ui_server.ApiError) as e:
                ui_server.profile_use(server, {"id": "default"})
            self.assertEqual(e.exception.status, 409)
        finally:
            server.server_close()


if __name__ == "__main__":
    unittest.main()
