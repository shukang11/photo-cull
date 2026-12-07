"""把探针分与盲评判官分拼成记分卡，并按预登记规则判定保留/丢弃。

    uv run python scripts/ablate_score.py --root /tmp/ablate --judges <dir-with-judge-json>

为什么单独成一个脚本：预登记里写死了"中位数 + 大于等于 2 分才保留"，判定过程必须能重跑，
否则结论就只是我的一面之词。判官 JSON 从 subagent 产物里原样喂进来，脚本不猜。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

DIMS = ("fit", "contract", "falsifiable", "evidence")
MARGIN = 2
CONDITIONS = ("a", "b", "c")


def load_judge(path: Path) -> dict[str, int]:
    """把一份判官输出读成 {cand-id: 0-40}。容许外面裹了 markdown 围栏。"""

    text = path.read_text(encoding="utf-8").strip()
    start, end = text.find("["), text.rfind("]")
    rows = json.loads(text[start : end + 1])
    return {row["id"]: sum(int(row.get(d, 0)) for d in DIMS) for row in rows}


def unblind(patch_dir: Path) -> dict[str, str]:
    """{cand-id: arm}，来自同一目录的 key.json。"""

    key = json.loads((patch_dir / "key.json").read_text(encoding="utf-8"))
    return {token: meta["arm"] for token, meta in key.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ablate_score.py")
    parser.add_argument("--root", type=Path, default=Path("/tmp/ablate"))
    parser.add_argument("--judges", type=Path, required=True, help="放 judge-*.json 的目录")
    parser.add_argument("--probes", type=Path, help="放 probe-*.json 的目录；缺省则现跑")
    args = parser.parse_args(argv)

    # probe 结果：{task}/{arm} -> 0..60
    probe: dict[str, dict[str, int]] = defaultdict(dict)
    for path in sorted(args.probes.glob("probe-*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        probe[payload["task"]][Path(payload["arm"]).name] = int(payload["probe_total"])

    # judge 结果：{task}/{arm} -> [pass1, pass2]
    judge: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for path in sorted(args.judges.glob("judge-*.json")):
        task = "t1" if path.name.startswith("judge-t1") else "t2"
        blind_dir = args.root / ("blind-t1" if task == "t1" else "blind-t2")
        if path.name.endswith("b.json"):
            blind_dir = args.root / ("blind-t1b" if task == "t1" else "blind-t2b")
        names = unblind(blind_dir)
        for token, total in load_judge(path).items():
            judge[task][names[token]].append(total)

    print(f"{'arm':12} {'probe':>6} {'judge':>7} {'total':>6}")
    table: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for task in ("t1", "t2"):
        for arm, p in sorted(probe[task].items()):
            js = judge[task].get(arm, [])
            j = statistics.mean(js) if js else 0.0
            total = p + j
            table[task][arm.split("-")[1]].append(total)
            print(f"{arm:12} {p:6d} {j:7.1f} {total:6.1f}")

    print("\n== 每条件中位数（3 次重复） ==")
    for task in ("t1", "t2"):
        row = {c: statistics.median(table[task][c]) for c in CONDITIONS if table[task][c]}
        print(f"{task}: " + "  ".join(f"{c.upper()}={v:.1f}" for c, v in row.items()))
        for hi, lo in (("a", "c"), ("b", "c"), ("a", "b")):
            if hi in row and lo in row:
                delta = row[hi] - row[lo]
                verdict = (
                    f"保留 {hi.upper()}"
                    if delta >= MARGIN
                    else f"丢弃 {hi.upper()}，留 {lo.upper()}"
                )
                print(f"   {hi.upper()}-{lo.upper()} = {delta:+.1f}  (门槛 +{MARGIN}) → {verdict}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
