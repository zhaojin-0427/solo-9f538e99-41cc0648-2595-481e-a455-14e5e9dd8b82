"""套色版画印序管理网页（Flask）。

页面：
- /blocks   印版编辑页：录入/修改/删除印版、点选着墨格；展签待复核列表也在此页；
            每块版有"对位"入口，用两张残拓校正印版格图。
- /observe  成品观测页：在 32x32 成品格图上点记、改色、擦除观测。
- /query    印序查询页：选两块版，给出确定结论或两条相反的相符印序。
- /label    展签页：当前有效的印序结论。

规则：
- 任何改动提交前校验：若导致没有任何印序符合观测，则回滚本次改动，
  原观测与展签照用。
- 改动生效后复核展签：失去依据的结论自动撤下，在编辑页标为待复核。
- 残拓对位写回前再查两道：对位开始后原版着墨格被改动、或新格图过不了
  观测校验，都整批退回——印版、展签与本次点记均保留。
"""

import json
import os

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, url_for)

import align
import db as dbmod
import logic

GRID = 32
MAX_BLOCKS = 12
DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "data", "printshop.db")


def create_app(db_path=None):
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or os.environ.get("PRINTSHOP_DB", DEFAULT_DB)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "printshop-dev-secret")
    dbmod.init_db(app.config["DB_PATH"])

    def get_db():
        if "db" not in g:
            g.db = dbmod.connect(app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    # ---------------- 数据装载 ----------------

    def load_blocks(conn):
        rows = conn.execute("SELECT * FROM blocks ORDER BY id").fetchall()
        blocks = [dict(r, cells=set()) for r in rows]
        by_id = {b["id"]: b for b in blocks}
        for r in conn.execute("SELECT block_id, x, y FROM block_cells"):
            by_id[r["block_id"]]["cells"].add((r["x"], r["y"]))
        return blocks

    def load_obs(conn):
        return {(r["x"], r["y"]): r["color"]
                for r in conn.execute("SELECT x, y, color FROM observations")}

    def palette_of(blocks):
        """墨色 -> 展示色（取第一块同色的版）。"""
        pal = {}
        for b in blocks:
            pal.setdefault(b["color"], b["hex"])
        return pal

    # ---------------- 改动校验与展签复核 ----------------

    def revalidate_labels(conn, blocks, obs):
        """改动生效前复核展签：失去依据的结论撤下并标为待复核。"""
        idx = {b["id"]: i for i, b in enumerate(blocks)}
        entries = conn.execute(
            "SELECT * FROM label_entries WHERE status='active'").fetchall()
        for e in entries:
            if e["a_id"] not in idx or e["b_id"] not in idx:
                conn.execute(
                    "UPDATE label_entries SET status='pending', reason=?, "
                    "updated_at=datetime('now','localtime') WHERE id=?",
                    ("相关印版已被删除，结论失去依据", e["id"]))
                continue
            res = logic.analyze_pair(blocks, obs, idx[e["a_id"]], idx[e["b_id"]])
            if res["status"] == "a_first":
                # 结论仍成立，刷新版名/墨色快照
                a, b = blocks[idx[e["a_id"]]], blocks[idx[e["b_id"]]]
                conn.execute(
                    "UPDATE label_entries SET a_name=?, b_name=?, a_color=?, "
                    "b_color=?, updated_at=datetime('now','localtime') WHERE id=?",
                    (a["name"], b["name"], a["color"], b["color"], e["id"]))
            else:
                reason = {
                    "undetermined": "改动后两块版的先后已不能确定",
                    "b_first": "改动后相符印序支持相反的先后",
                    "unsat": "当前观测下不存在相符印序",
                    "timeout": "印序校验超时",
                }.get(res["status"], "结论失去依据")
                conn.execute(
                    "UPDATE label_entries SET status='pending', reason=?, "
                    "updated_at=datetime('now','localtime') WHERE id=?",
                    (reason, e["id"]))

    def finalize_change(conn):
        """改动提交前校验。返回 (ok, msg)；无解或超时则回滚。"""
        blocks, obs = load_blocks(conn), load_obs(conn)
        try:
            solvable = logic.has_solution(blocks, obs)
            if solvable:
                revalidate_labels(conn, blocks, obs)
        except logic.SearchBudgetExceeded:
            conn.rollback()
            return False, "印序校验超时，本次改动已退回，原观测与展签照用。"
        if not solvable:
            conn.rollback()
            return False, "本次改动会导致没有任何印序符合观测，已退回，原观测与展签照用。"
        conn.commit()
        return True, None

    def valid_xy(x, y):
        return isinstance(x, int) and isinstance(y, int) \
            and 0 <= x < GRID and 0 <= y < GRID

    # ---------------- 残拓对位 ----------------

    def load_align_marks(conn, sid):
        """读出一次对位的全部点记。

        返回 (marks1, marks2, last2)：第一张版面坐标、第二张纸面坐标，
        以及第二张最近一次点记 (u, y)（无则 None）。
        """
        marks1, marks2 = {}, {}
        last2 = None
        rows = conn.execute(
            "SELECT sheet, x, y, inked, id FROM align_marks "
            "WHERE session_id=? ORDER BY id", (sid,)).fetchall()
        max_id2 = -1
        for r in rows:
            inked = bool(r["inked"])
            if r["sheet"] == 1:
                marks1[(r["x"], r["y"])] = inked
            else:
                marks2[(r["x"], r["y"])] = inked
                if r["id"] > max_id2:
                    max_id2 = r["id"]
                    last2 = (r["x"], r["y"])
        return marks1, marks2, last2

    def align_status(session, marks1, marks2, last2):
        """汇总一次对位的当前状态（供页面渲染与点记接口返回）。"""
        width = session["width"]
        cands = align.candidate_lefts(width, session["left_min"],
                                      session["left_max"])
        lefts = align.remaining_lefts(marks1, marks2, cands)
        st = {"total": len(cands), "remaining": lefts,
              "excluded": len(cands) - len(lefts),
              "rec": None, "confirmable": False, "agreed": 0,
              "confirmed_left": None}
        n = len(lefts)
        if n == 0:
            st["remaining_text"] = \
                "所有摆法均被排除：两张纸的点记相互矛盾，请擦除矛盾点记。"
            st["rec_text"] = ""
            st["confirm_hint"] = "所有摆法均被排除，请先擦除矛盾点记。"
        elif n == 1:
            left = lefts[0]
            agreed = align.agreed_pairs(marks1, marks2, left)
            st.update(confirmed_left=left, agreed=agreed,
                      confirmable=agreed >= 1)
            st["remaining_text"] = \
                "只剩一种摆法：左缘 = %d（同格点记相符 %d 对）。" % (left, agreed)
            st["rec_text"] = ""
            st["confirm_hint"] = (
                "可确认：摆法唯一且同格点记相符 %d 对。" % agreed
                if agreed >= 1 else
                "摆法唯一，但尚无同格点记相符，不能确认写回。")
        else:
            st["remaining_text"] = "还可能左缘（剩 %d / 共 %d 种）：%s" % (
                n, len(cands), "、".join(str(v) for v in lefts))
            rec = align.recommend_cell(marks1, marks2, lefts, width)
            if rec is None:
                st["rec_text"] = ("点记不足：第二张剩余未查格都不能再排除摆法，"
                                  "请先在第一张补点着墨或留白。")
            else:
                if last2 is not None:
                    rec["delta"] = align.delta_text(rec["u"] - last2[0],
                                                    rec["y"] - last2[1])
                    where = "第%d列、第%d行（距上次点记：%s）" % (
                        rec["u"] + 1, rec["y"] + 1, rec["delta"])
                else:
                    where = "第%d列、第%d行" % (rec["u"] + 1, rec["y"] + 1)
                st["rec"] = rec
                st["rec_text"] = (
                    "建议补查第二张%s：点记着墨则剩 %d 种，点记留白则剩 %d 种。"
                    % (where, rec["remain_inked"], rec["remain_blank"]))
            st["confirm_hint"] = \
                "还剩 %d 种摆法，排除到唯一且至少一对同格点记相符后可确认。" % n
        return st

    def open_align_sessions(conn):
        return {r["block_id"] for r in conn.execute(
            "SELECT DISTINCT block_id FROM align_sessions WHERE status='open'")}

    # ---------------- 页面 ----------------

    @app.route("/")
    def index():
        return redirect(url_for("blocks_page"))

    @app.route("/blocks")
    def blocks_page():
        conn = get_db()
        blocks = load_blocks(conn)
        obs = load_obs(conn)
        pal = palette_of(blocks)
        selected = request.args.get("selected", type=int)
        ids = {b["id"] for b in blocks}
        if selected not in ids:
            selected = blocks[0]["id"] if blocks else None
        sel = next((b for b in blocks if b["id"] == selected), None)
        owners = {}
        for b in blocks:
            for cell in b["cells"]:
                owners.setdefault(cell, []).append(b["name"])
        cells = []
        for y in range(GRID):
            for x in range(GRID):
                cell = (x, y)
                if sel and cell in sel["cells"]:
                    bg, cls = sel["hex"], "cell inked"
                elif cell in owners:
                    bg, cls = "#e3e3e3", "cell"
                else:
                    bg, cls = "#ffffff", "cell"
                style = "background:" + bg
                title = "、".join(owners.get(cell, []))
                if cell in obs:
                    cls += " has-obs"
                    style += ";--obs:" + pal.get(obs[cell], "#000000")
                    title += ("｜观测：" if title else "观测：") + obs[cell]
                cells.append({"x": x, "y": y, "cls": cls, "style": style,
                              "title": title, "other": 1 if cell in owners else 0})
        pending = [dict(r) for r in conn.execute(
            "SELECT * FROM label_entries WHERE status='pending' "
            "ORDER BY updated_at DESC")]
        return render_template("blocks.html", blocks=blocks, sel=sel,
                               cells=cells, pending=pending, obs_count=len(obs),
                               open_aligns=open_align_sessions(conn),
                               max_blocks=MAX_BLOCKS, g32=range(GRID))

    @app.route("/blocks/add", methods=["POST"])
    def add_block():
        conn = get_db()
        count = conn.execute("SELECT COUNT(*) c FROM blocks").fetchone()["c"]
        if count >= MAX_BLOCKS:
            flash("至多录入 %d 块印版。" % MAX_BLOCKS)
            return redirect(url_for("blocks_page"))
        name = (request.form.get("name") or "").strip() or "版%d" % (count + 1)
        color = (request.form.get("color") or "").strip()
        hexv = (request.form.get("hex") or "#888888").strip()
        if not color:
            flash("请填写墨色。")
            return redirect(url_for("blocks_page"))
        cur = conn.execute(
            "INSERT INTO blocks (name, color, hex) VALUES (?,?,?)",
            (name[:40], color[:40], hexv[:20]))
        ok, msg = finalize_change(conn)
        flash(msg) if not ok else None
        return redirect(url_for("blocks_page", selected=cur.lastrowid))

    @app.route("/blocks/<int:bid>/update", methods=["POST"])
    def update_block(bid):
        conn = get_db()
        if not conn.execute("SELECT 1 FROM blocks WHERE id=?", (bid,)).fetchone():
            abort(404)
        name = (request.form.get("name") or "").strip()
        color = (request.form.get("color") or "").strip()
        hexv = (request.form.get("hex") or "#888888").strip()
        if not name or not color:
            flash("版名与墨色均不能为空。")
            return redirect(url_for("blocks_page", selected=bid))
        conn.execute("UPDATE blocks SET name=?, color=?, hex=? WHERE id=?",
                     (name[:40], color[:40], hexv[:20], bid))
        ok, msg = finalize_change(conn)
        flash(msg if not ok else "已保存。")
        return redirect(url_for("blocks_page", selected=bid))

    @app.route("/blocks/<int:bid>/delete", methods=["POST"])
    def delete_block(bid):
        conn = get_db()
        conn.execute("DELETE FROM blocks WHERE id=?", (bid,))
        ok, msg = finalize_change(conn)
        flash(msg if not ok else "已删除该印版。")
        return redirect(url_for("blocks_page"))

    @app.route("/blocks/<int:bid>/toggle_cell", methods=["POST"])
    def toggle_cell(bid):
        conn = get_db()
        data = request.get_json(silent=True) or {}
        x, y = data.get("x"), data.get("y")
        if not valid_xy(x, y):
            return jsonify(ok=False, msg="格子坐标无效。")
        if not conn.execute("SELECT 1 FROM blocks WHERE id=?", (bid,)).fetchone():
            return jsonify(ok=False, msg="印版不存在。")
        exists = conn.execute(
            "SELECT 1 FROM block_cells WHERE block_id=? AND x=? AND y=?",
            (bid, x, y)).fetchone()
        if exists:
            conn.execute(
                "DELETE FROM block_cells WHERE block_id=? AND x=? AND y=?",
                (bid, x, y))
            inked = False
        else:
            conn.execute(
                "INSERT INTO block_cells (block_id, x, y) VALUES (?,?,?)",
                (bid, x, y))
            inked = True
        ok, msg = finalize_change(conn)
        if not ok:
            return jsonify(ok=False, msg=msg)
        return jsonify(ok=True, inked=inked)

    # ---------------- 残拓对位 ----------------

    @app.route("/blocks/<int:bid>/align", methods=["GET", "POST"])
    def align_page(bid):
        conn = get_db()
        block = conn.execute("SELECT * FROM blocks WHERE id=?",
                             (bid,)).fetchone()
        if not block:
            abort(404)
        if request.method == "POST":
            # 开始新对位：第二张宽度 + 左缘可能列范围
            if conn.execute(
                    "SELECT 1 FROM align_sessions "
                    "WHERE block_id=? AND status='open'", (bid,)).fetchone():
                flash("该印版已有进行中的对位，请先完成或放弃。")
                return redirect(url_for("align_page", bid=bid))
            width = request.form.get("width", type=int)
            left_min = request.form.get("left_min", type=int)
            left_max = request.form.get("left_max", type=int)
            if width is None or not 1 <= width <= GRID:
                flash("第二张宽度须为 1–32 的整数。")
                return redirect(url_for("align_page", bid=bid))
            if left_min is None or left_max is None \
                    or not 0 <= left_min <= left_max <= GRID - width:
                flash("左缘范围无效：宽度 %d 格时左缘须在 0–%d 之间，"
                      "且下界不大于上界。" % (width, GRID - width))
                return redirect(url_for("align_page", bid=bid))
            cells = ["%d,%d" % (r["x"], r["y"]) for r in conn.execute(
                "SELECT x, y FROM block_cells WHERE block_id=? ORDER BY y, x",
                (bid,))]
            conn.execute(
                "INSERT INTO align_sessions "
                "(block_id, width, left_min, left_max, baseline) "
                "VALUES (?,?,?,?,?)",
                (bid, width, left_min, left_max, json.dumps(cells)))
            conn.commit()
            flash("已开始对位：第二张宽 %d 格，左缘候选 %d–%d 列。"
                  "点记随点随存。" % (width, left_min, left_max))
            return redirect(url_for("align_page", bid=bid))

        session = conn.execute(
            "SELECT * FROM align_sessions WHERE block_id=? AND status='open' "
            "ORDER BY id DESC", (bid,)).fetchone()
        done = [dict(r) for r in conn.execute(
            "SELECT * FROM align_sessions WHERE block_id=? AND status='done' "
            "ORDER BY id DESC", (bid,))]
        st = cells1 = cells2 = plate_count = None
        if session:
            session = dict(session)
            marks1, marks2, last2 = load_align_marks(conn, session["id"])
            st = align_status(session, marks1, marks2, last2)
            plate = {(r["x"], r["y"]) for r in conn.execute(
                "SELECT x, y FROM block_cells WHERE block_id=?", (bid,))}
            plate_count = len(plate)
            cells1 = []
            for y in range(GRID):
                for x in range(GRID):
                    m = marks1.get((x, y))
                    cls = "cell"
                    if (x, y) in plate:
                        cls += " plate"
                    if m is True:
                        cls += " m-ink"
                    elif m is False:
                        cls += " m-blank"
                    cells1.append({"x": x, "y": y, "cls": cls,
                                   "title": "版面 第%d列 第%d行" % (x + 1, y + 1)})
            cells2 = []
            rec = st["rec"]
            for y in range(GRID):
                for u in range(session["width"]):
                    m = marks2.get((u, y))
                    cls = "cell"
                    if m is True:
                        cls += " m-ink"
                    elif m is False:
                        cls += " m-blank"
                    if rec and rec["u"] == u and rec["y"] == y:
                        cls += " rec"
                    cells2.append({"x": u, "y": y, "cls": cls,
                                   "title": "纸面 第%d列 第%d行" % (u + 1, y + 1)})
        return render_template("align.html", block=dict(block),
                               session=session, st=st,
                               cells1=cells1, cells2=cells2,
                               plate_count=plate_count, done=done,
                               g32=range(GRID))

    @app.route("/align/<int:sid>/mark", methods=["POST"])
    def align_mark(sid):
        conn = get_db()
        s = conn.execute("SELECT * FROM align_sessions WHERE id=?",
                         (sid,)).fetchone()
        if not s or s["status"] != "open":
            return jsonify(ok=False, msg="对位不存在或已结束。")
        data = request.get_json(silent=True) or {}
        sheet, state = data.get("sheet"), data.get("state")
        x, y = data.get("x"), data.get("y")
        if sheet not in (1, 2) or state not in ("ink", "blank", "erase") \
                or not isinstance(x, int) or not isinstance(y, int) \
                or not 0 <= y < GRID:
            return jsonify(ok=False, msg="点记无效。")
        if sheet == 1 and not 0 <= x < GRID:
            return jsonify(ok=False, msg="格子坐标无效。")
        if sheet == 2 and not 0 <= x < s["width"]:
            return jsonify(ok=False, msg="该列超出第二张纸面宽度。")
        # 先删后插，让 id 递增，"上次点记"取最新一条
        conn.execute(
            "DELETE FROM align_marks WHERE session_id=? AND sheet=? "
            "AND x=? AND y=?", (sid, sheet, x, y))
        if state != "erase":
            conn.execute(
                "INSERT INTO align_marks (session_id, sheet, x, y, inked) "
                "VALUES (?,?,?,?,?)",
                (sid, sheet, x, y, 1 if state == "ink" else 0))
        conn.execute(
            "UPDATE align_sessions SET updated_at=datetime('now','localtime') "
            "WHERE id=?", (sid,))
        conn.commit()   # 点记随点随存：写回被退回时点记仍保留
        marks1, marks2, last2 = load_align_marks(conn, sid)
        st = align_status(dict(s), marks1, marks2, last2)
        st["ok"] = True
        st["mark"] = None if state == "erase" else state
        return jsonify(st)

    @app.route("/align/<int:sid>/confirm", methods=["POST"])
    def align_confirm(sid):
        conn = get_db()
        s = conn.execute("SELECT * FROM align_sessions WHERE id=?",
                         (sid,)).fetchone()
        if not s or s["status"] != "open":
            abort(404)
        bid = s["block_id"]
        marks1, marks2, last2 = load_align_marks(conn, sid)
        st = align_status(dict(s), marks1, marks2, last2)
        if len(st["remaining"]) != 1:
            if st["remaining"]:
                flash("摆法尚未唯一（还剩 %d 种），不能确认写回。"
                      % len(st["remaining"]))
            else:
                flash("所有摆法均被排除，请先擦除矛盾点记，不能确认写回。")
            return redirect(url_for("align_page", bid=bid))
        if not st["confirmable"]:
            flash("尚无同格点记相符，不能确认写回。")
            return redirect(url_for("align_page", bid=bid))
        left = st["confirmed_left"]
        # 闸一：对位开始后原版着墨格是否已有改动
        current = {"%d,%d" % (r["x"], r["y"]) for r in conn.execute(
            "SELECT x, y FROM block_cells WHERE block_id=?", (bid,))}
        if current != set(json.loads(s["baseline"])):
            flash("对位开始后印版着墨格已有改动，本次写回整批退回；"
                  "印版、展签与本次点记均保留。")
            return redirect(url_for("align_page", bid=bid))
        # 两张纸的已查格一并写回：着墨补上、留白除去
        for (x, y), inked in marks1.items():
            if inked:
                conn.execute(
                    "INSERT OR IGNORE INTO block_cells (block_id, x, y) "
                    "VALUES (?,?,?)", (bid, x, y))
            else:
                conn.execute(
                    "DELETE FROM block_cells WHERE block_id=? AND x=? AND y=?",
                    (bid, x, y))
        for (u, y), inked in marks2.items():
            if inked:
                conn.execute(
                    "INSERT OR IGNORE INTO block_cells (block_id, x, y) "
                    "VALUES (?,?,?)", (bid, left + u, y))
            else:
                conn.execute(
                    "DELETE FROM block_cells WHERE block_id=? AND x=? AND y=?",
                    (bid, left + u, y))
        conn.execute(
            "UPDATE align_sessions SET status='done', confirmed_left=?, "
            "updated_at=datetime('now','localtime') WHERE id=?", (left, sid))
        # 闸二：新格图须过现有观测校验；不过则整批退回（点记已另行提交，保留）
        ok, _msg = finalize_change(conn)
        if not ok:
            flash("新格图未通过现有观测校验，本次写回整批退回；"
                  "印版、展签与本次点记均保留。")
            return redirect(url_for("align_page", bid=bid))
        flash("已确认左缘 = %d，两张残拓的已查格已写回印版。" % left)
        return redirect(url_for("blocks_page", selected=bid))

    @app.route("/align/<int:sid>/discard", methods=["POST"])
    def align_discard(sid):
        conn = get_db()
        s = conn.execute("SELECT * FROM align_sessions WHERE id=?",
                         (sid,)).fetchone()
        if not s:
            abort(404)
        bid = s["block_id"]
        conn.execute("DELETE FROM align_sessions WHERE id=?", (sid,))
        conn.commit()
        flash("已放弃本次对位，点记已清除；印版未改动。")
        return redirect(url_for("blocks_page", selected=bid))

    @app.route("/observe")
    def observe_page():
        conn = get_db()
        blocks = load_blocks(conn)
        obs = load_obs(conn)
        pal = palette_of(blocks)
        owners = {}
        for b in blocks:
            for cell in b["cells"]:
                owners.setdefault(cell, []).append(b["name"])
        cells = []
        for y in range(GRID):
            for x in range(GRID):
                cell = (x, y)
                title = "、".join(owners.get(cell, []))
                if cell in obs:
                    bg, cls = pal.get(obs[cell], "#000000"), "cell obs"
                    title += ("｜观测：" if title else "观测：") + obs[cell]
                elif cell in owners:
                    bg, cls = "#f0f0f0", "cell"
                else:
                    bg, cls = "#ffffff", "cell"
                cells.append({"x": x, "y": y, "cls": cls,
                              "style": "background:" + bg, "title": title,
                              "any": 1 if cell in owners else 0})
        return render_template("observe.html", cells=cells, palette=pal,
                               obs_count=len(obs), g32=range(GRID))

    @app.route("/observe/set", methods=["POST"])
    def observe_set():
        conn = get_db()
        data = request.get_json(silent=True) or {}
        x, y, color = data.get("x"), data.get("y"), (data.get("color") or "").strip()
        if not valid_xy(x, y) or not color:
            return jsonify(ok=False, msg="观测无效。")
        conn.execute(
            "INSERT INTO observations (x, y, color) VALUES (?,?,?) "
            "ON CONFLICT(x, y) DO UPDATE SET color=excluded.color",
            (x, y, color[:40]))
        ok, msg = finalize_change(conn)
        if not ok:
            return jsonify(ok=False, msg=msg)
        return jsonify(ok=True)

    @app.route("/observe/erase", methods=["POST"])
    def observe_erase():
        conn = get_db()
        data = request.get_json(silent=True) or {}
        x, y = data.get("x"), data.get("y")
        if not valid_xy(x, y):
            return jsonify(ok=False, msg="格子坐标无效。")
        conn.execute("DELETE FROM observations WHERE x=? AND y=?", (x, y))
        ok, msg = finalize_change(conn)
        if not ok:
            return jsonify(ok=False, msg=msg)
        return jsonify(ok=True)

    @app.route("/query")
    def query_page():
        conn = get_db()
        blocks = load_blocks(conn)
        obs = load_obs(conn)
        a_id = request.args.get("a", type=int)
        b_id = request.args.get("b", type=int)
        idx = {b["id"]: i for i, b in enumerate(blocks)}
        result = None
        if a_id is not None and b_id is not None:
            if a_id == b_id:
                result = {"status": "same"}
            elif a_id not in idx or b_id not in idx:
                result = {"status": "missing"}
            else:
                res = logic.analyze_pair(blocks, obs, idx[a_id], idx[b_id])
                result = dict(res)
                for key in ("order", "order_ab", "order_ba"):
                    if key in result:
                        result[key] = [blocks[i] for i in result[key]]
                result["a"] = blocks[idx[a_id]]
                result["b"] = blocks[idx[b_id]]
        return render_template("query.html", blocks=blocks, result=result,
                               a_id=a_id, b_id=b_id)

    @app.route("/label")
    def label_page():
        conn = get_db()
        entries = [dict(r) for r in conn.execute(
            "SELECT * FROM label_entries WHERE status='active' ORDER BY id")]
        pending_count = conn.execute(
            "SELECT COUNT(*) c FROM label_entries WHERE status='pending'"
        ).fetchone()["c"]
        return render_template("label.html", entries=entries,
                               pending_count=pending_count)

    @app.route("/label/collect", methods=["POST"])
    def collect_label():
        conn = get_db()
        a_id = request.form.get("a_id", type=int)
        b_id = request.form.get("b_id", type=int)
        blocks = load_blocks(conn)
        obs = load_obs(conn)
        idx = {b["id"]: i for i, b in enumerate(blocks)}
        if a_id not in idx or b_id not in idx or a_id == b_id:
            flash("印版选择无效，未收录。")
            return redirect(url_for("query_page"))
        res = logic.analyze_pair(blocks, obs, idx[a_id], idx[b_id])
        if res["status"] != "a_first":
            flash("该结论在当前观测下不成立，未收录。")
            return redirect(url_for("query_page", a=a_id, b=b_id))
        a, b = blocks[idx[a_id]], blocks[idx[b_id]]
        row = conn.execute(
            "SELECT * FROM label_entries WHERE a_id=? AND b_id=?",
            (a_id, b_id)).fetchone()
        if row and row["status"] == "active":
            flash("展签中已有该结论。")
        elif row:
            conn.execute(
                "UPDATE label_entries SET status='active', reason=NULL, "
                "a_name=?, b_name=?, a_color=?, b_color=?, "
                "updated_at=datetime('now','localtime') WHERE id=?",
                (a["name"], b["name"], a["color"], b["color"], row["id"]))
            conn.commit()
            flash("已重新收进展签。")
        else:
            conn.execute(
                "INSERT INTO label_entries (a_id, b_id, a_name, b_name, "
                "a_color, b_color) VALUES (?,?,?,?,?,?)",
                (a_id, b_id, a["name"], b["name"], a["color"], b["color"]))
            conn.commit()
            flash("已收进展签。")
        return redirect(url_for("label_page"))

    @app.route("/label/<int:eid>/review", methods=["POST"])
    def review_entry(eid):
        conn = get_db()
        e = conn.execute("SELECT * FROM label_entries WHERE id=?",
                         (eid,)).fetchone()
        if not e:
            abort(404)
        blocks = load_blocks(conn)
        obs = load_obs(conn)
        idx = {b["id"]: i for i, b in enumerate(blocks)}
        if e["a_id"] not in idx or e["b_id"] not in idx:
            flash("相关印版已被删除，无法恢复，请移除该条。")
        else:
            res = logic.analyze_pair(blocks, obs, idx[e["a_id"]], idx[e["b_id"]])
            if res["status"] == "a_first":
                a, b = blocks[idx[e["a_id"]]], blocks[idx[e["b_id"]]]
                conn.execute(
                    "UPDATE label_entries SET status='active', reason=NULL, "
                    "a_name=?, b_name=?, a_color=?, b_color=?, "
                    "updated_at=datetime('now','localtime') WHERE id=?",
                    (a["name"], b["name"], a["color"], b["color"], eid))
                conn.commit()
                flash("复核通过，结论已重新收进展签。")
            else:
                msg = {"undetermined": "复核：当前观测下先后仍不能确定。",
                       "b_first": "复核：当前相符印序支持相反的先后。",
                       "unsat": "复核：当前观测下不存在相符印序。",
                       "timeout": "复核：印序校验超时。"}.get(res["status"],
                                                            "复核未通过。")
                flash(msg)
        return redirect(url_for("blocks_page"))

    @app.route("/label/<int:eid>/dismiss", methods=["POST"])
    def dismiss_entry(eid):
        conn = get_db()
        conn.execute("DELETE FROM label_entries WHERE id=?", (eid,))
        conn.commit()
        flash("已移除该待复核结论。")
        return redirect(url_for("blocks_page"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
