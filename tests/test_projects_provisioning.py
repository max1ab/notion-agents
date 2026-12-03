from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

from notion_agent import kinds, project_sync, workspace
from notion_agent.config import load, save
from notion_agent.notion import Notion, rich, value
from notion_agent.store import Store
from notion_agent.worker import Worker


def project_row(row_id: str, name: str, machine: str = "", path: str = "", edited: str = "t1") -> dict:
    return {
        "id": row_id,
        "last_edited_time": edited,
        "properties": {
            "项目": {"type": "title", "title": rich(name)},
            "执行机器": {"type": "rich_text", "rich_text": rich(machine) if machine else []},
            "本机目录": {"type": "rich_text", "rich_text": rich(path) if path else []},
        },
    }


class ProvisioningTests(unittest.IsolatedAsyncioTestCase):
    def test_sanitize_and_derive_project_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(workspace.project_dir_for_name(root, "Research"), root.resolve() / "Research")
            self.assertEqual(
                workspace.project_dir_for_name(root, '  AI / 竞品调研: 2027...  '),
                root.resolve() / "AI - 竞品调研- 2027",
            )
            self.assertEqual(workspace.project_dir_for_name(root, "CON"), root.resolve() / "_CON")
            with self.assertRaises(ValueError):
                workspace.project_dir_for_name(root, "..")
            with self.assertRaises(ValueError):
                workspace.project_dir_for_name(root, "   ...   ")

    def test_ensure_project_dir_respects_root_boundary(self):
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            root = Path(tmp1).resolve()
            outside_existing = Path(tmp2).resolve()
            outside_missing = outside_existing / "should-not-create"

            created = workspace.ensure_project_dir(root / "NewProj", projects_root=root, allow_create=True)
            self.assertTrue(created.is_dir())

            # Existing directories outside projects_root remain usable.
            self.assertEqual(
                workspace.ensure_project_dir(outside_existing, projects_root=root, allow_create=True),
                outside_existing,
            )

            # Missing directories outside projects_root are never auto-created.
            with self.assertRaises(ValueError):
                workspace.ensure_project_dir(outside_missing, projects_root=root, allow_create=True)
            self.assertFalse(outside_missing.exists())

    def test_config_loads_and_validates_provisioning_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cfg_path = root / "config.toml"
            save({
                "machine_id": "jasper-win",
                "data_source_id": "tasks-ds",
                "projects_data_source_id": "projects-ds",
                "projects_root": str(root / "Work"),
                "auto_create_project_dirs": True,
                "claim_unassigned_projects": True,
                "agents": {"agy": {"command": sys.executable, "enabled": True}},
                "projects": {},
            }, cfg_path)
            cfg = load(cfg_path)
            self.assertEqual(cfg.projects_root, (root / "Work").resolve())
            self.assertTrue(cfg.auto_create_project_dirs)
            self.assertTrue(cfg.claim_unassigned_projects)

            save({
                "machine_id": "jasper-win",
                "data_source_id": "tasks-ds",
                "projects_root": "relative/path",
                "agents": {},
                "projects": {},
            }, cfg_path)
            with self.assertRaises(ValueError):
                load(cfg_path)

    def test_notion_provision_projects_claims_creates_dir_writebacks_and_prevents_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = (Path(tmp) / "Work").resolve()
            existing_playground = root / "Playground" / "notion-agents-work"
            existing_playground.mkdir(parents=True)

            rows = {
                "proj-play": project_row("proj-play", "playground", "jasper-win", str(existing_playground), "t1"),
                "proj-res": project_row("proj-res", "Research", "", "", "t1"),
                "proj-col1": project_row("proj-col1", "A/B", "jasper-win", "", "t1"),
                "proj-col2": project_row("proj-col2", "A:B", "", "", "t1"),
                "proj-blank": project_row("proj-blank", "   ", "", "", "t1"),
            }
            patches = []

            notion = Notion("fake-token", "tasks-ds")

            def fake_request(method, path, body=None):
                if method == "GET" and path == "data_sources/projects-ds":
                    return {"properties": {
                        "项目": {"type": "title"},
                        "执行机器": {"type": "rich_text"},
                        "本机目录": {"type": "rich_text"},
                    }}
                if method == "POST" and path == "data_sources/projects-ds/query":
                    return {"results": [copy.deepcopy(r) for r in rows.values()], "has_more": False}
                if method == "PATCH" and path.startswith("pages/"):
                    pid = path.split("/", 1)[1]
                    patches.append((pid, copy.deepcopy(body["properties"])))
                    for k, v in body["properties"].items():
                        kind = next(iter(v))
                        rows[pid]["properties"][k] = {"type": kind, kind: v[kind]}
                    rows[pid]["last_edited_time"] = "t2"
                    return copy.deepcopy(rows[pid])
                raise AssertionError(f"unexpected request: {method} {path}")

            notion.request = fake_request
            projects, provisioned = notion.provision_projects(
                "projects-ds", "jasper-win", by_id=True,
                projects_root=root, claim_unassigned=True, auto_create_dirs=True,
            )

            expected_research = root / "Research"
            self.assertTrue(expected_research.is_dir())
            self.assertIn("proj-res", projects)
            self.assertEqual(projects["proj-res"]["path"], str(expected_research))
            self.assertEqual(projects["proj-res"]["machine_id"], "jasper-win")
            self.assertEqual(projects["proj-res"]["notion_last_edited_time"], "t2")
            self.assertEqual(value(rows["proj-res"], "执行机器"), "jasper-win")
            self.assertEqual(value(rows["proj-res"], "本机目录"), str(expected_research))

            # Colliding unassigned row proj-col2 is NOT claimed or overwritten onto A-B.
            self.assertIn("proj-col1", projects)
            self.assertNotIn("proj-col2", projects)
            self.assertEqual(value(rows["proj-col2"], "执行机器"), "")
            self.assertNotIn("proj-blank", projects)
            self.assertEqual(len(provisioned), 2)

            # Renaming Research later in Notion keeps the written path intact without extra PATCHes.
            patches.clear()
            rows["proj-res"]["properties"]["项目"] = {"type": "title", "title": rich("Reddit 深度调研")}
            projects2, provisioned2 = notion.provision_projects(
                "projects-ds", "jasper-win", by_id=True,
                projects_root=root, claim_unassigned=True, auto_create_dirs=True,
            )
            self.assertEqual(patches, [])
            self.assertEqual(provisioned2, [])
            self.assertEqual(projects2["proj-res"]["path"], str(expected_research))

    async def test_worker_scan_provisions_and_executes_task_in_same_cycle_while_dry_run_is_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            work_root = base / "Work"
            cfg_path = base / "config.toml"
            save({
                "machine_id": "jasper-win",
                "data_source_id": "tasks-ds",
                "projects_data_source_id": "projects-ds",
                "projects_root": str(work_root),
                "auto_create_project_dirs": True,
                "claim_unassigned_projects": True,
                "comments": False,
                "agents": {"agy": {"command": sys.executable, "enabled": True}},
                "projects": {},
            }, cfg_path)
            config = load(cfg_path)
            store = Store(config.state_dir)
            try:
                proj_rows = {"proj-res": project_row("proj-res", "Research", "", "", "t1")}
                task_card = {
                    "id": "task-1",
                    "last_edited_time": "2026-12-02T12:00:00.000Z",
                    "properties": {
                        "任务": {"type": "title", "title": rich("Reddit 调研")},
                        "状态": {"type": "status", "status": {"name": "待办"}},
                        "执行人": {"type": "select", "select": {"name": "agy"}},
                        "项目": {"type": "relation", "relation": [{"id": "proj-res"}]},
                        "类型": {"type": "select", "select": {"name": "调研"}},
                        "优先级": {"type": "select", "select": {"name": "中"}},
                        "最近运行 ID": {"type": "rich_text", "rich_text": []},
                        "运行摘要": {"type": "rich_text", "rich_text": []},
                    },
                }

                notion = Notion("fake-token", "tasks-ds")
                notion.project_property_type = "relation"
                notion.project_relation_target = "projects-ds"
                notion.timing_enabled = False

                def fake_request(method, path, body=None):
                    if method == "GET" and path == "data_sources/projects-ds":
                        return {"properties": {
                            "项目": {"type": "title"},
                            "执行机器": {"type": "rich_text"},
                            "本机目录": {"type": "rich_text"},
                        }}
                    if method == "POST" and path == "data_sources/projects-ds/query":
                        filt = body.get("filter", {})
                        if "or" in filt:
                            res = list(proj_rows.values())
                        else:
                            res = [r for r in proj_rows.values() if value(r, "执行机器") == "jasper-win"]
                        return {"results": copy.deepcopy(res), "has_more": False}
                    if method == "PATCH" and path == "pages/proj-res":
                        for k, v in body["properties"].items():
                            kind = next(iter(v))
                            proj_rows["proj-res"]["properties"][k] = {"type": kind, kind: v[kind]}
                        proj_rows["proj-res"]["last_edited_time"] = "t2"
                        return copy.deepcopy(proj_rows["proj-res"])
                    if method == "GET" and path == "pages/proj-res":
                        return copy.deepcopy(proj_rows["proj-res"])
                    if method == "GET" and path == "pages/task-1":
                        return copy.deepcopy(task_card)
                    if method == "PATCH" and path == "pages/task-1":
                        for k, v in body["properties"].items():
                            kind = "status" if "status" in v else "rich_text"
                            task_card["properties"][k] = {"type": kind, kind: v[kind]}
                        return copy.deepcopy(task_card)
                    if method == "POST" and path == "data_sources/tasks-ds/query":
                        if not config.projects:
                            return {"results": [], "has_more": False}
                        st = None
                        for item in body.get("filter", {}).get("and", []):
                            if item.get("property") == "状态":
                                st = item["status"]["equals"]
                        if st is None or value(task_card, "状态") == st:
                            return {"results": [copy.deepcopy(task_card)], "has_more": False}
                        return {"results": [], "has_more": False}
                    if method == "GET" and path.startswith("blocks/proj-res/children"):
                        return {"results": [], "has_more": False}
                    if method == "GET" and path.startswith("blocks/task-1/children"):
                        return {"results": [{"id": "b1", "type": "paragraph",
                                             "paragraph": {"rich_text": rich("请调研 Reddit 用户访谈方式")}}],
                                "has_more": False}
                    if method == "GET" and path.startswith("comments?block_id=task-1"):
                        return {"results": [], "has_more": False}
                    if method == "GET" and path == "users/me":
                        return {"id": "bot-1"}
                    if method == "PATCH" and path.startswith("blocks/"):
                        children = body["children"]
                        return {"results": [{"id": f"new-{i}", **c} for i, c in enumerate(children)]}
                    raise AssertionError(f"unexpected request: {method} {path}")

                notion.request = fake_request
                notion.ensure_timeline_section = lambda page_id: "tl-sec"
                notion.append_timeline_entry = lambda section_id, author, meta, text, op, persist: (op.update(written=True), persist())

                executed_workspaces = []

                async def fake_runner(cfg, run, st):
                    executed_workspaces.append(run["workspace"])
                    run.update(
                        session_id="sess-1",
                        exit_code=0,
                        protocol_success=True,
                        answer='调研完成\n{"task_outcome":"ready_for_review","tests":"不适用","limitations":"无"}',
                    )

                worker = Worker(config, notion, store, runner=fake_runner)

                # 1) dry_run never creates directories or patches Notion
                await worker.scan(dry_run=True)
                self.assertFalse((work_root / "Research").exists())
                self.assertEqual(value(proj_rows["proj-res"], "执行机器"), "")

                # 2) normal scan provisions Research AND executes task-1 in the very same scan cycle
                await worker.scan()
                expected_dir = (work_root / "Research").resolve()
                self.assertTrue(expected_dir.is_dir())
                self.assertEqual(executed_workspaces, [str(expected_dir)])
                self.assertEqual(value(task_card, "状态"), "待我验收")
            finally:
                store.db.close()

    async def test_agy_and_codex_project_sync_idempotency_and_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            agy_dir = base / "agy-projects"
            proj_folder = base / "Work" / "Research"
            proj_folder.mkdir(parents=True)

            pid1, created1 = project_sync.ensure_agy_project("Research", proj_folder, projects_dir=agy_dir)
            self.assertTrue(created1)
            self.assertTrue((agy_dir / f"{pid1}.json").is_file())

            # Second call reuses the exact same Antigravity Project ID and updates managed name on rename.
            pid2, created2 = project_sync.ensure_agy_project("Reddit 调研项目", proj_folder, projects_dir=agy_dir)
            self.assertFalse(created2)
            self.assertEqual(pid1, pid2)
            self.assertIn("Reddit 调研项目", (agy_dir / f"{pid1}.json").read_text(encoding="utf-8"))

            # Codex RPC sync creates once, then reuses single-root match.
            codex_projects = []

            async def fake_rpc(method, params):
                if method == "project/list":
                    return {"data": copy.deepcopy(codex_projects), "nextCursor": None}
                if method == "project/create":
                    entry = {"id": "codex-proj-1", "name": params["name"], "roots": params["roots"]}
                    codex_projects.append(entry)
                    return {"project": entry}
                raise AssertionError(method)

            cpid1, c_created1 = await project_sync.ensure_codex_project_via_rpc(fake_rpc, "Research", proj_folder)
            self.assertTrue(c_created1)
            self.assertEqual(cpid1, "codex-proj-1")
            cpid2, c_created2 = await project_sync.ensure_codex_project_via_rpc(fake_rpc, "Research", proj_folder)
            self.assertFalse(c_created2)
            self.assertEqual(cpid2, "codex-proj-1")

    async def test_dynamic_kinds_bidirectional_sync_and_custom_prompt_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            work_root = base / "Work"
            proj_dir = work_root / "Study"
            proj_dir.mkdir(parents=True)
            prompts_dir = base / "prompts" / "kinds"

            cfg_path = base / "config.toml"
            save({
                "machine_id": "jasper-win",
                "data_source_id": "tasks-ds",
                "kinds_data_source_id": "kinds-ds",
                "kind_prompts_dir": str(prompts_dir),
                "comments": False,
                "agents": {"agy": {"command": sys.executable, "enabled": True}},
                "projects": {"study": {"path": str(proj_dir)}},
            }, cfg_path)
            config = load(cfg_path)
            store = Store(config.state_dir)
            try:
                task_options = [{"id": "o1", "name": "学习", "color": "blue"},
                                {"id": "o2", "name": "写作", "color": "green"}]
                kind_rows = {
                    "k-review": {
                        "id": "k-review",
                        "last_edited_time": "t1",
                        "properties": {
                            "类型": {"type": "title", "title": rich("复盘")},
                            "说明": {"type": "rich_text", "rich_text": rich("自定义复盘")},
                        },
                    }
                }
                kind_bodies = {"k-review": "## 复盘专属准则\n请按事实、原因、改进三段输出。"}

                task_card = {
                    "id": "task-study",
                    "last_edited_time": "2026-12-02T12:00:00.000Z",
                    "properties": {
                        "任务": {"type": "title", "title": rich("Transformer 架构拆解")},
                        "状态": {"type": "status", "status": {"name": "待办"}},
                        "执行人": {"type": "select", "select": {"name": "agy"}},
                        "执行机器": {"type": "select", "select": {"name": "jasper-win"}},
                        "项目": {"type": "select", "select": {"name": "study"}},
                        "类型": {"type": "select", "select": {"name": "写作"}},
                        "优先级": {"type": "select", "select": {"name": "高"}},
                        "最近运行 ID": {"type": "rich_text", "rich_text": []},
                        "运行摘要": {"type": "rich_text", "rich_text": []},
                    },
                }

                notion = Notion("fake-token", "tasks-ds")
                notion.project_property_type = "select"
                notion.timing_enabled = False

                def fake_request(method, path, body=None):
                    if method == "GET" and path == "data_sources/tasks-ds":
                        return {"properties": {
                            "类型": {"type": "select", "select": {"options": copy.deepcopy(task_options)}}
                        }}
                    if method == "PATCH" and path == "data_sources/tasks-ds":
                        new_opts = body["properties"]["类型"]["select"]["options"]
                        task_options[:] = [{"id": o.get("id", f"id-{i}"), "name": o["name"], "color": o.get("color", "default")}
                                           for i, o in enumerate(new_opts)]
                        return {}
                    if method == "GET" and path == "data_sources/kinds-ds":
                        return {"properties": {"类型": {"type": "title"}, "说明": {"type": "rich_text"}}}
                    if method == "POST" and path == "data_sources/kinds-ds/query":
                        return {"results": copy.deepcopy(list(kind_rows.values())), "has_more": False}
                    if method == "POST" and path == "pages":
                        kid = f"k-{len(kind_rows) + 1}"
                        row = {"id": kid, "last_edited_time": "t2", "properties": {
                            "类型": {"type": "title", "title": body["properties"]["类型"]["title"]},
                            "说明": {"type": "rich_text", "rich_text": body["properties"]["说明"]["rich_text"]},
                        }}
                        kind_rows[kid] = row
                        kind_bodies[kid] = ""
                        return copy.deepcopy(row)
                    if method == "PATCH" and path.startswith("blocks/k-"):
                        kid = path.split("/")[1]
                        children = body["children"]
                        kind_bodies[kid] += "\n".join(
                            "".join(x.get("text", {}).get("content", "") for x in c[c["type"]].get("rich_text", []))
                            for c in children
                        )
                        return {"results": [{"id": f"kb-{i}", **c} for i, c in enumerate(children)]}
                    if method == "GET" and path == "pages/task-study":
                        return copy.deepcopy(task_card)
                    if method == "GET" and path.startswith("comments?block_id=task-study"):
                        return {"results": [], "has_more": False}
                    if method == "PATCH" and path == "pages/task-study":
                        for k, v in body["properties"].items():
                            kind = "status" if "status" in v else "rich_text"
                            task_card["properties"][k] = {"type": kind, kind: v[kind]}
                        return copy.deepcopy(task_card)
                    if method == "POST" and path == "data_sources/tasks-ds/query":
                        st = None
                        for item in body.get("filter", {}).get("and", []):
                            if item.get("property") == "状态":
                                st = item["status"]["equals"]
                        if st is None or value(task_card, "状态") == st:
                            return {"results": [copy.deepcopy(task_card)], "has_more": False}
                        return {"results": [], "has_more": False}
                    raise AssertionError(f"unexpected request: {method} {path}")

                notion.request = fake_request
                notion.body = lambda pid: "写一篇架构科普稿" if pid == "task-study" else kind_bodies.get(pid, "")
                notion.ensure_timeline_section = lambda page_id: "tl-sec"
                notion.append_timeline_entry = lambda section_id, author, meta, text, op, persist: (op.update(written=True), persist())

                captured_prompts = []

                async def fake_runner(cfg, run, st):
                    captured_prompts.append(Path(run["run_dir"], "prompt.txt").read_text(encoding="utf-8"))
                    run.update(
                        session_id="sess-kind-1",
                        exit_code=0,
                        protocol_success=True,
                        answer='初稿完成\n{"task_outcome":"ready_for_review","tests":"已核验结构与概念准确性","limitations":"无"}',
                    )

                worker = Worker(config, notion, store, runner=fake_runner)
                await worker.scan()

                # 1) "学习" and custom "写作" were auto-created in Notion kinds table & local prompts/kinds/
                self.assertTrue((prompts_dir / "学习.md").is_file())
                self.assertTrue((prompts_dir / "写作.md").is_file())
                self.assertEqual({value(r, "类型") for r in kind_rows.values()}, {"复盘", "学习", "写作"})
                # 2) "复盘" from Notion kinds table was synced back into 任务看板.类型 options!
                self.assertIn("复盘", [o["name"] for o in task_options])
                # 3) Custom kind "写作" task succeeded and received its dedicated kind prompt!
                self.assertEqual(value(task_card, "状态"), "待我验收")
                self.assertEqual(len(captured_prompts), 1)
                self.assertNotIn("任务类型指引", captured_prompts[0])
            finally:
                store.db.close()


if __name__ == "__main__":
    unittest.main()
