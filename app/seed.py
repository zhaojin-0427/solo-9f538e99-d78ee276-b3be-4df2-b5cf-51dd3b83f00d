"""演示种子数据：正好 12 户、12 件玩具，覆盖题目剧情与多种闭环情形。

剧情主线（3 户闭环）：
    H01 小车家  T01 小车   愿收 T02 拼图   —— “想拿小车换拼图”
    H02 拼图家  T02 拼图   愿收 T03 积木   —— “拼图主人偏想要积木”
    H03 积木家  T03 积木   愿收 T01 小车   —— 串起闭环

其余 9 户用于演示最短闭环、二人闭环、凑不成、四人闭环等：
    H04/H05：T04 绘本 <-> T05 皮球（2 人闭环）
    H06：T06 玩偶 -> T07 魔方 -> T08 娃娃 -> T07（从 H06 出发不闭合，凑不成）
    H07/H08：T07 魔方 <-> T08 娃娃（2 人闭环）
    H09..H12：T09 恐龙 -> T10 飞机 -> T11 火车 -> T12 轮船 -> T09（4 人闭环）
"""
from __future__ import annotations

from . import db
from .models import RegisterRequest
from .service import register_household

# (户编号, 户名称, 玩具编号, 玩具名称, 愿收玩具编号)
SEED_HOUSEHOLDS: list[tuple[str, str, str, str, str]] = [
    ("H01", "小车家", "T01", "小车", "T02"),
    ("H02", "拼图家", "T02", "拼图", "T03"),
    ("H03", "积木家", "T03", "积木", "T01"),
    ("H04", "绘本家", "T04", "绘本", "T05"),
    ("H05", "皮球家", "T05", "皮球", "T04"),
    ("H06", "玩偶家", "T06", "布偶玩偶", "T07"),
    ("H07", "魔方家", "T07", "三阶魔方", "T08"),
    ("H08", "娃娃家", "T08", "洋娃娃", "T07"),
    ("H09", "恐龙家", "T09", "恐龙玩具", "T10"),
    ("H10", "飞机家", "T10", "航模飞机", "T11"),
    ("H11", "火车家", "T11", "小火车", "T12"),
    ("H12", "轮船家", "T12", "玩具轮船", "T09"),
]


def seed_if_empty() -> bool:
    """库中没有任何户时写入演示数据；已有数据则原样保留。返回是否执行了播种。"""
    db.init_db()
    with db.session() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM households").fetchone()["c"]
    if count > 0:
        return False

    for household_no, name, toy_no, toy_name, wanted in SEED_HOUSEHOLDS:
        register_household(
            RegisterRequest(
                household_no=household_no,
                household_name=name,
                toy_no=toy_no,
                toy_name=toy_name,
                wanted_toy_no=wanted,
            )
        )
    return True


if __name__ == "__main__":
    seeded = seed_if_empty()
    print(f"seed done: {'inserted 12 demo households' if seeded else 'database not empty, skipped'}")
