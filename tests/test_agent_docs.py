"""面向智能体的文本自身的机械约束：链接、状态、别名、易腐数字。

为什么这些不是"文档风格建议"：AGENTS.md 每次会话都被塞进系统提示词（实测 6.6 KB），
而它里面写死的数字与清单每轮都在悄悄失真（2026-12-07 审计时「356 个测试」实际是 488，
playbook 清单少了 `wayfinder`）。凡是能被测试钉住的事实，文字里就不该再复述一遍 ——
复述的那一份没人更新，读过它的人反而会相信错的。

所以本文件的每一条都在做同一件事：把一句话换成一次断言。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "AGENTS.md"
NOTES = ROOT / ".agents" / "notes"
SKILLS = ROOT / ".agents" / "skills"

_MD_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_FENCE = re.compile(r"^\s*```")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _prose(path: Path) -> str:
    """去掉代码块与行内代码：命令和路径里的数字不算"散文里的易腐数字"。"""

    kept: list[str] = []
    in_fence = False
    for line in _text(path).splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            kept.append(_INLINE_CODE.sub("", line))
    return "\n".join(kept)


def _local_targets(markdown: Path) -> list[str]:
    """只取仓库内相对链接：外部 URL、锚点、图片之外的东西都跳过。"""

    out: list[str] = []
    for target in _MD_LINK.findall(_text(markdown)):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        out.append(target.split("#", maxsplit=1)[0])
    return [t for t in out if t]


# ------------------------------------------------------------------ 链接不烂


@pytest.mark.parametrize("doc", ["AGENTS.md", "README.md", "README.zh-CN.md"])
def test_every_local_link_resolves(doc: str) -> None:
    """指向不存在文件的链接比没有链接更坏：它让人相信那里有答案。"""

    path = ROOT / doc
    missing = [t for t in _local_targets(path) if not (ROOT / t).exists()]

    assert not missing, f"{doc} 里有断链：{missing}"


def test_agents_md_cites_only_accepted_notes() -> None:
    """AGENTS.md 声称规格是"唯一真源"，那它就不能把 proposed 的草稿当权威指过去。"""

    cited = [t for t in _local_targets(AGENTS) if t.startswith(".agents/notes/")]

    for target in cited:
        body = _text(ROOT / target)
        assert re.search(r"(?im)^\s*-?\s*status:\s*accepted", body), (
            f"{target} 没有 Status: accepted，不该被 AGENTS.md 当作权威引用"
        )


# ------------------------------------------------------- 笔记的落点与状态约定


def _note_files() -> list[Path]:
    return sorted(NOTES.rglob("*.md"))


def test_there_are_notes_to_check() -> None:
    assert _note_files(), "笔记目录空了：要么路径变了，要么约定作废了，两者都得先改测试"


@pytest.mark.parametrize("note", _note_files(), ids=lambda p: p.name)
def test_note_filename_is_dated(note: Path) -> None:
    """`proposed/` → accepted 的流程按日期排队，文件名没有日期就无法排序与追溯。"""

    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}-[a-z0-9-]+\.md", note.name), (
        f"{note.name} 不符合 YYYY-MM-DD-<slug>.md"
    )


@pytest.mark.parametrize("note", _note_files(), ids=lambda p: p.name)
def test_note_declares_a_status(note: Path) -> None:
    """没有 Status 的笔记既不算草稿也不算决定，读的人无从判断该不该信。"""

    assert re.search(r"(?im)^\s*-?\s*status:\s*\S+", _text(note)), f"{note.name} 缺 Status"


def test_adr_directory_does_not_exist() -> None:
    """本项目没采用 spec-anchor 契约；再建 docs/adr 就是第二套落点。"""

    assert not (ROOT / "docs" / "adr").exists()


# ------------------------------------------------------ 技能拷贝的项目内约束


def _skill_files() -> list[Path]:
    return sorted(SKILLS.rglob("SKILL.md"))


def test_skills_are_a_project_local_copy_not_a_symlink() -> None:
    """作者 2026-11-16 定：项目内拷贝，不挂全局聚合链接。"""

    assert SKILLS.is_dir()
    assert not SKILLS.is_symlink(), ".agents/skills 被换成了链接，换机器就会塌"


@pytest.mark.parametrize("skill", _skill_files(), ids=lambda p: p.parent.name)
def test_skills_opt_out_of_model_invocation(skill: Path) -> None:
    """59 个源技能全部如此：模型不自己挑，得由人显式唤起。少一个就是行为变了。"""

    assert "disable-model-invocation: true" in _text(skill), (
        f"{skill.parent.name} 允许模型自动唤起，与「由人显式挑」的决定不符"
    )


def test_the_pstack_entry_point_and_its_playbooks_exist() -> None:
    """AGENTS.md 只保留"入口在哪"这半句，清单由这里钉住（含曾漏报的 wayfinder）。"""

    playbooks = SKILLS / "mode" / "pstack-mode" / "playbooks"

    found = {p.stem for p in playbooks.glob("*.md")}
    assert "wayfinder" in found
    assert len(found) == 12
    assert (SKILLS / "mode" / "pstack-mode" / "SKILL.md").is_file()


def test_judgment_principles_count_is_pinned() -> None:
    assert len(list((SKILLS / "judgment").glob("principle-*"))) == 22


def test_no_tdd_skill_is_reintroduced() -> None:
    """源库在 9f39b61 拆掉了 tdd；再出现就是自己发明第二套。"""

    assert not [p for p in _skill_files() if "tdd" in str(p.parent)]


# ------------------------------------------------- 易腐数字：不许进系统提示词


VOLATILE = (
    (re.compile(r"共\s*\d+\s*个"), "测试/条目总数"),
    (re.compile(r"\d+\s*个测试"), "测试条数"),
    (re.compile(r"\d+\s*条测试"), "测试条数"),
    (re.compile(r"约\s*\d+(?:\.\d+)?\s*秒"), "实测耗时"),
)


@pytest.mark.parametrize(("pattern", "what"), VOLATILE, ids=[w for _, w in VOLATILE])
def test_agents_md_carries_no_volatile_numbers(pattern: re.Pattern[str], what: str) -> None:
    """数字一旦进了系统提示词，就只能靠人记得去改。

    2026-12-07 审计的实证：AGENTS.md 写「当前共 356 个」，实测 488；写「约 16 秒」，
    实测 23.5 秒。两处都在骗人，且没人更新。要报数就报在 `cull report` 或测试输出里。
    """

    hit = pattern.search(_prose(AGENTS))

    assert hit is None, f"AGENTS.md 里出现易腐数字（{what}）：{hit.group(0)!r}；改由测试或命令产出"


# ------------------------------------- `.agents/` 不入 git：这件事必须写在明处


def test_agents_md_discloses_that_the_spec_is_not_in_version_control() -> None:
    """作者 2026-11-16 决定 `.agents/` 不入 git，于是"唯一真源"在 clone 里根本不存在。

    2026-12-07 的消融实验里，三个臂各有一份工作副本没有 `.agents/notes`，全部报告"规格缺失"。
    那是设计，不是意外 —— 但读文档的人必须先被告知，否则他会以为自己是照着真源在做。
    反过来：哪天把 notes 纳入版本控制，这条断言会红，提醒把这句披露删掉。
    """

    ignored = any(
        line.strip() in {".agents/", ".agents", "/.agents/"}
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        # 只认未取反的规则行
        if line.strip() and not line.strip().startswith("#") and not line.startswith("!")
    )
    disclosed = "不入 git" in _text(AGENTS)

    assert ignored == disclosed, (
        f".gitignore 是否忽略 .agents/ = {ignored}，"
        f"AGENTS.md 是否披露 = {disclosed}；两者必须同时为真或同时为假"
    )


# ------------------------------------------------ 双语 README 不许单边走


def test_bilingual_readmes_keep_the_same_shape() -> None:
    """历史上有过 `docs: bilingual docs sync` 这种补丁 —— 说明漂移真的发生过。

    中英两份都面向人，改一份忘一份是最常见的文档退化。这里只钉形状（章节数、
    代码块数、同一组仓库内链接），不钉译文措辞：钉措辞会逼人做假同步。
    """

    en = ROOT / "README.md"
    zh = ROOT / "README.zh-CN.md"

    for pattern, what in (
        (re.compile(r"(?m)^## "), "二级标题"),
        (re.compile(r"(?m)^```"), "围栏代码标记"),
    ):
        assert len(pattern.findall(_text(en))) == len(pattern.findall(_text(zh))), (
            f"README 两份的{what}数量不一致：改了一份忘了另一份"
        )

    # 顶部的语言切换链接天然互为对方，不算漂移
    toggle = {"README.md", "README.zh-CN.md"}
    assert sorted(set(_local_targets(en)) - toggle) == sorted(set(_local_targets(zh)) - toggle), (
        "两份 README 的仓库内链接不一致"
    )


# ---------------------------------------------- 系统提示词要有预算，不能只靠自觉


# 预算来自 2026-12-07 的消融实验：6425 B 的 A 臂与 296 B 的 C 臂在 6 次任务里
# 分不出差别（两条任务上区间都重叠），而 1132 B 的领域臂在约束型任务上比两者都高
# 且三次重复不重叠。所以上限按"领域规则 + 一处指针"设在 3000 B，超了就得先证明
# 多出来的那几句买到了什么。见 .agents/notes/proposed/2026-12-07-agent-text-audit.md
AGENTS_BUDGET = 3000


def test_agents_md_stays_within_its_context_budget() -> None:
    size = AGENTS.stat().st_size

    assert size <= AGENTS_BUDGET, (
        f"AGENTS.md 现在 {size} B，超过 {AGENTS_BUDGET} B 的预算。"
        "它是每次会话都注入的系统提示词：要么把它变成一条测试/类型/"
        "脚本 --help，要么先改这条预算并在审计记录里补证据。"
    )
