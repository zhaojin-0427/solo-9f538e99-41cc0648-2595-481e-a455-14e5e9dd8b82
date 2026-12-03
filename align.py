"""残拓对位推理：同一印版的两张残拓横向对位。

模型：
- 两张纸行号已对齐（行一一对应），第二张只在 32×32 格内整格横移。
- 第一张按版面坐标点记；第二张有固定宽度（格），左缘落在候选列范围内。
- 两张纸都可点记着墨或留白；只比较两边都查过的格子：
  同一版面格上一边着墨、一边留白即冲突，有冲突的左缘摆法被排除。
"""

GRID = 32


def candidate_lefts(width, left_min, left_max, grid=GRID):
    """左缘候选列：在用户给定范围内、且整张纸不超出格图。"""
    lo = max(0, left_min)
    hi = min(grid - width, left_max)
    if lo > hi:
        return []
    return list(range(lo, hi + 1))


def remaining_lefts(marks1, marks2, lefts):
    """筛出未被排除的左缘摆法。

    marks1: {(x, y): bool} 第一张点记（版面坐标，True=着墨，False=留白）
    marks2: {(u, y): bool} 第二张点记（纸面坐标，u 为距纸左缘的列数）
    摆法 left 被排除，当且仅当存在两边都查过、但着墨/留白不一致的格子。
    """
    out = []
    for left in lefts:
        ok = True
        for (u, y), inked2 in marks2.items():
            v1 = marks1.get((left + u, y))
            if v1 is not None and v1 != inked2:
                ok = False
                break
        if ok:
            out.append(left)
    return out


def agreed_pairs(marks1, marks2, left):
    """某摆法下两边都查过且着墨/留白一致的版面格数量。"""
    n = 0
    for (u, y), inked2 in marks2.items():
        v1 = marks1.get((left + u, y))
        if v1 is not None and v1 == inked2:
            n += 1
    return n


def recommend_cell(marks1, marks2, lefts, width, grid=GRID):
    """推荐第二张上一个未查格：点记后可能排除摆法。

    返回 {"u", "y", "remain_inked", "remain_blank"}：分别表示该格点记着墨 /
    点记留白后还剩几种摆法；找不到能排除摆法的格子时返回 None（点记不足）。
    优选"两种点法都能排除摆法"（保证有进展）、再按排除总数多的格子。
    """
    best = None
    for y in range(grid):
        for u in range(width):
            if (u, y) in marks2:
                continue
            elim_inked = elim_blank = 0
            for left in lefts:
                v1 = marks1.get((left + u, y))
                if v1 is None:
                    continue
                if v1:
                    elim_blank += 1   # 第一张着墨 -> 第二张留白则该摆法冲突
                else:
                    elim_inked += 1
            if elim_inked == 0 and elim_blank == 0:
                continue
            score = (min(elim_inked, elim_blank), elim_inked + elim_blank)
            if best is None or score > best[0]:
                best = (score, u, y,
                        len(lefts) - elim_inked, len(lefts) - elim_blank)
    if best is None:
        return None
    _, u, y, remain_inked, remain_blank = best
    return {"u": u, "y": y, "remain_inked": remain_inked,
            "remain_blank": remain_blank}


def delta_text(du, dy):
    """两格行列差的中文读法：du>0 向右，dy>0 向下。"""
    cols = "同列" if du == 0 else ("右%d列" % du if du > 0 else "左%d列" % -du)
    rows = "同行" if dy == 0 else ("下%d行" % dy if dy > 0 else "上%d行" % -dy)
    return cols + "、" + rows
