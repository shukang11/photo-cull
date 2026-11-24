# AGENTS.md —— photo-cull

**先读，按顺序：**

1. [`README.md`](README.md) —— 一句话定位、验收信号、为什么不重蹈 2026-05 的覆辙
2. [`.agents/notes/proposed/2026-11-16-cull-spec.md`](.agents/notes/proposed/2026-11-16-cull-spec.md) —— **`Status: accepted`，唯一真源**

规格里没写的，不要自己发明。要改就先改规格。

## 技能

本项目的技能是**项目内拷贝**，不走全局聚合链接（作者 2026-11-16 决定）。
位置 `.agents/skills/`，**59 个**（源库全量，作者 2026-11-18 决定）。
指纹与来源记在 `SOURCE.lock.json`：源库位置只记**相对仓库根**的路径，不写死机器路径。

**不要安装或挂载全局技能**，也不要在本项目里再建第二份副本以外的来源。

**入口是 `mode/pstack-mode`**：它按任务挑一个 playbook（feature / bug-fix / design /
review / simplify / refactor / prototype / handoff / authoring / repo-audit / investigate），
再打开下面的叶子。跨叶子复用的判据在 `judgment/` 的 22 条 `principle-*`，`/` 可直接点。

**59 个技能全部带 `disable-model-invocation: true`（源库就这么写的，本仓库不 fork）** ——
模型不会自己挑，得由人显式唤起：`/pstack-mode` 起手，或 `/skill:<技能名>` 直点。
下表只是「在 pstack-mode 里该往哪条走」的对照，不是自动路由表。

| 场景 | 技能 |
|---|---|
| 任务对不上任何 playbook | `figure-it-out` |
| 需求不清、要盘问 | `grilling` |
| 讨论收敛成规格 | `to-spec` |
| 写实现 | `architect` 先落类型与签名；节奏与证据归 `principle-sequence-verifiable-units`、`principle-prove-it-works` |
| 定模块边界 | `codebase-design`（深模块，先查既有文档） |
| 每轮收口 | `code-review`（Standards 轴 + Spec 轴）、`code-simplify` |
| 出疑难 bug | `diagnosing-bugs` |
| 定术语/状态机 | `domain-modeling` |
| 交互形态验证 | `prototype`（M3 前的静态原型） |
| 写本项目文档 | `writing-for-agents` |
| **环境体检（poteto 落地形态）** | `agent-ready-repository` |
| 上下文将满时交接 | `handoff` |

**没有 `tdd` 技能**：源库于 `9f39b61` 把它拆成 `principle-test-behavior-not-implementation`
与 `principle-prove-it-works`，同步时整技能被移除。再写 `tdd` 就是自己发明第二套。

## 硬规则（来自规格，违反即返工）

1. **P0 可测试性高于一切**。不能被自动化验证的部分要缩到最薄一层并明说；能被验证的先写验证再写实现。
2. **M6 每一步必须留下一条可重跑的命令** —— 包括改文档、改配置。
3. **M5 没有真实导入样本时，禁止产出阈值结论**，也禁止据此判 GO/NO-GO。只允许验证管线。
4. **没有对应测试的模块不允许存在。** 不做探索式代码。
5. **P2 永不真删、默认保留**。代码里不得出现任何直接删除用户照片的路径。
6. **P5 结论必须带证据**：命令、输入、阈值，以及"这批数据是否适用"。

## 自检（每个收口点都跑）

**只有一个验证入口**，不并列列出 ruff / mypy / pytest 三条：

```bash
uv run python scripts/verify.py
```

它按 ruff → mypy → pytest 顺序跑，每步打印自己的耗时，任一步失败立即以非零码退出。
M0 验收时 36 个测试（`test_cli_version` 5 + 五条契约 21 + 夹具自检 10）；验收后契约 2 补了 1 条不可读子目录，现在 37 个。
M1 追加迁移、EXIF、切簇、缓存、HTTP、依赖规则与真实样本回归；M2-0 追加标记与迁移 v4；
M2-1 追加信号数学（`signals`）、评分编排（`scores`）、迁移 v5、两条表态路由与右栏；
M2.5 追加试用轨迹（`trials` + `cull report` 的 trace 段）与「诊断」开关；
M2.6 把单页时间线改成「网格 + 工作台」双模式（原图 100%）、批量丢升级为批次、进度改为组复核；
M2.6 收口追加 939 张试用批次的端到端回归（`tests/test_trial_browser.py`，样本不在盘上时整文件跳过）。
**当前共 356 个**（本机实测 334 通过 + 22 跳过：跳过的是浏览器用例、大批次回归，以及样本不在盘上的真实样本用例）。
本机（macOS，939 张试用库在盘上）实测 `verify.py` 约 16 秒，其中 pytest 约 15.5 秒 —— 旧的「约 2 秒」是更小机器上的旧记录，不是当前事实。

浏览器回归**不是**这条入口的一部分（要 `--with playwright` 才有依赖）：

```bash
uv run --with playwright pytest tests/test_review_browser.py        # 合成夹具，默认浏览器用例
uv run python scripts/trial_regression.py                           # 真实批次：备份 → 浏览器回归 → 前后 report
uv run --with playwright python scripts/trial_walkthrough.py        # 录一段真实批次的使用视频（演示，不是验收）
```

页面默认只做「看照片 / 标要不要 / 确认」；分组反馈、诊断、信号表态是标定量具，
只有显式 `uv run cull review --db <库> --calibrate` 才出现（见
[`.agents/notes/proposed/2026-11-20-page-surface.md`](.agents/notes/proposed/2026-11-20-page-surface.md)）。

另有一条仓库卫生检查，**不是功能验证**，别混为一谈：

```bash
uv run python scripts/skill_sync.py --verify
```

它报两类事实，别混读：本地与锁不符（改动 / 缺失 / 多出，非零退出），以及本地落后于
上游（上游已变 / 上游已无，只报告）。落后不等于本地坏了，且换机器时源库可能根本不在。

技能漂移时用**镜像同步**，别整目录覆盖 —— 覆盖会把不用的技能一起搬进来，也留不住删除：

```bash
uv run python scripts/skill_sync.py --sync     # 以源库为准镜像，然后重建锁
uv run python scripts/skill_sync.py --lock     # 源库不在时，只按盘上内容重登记
```

源库位置按 `--source` → 环境变量 `CULL_SKILLS_SOURCE` → 锁里的相对路径 依次解析。
换机器改这三处之一即可；**不要在脚本或文档里写绝对路径**（`tests/test_skill_sync.py`
盯着这条，锁里出现绝对路径或反斜杠就会红）。

## 文档落点

- 规格与决策记录：`.agents/notes/`（`proposed/` → 接受后标 `Status: accepted`）
- 不要另建 `docs/adr/`；本项目未采用 spec-anchor 契约
