from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import plistlib
import signal
import sys
import tomllib
from pathlib import Path

from .config import NOTION_AGENT_CONFIG_ENV, initial, load, save
from .delivery import notice_alerts
from .explain import parse_share_url, run_explain
from .wait import parse_issue_ref, wait_for_delivery
from .notion import Notion
from .permissions import describe_policy, resolve_permission_policy
from .progress import parse_percent, parse_remaining_minutes, parse_stage, write_progress
from .runners import process_alive
from .store import Store, machine_lock
from .worker import Worker


def parser():
    p = argparse.ArgumentParser(description="Notion 本机 Agent 接单服务")
    p.add_argument("--config", default=None)
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("init", help="生成本机配置，不启动服务")
    for name in ("doctor", "register", "dry-run", "once", "run", "status"):
        sub.add_parser(name)
    trust = sub.add_parser("trust-harness", help="信任指定项目当前版本的 .notion-agent/harness.py")
    trust.add_argument("project", type=Path)
    machine = sub.add_parser("machine", help="设置机器名，服务需重启")
    machine.add_argument("name")
    project = sub.add_parser("project", help="新增/修改项目，下一轮自动生效")
    project.add_argument("key")
    project.add_argument("path", type=Path)
    logs = sub.add_parser("logs")
    logs.add_argument("run_id")
    resolve = sub.add_parser("resolve", help="人工确认旧运行结束后解除本地阻塞，不重新执行")
    resolve.add_argument("run_id")
    resolve.add_argument("--confirm-stopped", action="store_true", required=True)
    service = sub.add_parser("service-files", help="生成 launchd/systemd 文件供安装")
    service.add_argument("--output", type=Path, default=Path("deploy/generated"))
    explain = sub.add_parser("explain", help="基于本机最近已交付的主 Agent 会话打开只读解释分支")
    explain.add_argument("url", help="Notion 任务卡分享链接")
    wait = sub.add_parser("wait", help="只读等待本机任务卡的一轮最终交付")
    wait.add_argument("issue", help="Notion 任务卡分享链接或页面 ID")
    wait.add_argument("--run", dest="run_id", help="精确等待指定运行")
    wait.add_argument("--comment", dest="comment_id", help="等待指定评论触发的运行")
    wait.add_argument("--after-run", dest="after_run_id", help="等待指定运行之后的下一轮交付")
    wait.add_argument("--timeout", type=float, default=1800, help="超时秒数；0 表示不限时（默认 1800）")
    wait.add_argument("--interval", type=float, default=2, help="轮询间隔秒数（默认 2）")
    progress = sub.add_parser("progress", help="向当前运行目录原子写入执行进度（无需 Notion 凭据）")
    progress.add_argument("percent", help="完成百分比（0–99 的整数）")
    progress.add_argument("remaining_minutes", help="预计剩余分钟（1–1440 的整数，未知填 null）")
    progress.add_argument("stage", nargs="+", help="当前阶段描述（对用户可见，勿含私密信息）")
    return p


def resolve_config_path(args):
    if args.config is not None:
        raw = str(args.config).strip()
        if not raw:
            raise ValueError("--config 不能为空")
        return Path(raw).expanduser().resolve()
    if args.action == "wait":
        configured = os.environ.get(NOTION_AGENT_CONFIG_ENV, "").strip()
        if configured:
            return Path(configured).expanduser().resolve()
        home = Path("~/.config/notion-agent/config.toml").expanduser()
        if home.is_file():
            return home.resolve()
    return Path("config.toml").resolve()


def service_files(config, output):
    output.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parent.parent
    argv = [sys.executable, "-m", "notion_agent", "--config", str(config.path), "run"]
    config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = {"Label": "top.mclab.notion-agent", "ProgramArguments": argv, "WorkingDirectory": str(root),
            "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
            "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            "StandardOutPath": str(config.state_dir / "service.log"),
            "StandardErrorPath": str(config.state_dir / "service.log")}
    (output / "top.mclab.notion-agent.plist").write_bytes(plistlib.dumps(data))
    # systemd quoting escapes %, slashes and double quotes independently of a shell.
    def quote(s):
        return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'
    unit = ("[Unit]\nDescription=Notion local agent worker\nAfter=network-online.target\n\n[Service]\nType=simple\n"
            + "WorkingDirectory=" + str(root).replace("%", "%%") + "\nExecStart=" + " ".join(map(quote, argv))
            + "\nRestart=on-failure\nRestartSec=30\nTimeoutStopSec=30\nKillMode=control-group\nUMask=0077\n\n[Install]\nWantedBy=default.target\n")
    (output / "notion-agent.service").write_text(unit)
    print(f"服务文件已生成：{output.resolve()}")


def main(argv=None):
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.action != "explain":
        os.umask(0o077)
    try:
        return run(args)
    except (ValueError, RuntimeError, OSError, KeyError) as error:
        print(f"错误：{error}", file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("服务已停止；运行中的任务保留在本地以便对账。", file=sys.stderr)


def run(args):
    if args.action == "progress":
        percent = parse_percent(args.percent)
        remaining_minutes = parse_remaining_minutes(args.remaining_minutes)
        stage = parse_stage(args.stage)
        write_progress(percent, remaining_minutes, stage)
        return
    path = resolve_config_path(args)
    if args.action == "init":
        if path.exists():
            raise ValueError("配置已存在，不覆盖")
        save(initial(), path)
        print(f"配置已生成：{path}；请配置凭证并添加项目")
        return
    if args.action in ("machine", "project"):
        data = tomllib.loads(path.read_text())
        if args.action == "machine":
            if not args.name.strip():
                raise ValueError("机器名不能为空")
            data["machine_id"] = args.name
        else:
            if data.get("projects_data_source_id"):
                raise ValueError("已启用 Notion 项目表，请直接在 Notion 添加项目、执行机器和本机目录")
            project_path = args.path.expanduser().resolve()
            if not project_path.is_dir():
                raise ValueError("项目目录不存在")
            project = {"path": str(project_path)}
            data.setdefault("projects", {})[args.key] = project
        save(data, path)
        print("配置已更新；项目下轮生效，机器名修改后需重启。使用 register 同步下拉选项。")
        return
    if args.action == "explain":
        parse_share_url(args.url)
        config = load(path)
        code = run_explain(config, args.url)
        if code:
            raise SystemExit(code)
        return
    config = load(path)
    if args.action == "trust-harness":
        from .harness_runtime import trust
        trust(config, args.project)
        print("已信任该项目当前版本的 Harness，修改后需重新确认。")
        return
    if args.action == "service-files":
        service_files(config, args.output)
        return
    if args.action == "wait":
        page_id = parse_issue_ref(args.issue)
        result = wait_for_delivery(
            config.state_dir,
            page_id,
            run_id=args.run_id,
            comment_id=args.comment_id,
            after_run_id=args.after_run_id,
            timeout=args.timeout,
            interval=args.interval,
        )
        print(json.dumps(result.payload, ensure_ascii=False))
        if result.code:
            raise SystemExit(result.code)
        return
    store = Store(config.state_dir)
    if args.action == "status":
        try:
            for r in store.all():
                row = {key: r.get(key) for key in ("id", "page_id", "phase", "agent", "workspace", "session_id", "error",
                                                   "delivery_error", "delivery_attempts")}
                for key in ("trigger_created_at", "claim_wait_seconds", "claim_retry_attempts",
                            "delivery_retry_stage", "delivery_first_failed_at", "delivery_failed_at",
                            "delivery_wait_seconds", "progress_retry", "workspace_branch", "workspace_base",
                            "failure", "session_locked", "execution_retry_attempts"):
                    if r.get(key) is not None:
                        row[key] = r[key]
                if alerts := notice_alerts(r):
                    row["notice_alerts"] = alerts
                print(json.dumps(row, ensure_ascii=False))
            for item in store.network_retries():
                print(json.dumps({"network_retry": item["scope"], **item}, ensure_ascii=False))
            for item in store.pending_stats():
                print(json.dumps({"pending_stats": item["channel"], **item}, ensure_ascii=False))
        finally:
            store.db.close()
        return
    if args.action == "logs":
        r = store.get(args.run_id)
        if not r:
            raise ValueError("运行不存在")
        print(json.dumps(r, ensure_ascii=False, indent=2))
        print(f"原始日志：{r['run_dir']}/events.jsonl 和 stderr.log")
        return
    if args.action == "resolve":
        with machine_lock(config):
            r = store.get(args.run_id)
            if not r:
                raise ValueError("运行不存在")
            if process_alive(r):
                raise ValueError("原进程尚在，不能解除运行")
            r.update(phase="complete", resolution="用户已确认原进程结束；人工处理 Notion 状态和本地结果")
            store.put(r)
            print("本地阻塞已解除。请先处理 Notion 原卡状态；只有重置为待办才会重新派单。")
        return
    if args.action == "doctor":
        failed = False
        print(f"机器：{config.machine_id}\n状态目录：{config.state_dir}")
        if not config.projects_data_source_id:
            print("本地项目：" + (", ".join(config.projects) or "尚无"))
        for name, settings in config.agents.items():
            available = os.access(settings["command"], os.X_OK)
            print(f"{name}：{'CLI 可用' if available else 'CLI 不存在'} ({settings['command']})")
            policy = resolve_permission_policy(name, settings, config.permissions)
            print(f"{name} 权限策略：{describe_policy(name, settings, policy)}")
            memory_args = settings.get("disable_memory_args")
            if memory_args:
                print(f"{name} 禁用记忆参数：{json.dumps(memory_args, ensure_ascii=False)}")
            else:
                print(f"{name} 禁用记忆参数：未配置（默认无记忆，勾选「禁用记忆」时不附带额外参数）")
            failed |= not available
        print("权限说明：以上展示配置意图与调度器生成的参数，实际权限仍受各 CLI 版本及本机外部配置影响")
        try:
            notion = Notion(config.token(), config.data_source_id, config.parent_property)
            notion.check_schema()
            print("任务表父项字段：" + (notion.parent_property or "未识别，按独立任务处理"))
            if config.execution_data_source_id:
                notion.check_execution_schema(config.execution_data_source_id)
                print("Notion 执行记录 schema：通过")
            if config.projects_data_source_id:
                config.projects = notion.projects(config.projects_data_source_id, config.machine_id,
                                                 by_id=notion.project_property_type == "relation")
                print("Notion 项目配置：" + (", ".join(p.get("name", k) for k, p in config.projects.items()) or "本机尚无项目"))
            print("Notion 凭证与看板 schema：通过")
        except (ValueError, OSError, RuntimeError) as error:
            print(f"Notion：{error}")
            failed = True
        print("CLI 登录、MCP、技能与 OpenViking：需真实任务验收，doctor 不据 CLI 路径推断")
        if failed:
            raise SystemExit(1)
        return
    notion = Notion(config.token(), config.data_source_id, config.parent_property)
    if args.action == "register":
        notion.check_schema()
        if notion.project_property_type == "relation":
            print("项目使用 Notion 原生关联，无需同步下拉选项；机器和目录从项目记录读取。")
            return
        if config.projects_data_source_id:
            config.projects = notion.projects(config.projects_data_source_id, config.machine_id)
        notion.register(config.machine_id, list(config.projects))
        print("机器名与项目下拉选项已同步；旧选项已保留。")
        return
    with machine_lock(config):
        notion.check_schema()
        # The optional execution table is checked by the statistics queue on use.
        worker = Worker(config, notion, store)
        async def work():
            loop = asyncio.get_running_loop()
            task = asyncio.current_task()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, task.cancel)
            try:
                if args.action == "run":
                    await worker.serve()
                else:
                    result = await worker.once() if args.action == "once" else await worker.scan(dry_run=True)
                    print(json.dumps(result, ensure_ascii=False, indent=2))
            except asyncio.CancelledError:
                pass
        asyncio.run(work())
