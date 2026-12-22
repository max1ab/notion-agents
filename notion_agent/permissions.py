from __future__ import annotations

import json
from typing import Any


UNIFIED_PROFILES = ("read_only", "workspace_write", "full_access")
PROFILES = (*UNIFIED_PROFILES, "custom")
TOOL_APPROVALS = ("deny", "auto_approve")
RULE_KINDS = ("allow", "ask", "deny")

SUPPORTED_PROFILES: dict[str, tuple[str, ...]] = {
    "Codex": ("read_only", "workspace_write", "full_access", "custom"),
    "Claude Code": ("full_access", "custom"),
    "agy": ("workspace_write", "full_access"),
    "pi": ("full_access", "custom"),
}
PROTOCOL_APPROVAL_AGENTS = frozenset({"Codex", "agy"})
RULE_AGENTS = frozenset({"agy"})

_CODEX_SANDBOX_MAP = {
    "read_only": "read-only",
    "workspace_write": "workspace-write",
    "full_access": "danger-full-access",
}

_CODEX_CONFLICTING_CONFIG_KEYS = (
    "sandbox_mode",
    "approval_policy",
    "sandbox_permissions",
    "sandbox_workspace_write",
    "permissions",
    "profile",
)

_SOURCE_LABELS = {
    "default": "默认策略",
    "derived": "由档位推导",
    "global": "全局 [permissions]",
    "agent": "Agent 配置",
    "custom": "自定义 args",
    "legacy_args": "旧版 args 兼容",
    "not_applicable": "不适用",
}


def _agent_section(agent_name: str) -> str:
    return f'[agents."{agent_name}"]' if " " in agent_name else f"[agents.{agent_name}]"


def _agent_permissions_section(agent_name: str) -> str:
    return f'[agents."{agent_name}".permissions]' if " " in agent_name else f"[agents.{agent_name}.permissions]"


def validate_global_permissions(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("全局 [permissions] 必须为配置表")
    allowed = {"profile", "tool_approval"}
    for key in raw:
        if key in RULE_KINDS:
            raise ValueError(
                "全局 [permissions] 不支持 allow/ask/deny 规则；仅 agy 支持细粒度规则，请配置在 [agents.agy.permissions]"
            )
        if key not in allowed:
            raise ValueError(f"全局 [permissions] 包含未知配置项：{key}")
    cleaned: dict[str, Any] = {}
    if "profile" in raw:
        profile = raw["profile"]
        if not isinstance(profile, str) or profile not in UNIFIED_PROFILES:
            raise ValueError(
                f"全局 [permissions].profile 必须为 {', '.join(UNIFIED_PROFILES)} 之一"
            )
        cleaned["profile"] = profile
    if "tool_approval" in raw:
        approval = raw["tool_approval"]
        if not isinstance(approval, str) or approval not in TOOL_APPROVALS:
            raise ValueError(
                f"全局 [permissions].tool_approval 必须为 {', '.join(TOOL_APPROVALS)} 之一"
            )
        cleaned["tool_approval"] = approval
    return cleaned


def _validate_agent_permissions_table(agent_name: str, raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    section = _agent_permissions_section(agent_name)
    if not isinstance(raw, dict):
        raise ValueError(f"{section} 必须为配置表")
    allowed = {"profile", "tool_approval"}
    if agent_name in RULE_AGENTS:
        allowed |= set(RULE_KINDS)
    for key in raw:
        if key in RULE_KINDS and agent_name not in RULE_AGENTS:
            raise ValueError(f"{section} 不支持 {key} 规则数组（当前仅 agy 支持 allow/ask/deny 规则）")
        if key not in allowed:
            raise ValueError(f"{section} 包含未知配置项：{key}")
    cleaned: dict[str, Any] = {}
    if "profile" in raw:
        profile = raw["profile"]
        if not isinstance(profile, str) or profile not in PROFILES:
            raise ValueError(f"{section}.profile 必须为 {', '.join(PROFILES)} 之一")
        cleaned["profile"] = profile
    if "tool_approval" in raw:
        approval = raw["tool_approval"]
        if not isinstance(approval, str) or approval not in TOOL_APPROVALS:
            raise ValueError(f"{section}.tool_approval 必须为 {', '.join(TOOL_APPROVALS)} 之一")
        if agent_name not in PROTOCOL_APPROVAL_AGENTS:
            raise ValueError(f"{section} 不支持 tool_approval（{agent_name} 无运行时协议审批回调）")
        cleaned["tool_approval"] = approval
    if agent_name in RULE_AGENTS:
        for kind in RULE_KINDS:
            if kind in raw:
                rules = raw[kind]
                if not isinstance(rules, list) or not all(isinstance(rule, str) and rule.strip() for rule in rules):
                    raise ValueError(f"{section} 的 allow、ask、deny 必须为非空字符串数组")
                cleaned[kind] = list(rules)
    return cleaned


def _check_supported_profile(agent_name: str, profile: str, source: str) -> None:
    if profile == "legacy_args":
        return
    supported = SUPPORTED_PROFILES.get(agent_name, ())
    if profile in supported:
        return
    source_desc = _SOURCE_LABELS.get(source, source)
    section = _agent_permissions_section(agent_name)
    if agent_name == "Claude Code":
        raise ValueError(
            f"Claude Code 不支持权限档位 {profile}（来源：{source_desc}；"
            "Claude Code CLI 不提供等价于工作区/只读沙箱的内建隔离）；"
            f'请在 {section} 中设为 profile = "full_access"，或设为 profile = "custom" 并在 args 中显式配置'
        )
    if agent_name == "pi":
        raise ValueError(
            f"pi 不支持权限档位 {profile}（来源：{source_desc}；"
            "pi CLI 不提供等价于工作区/只读沙箱的内建隔离）；"
            f'请在 {section} 中设为 profile = "full_access"，或设为 profile = "custom" 并在 args 中显式配置'
        )
    if agent_name == "agy":
        if profile == "read_only":
            raise ValueError(
                f"agy 不支持权限档位 read_only（来源：{source_desc}；"
                "agy CLI 不提供可靠的只读沙箱隔离）；请使用 workspace_write 或 full_access"
            )
        raise ValueError(
            f"agy 不支持权限档位 {profile}（来源：{source_desc}；"
            "agy 不支持自定义 args）；请使用 workspace_write 或 full_access"
        )
    raise ValueError(f"{agent_name} 不支持权限档位 {profile}（来源：{source_desc}）")


def _extract_codex_config_key(raw_assignment: str) -> str:
    return raw_assignment.split("=", 1)[0].strip().strip('"').strip("'")


def _is_conflicting_codex_config(raw_assignment: str) -> bool:
    key = _extract_codex_config_key(raw_assignment)
    return any(key == item or key.startswith(item + ".") for item in _CODEX_CONFLICTING_CONFIG_KEYS)


def _codex_conflicting_args(args: list[str]) -> list[str]:
    conflicts: list[str] = []
    options = iter(args)
    for option in options:
        if option in ("--sandbox", "-s", "--ask-for-approval", "-a", "--profile", "-p", "--add-dir", "--cd", "-C"):
            next(options, None)
            conflicts.append(option)
        elif option.startswith(("--sandbox=", "--ask-for-approval=", "--profile=", "--add-dir=", "--cd=")):
            conflicts.append(option)
        elif (
            (option.startswith("-s") and len(option) > 2)
            or (option.startswith("-a") and len(option) > 2)
            or (option.startswith("-p") and len(option) > 2)
            or (option.startswith("-C") and len(option) > 2)
        ):
            conflicts.append(option)
        elif option in (
            "--dangerously-bypass-approvals-and-sandbox",
            "--approve-for-me",
            "--full-auto",
            "--worktree",
        ):
            conflicts.append(option)
        elif option in ("-c", "--config"):
            value = next(options, "")
            if _is_conflicting_codex_config(value):
                conflicts.append(f"{option} {value}")
        elif option.startswith("--config="):
            _, value = option.split("=", 1)
            if _is_conflicting_codex_config(value):
                conflicts.append(option)
        elif option.startswith("-c") and len(option) > 2:
            value = option[3:] if option.startswith("-c=") else option[2:]
            if _is_conflicting_codex_config(value):
                conflicts.append(option)
    return conflicts


def _claude_conflicting_args(args: list[str]) -> list[str]:
    conflicts: list[str] = []
    options = iter(args)
    for option in options:
        if option in ("--permission-mode", "--permission-prompts", "--add-dir"):
            next(options, None)
            conflicts.append(option)
        elif option.startswith(("--permission-mode=", "--permission-prompts=", "--add-dir=", "--worktree=")):
            conflicts.append(option)
        elif option in ("--worktree", "-w") or (option.startswith("-w") and len(option) > 2):
            conflicts.append(option)
        elif option in (
            "--dangerously-skip-permissions",
            "--allow-dangerously-skip-permissions",
            "--restricted",
        ):
            conflicts.append(option)
    return conflicts


def _check_arg_conflicts(agent_name: str, agent_settings: dict[str, Any], profile: str, source: str) -> None:
    if profile not in UNIFIED_PROFILES:
        return
    detector = (
        _codex_conflicting_args
        if agent_name == "Codex"
        else _claude_conflicting_args
        if agent_name == "Claude Code"
        else None
    )
    if detector is None:
        return
    source_desc = _SOURCE_LABELS.get(source, source)
    section = _agent_section(agent_name)
    perm_section = _agent_permissions_section(agent_name)
    for field_name in ("args", "disable_memory_args"):
        raw_args = agent_settings.get(field_name) or []
        if not isinstance(raw_args, list):
            continue
        conflicts = detector(raw_args)
        if conflicts:
            joined = ", ".join(conflicts)
            raise ValueError(
                f"{section}.{field_name} 包含与统一权限档位 {profile}（来源：{source_desc}）冲突或扩展边界的参数：{joined}；"
                f'请移除 {field_name} 中的权限/目录/配置档位参数，或在 {perm_section} 设置 profile = "custom" 沿用自定义参数'
            )


def _check_supported_tool_approval(
    agent_name: str,
    profile: str,
    tool_approval: str,
    tool_approval_source: str,
) -> None:
    source_desc = _SOURCE_LABELS.get(tool_approval_source, tool_approval_source)
    if agent_name == "Codex":
        if tool_approval == "auto_approve":
            raise ValueError(
                f'Codex 不支持 tool_approval = "auto_approve"（来源：{source_desc}；'
                'Codex 在 app-server 固定使用 approvalPolicy="never"，且 exec 单次路径无协议审批回调，调度器无法跨路径提供交互式自动放行）'
            )
        return
    if agent_name == "agy":
        if profile == "full_access" and tool_approval == "deny":
            raise ValueError(
                f'agy 在 full_access 档位下不支持 tool_approval = "deny"（来源：{source_desc}；'
                'full_access 会向 agy 传入 --dangerously-skip-permissions 与 toolPermission="always-proceed"，CLI 自身会自动放行工具请求，无法可靠保证拒绝审批；如需拒绝审批请使用 profile = "workspace_write"）'
            )
        if profile == "workspace_write" and tool_approval == "auto_approve":
            raise ValueError(
                f'agy 在 workspace_write 档位下不支持 tool_approval = "auto_approve"（来源：{source_desc}；'
                "单次 stream-json 路径无交互审批回调，且在受限沙箱下自动放行会突破 workspace_write 边界；如需放开请使用 profile = \"full_access\"）"
            )


def resolve_permission_policy(
    agent_name: str,
    agent_settings: dict[str, Any] | None,
    global_permissions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve and validate the effective permission policy for one agent."""
    if agent_name not in SUPPORTED_PROFILES:
        raise ValueError(f"未知执行器：{agent_name}")
    settings = agent_settings or {}
    global_perms = validate_global_permissions(global_permissions)
    agent_perms = _validate_agent_permissions_table(agent_name, settings.get("permissions"))

    if "profile" in agent_perms:
        profile = agent_perms["profile"]
        profile_source = "agent"
    elif "profile" in global_perms:
        profile = global_perms["profile"]
        profile_source = "global"
    elif agent_name == "agy":
        profile = "workspace_write"
        profile_source = "default"
    else:
        profile = "legacy_args"
        profile_source = "legacy_args"

    _check_supported_profile(agent_name, profile, profile_source)
    _check_arg_conflicts(agent_name, settings, profile, profile_source)

    if agent_name not in PROTOCOL_APPROVAL_AGENTS:
        if "tool_approval" in global_perms and global_perms["tool_approval"] == "auto_approve":
            raise ValueError(
                f'{agent_name} 不支持全局 [permissions].tool_approval = "auto_approve"（{agent_name} 无运行时协议审批回调）'
            )
        tool_approval = "not_applicable"
        tool_approval_source = "not_applicable"
    elif agent_name == "Codex" and profile in ("custom", "legacy_args"):
        if "tool_approval" in agent_perms:
            if agent_perms["tool_approval"] == "auto_approve":
                _check_supported_tool_approval(agent_name, profile, "auto_approve", "agent")
            raise ValueError(
                f'Codex 在 {profile} 模式下由自定义 args 自行管理权限，不支持同时声明 tool_approval；'
                "如需调度器统一管控权限，请改用 read_only、workspace_write 或 full_access 档位"
            )
        if "tool_approval" in global_perms and global_perms["tool_approval"] == "auto_approve":
            _check_supported_tool_approval(agent_name, profile, "auto_approve", "global")
        tool_approval = "unmanaged"
        tool_approval_source = "custom" if profile == "custom" else "legacy_args"
    else:
        if "tool_approval" in agent_perms:
            tool_approval = agent_perms["tool_approval"]
            tool_approval_source = "agent"
        elif "tool_approval" in global_perms:
            tool_approval = global_perms["tool_approval"]
            tool_approval_source = "global"
        elif agent_name == "agy" and profile == "full_access":
            tool_approval = "auto_approve"
            tool_approval_source = "derived"
        else:
            tool_approval = "deny"
            tool_approval_source = "default"

        _check_supported_tool_approval(agent_name, profile, tool_approval, tool_approval_source)

    policy: dict[str, Any] = {
        "profile": profile,
        "profile_source": profile_source,
        "tool_approval": tool_approval,
        "tool_approval_source": tool_approval_source,
        "user_input": "decline",
        "elicitation": "decline",
        "dynamic_permissions": "decline",
    }
    if agent_name in RULE_AGENTS:
        rules = {kind: list(agent_perms[kind]) for kind in RULE_KINDS if kind in agent_perms}
        if profile == "full_access" and ("ask" in rules or "deny" in rules):
            raise ValueError(
                'agy 在 full_access 档位下会传入 --dangerously-skip-permissions 与 toolPermission="always-proceed"，'
                '当前尚未经真实端到端轮次验证其与 ask/deny 规则的优先级；为避免误以为拒绝规则有保障，'
                '请移除 [agents.agy.permissions] 中的 ask/deny 规则，或改用 profile = "workspace_write"'
            )
        if rules:
            policy["rules"] = rules
    return policy


def codex_exec_permission_args(policy: dict[str, Any]) -> list[str]:
    sandbox = _CODEX_SANDBOX_MAP.get(policy.get("profile", ""))
    if not sandbox:
        return []
    return ["--sandbox", sandbox, "-c", "approval_policy=" + json.dumps(codex_approval_policy(policy))]


def codex_app_server_permission_args(policy: dict[str, Any]) -> list[str]:
    sandbox = _CODEX_SANDBOX_MAP.get(policy.get("profile", ""))
    if not sandbox:
        return []
    return [
        "-c", "sandbox_mode=" + json.dumps(sandbox),
        "-c", "approval_policy=" + json.dumps(codex_approval_policy(policy)),
    ]


def codex_approval_policy(policy: dict[str, Any]) -> str:
    # Unattended workers never pause on interactive approval prompts inside Codex.
    return "never"


def claude_permission_args(policy: dict[str, Any]) -> list[str]:
    if policy.get("profile") == "full_access":
        return ["--dangerously-skip-permissions"]
    return []


def agy_cli_settings(policy: dict[str, Any]) -> dict[str, Any]:
    if policy.get("profile") == "full_access":
        cli_settings: dict[str, Any] = {
            "enableTerminalSandbox": False,
            "allowNonWorkspaceAccess": True,
            "toolPermission": "always-proceed",
        }
    else:
        cli_settings = {
            "enableTerminalSandbox": True,
            "allowNonWorkspaceAccess": False,
            # agy falls back to default mode for accounts that cannot use auto.
            "toolPermission": "proceed-in-sandbox",
        }
    if rules := policy.get("rules"):
        cli_settings["permissions"] = rules
    return cli_settings


def agy_acp_flag(policy: dict[str, Any]) -> str:
    return "--dangerously-skip-permissions" if policy.get("profile") == "full_access" else "--sandbox"


def agy_oneshot_mode_args(policy: dict[str, Any]) -> list[str]:
    if policy.get("profile") == "full_access":
        return ["--dangerously-skip-permissions"]
    return ["--mode", "auto", "--sandbox"]


def agy_should_set_auto_mode(policy: dict[str, Any]) -> bool:
    return policy.get("profile") != "full_access"


def compiled_permission_summary(agent_name: str, settings: dict[str, Any], policy: dict[str, Any]) -> str:
    if agent_name == "agy":
        flag = agy_acp_flag(policy)
        oneshot = " ".join(agy_oneshot_mode_args(policy))
        cli_settings = agy_cli_settings(policy)
        parts = [
            f"acp={flag}",
            f"one-shot={oneshot}",
            f"sandbox={cli_settings['enableTerminalSandbox']}",
            f"nonWorkspace={cli_settings['allowNonWorkspaceAccess']}",
            f"toolPermission={cli_settings['toolPermission']}",
            f"set_mode_auto={agy_should_set_auto_mode(policy)}",
        ]
        if rules := policy.get("rules"):
            parts.append("rules=" + json.dumps(rules, ensure_ascii=False))
        return ", ".join(parts)
    if agent_name == "Codex":
        live_args = codex_app_server_permission_args(policy)
        exec_args = codex_exec_permission_args(policy)
        if exec_args:
            return (
                f"exec={' '.join(exec_args)}, "
                f"app-server={' '.join(live_args)}, "
                f"live approvalPolicy={codex_approval_policy(policy)}"
            )
        raw_args = settings.get("args") or []
        return f"沿用 args={json.dumps(raw_args, ensure_ascii=False)}（live 路径仍传 approvalPolicy={codex_approval_policy(policy)} 并拒绝未授权回调）"
    if agent_name == "Claude Code":
        perm_args = claude_permission_args(policy)
        if perm_args:
            return "cli=" + " ".join(perm_args)
        raw_args = settings.get("args") or []
        return f"沿用 args={json.dumps(raw_args, ensure_ascii=False)}"
    if agent_name == "pi":
        raw_args = settings.get("args") or []
        if policy.get("profile") == "full_access":
            return "pi 无内建沙箱，以当前 OS 用户权限直接执行工具（默认附带 --no-approve）"
        return f"沿用 args={json.dumps(raw_args, ensure_ascii=False)}"
    return ""


def describe_policy(agent_name: str, settings: dict[str, Any], policy: dict[str, Any]) -> str:
    profile = policy["profile"]
    p_src = _SOURCE_LABELS.get(policy["profile_source"], policy["profile_source"])
    approval = policy["tool_approval"]
    a_src = _SOURCE_LABELS.get(policy["tool_approval_source"], policy["tool_approval_source"])
    summary = compiled_permission_summary(agent_name, settings, policy)
    return (
        f"配置意图 profile={profile}（{p_src}），"
        f"工具审批 tool_approval={approval}（{a_src}），"
        f"用户输入/elicitation=decline；生成参数：{summary}"
    )
