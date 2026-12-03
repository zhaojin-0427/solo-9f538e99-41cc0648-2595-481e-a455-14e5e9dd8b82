"""残拓对位：align.py 纯逻辑测试 + Flask 端到端流程测试。

端到端覆盖：补查定出摆位并写回、对位开始后原版被改动的整批退回、
新格图过不了观测校验的整批退回、确认门槛、点记不足、会话与点记校验。
"""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import align
from app import create_app


# ---------------- align.py 纯逻辑 ----------------

def test_candidate_lefts_clamped_to_grid():
    assert align.candidate_lefts(4, 0, 28) == list(range(0, 29))
    assert align.candidate_lefts(4, -3, 40) == list(range(0, 29))
    assert align.candidate_lefts(4, 30, 31) == []          # 纸宽 4 时左缘最大 28
    assert align.candidate_lefts(32, 0, 0) == [0]
    assert align.candidate_lefts(1, 5, 5) == [5]


def test_remaining_lefts_only_compares_cells_checked_on_both():
    marks1 = {(3, 0): True, (4, 0): False}
    # 第二张宽 1，纸面 (0,0) 着墨：left=3 相符，left=4 冲突，其余未查不比
    marks2 = {(0, 0): True}
    assert align.remaining_lefts(marks1, marks2, [2, 3, 4, 5]) == [2, 3, 5]
    # 第二张留白同理
    marks2 = {(0, 0): False}
    assert align.remaining_lefts(marks1, marks2, [2, 3, 4, 5]) == [2, 4, 5]
    # 两边都查过且全部一致 -> 不排除
    marks2 = {(0, 0): True, (1, 0): False}
    assert align.remaining_lefts(marks1, marks2, [3]) == [3]


def test_agreed_pairs():
    marks1 = {(3, 0): True, (4, 0): False, (5, 0): True}
    marks2 = {(0, 0): True, (1, 0): True, (2, 0): True}   # left=3 -> 格 3,4,5
    assert align.agreed_pairs(marks1, marks2, 3) == 2     # (3,0)、(5,0) 相符
    assert align.agreed_pairs(marks1, marks2, 6) == 0     # 无重叠


def test_recommend_cell_counts_and_insufficient():
    marks1 = {(9, 2): False, (10, 2): True, (11, 2): True, (12, 2): False}
    marks2 = {(0, 2): True}
    lefts = [8, 10, 11]
    rec = align.recommend_cell(marks1, marks2, lefts, width=2)
    assert rec is not None and (rec["u"], rec["y"]) == (1, 2)
    # 点着墨：left 8、11 冲突 -> 剩 1；留白：left 10 冲突 -> 剩 2
    assert rec["remain_inked"] == 1 and rec["remain_blank"] == 2
    # 第一张没有任何点记 -> 第二张未查格都排除不了摆法 -> 点记不足
    assert align.recommend_cell({}, marks2, lefts, width=2) is None
    # 全部未查格都排除不了摆法时也是点记不足
    assert align.recommend_cell(marks1, marks2, lefts, width=1) is None


def test_delta_text():
    assert align.delta_text(0, 0) == "同列、同行"
    assert align.delta_text(2, -3) == "右2列、上3行"
    assert align.delta_text(-1, 4) == "左1列、下4行"


# ---------------- Flask 端到端 ----------------

@pytest.fixture()
def client(tmp_path):
    db_path = str(tmp_path / "test.db")
    app = create_app(db_path=db_path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        c.db_path = db_path
        yield c


def q(sql, db_path, args=()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return rows


def add_block(client, name, color, hexv="#888888"):
    return client.post("/blocks/add",
                       data={"name": name, "color": color, "hex": hexv})


def toggle(client, bid, x, y):
    return client.post(f"/blocks/{bid}/toggle_cell", json={"x": x, "y": y})


def observe(client, x, y, color):
    return client.post("/observe/set", json={"x": x, "y": y, "color": color})


def block_ids(client):
    return [r["id"] for r in q("SELECT id FROM blocks ORDER BY id", client.db_path)]


def start_align(client, bid, width=2, left_min=8, left_max=12):
    return client.post(f"/blocks/{bid}/align",
                       data={"width": width, "left_min": left_min,
                             "left_max": left_max})


def mark(client, sid, sheet, x, y, state):
    return client.post(f"/align/{sid}/mark",
                       json={"sheet": sheet, "x": x, "y": y, "state": state})


def open_session(client):
    rows = q("SELECT * FROM align_sessions WHERE status='open'", client.db_path)
    assert len(rows) == 1
    return rows[0]


def plate_cells(client, bid):
    return {(r["x"], r["y"]) for r in q(
        "SELECT x, y FROM block_cells WHERE block_id=?", client.db_path, (bid,))}


def setup_fragment_scene(client):
    """印版记录有误：多 (9,2)、缺 (11,2)；残拓一按版面坐标、残拓二宽 2。"""
    add_block(client, "版甲", "红", "#cc0000")
    (bid,) = block_ids(client)
    assert toggle(client, bid, 9, 2).get_json()["ok"]
    assert toggle(client, bid, 10, 2).get_json()["ok"]
    start_align(client, bid)
    sid = open_session(client)["id"]
    # 第一张（版面坐标）：(9,2) 留白、(10,2)(11,2) 着墨、(12,2) 留白
    assert mark(client, sid, 1, 9, 2, "blank").get_json()["ok"]
    assert mark(client, sid, 1, 10, 2, "ink").get_json()["ok"]
    assert mark(client, sid, 1, 11, 2, "ink").get_json()["ok"]
    assert mark(client, sid, 1, 12, 2, "blank").get_json()["ok"]
    return bid, sid


def test_align_entry_on_blocks_page(client):
    add_block(client, "版甲", "红")
    (bid,) = block_ids(client)
    html = client.get("/blocks").get_data(as_text=True)
    assert f"/blocks/{bid}/align" in html and "对位" in html
    start_align(client, bid)
    html = client.get("/blocks").get_data(as_text=True)
    assert "对位中" in html


def test_marks_narrow_down_to_unique_placement_and_writeback(client):
    """补查定出摆位：点记 -> 推荐 -> 再点记 -> 唯一摆法 -> 确认写回。"""
    bid, sid = setup_fragment_scene(client)

    # 第二张 (0,2) 着墨：排除 left 9、12，剩 8、10、11
    st = mark(client, sid, 2, 0, 2, "ink").get_json()
    assert st["ok"] and st["remaining"] == [8, 10, 11] and not st["confirmable"]
    # 推荐第二张 (1,2)：点着墨剩 1 种、留白剩 2 种；距上次点记右 1 列同行
    rec = st["rec"]
    assert rec and (rec["u"], rec["y"]) == (1, 2)
    assert rec["remain_inked"] == 1 and rec["remain_blank"] == 2
    assert rec["delta"] == "右1列、同行"
    assert "剩 1 种" in st["rec_text"] and "剩 2 种" in st["rec_text"]

    # 页面同步展示剩余左缘与推荐
    html = client.get(f"/blocks/{bid}/align").get_data(as_text=True)
    assert "8、10、11" in html and "建议补查第二张" in html

    # 按推荐补查 (1,2) 着墨 -> 只剩 left=10，同格相符 2 对，可确认
    st = mark(client, sid, 2, 1, 2, "ink").get_json()
    assert st["remaining"] == [10] and st["confirmable"] and st["agreed"] == 2

    client.post(f"/align/{sid}/confirm")
    # 两张纸的已查格一并写回：(9,2) 除去、(11,2) 补上
    assert plate_cells(client, bid) == {(10, 2), (11, 2)}
    sess = q("SELECT * FROM align_sessions", client.db_path)[0]
    assert sess["status"] == "done" and sess["confirmed_left"] == 10
    # 点记保留为档案
    assert len(q("SELECT * FROM align_marks WHERE session_id=?",
                 client.db_path, (sid,))) == 6
    # 已结束的会话不能再点记
    assert not mark(client, sid, 1, 0, 0, "ink").get_json()["ok"]


def test_writeback_rejected_when_plate_changed_during_align(client):
    """整批退回：对位开始后原版着墨格已有改动。"""
    bid, sid = setup_fragment_scene(client)
    mark(client, sid, 2, 0, 2, "ink")
    st = mark(client, sid, 2, 1, 2, "ink").get_json()
    assert st["remaining"] == [10] and st["confirmable"]

    # 对位期间印版被改动（另一人补了一格）
    assert toggle(client, bid, 0, 0).get_json()["ok"]

    r = client.post(f"/align/{sid}/confirm", follow_redirects=True)
    assert "整批退回" in r.get_data(as_text=True)
    # 写回未发生：(11,2) 未补、(9,2) 未除；对位期间的改动 (0,0) 保留
    assert plate_cells(client, bid) == {(9, 2), (10, 2), (0, 0)}
    # 会话与本次点记都保留
    sess = open_session(client)
    assert sess["id"] == sid
    assert len(q("SELECT * FROM align_marks WHERE session_id=?",
                 client.db_path, (sid,))) == 6
    html = client.get(f"/blocks/{bid}/align").get_data(as_text=True)
    assert "只剩一种摆法" in html


def test_writeback_rejected_when_observation_check_fails(client):
    """整批退回：新格图过不了现有观测校验；印版、展签、点记都保留。"""
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)
    toggle(client, a, 1, 1)
    toggle(client, b, 1, 1)
    toggle(client, a, 5, 5)
    assert observe(client, 1, 1, "蓝").get_json()["ok"]   # 甲先于乙
    assert observe(client, 5, 5, "红").get_json()["ok"]   # 只有甲印 (5,5)
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    assert q("SELECT status FROM label_entries",
             client.db_path)[0]["status"] == "active"

    # 对位：残拓说 (5,5) 留白（若写回则观测 (5,5)=红 无解）
    start_align(client, a, width=1, left_min=5, left_max=5)
    sid = open_session(client)["id"]
    mark(client, sid, 1, 5, 5, "blank")
    mark(client, sid, 1, 5, 6, "ink")
    st = mark(client, sid, 2, 0, 6, "ink").get_json()   # 与第一张 (5,6) 相符
    assert st["remaining"] == [5] and st["confirmable"]

    r = client.post(f"/align/{sid}/confirm", follow_redirects=True)
    assert "未通过现有观测校验" in r.get_data(as_text=True)
    assert plate_cells(client, a) == {(1, 1), (5, 5)}
    assert q("SELECT status FROM label_entries",
             client.db_path)[0]["status"] == "active"
    assert open_session(client)["id"] == sid
    assert len(q("SELECT * FROM align_marks WHERE session_id=?",
                 client.db_path, (sid,))) == 3


def test_confirm_requires_unique_placement(client):
    bid, sid = setup_fragment_scene(client)
    mark(client, sid, 2, 0, 2, "ink")   # 剩 8、10、11 三种
    client.post(f"/align/{sid}/confirm", follow_redirects=True)
    assert plate_cells(client, bid) == {(9, 2), (10, 2)}   # 未写回
    assert open_session(client)["id"] == sid


def test_confirm_requires_agreed_pair(client):
    add_block(client, "版甲", "红")
    (bid,) = block_ids(client)
    start_align(client, bid, width=1, left_min=7, left_max=7)   # 候选只有 7
    sid = open_session(client)["id"]
    st = mark(client, sid, 2, 0, 3, "ink").get_json()
    assert st["remaining"] == [7] and st["agreed"] == 0
    assert not st["confirmable"]
    client.post(f"/align/{sid}/confirm", follow_redirects=True)
    assert plate_cells(client, bid) == set()               # 未写回
    assert open_session(client)["id"] == sid


def test_insufficient_marks_hint(client):
    add_block(client, "版甲", "红")
    (bid,) = block_ids(client)
    start_align(client, bid, width=2, left_min=0, left_max=3)
    sid = open_session(client)["id"]
    # 第一张没有任何点记：第二张未查格都排除不了摆法
    st = mark(client, sid, 2, 0, 0, "ink").get_json()
    assert st["remaining"] == [0, 1, 2, 3]
    assert st["rec"] is None and "点记不足" in st["rec_text"]
    html = client.get(f"/blocks/{bid}/align").get_data(as_text=True)
    assert "点记不足" in html


def test_conflicting_marks_exclude_all(client):
    add_block(client, "版甲", "红")
    (bid,) = block_ids(client)
    start_align(client, bid, width=1, left_min=4, left_max=5)
    sid = open_session(client)["id"]
    mark(client, sid, 1, 4, 0, "ink")
    mark(client, sid, 1, 5, 0, "ink")
    st = mark(client, sid, 2, 0, 0, "blank").get_json()   # 两种摆法都冲突
    assert st["remaining"] == [] and not st["confirmable"]
    assert "矛盾" in st["remaining_text"]


def test_start_session_validation(client):
    add_block(client, "版甲", "红")
    (bid,) = block_ids(client)
    start_align(client, bid, width=0)
    assert q("SELECT * FROM align_sessions", client.db_path) == []
    start_align(client, bid, width=4, left_min=5, left_max=2)     # 下界>上界
    assert q("SELECT * FROM align_sessions", client.db_path) == []
    start_align(client, bid, width=4, left_min=0, left_max=29)    # 超出格图
    assert q("SELECT * FROM align_sessions", client.db_path) == []
    start_align(client, bid, width=4, left_min=0, left_max=28)
    assert len(q("SELECT * FROM align_sessions", client.db_path)) == 1
    # 已有进行中的对位，不得再开
    start_align(client, bid, width=4, left_min=0, left_max=28)
    assert len(q("SELECT * FROM align_sessions", client.db_path)) == 1


def test_mark_validation(client):
    add_block(client, "版甲", "红")
    (bid,) = block_ids(client)
    start_align(client, bid, width=2, left_min=0, left_max=4)
    sid = open_session(client)["id"]
    assert not mark(client, sid, 2, 2, 0, "ink").get_json()["ok"]   # 超出纸宽
    assert not mark(client, sid, 1, 32, 0, "ink").get_json()["ok"]  # 超出版面
    assert not mark(client, sid, 1, 0, 32, "ink").get_json()["ok"]
    assert not mark(client, sid, 3, 0, 0, "ink").get_json()["ok"]   # 纸张编号
    assert not mark(client, sid, 1, 0, 0, "pencil").get_json()["ok"]
    assert q("SELECT * FROM align_marks", client.db_path) == []


def test_erase_and_remark_updates_last_mark(client):
    add_block(client, "版甲", "红")
    (bid,) = block_ids(client)
    start_align(client, bid, width=2, left_min=0, left_max=5)
    sid = open_session(client)["id"]
    mark(client, sid, 2, 0, 0, "ink")
    mark(client, sid, 2, 1, 1, "blank")
    mark(client, sid, 2, 1, 1, "erase")          # 擦除
    mark(client, sid, 2, 0, 5, "blank")          # 上次点记变为 (0,5)
    mark(client, sid, 1, 2, 0, "blank")          # 第一张补点，制造可推荐情形
    st = mark(client, sid, 1, 3, 0, "blank").get_json()
    assert st["ok"]
    rows = q("SELECT sheet, x, y, inked FROM align_marks WHERE session_id=? "
             "ORDER BY id", client.db_path, (sid,))
    assert [(r["sheet"], r["x"], r["y"]) for r in rows] == \
        [(2, 0, 0), (2, 0, 5), (1, 2, 0), (1, 3, 0)]
    # 推荐格 (1,0) 相对上次点记 (0,5)：右 1 列、上 5 行
    assert st["rec"] and st["rec"]["delta"] == "右1列、上5行"


def test_discard_session(client):
    bid, sid = setup_fragment_scene(client)
    mark(client, sid, 2, 0, 2, "ink")
    client.post(f"/align/{sid}/discard")
    assert q("SELECT * FROM align_sessions", client.db_path) == []
    assert q("SELECT * FROM align_marks", client.db_path) == []
    assert plate_cells(client, bid) == {(9, 2), (10, 2)}   # 印版未动


def test_align_pages_render(client):
    add_block(client, "版甲", "红")
    (bid,) = block_ids(client)
    assert client.get(f"/blocks/{bid}/align").status_code == 200
    start_align(client, bid)
    assert client.get(f"/blocks/{bid}/align").status_code == 200
