# AGENTS.md —— photo-cull

**先读，按顺序：**

1. [`README.md`](README.md) —— 一句话定位、验收信号、为什么不重蹈 2026-05 的覆辙
2. [`.agents/notes/proposed/2026-11-16-cull-spec.md`](.agents/notes/proposed/2026-11-16-cull-spec.md) —— **`Status: accepted`，唯一真源**

规格里没写的，不要自己发明。要改就先改规格。

## 硬规则

能被类型、测试或 lint 卡住的都已经卡住了，所以这里只剩人的判断：

1. **可测试性优先**（P0）。不能被自动化验证的部分缩到最薄一层，并在代码里明说它不可测。
2. **没有对应测试的模块不允许存在**，不做探索式代码。
3. **没有真实导入样本时不出阈值结论**（M5），也不据此判 GO/NO-GO；只允许验证管线。
4. **每条结论带证据**（P5）：命令、输入、阈值，以及「这批数据是否适用」。
5. 每做完一件事留一条可重跑的命令（M6）—— 改文档、改配置也算。

P2「永不真删、默认保留」不靠自觉：`tests/test_dependency_rules.py` 扫遍 `src/cull/**`，
出现 `unlink` / `remove` / `rmtree` 就红。

## 自检

唯一入口（ruff → mypy → pytest；前端没有构建链）：

```bash
uv run python scripts/verify.py
```

顺序、遇错即停、退出码与耗时打印由 `tests/test_verify_entry.py` 钉着；测试条数以
`uv run pytest --collect-only -q` 为准，本文不复述数字。

浏览器回归不在入口里（要 `--with playwright`）：

```bash
uv run --with playwright pytest tests/test_review_browser.py   # 合成夹具
uv run python scripts/trial_regression.py                      # 真实批次：备份 → 回归 → 前后 report
uv run --with playwright python scripts/trial_walkthrough.py   # 录演示视频，不是验收
```

页面默认只做「看照片 / 标要不要 / 确认」；分组反馈、诊断、信号表态是标定量具，
只有 `uv run cull review --db <库> --calibrate` 才出现（见
[`2026-11-20-page-surface.md`](.agents/notes/proposed/2026-11-20-page-surface.md)）。

另有一条仓库卫生检查，**不是功能验证**，别混为一谈：

```bash
uv run python scripts/skill_sync.py --verify
```

它报两类事实，别混读：与锁不符（改动 / 缺失 / 多出，非零退出）＝本地坏了；
落后于上游（上游已变 / 上游已无，只报告）＝本地没坏，且换机器时源库可能根本不在。

技能漂移用**镜像同步**，别整目录覆盖 —— 覆盖会把不用的技能一起搬进来，也留不住删除：
`--sync` 以源库为准重建并重写锁，`--lock` 在源库不在时按盘上内容重登记。

## 技能

`.agents/skills/` 是源库的项目内拷贝，不挂全局聚合链接。入口是
`.agents/skills/mode/pstack-mode`：它按任务挑 playbook，再打开叶子；跨叶子复用的判据是
`judgment/` 下的 `principle-*`。全部技能都带 `disable-model-invocation: true`，模型不会
自己挑，必须由人显式唤起（`/pstack-mode` 起手，或 `/skill:<技能名>` 直点）。

「项目内拷贝、编号、入口与 playbook 存在、没有 tdd」由 `tests/test_agent_docs.py` 钉住，
本文不复述。

## 文档落点

- 规格与决策记录：`.agents/notes/`（文件名 `YYYY-MM-DD-<slug>.md`，接受后标 `Status: accepted`）
- 不要另建 `docs/adr/`；本项目未采用 spec-anchor 契约
