#!/usr/bin/env python3
"""demo.sh 的 JSON 美化/提取小工具：从 stdin 读 API JSON，按子命令打印演示文本。

用法：curl ... | python3 scripts/demo_view.py <mode> [args...]
"""
from __future__ import annotations

import json
import sys


def load() -> dict:
    return json.load(sys.stdin)


def cmd_registry(_args: list[str]) -> None:
    d = load()
    print(f"已登记 {d['household_count']}/{d['max_households']} 户：")
    for h in d["households"]:
        print(
            f"  {h['household_no']} {h['household_name']:<5} "
            f"带来 {h['toy_no']} {h['toy_name']} -> 愿收 {h['wanted_toy_no']} "
            f"（状态 {h['toy_status']}）"
        )


def cmd_steps(_args: list[str]) -> None:
    d = load()
    for s in d["exchange_steps"]:
        print(
            f"  第{s['step']}步：{s['giver_household_no']} {s['giver_household_name']} "
            f"交出 {s['toy_no']} {s['toy_name']} → "
            f"{s['receiver_household_no']} {s['receiver_household_name']}"
        )


def cmd_result(_args: list[str]) -> None:
    d = load()
    print("  status =", d.get("status"), "|", d.get("event"))
    print("  message =", d.get("message"))
    if d.get("reason"):
        print("  reason =", d["reason"])
    h = d.get("handover")
    if h:
        print("  交接单:", h["order_no"], "created:", h["created_at"])
        for i in h["items"]:
            print(
                f"    {i['step']}. {i['giver_household_no']} 交 {i['toy_no']} "
                f"{i['toy_name']} -> {i['receiver_household_no']}"
            )
    s = d.get("confirmation_summary")
    if s:
        print("  确认进度:", s)


def cmd_confirm(_args: list[str]) -> None:
    d = load()
    print("  ->", d.get("event"), "|", d.get("status"), "|", (d.get("message") or "")[:110])
    if d.get("reason"):
        print("     reason:", d["reason"])


def cmd_reason(_args: list[str]) -> None:
    d = load()
    print("  status =", d.get("status"))
    print("  reason =", d.get("reason"))


def cmd_nocycle(_args: list[str]) -> None:
    d = load()
    print("  found =", d.get("found"))
    print("  reason =", d.get("reason"))


def cmd_toys(args: list[str]) -> None:
    wanted = set(args)
    d = load()
    for h in d["households"]:
        if h["toy_no"] in wanted:
            print(
                f"  {h['toy_no']} {h['toy_name']}: {h['toy_status']} "
                f"held_by={h['held_by_inquiry_no']} owner={h['owner_household_no']}"
            )


MODES = {
    "registry": cmd_registry,
    "steps": cmd_steps,
    "result": cmd_result,
    "confirm": cmd_confirm,
    "reason": cmd_reason,
    "nocycle": cmd_nocycle,
    "toys": cmd_toys,
}


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in MODES:
        print(f"usage: {sys.argv[0]} {{{'|'.join(MODES)}}} [mode-args...]", file=sys.stderr)
        return 2
    MODES[sys.argv[1]](sys.argv[2:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
