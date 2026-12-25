# AGENTS.md —— photo-cull

本地离线照片挑片工具：归组 + 技术瑕疵信号（糊 / 过曝 / 欠曝，不做美学分）+ 安全隔离。

**先读，按顺序：**

1. [`README.md`](README.md) —— 一句话定位、验收信号、为什么不重蹈 2026-05 的覆辙
2. [`.agents/notes/proposed/2026-11-16-cull-spec.md`](.agents/notes/proposed/2026-11-16-cull-spec.md) —— **`Status: accepted`，唯一真源**

规格里没写的，不要自己发明。要改就先改规格。

## 硬规则

能被类型、测试或 lint 卡住的都已经卡住了，所以这里只剩人的判断：

1. **P1 不做审美判断**：只做可被人反驳的技术判断，不给照片打「好看」的分。
2. **可测试性优先**（P0）。不能被自动化验证的部分缩到最薄一层，并在代码里明说它不可测。
3. **没有对应测试的模块不允许存在**，不做探索式代码。
4. **没有真实导入样本时不出阈值结论**（M5），也不据此判 GO/NO-GO；只允许验证管线。
   信号切点的唯一来源是 `rate_run.cutoffs`，不是 CLI 参数、不是散落的常量表。
5. **每条结论带证据**（P5）：命令、输入、阈值，以及「这批数据是否适用」。
6. **分组宽松、判定严格**（P4）：宁可错合，不可错拆。

P2「永不真删、默认保留」不靠自觉：`tests/test_dependency_rules.py` 扫遍 `src/cull/**`，
出现 `unlink` / `remove` / `rmtree` 就红。
安全红线与不设防边界：[docs/SECURITY.md](docs/SECURITY.md)。

## 自检

唯一入口（ruff → mypy → pytest；前端没有构建链）：

```bash
uv run python scripts/verify.py
```

Launch / Doctor / Drive / Evidence / Cleanup：[docs/VERIFY.md](docs/VERIFY.md)。

顺序、遇错即停、退出码与耗时由 `tests/test_verify_entry.py` 钉着。测试条数、实测耗时这类
会变的数字一律以命令输出为准 —— 本文不复述，`tests/test_agent_docs.py` 会拦下它们。

其余命令（浏览器回归、试用批次回归、技能镜像同步）住在各自脚本的 docstring 与 `--help` 里。
**别在本文再抄一份**：抄的那份没人更新，而它进了每次会话的系统提示词。

## 技能

通用技能不在本仓：源库住在 `Workspace/projects/skills`，按需在用户级安装后由人显式唤起
（`/skill:<技能名>`），模型不自己挑。本仓只在真的需要一条**只属于这个项目**的技能时才建
`.agents/skills/`，不要把那 59 个再拷回来。

## 文档落点

- 规格与决策记录：`.agents/notes/`（文件名 `YYYY-MM-DD-<slug>.md`，接受后标 `Status: accepted`）
- **`.agents/` 不入 git**（作者 2026-11-16）：clone 出来的仓库里没有规格，也没有项目技能。
- 不要另建 `docs/adr/`；本项目未采用 spec-anchor 契约
- 双语 `README.md` / `README.zh-CN.md` 成对同步；版本号唯一来源 `pyproject.toml`；git tag 待验证通过后再打
