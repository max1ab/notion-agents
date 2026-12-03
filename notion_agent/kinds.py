"""Dynamic task kinds (类型) and per-kind prompt templates.

Built-in presets cover common kinds (`代码`, `调研`, `学习`, `行动`). Any new `类型` option
added in Notion is automatically accepted and receives a structured starter prompt, persisted
both in the optional Notion「Agent 类型配置」data source and under `prompts/kinds/<类型>.md`.
"""
from __future__ import annotations

from pathlib import Path

from . import workspace


BUILTIN_KIND_PROMPTS: dict[str, tuple[str, str]] = {
    "代码": (
        "软件开发、Bug 修复、重构与脚本工程",
        """## 代码类任务工作准则
1. **先读后改**：先查看项目目录现有结构、相关模块与代码风格约定，遵循最小改动原则，不触碰无关文件。
2. **直接落盘**：直接在输出工作目录修改或创建代码文件，保留工作区已有改动，不切换分支或创建 worktree。
3. **实测验证**：修改完成后运行相关的单元测试、类型检查、构建或最小复现验证命令；若测试失败，先定位修复，不能把未通过的代码声称为完成。
4. **交付要求**：在回复中清晰列出改动的文件路径与关键说明、实际执行的验证命令及真实输出摘要，以及剩余风险或限制；验收 JSON 的 `tests` 字段必须如实填写运行过的测试/验证事实。""",
    ),
    "调研": (
        "市场/竞品/用户调研、技术选型与深度信息检索",
        """## 调研类任务工作准则
1. **明确边界与维度**：先界定调研核心问题、目标对象与对比评估维度，避免泛泛而谈。
2. **一手信源优先**：优先检索并交叉核实官方文档、学术论文、权威行业报告或真实社区讨论（如 Reddit、GitHub、HN 等原帖），明确标注来源链接与信息时效。
3. **区分事实与判断**：严格区分「已核实的客观事实/数据」与「基于事实的推断/建议」，给出结构化对比（优劣势、适用场景、成本与潜在坑点）和可执行下一步建议。
4. **成果沉淀与验收**：长篇调研报告可在项目目录下保存结构化 Markdown 文档并在正文中汇总核心结论与文件引用；若无需运行代码测试，验收 JSON 的 `tests` 字段填写信源交叉核查说明（如“已核查官方文档与真实案例链接”）。""",
    ),
    "学习": (
        "概念拆解、原理解析、导师式讲解与知识库沉淀",
        """## 学习类任务工作准则
1. **直觉先行，层层递进**：先用通俗直白的语言讲清核心直觉（它解决什么问题、为什么这样设计），再展开核心定义、底层机制、边界条件与常见误区对比。
2. **案例与类比驱动**：配合最小可理解示例、流程图/对比表或实际场景推演，避免堆砌干瘪术语；涉及公式或代码时逐步解释关键变量与步骤含义。
3. **知识沉淀**：结合项目目录已有学习资料建立知识关联，必要时在项目目录整理结构化笔记或速查卡片并引用路径。
4. **检验与巩固**：在结尾给出 2~3 个费曼自测问题或动手小练习，帮助巩固理解；若无代码运行测试，验收 JSON 的 `tests` 字段说明示例推演或资料核实情况。""",
    ),
    "行动": (
        "具体事务推进、方案落地执行、配置整理与清单核查",
        """## 行动类任务工作准则
1. **拆解可执行清单**：将目标拆解为清晰、可验证的具体执行步骤与前置检查项，逐项推进。
2. **稳妥可控**：操作本机文件、脚本或环境时保持最小影响面与可回滚性；未经本次任务明确授权，不对外发送消息、不发布公开内容、不执行不可逆删除。
3. **逐项核验结果**：每完成一步都核实真实产物或状态变化，不凭假设声称完成。
4. **闭环汇报**：在回复中列出已完成事项、真实核验结果，以及需要用户亲自确认或继续跟进的事项；验收 JSON 的 `tests` 字段填写实际核查结果。""",
    ),
}


def default_kind_summary(kind: str) -> str:
    if kind in BUILTIN_KIND_PROMPTS:
        return BUILTIN_KIND_PROMPTS[kind][0]
    return f"「{kind}」类型任务专属工作流指引（可在页面正文中自定义细化）"


def default_kind_prompt(kind: str) -> str:
    if kind in BUILTIN_KIND_PROMPTS:
        return BUILTIN_KIND_PROMPTS[kind][1].strip()
    return f"""## {kind}类任务工作准则
1. **目标对齐**：准确理解本次「{kind}」任务的核心目标、受众与验收标准；若关键前置信息缺失，明确指出需补充的信息。
2. **结构化推进**：结合项目目录中的已有资料与上下文，分步骤开展工作，必要时将阶段性或最终文档沉淀到输出工作目录。
3. **事实与质量把关**：确保产出的内容、数据或操作结果真实可核查，不编造未经验证的事实或来源。
4. **交付与验收说明**：在最终回复中给出完整、清晰的交付正文与重点总结；代码或命令执行请如实记录验证输出，纯文档/思考类任务在验收 JSON 的 `tests` 字段说明自检与核查情况。""".strip()


def local_prompt_file(prompts_dir: Path, kind: str) -> Path:
    safe = workspace.sanitize_project_dirname(kind)
    return prompts_dir / f"{safe}.md"


def ensure_local_kind_prompt(prompts_dir: Path, kind: str) -> str:
    """Return the local prompt for `kind`, creating a starter `.md` file if absent."""
    prompts_dir.mkdir(parents=True, exist_ok=True)
    path = local_prompt_file(prompts_dir, kind)
    if path.is_file():
        content = path.read_text(encoding="utf-8").strip()
        if content:
            return content
    prompt = default_kind_prompt(kind)
    path.write_text(prompt + "\n", encoding="utf-8")
    return prompt
