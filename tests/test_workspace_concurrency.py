import asyncio
import copy
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from notion_agent import workspace
from notion_agent.config import initial, load, save
from notion_agent.notion import value
from notion_agent.store import Store
from notion_agent.worker import Worker
from tests.test_worker import FakeNotion, page, rich


class SlowGitSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_git_does_not_block_loop_and_rechecks_new_jobs(self):
        worker = Worker.__new__(Worker)
        worker.config = SimpleNamespace(token_env="NOTION_TEST_TOKEN")
        worker.jobs = {"one": ({"page_id": "one", "workspace": "/one"}, None)}
        planned = {"workspace": "/candidate"}
        entered, release = threading.Event(), threading.Event()
        calls = []

        def slow_root(target, env=None):
            calls.append(target)
            if len(calls) == 1:
                entered.set()
                if not release.wait(5):
                    raise AssertionError("test did not release Git check")
            return Path("/candidate")

        def conflict(first, second, **kwargs):
            return second["page_id"] == "two"

        with patch.object(workspace, "worktree_root", side_effect=slow_root), \
                patch.object(workspace, "conflicts", side_effect=conflict):
            task = asyncio.create_task(worker.project_busy({"id": "candidate"}, planned))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                # This executes while the simulated Git call is still blocked.
                worker.jobs["two"] = ({"page_id": "two", "workspace": "/candidate"}, None)
            finally:
                release.set()
            self.assertTrue(await asyncio.wait_for(task, 2))
            self.assertGreaterEqual(len(calls), 2)


def _run_git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.check_output(
        [
            "git",
            "-c", "user.name=Test User",
            "-c", "user.email=test@example.com",
            "-c", "commit.gpgsign=false",
            "-c", "core.hooksPath=/dev/null",
            "-c", "protocol.file.allow=always",
            "-C", str(cwd),
            *args,
        ],
        env=env,
        text=True,
        stderr=subprocess.STDOUT,
    ).strip()


def _init_repo(path: Path, filename: str = "README.txt", content: str = "init\n") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(path, "init")
    (path / filename).write_text(content)
    _run_git(path, "add", filename)
    _run_git(path, "commit", "-m", "initial commit")
    return path


class WorkspaceConcurrencyUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()

    def tearDown(self):
        self.temp.cleanup()

    def test_same_git_worktree_conflicts_across_subdirs_symlinks_and_aliases(self):
        repo = _init_repo(self.base / "MyRepo")
        sub_a = repo / "pkg-a"
        sub_b = repo / "pkg-b"
        sub_a.mkdir()
        sub_b.mkdir()
        symlink_repo = self.base / "repo-link"
        symlink_repo.symlink_to(repo)

        self.assertTrue(workspace.conflicts(repo, repo))
        self.assertTrue(workspace.conflicts(repo, sub_a))
        self.assertTrue(workspace.conflicts(sub_a, sub_b))
        self.assertTrue(workspace.conflicts(sub_a, symlink_repo / "pkg-b"))

        # Case-insensitive volume alias check (e.g. macOS APFS).
        case_alias = self.base / "myrepo"
        if case_alias.exists() and case_alias.samefile(repo):
            self.assertTrue(workspace.conflicts(sub_a, case_alias / "pkg-b"))

    def test_different_git_worktrees_submodules_and_nested_repos_do_not_conflict(self):
        # Origin for submodule.
        sub_origin = _init_repo(self.base / "sub-origin", "sub.txt", "sub\n")

        # Parent repo with initialized submodule, ordinary nested repo, and manual worktrees.
        parent = _init_repo(self.base / "parent", "parent.txt", "parent\n")
        _run_git(parent, "submodule", "add", str(sub_origin), "libs/submod")
        _run_git(parent, "commit", "-m", "add submodule")

        submod = parent / "libs" / "submod"
        submod_a = submod / "a"
        submod_b = submod / "b"
        submod_a.mkdir()
        submod_b.mkdir()

        nested = _init_repo(parent / "nested", "nested.txt", "nested\n")
        nested_a = nested / "a"
        nested_b = nested / "b"
        nested_a.mkdir()
        nested_b.mkdir()

        wt1 = self.base / "wt1"
        wt2 = self.base / "wt2"
        _run_git(parent, "worktree", "add", "-b", "branch-wt1", str(wt1))
        _run_git(parent, "worktree", "add", "-b", "branch-wt2", str(wt2))
        (wt1 / "dir-a").mkdir()
        (wt1 / "dir-b").mkdir()
        (wt2 / "dir-a").mkdir()

        # Parent repo vs initialized submodule -> parallel; two subdirs in same submodule -> serial.
        self.assertFalse(workspace.conflicts(parent, submod))
        self.assertFalse(workspace.conflicts(parent, submod_a))
        self.assertTrue(workspace.conflicts(submod_a, submod_b))

        # Uninitialized submodule in wt1 (no .git inside wt1/libs/submod) resolves to wt1 -> serial with wt1.
        uninit_submod = wt1 / "libs" / "submod"
        self.assertTrue(uninit_submod.is_dir())
        self.assertFalse((uninit_submod / ".git").exists())
        self.assertTrue(workspace.conflicts(wt1, uninit_submod))
        self.assertTrue(workspace.conflicts(wt1 / "dir-a", uninit_submod))

        # Parent repo vs ordinary nested Git repo -> parallel; two subdirs in nested repo -> serial.
        self.assertFalse(workspace.conflicts(parent, nested))
        self.assertFalse(workspace.conflicts(parent, nested_a))
        self.assertTrue(workspace.conflicts(nested_a, nested_b))
        self.assertFalse(workspace.conflicts(submod, nested))

        # Main worktree vs manual worktrees, and different worktrees -> parallel.
        self.assertFalse(workspace.conflicts(parent, wt1))
        self.assertFalse(workspace.conflicts(wt1, wt2))
        self.assertFalse(workspace.conflicts(wt1 / "dir-a", wt2 / "dir-a"))
        # Different subdirs in the same manual worktree -> serial.
        self.assertTrue(workspace.conflicts(wt1, wt1 / "dir-a"))
        self.assertTrue(workspace.conflicts(wt1 / "dir-a", wt1 / "dir-b"))

    def test_uncreated_builtin_worktree_conflicts_logic(self):
        repo = _init_repo(self.base / "repo")
        # Place state_dir INSIDE the repo itself to verify uncreated worktrees still parallelize with main worktree.
        state_dir = repo / ".state"
        project_wt = {"path": str(repo), "workspace_provider": "worktree"}
        project_direct = {"path": str(repo), "workspace_provider": "direct"}

        plan_direct = workspace.plan(project_direct, state_dir, "card-direct")
        plan_wt1 = workspace.plan(project_wt, state_dir, "card-wt-1")
        plan_wt2 = workspace.plan(project_wt, state_dir, "card-wt-2")

        self.assertFalse(Path(plan_wt1["workspace"]).exists())
        self.assertFalse(Path(plan_wt2["workspace"]).exists())

        # Main worktree vs uncreated built-in worktree (even inside repo/.state) -> parallel.
        self.assertFalse(workspace.conflicts(plan_direct, plan_wt1))
        self.assertFalse(workspace.conflicts(plan_wt1, plan_direct))
        # Two uncreated built-in worktrees -> parallel.
        self.assertFalse(workspace.conflicts(plan_wt1, plan_wt2))

        # If an unexpected directory already occupies the planned worktree path inside repo/.state,
        # rev-parse walks up to repo so it conservatively serializes with repo.
        Path(plan_wt1["workspace"]).mkdir(parents=True)
        self.assertTrue(workspace.conflicts(plan_direct, plan_wt1))
        # During our own prepare, the directory can exist before .git is installed.
        preparing = {**plan_wt1, "workspace_preparing": True}
        self.assertFalse(workspace.conflicts(plan_direct, preparing))

    def test_non_git_and_mixed_fallback_to_directory_overlap_with_symlinks_and_aliases(self):
        plain = self.base / "PlainDir"
        plain_child = plain / "nested"
        plain_other = self.base / "OtherDir"
        plain_child.mkdir(parents=True)
        plain_other.mkdir()

        link_plain = self.base / "plain-link"
        link_plain.symlink_to(plain)

        # Non-Git same, parent-child, symlink, and independent checks.
        self.assertTrue(workspace.conflicts(plain, plain))
        self.assertTrue(workspace.conflicts(plain, plain_child))
        self.assertTrue(workspace.conflicts(plain, link_plain))
        self.assertTrue(workspace.conflicts(plain_child, link_plain))
        self.assertTrue(workspace.conflicts(plain, link_plain / "nested"))
        self.assertFalse(workspace.conflicts(plain, plain_other))
        self.assertFalse(workspace.conflicts(link_plain, plain_other))

        # Case-insensitive alias check (native on case-insensitive FS, plus explicit samefile alias test).
        alias_plain = self.base / "plaindir"
        if alias_plain.exists() and alias_plain.samefile(plain):
            self.assertTrue(workspace.conflicts(plain, alias_plain))
            self.assertTrue(workspace.conflicts(plain_child, alias_plain))

        # Cross-platform path alias check via samefile (e.g. bind mounts or case-insensitive volumes).
        fake_alias = self.base / "bind-alias"
        fake_alias.mkdir()
        real_samefile = Path.samefile

        def aliased_samefile(self_path, other_path):
            if {self_path, other_path} == {plain, fake_alias}:
                return True
            return real_samefile(self_path, other_path)

        with patch.object(Path, "samefile", aliased_samefile):
            self.assertTrue(workspace.conflicts(plain_child, fake_alias))

        # Mixed: Git repo nested inside a non-Git parent -> non-Git side has no Git worktree -> fallback to overlap.
        git_inside_plain = _init_repo(plain / "git-child")
        self.assertTrue(workspace.conflicts(plain, git_inside_plain))
        self.assertTrue(workspace.conflicts(git_inside_plain, plain))
        # Non-Git parent vs uncreated built-in worktree placed inside plain/.state -> fallback to overlap (serial).
        external_repo = _init_repo(self.base / "external-repo")
        plan_inside_plain = workspace.plan(
            {"path": str(external_repo), "workspace_provider": "worktree"},
            plain / ".state",
            "card-in-plain",
        )
        self.assertTrue(workspace.conflicts(plain, plan_inside_plain))
        # Independent Git repo vs independent non-Git dir -> parallel.
        self.assertFalse(workspace.conflicts(plain_other, external_repo))

        # Uncreated built-in worktree misconfigured on a non-Git root falls back to directory overlap.
        misconfigured_wt = workspace.plan({"path": str(plain), "workspace_provider": "worktree"}, plain / ".state", "bad")
        self.assertIsNone(workspace.worktree_root(misconfigured_wt))
        self.assertTrue(workspace.conflicts(plain, misconfigured_wt))

    def test_missing_git_binary_and_inherited_git_env_are_handled_safely(self):
        repo_a = _init_repo(self.base / "repo-a")
        sub_a = repo_a / "sub"
        sub_a.mkdir()
        repo_b = _init_repo(self.base / "repo-b")

        # Missing git binary falls back cleanly to directory overlap.
        no_git_env = {"PATH": ""}
        self.assertIsNone(workspace.git_toplevel(repo_a, env=no_git_env))
        self.assertTrue(workspace.conflicts(repo_a, sub_a, env=no_git_env))
        self.assertFalse(workspace.conflicts(repo_a, repo_b, env=no_git_env))

        # Inherited GIT_DIR / GIT_WORK_TREE must NOT redirect repo_b to repo_a.
        polluted_env = {**os.environ, "GIT_DIR": str(repo_a / ".git"), "GIT_WORK_TREE": str(repo_a)}
        self.assertEqual(workspace.git_toplevel(repo_b, env=polluted_env), repo_b)
        self.assertFalse(workspace.conflicts(repo_a, repo_b, env=polluted_env))


class RealRepoWorkerConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()

    def tearDown(self):
        self.temp.cleanup()

    def _make_worker(self, state_dir: Path, projects: dict, cards: list[dict], runner):
        config_path = self.base / "config.toml"
        data = initial()
        data.update(machine_id="test-machine", state_dir=str(state_dir))
        data["agents"]["Codex"]["command"] = "/usr/bin/true"
        data["projects"] = {}
        save(data, config_path)
        config = load(config_path)
        store = Store(config.state_dir)
        self.addCleanup(store.db.close)

        first = cards[0]
        notion = FakeNotion(first)
        for card in cards[1:]:
            notion.extra_pages[card["id"]] = card

        notion.project_property_type = "relation"
        notion.project_relation_target = "remote-projects"
        config.projects_data_source_id = "remote-projects"

        remote = {}
        for pid, spec in projects.items():
            remote[pid] = {
                "name": spec.get("name", pid),
                "path": str(spec["path"]),
                "machine_id": "test-machine",
                "notion_page_id": pid,
                "notion_last_edited_time": "v1",
                **({"worktree": spec["worktree"]} if "worktree" in spec else {}),
            }

        def project_props(entry):
            props = {
                "项目": {"type": "title", "title": rich(entry["name"])},
                "执行机器": {"type": "rich_text", "rich_text": rich(entry["machine_id"])},
                "本机目录": {"type": "rich_text", "rich_text": rich(entry["path"])},
            }
            if "worktree" in entry:
                props["Worktree"] = {"type": "checkbox", "checkbox": entry["worktree"]}
            return props

        def load_projects(source, machine, by_id=False):
            loaded = {}
            for pid, entry in remote.items():
                item = {k: v for k, v in copy.deepcopy(entry).items() if k != "worktree"}
                if "worktree" in entry:
                    item["workspace_provider"] = "worktree" if entry["worktree"] else None
                loaded[pid] = item
            return loaded

        notion.projects = load_projects
        orig_page = notion.page
        orig_body = notion.body

        def get_page(pid):
            if pid in remote:
                return {"last_edited_time": remote[pid]["notion_last_edited_time"], "properties": project_props(remote[pid])}
            return orig_page(pid)

        notion.page = get_page
        notion.body = lambda pid: "项目指令" if pid in remote else orig_body(pid)
        return Worker(config, notion, store, runner), notion, store, remote

    def _card(self, card_id: str, project_id: str, title: str = "任务") -> dict:
        card = page()
        card["id"] = card_id
        card["properties"]["任务"] = {"type": "title", "title": rich(title)}
        card["properties"]["项目"] = {"type": "relation", "relation": [{"id": project_id}]}
        card["properties"].pop("执行机器", None)
        return card

    async def test_real_repo_main_worktree_sibling_subdirs_and_uncreated_worktrees(self):
        repo = _init_repo(self.base / "repo")
        pkg_a = repo / "pkg-a"
        pkg_b = repo / "pkg-b"
        pkg_a.mkdir()
        pkg_b.mkdir()
        # Keep state_dir inside the repository to verify uncreated worktrees still run in parallel with main worktree.
        state_dir = repo / ".state"

        projects = {
            "proj-main-a": {"path": pkg_a, "worktree": False},
            "proj-main-b": {"path": pkg_b, "worktree": False},
            "proj-wt": {"path": repo, "worktree": True},
        }
        cards = [
            self._card("card-direct-a", "proj-main-a", "主工作区子目录A"),
            self._card("card-direct-b", "proj-main-b", "主工作区子目录B"),
            self._card("card-wt-1", "proj-wt", "独立 worktree 1"),
            self._card("card-wt-2", "proj-wt", "独立 worktree 2"),
        ]

        started, release = asyncio.Queue(), asyncio.Event()

        async def blocking_runner(config, run, store):
            started.put_nowait(run)
            await release.wait()
            run.update(exit_code=0, protocol_success=True, session_id=f"sess-{run['page_id']}",
                       answer='完成。\n{"task_outcome":"ready_for_review","tests":"ok","limitations":"无"}')

        worker, notion, store, _ = self._make_worker(state_dir, projects, cards, blocking_runner)
        await worker.scan(background=True)
        jobs = [job for _, job in worker.jobs.values()]
        try:
            runs = [await asyncio.wait_for(started.get(), 10) for _ in range(3)]
            self.assertEqual({r["page_id"] for r in runs}, {"card-direct-a", "card-wt-1", "card-wt-2"})
            # Same Git worktree sibling subdirectory MUST serialize.
            self.assertEqual(value(notion.card("card-direct-b"), "状态"), "待办")
            self.assertTrue(await worker.project_busy(notion.card("card-direct-b")))
            # Same Issue ALWAYS serializes.
            self.assertTrue(await worker.project_busy(notion.card("card-direct-a")))
            self.assertTrue(await worker.project_busy(notion.card("card-wt-1")))

            # Verify real Git worktrees were created and report their own toplevel.
            for run in runs:
                if run["page_id"].startswith("card-wt-"):
                    wt_dir = Path(run["workspace"])
                    self.assertTrue((wt_dir / ".git").is_file())
                    self.assertEqual(workspace.git_toplevel(wt_dir), wt_dir.resolve())
        finally:
            release.set()
            await asyncio.gather(*jobs)
            if worker.claim_notice_task:
                await worker.claim_notice_task

        # Once card-direct-a finishes, card-direct-b can run.
        release.set()
        await worker.scan(background=True)
        jobs2 = [job for _, job in worker.jobs.values()]
        run_b = await asyncio.wait_for(started.get(), 10)
        self.assertEqual(run_b["page_id"], "card-direct-b")
        await asyncio.gather(*jobs2)
        if worker.claim_notice_task:
            await worker.claim_notice_task
        self.assertEqual(value(notion.card("card-direct-b"), "状态"), "待我验收")

        # Verify reverse queue order: uncreated built-in worktree claimed first (inside repo/.state)
        # still allows a direct card on the main worktree to start in the same scan.
        repo2 = _init_repo(self.base / "repo-reverse")
        state_dir2 = repo2 / ".state"
        projects2 = {
            "proj-wt2": {"path": repo2, "worktree": True},
            "proj-direct2": {"path": repo2, "worktree": False},
        }
        cards2 = [
            self._card("card-wt-first", "proj-wt2", "先接单的未创建 worktree"),
            self._card("card-direct-second", "proj-direct2", "后接单的主工作区"),
        ]
        started2, release2 = asyncio.Queue(), asyncio.Event()

        async def blocking_runner2(config, run, store):
            started2.put_nowait(run)
            await release2.wait()
            run.update(exit_code=0, protocol_success=True, session_id=f"sess-{run['page_id']}",
                       answer='完成。\n{"task_outcome":"ready_for_review","tests":"ok","limitations":"无"}')

        worker2, _, _, _ = self._make_worker(state_dir2, projects2, cards2, blocking_runner2)
        await worker2.scan(background=True)
        jobs3 = [job for _, job in worker2.jobs.values()]
        try:
            runs2 = [await asyncio.wait_for(started2.get(), 10) for _ in range(2)]
            self.assertEqual({r["page_id"] for r in runs2}, {"card-wt-first", "card-direct-second"})
        finally:
            release2.set()
            await asyncio.gather(*jobs3)
            if worker2.claim_notice_task:
                await worker2.claim_notice_task

    async def test_real_parent_submodule_nested_repo_and_manual_worktree_concurrency(self):
        sub_origin = _init_repo(self.base / "sub-origin", "sub.txt", "sub\n")
        parent = _init_repo(self.base / "parent", "parent.txt", "parent\n")
        _run_git(parent, "submodule", "add", str(sub_origin), "libs/submod")
        _run_git(parent, "commit", "-m", "add submodule")

        submod_src = parent / "libs" / "submod" / "src"
        submod_tests = parent / "libs" / "submod" / "tests"
        submod_src.mkdir()
        submod_tests.mkdir()

        nested = _init_repo(parent / "nested", "nested.txt", "nested\n")
        nested_sub = nested / "sub"
        nested_sub.mkdir()

        manual_wt = self.base / "manual-wt"
        _run_git(parent, "worktree", "add", "-b", "manual-branch", str(manual_wt))
        manual_wt_sub = manual_wt / "sub"
        manual_wt_sub.mkdir()
        uninit_submod_in_wt = manual_wt / "libs" / "submod"

        projects = {
            "proj-parent": {"path": parent, "worktree": False},
            "proj-submod-src": {"path": submod_src, "worktree": False},
            "proj-submod-tests": {"path": submod_tests, "worktree": False},
            "proj-nested": {"path": nested_sub, "worktree": False},
            "proj-manual-wt": {"path": manual_wt_sub, "worktree": False},
            "proj-uninit-submod": {"path": uninit_submod_in_wt, "worktree": False},
        }
        cards = [
            self._card("card-parent", "proj-parent"),
            self._card("card-submod-src", "proj-submod-src"),
            self._card("card-submod-tests", "proj-submod-tests"),
            self._card("card-nested", "proj-nested"),
            self._card("card-manual-wt", "proj-manual-wt"),
            self._card("card-uninit-submod", "proj-uninit-submod"),
        ]

        started, release = asyncio.Queue(), asyncio.Event()

        async def blocking_runner(config, run, store):
            started.put_nowait(run)
            await release.wait()
            run.update(exit_code=0, protocol_success=True, session_id=f"sess-{run['page_id']}",
                       answer='完成。\n{"task_outcome":"ready_for_review","tests":"ok","limitations":"无"}')

        worker, notion, _, _ = self._make_worker(self.base / "state", projects, cards, blocking_runner)
        await worker.scan(background=True)
        jobs = [job for _, job in worker.jobs.values()]
        try:
            # Parent, initialized submodule, nested repo, and manual worktree ALL run concurrently (4 jobs).
            runs = [await asyncio.wait_for(started.get(), 10) for _ in range(4)]
            self.assertEqual(
                {r["page_id"] for r in runs},
                {"card-parent", "card-submod-src", "card-nested", "card-manual-wt"},
            )
            # Same initialized submodule sibling subdir MUST wait.
            self.assertEqual(value(notion.card("card-submod-tests"), "状态"), "待办")
            # Uninitialized submodule in manual-wt belongs to manual-wt's Git worktree -> MUST wait.
            self.assertEqual(value(notion.card("card-uninit-submod"), "状态"), "待办")
        finally:
            release.set()
            await asyncio.gather(*jobs)
            if worker.claim_notice_task:
                await worker.claim_notice_task

    async def test_real_non_git_overlap_and_preserved_worktree_binding_safety(self):
        plain_parent = self.base / "plain-parent"
        plain_child = plain_parent / "child"
        plain_other = self.base / "plain-other"
        plain_child.mkdir(parents=True)
        plain_other.mkdir()
        plain_link = self.base / "plain-link"
        plain_link.symlink_to(plain_parent)

        git_inside_plain = _init_repo(plain_parent / "git-inside")
        wt_repo = _init_repo(self.base / "wt-repo")

        projects = {
            "proj-plain-parent": {"path": plain_parent},
            "proj-plain-link-child": {"path": plain_link / "child"},
            "proj-git-inside-plain": {"path": git_inside_plain},
            "proj-plain-other": {"path": plain_other},
            "proj-wt-repo": {"path": wt_repo, "worktree": True},
        }
        cards = [
            self._card("card-plain-parent", "proj-plain-parent"),
            self._card("card-plain-link-child", "proj-plain-link-child"),
            self._card("card-git-inside-plain", "proj-git-inside-plain"),
            self._card("card-plain-other", "proj-plain-other"),
            self._card("card-wt", "proj-wt-repo"),
        ]

        started, release = asyncio.Queue(), asyncio.Event()

        async def blocking_runner(config, run, store):
            started.put_nowait(run)
            await release.wait()
            run.update(exit_code=0, protocol_success=True, session_id=f"sess-{run['page_id']}",
                       answer='完成。\n{"task_outcome":"ready_for_review","tests":"ok","limitations":"无"}')

        worker, notion, store, remote = self._make_worker(self.base / "state", projects, cards, blocking_runner)
        await worker.scan(background=True)
        jobs = [job for _, job in worker.jobs.values()]
        try:
            runs = [await asyncio.wait_for(started.get(), 10) for _ in range(3)]
            self.assertEqual(
                {r["page_id"] for r in runs},
                {"card-plain-parent", "card-plain-other", "card-wt"},
            )
            # Symlinked child of non-Git parent AND Git repo inside non-Git parent MUST wait.
            self.assertEqual(value(notion.card("card-plain-link-child"), "状态"), "待办")
            self.assertEqual(value(notion.card("card-git-inside-plain"), "状态"), "待办")
        finally:
            release.set()
            await asyncio.gather(*jobs)
            # Finish the first round's follow-up scan before introducing the next comment.
            await worker.wait_for_background_tasks()

        # Verify preserved worktree binding & safety checks with real Git after toggling Worktree off:
        # switching the bound worktree's branch must fail verification cleanly without overwriting it.
        remote["proj-wt-repo"]["worktree"] = False
        bound_run = store.history("card-wt")[0]
        bound_wt = Path(bound_run["workspace"])
        _run_git(bound_wt, "checkout", "-b", "user-switched-branch")
        notion.list_comments = lambda pid: (
            [{
                "id": "c-wt-branch-changed",
                "created_time": "2099-01-01T00:00:00Z",
                "discussion_id": "d-wt",
                "created_by": {"id": "u1", "type": "person"},
                "rich_text": rich("@codex 继续修改"),
            }] if pid == "card-wt" else []
        )
        worker.runner = blocking_runner
        await worker.scan(background=False)
        last_wt_run = store.history("card-wt")[-1]
        self.assertEqual(value(notion.card("card-wt"), "状态"), "需处理")
        self.assertIn("原 worktree 已不存在或目录、仓库、分支发生变化", last_wt_run["timeline_answer"])


if __name__ == "__main__":
    unittest.main()
