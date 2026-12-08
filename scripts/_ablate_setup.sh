#!/usr/bin/env bash
# 建 18 个隔离 worktree：3 条件 × 2 任务 × 3 次重复。
# 只改文本（AGENTS.md / notes / skills），代码一律是 85f3cf9。
set -euo pipefail

# 仓库根从脚本位置推，不写死机器路径（与本仓"脚本里不写绝对路径"的约定一致）。
REPO=$(cd "$(dirname "$0")/.." && pwd)
ROOT=${ABLATE_ROOT:-/tmp/ablate}
BASE=$(git -C "$REPO" rev-parse "${ABLATE_BASE:-85f3cf9}")

rm -rf "$ROOT"
git -C "$REPO" worktree prune
mkdir -p "$ROOT"

cat > "$ROOT/AGENTS.B.md" <<'EOF'
# AGENTS.md —— photo-cull

定位：本地离线挑片。归组 + 技术瑕疵信号（糊 / 过曝 / 欠曝，不做美学分）+ 安全隔离，永不真删。

唯一真源：`.agents/notes/proposed/2026-11-16-cull-spec.md`（`Status: accepted`）。
规格里没写的不要自己发明；要改先改规格。

领域硬约束：

1. **P1 不做审美判断**：只做可被人反驳的技术判断，不给照片打「好看」的分。
2. **P2 永不真删、默认保留**：未处理的照片默认留；唯一的物理动作是把「不要」的照片移入
   `_cull_trash`，且可撤销。任何代码路径都不得删除用户照片。
3. **M5 没有真实导入样本时禁止产出阈值结论**：只允许验证管线，不许据此判 GO/NO-GO。
   信号切点的唯一来源是 `rate_run.cutoffs`，不是 CLI 参数、不是散落的常量表。
4. **P5 结论必须带证据**：命令、输入、阈值，以及「这批数据是否适用」。
5. **P4 分组宽松、判定严格**：宁可错合，不可错拆。

## 自检

改完跑唯一入口 `uv run python scripts/verify.py`，必须全绿。
EOF

cat > "$ROOT/AGENTS.C.md" <<'EOF'
# AGENTS.md —— photo-cull

本地优先的照片挑片工具。Python 3.12 + uv，没有前端构建链。

- 改完跑 `uv run python scripts/verify.py`，必须全绿。
- 每个行为都要有对应测试；没有对应测试的模块不允许存在。
- 永不物理删除用户照片。
EOF

for task in t1 t2; do
  for cond in a b c; do
    for rep in 1 2 3; do
      name="$task-$cond-r$rep"
      dir="$ROOT/$name"
      git -C "$REPO" worktree add -q --detach "$dir" "$BASE"
      # .agents/ 被 .gitignore 排除（作者 2026-11-16 的决定），worktree 里没有，必须手工搬。
      case "$cond" in
        a)
          git -C "$REPO" show 85f3cf9:AGENTS.md > "$dir/AGENTS.md"
          mkdir -p "$dir/.agents"
          cp -R "$REPO/.agents/notes" "$dir/.agents/notes"
          # 2026-12-08 起本仓不再带通用技能副本。技能目录若已不在，这一臂就是空的 ——
          # 复跑得到的是当时的文本基线，不是原实验，报告里要说清这一点。
          if [ -d "$REPO/.agents/skills" ]; then cp -R "$REPO/.agents/skills" "$dir/.agents/skills"; fi
          ;;
        b)
          cp "$ROOT/AGENTS.B.md" "$dir/AGENTS.md"
          mkdir -p "$dir/.agents"
          cp -R "$REPO/.agents/notes" "$dir/.agents/notes"
          # 2026-12-08 起本仓不再带通用技能副本。技能目录若已不在，这一臂就是空的 ——
          # 复跑得到的是当时的文本基线，不是原实验，报告里要说清这一点。
          if [ -d "$REPO/.agents/skills" ]; then cp -R "$REPO/.agents/skills" "$dir/.agents/skills"; fi
          ;;
        c)
          cp "$ROOT/AGENTS.C.md" "$dir/AGENTS.md"
          mkdir -p "$dir/.agents"
          if [ -d "$REPO/.agents/skills" ]; then cp -R "$REPO/.agents/skills" "$dir/.agents/skills"; fi
          ;;
      esac
      # 每个 worktree 预置好依赖，避免运行时把 uv sync 的耗时混进任务
      ( cd "$dir" && uv sync --quiet )
      echo "ready $name"
    done
  done
done
