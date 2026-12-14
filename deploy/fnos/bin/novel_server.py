#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YYX书库 · fnOS 版服务端（服务端查询架构）

与「HTTP Range 直读」旧架构的区别：
- 所有查询在服务端完成（书库 SQLite 在 NAS 本地/CIFS 挂载上直接打开），
  彻底解决旧版「搜索章节要全表扫 5GB 文件」导致的 disk I/O error；
- 章节标题索引落在**状态库**（可写）里，重启复用，不碰只读书库；
- 同时提供 /api/* 接口与 Flutter Web 静态资源（同源，客户端自动进入远程模式）。

端点（JSON 字段与客户端模型 fromJson 对齐，与 Dart 版 API 完全一致）：
  GET  /api/health
  GET  /api/books?page&perPage&sortBy&order&tagId&status&minRating&search&variants=a,b
       &fields=title,author,summary,chapter（默认 title；搜索结果按相关性排序：
       书名精确 > 书名前缀 > 书名包含 > 作者 > 简介 > 章节标题）
  GET  /api/books/<id>                   （含 tags + chapterCount）
  GET  /api/books/<id>/chapters          （章节索引，不含正文）
  GET  /api/chapters/<id>                （含正文，gzip 由服务端解码）
  GET  /api/tags
  GET  /api/stats
  GET  /api/user/progress?bookId=        POST /api/user/progress
  GET  /api/user/bookmarks?bookId=       POST /api/user/bookmarks   DELETE /api/user/bookmarks/<id>
  GET  /api/user/notes?bookId=           POST /api/user/notes       PUT/DELETE /api/user/notes/<id>

导入写入（Web 端远程导入，2026-10 新增）：
  GET  /api/books/by-title?title=&author=   按标题+作者查重（与客户端导入去重口径一致）
  POST /api/books                          创建书籍（含标签 find-or-create）
  PUT  /api/books/<id>                     更新书籍字段（含标签重挂）
  POST /api/books/<id>/touch               仅更新 updatedAt
  POST /api/books/<id>/chapters            创建单章或批量（{"chapters":[...]}）
  PUT  /api/chapters/<id>/content          更新章节正文，返回 {oldLength}（-1/0/>0 同客户端语义）
"""

import argparse
import gzip
import hashlib
import html
import json
import re
import secrets
import os
import sqlite3
import sys
import threading
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ============================================================
# 全局状态
# ============================================================

ARGS = None
_books_lock = threading.Lock()


def _re_match(pattern, s):
    return re.match(pattern, s)


def _db_usable(path):
    """书库文件存在且可作为书库打开（含 books 表）"""
    if not path or not os.path.isfile(path):
        return False
    try:
        con = sqlite3.connect(
            "file:%s?mode=ro" % path.replace("?", "%3f"), uri=True, timeout=10
        )
        try:
            con.execute("SELECT COUNT(*) FROM books").fetchone()
        finally:
            con.close()
        return True
    except Exception:  # noqa: BLE001
        return False


def resolve_db():
    """确定实际使用的书库：用户书库不可用时退回示例书库。

    返回 (路径, 是否示例库)。示例库只读，用于首次安装、用户尚未放入自有书库时
    仍能浏览/阅读，避免界面空白报错。
    """
    if _db_usable(ARGS.db):
        return ARGS.db, False
    if ARGS.demo_db and _db_usable(ARGS.demo_db):
        log("用户书库不可用（%s），改用示例书库: %s" % (ARGS.db, ARGS.demo_db))
        return ARGS.demo_db, True
    log("警告: 书库文件不存在: %s（服务仍启动，接口会报错）" % ARGS.db)
    return ARGS.db, False


def book_conn():
    """只读打开书库（每次调用新建连接，避免线程共享问题）"""
    con = sqlite3.connect(
        "file:%s?mode=ro" % ARGS.db.replace("?", "%3f"), uri=True, timeout=30
    )
    con.row_factory = sqlite3.Row
    return con


_book_write_lock = threading.Lock()

def book_conn_rw():
    """读写打开书库（仅导入写入端点使用；查询端点仍走只读连接）。

    书库默认只读是查询架构的安全默认；导入功能需要写库，因此
    写连接独立于此，全部写操作经 _book_write_lock 串行化，避免多线程
    同时写导致 database is locked。
    """
    con = sqlite3.connect(ARGS.db.replace("?", "%3f"), timeout=30)
    con.row_factory = sqlite3.Row
    return con


# 与客户端 ContentCodec.compressThresholdChars 对齐：>=4096 字 gzip 存储
COMPRESS_THRESHOLD_CHARS = 4096


def encode_content(text):
    """编码为可写入 content 列的值：小章节明文，大章节 gzip blob。

    必须与 Dart 端 ContentCodec.encode 完全一致（读取端两端自适应）。
    """
    if text is None:
        return ""
    if len(text) >= COMPRESS_THRESHOLD_CHARS:
        return gzip.compress(text.encode("utf-8"))
    return text


def ensure_tags(con, names):
    """查找或创建标签（客户端 _ensureTag 语义），返回 tagId 列表"""
    ids = []
    for name in names or []:
        name = (name or "").strip()
        if not name:
            continue
        row = con.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()
        if row:
            ids.append(row[0])
        else:
            cur = con.execute("INSERT INTO tags (name) VALUES (?)", (name,))
            ids.append(cur.lastrowid)
    return ids


def update_title_index_for_book(con, book_id):
    """写入后同步单本书的章节标题索引（状态库），保证搜索立即可命中"""
    try:
        sc = state_conn()
        sc.execute("DELETE FROM chapter_title_index WHERE bookId=?", (book_id,))
        sc.executemany(
            "INSERT INTO chapter_title_index VALUES (?, ?)",
            [
                (book_id, r[0] or "")
                for r in con.execute(
                    "SELECT title FROM chapters WHERE bookId=?", (book_id,)
                )
            ],
        )
        sc.commit()
        sc.close()
    except Exception as e:  # noqa: BLE001
        log("标题索引增量更新失败（bookId=%s）: %r" % (book_id, e))


_state_write_lock = threading.Lock()

def state_conn():
    con = sqlite3.connect(ARGS.state_db, timeout=30)
    con.row_factory = sqlite3.Row
    # 大库（章节标题索引千万行）LIKE 扫描为内存/CPU 密集：加大页缓存并启用
    # mmap，减少 HDD 冷扫描与重复扫描的 IO 开销
    try:
        con.execute("PRAGMA cache_size=-65536")   # 64MB
        con.execute("PRAGMA mmap_size=1073741824")  # 1GB
    except Exception:  # noqa: BLE001
        pass
    return con


def init_state_db():
    con = state_conn()
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS reading_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bookId INTEGER NOT NULL UNIQUE,
            chapterId INTEGER NOT NULL,
            scrollPosition INTEGER DEFAULT 0,
            lastReadAt TEXT,
            createdAt TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bookmarks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bookId INTEGER NOT NULL, chapterId INTEGER NOT NULL,
            position INTEGER DEFAULT 0, title TEXT, note TEXT, createdAt TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bookId INTEGER NOT NULL, chapterId INTEGER NOT NULL,
            position INTEGER DEFAULT 0, content TEXT NOT NULL,
            createdAt TEXT NOT NULL, updatedAt TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_consent (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            consentAt TEXT NOT NULL,
            clientIp TEXT,
            userAgent TEXT
        );
        CREATE TABLE IF NOT EXISTS chapter_title_index (
            bookId INTEGER NOT NULL, title TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_cti_title ON chapter_title_index(title);
        CREATE INDEX IF NOT EXISTS idx_cti_book ON chapter_title_index(bookId);
        """
    )
    con.commit()
    con.close()


INDEX_READY = False


def build_title_index():
    """后台构建章节标题索引（旧架构搜索失败的根因就在这一步）"""
    global INDEX_READY
    t0 = time.time()
    try:
        with _books_lock:
            bc = book_conn()
            total_books = bc.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            bc.close()
        sc = state_conn()
        have = sc.execute("SELECT COUNT(DISTINCT bookId) FROM chapter_title_index").fetchone()[0]
        if have >= total_books and have > 0:
            INDEX_READY = True
            log("标题索引已存在（%d 本书），跳过构建" % have)
            sc.close()
            return
        sc.execute("DELETE FROM chapter_title_index")
        sc.commit()

        bc = book_conn()
        cur = bc.execute("SELECT bookId, title FROM chapters")
        batch = []
        n = 0
        while True:
            rows = cur.fetchmany(2000)
            if not rows:
                break
            batch.extend((r["bookId"], r["title"] or "") for r in rows)
            n += len(rows)
            if len(batch) >= 20000:
                sc.executemany("INSERT INTO chapter_title_index VALUES (?, ?)", batch)
                sc.commit()
                batch = []
                if n % 100000 < 2000:
                    log("标题索引构建中: %d 行 (%.1fs)" % (n, time.time() - t0))
        if batch:
            sc.executemany("INSERT INTO chapter_title_index VALUES (?, ?)", batch)
            sc.commit()
        bc.close()
        sc.close()
        INDEX_READY = True
        log("标题索引构建完成: %d 条，耗时 %.1fs" % (n, time.time() - t0))
    except Exception as e:  # noqa: BLE001
        log("标题索引构建失败（搜索将不含章节标题命中）: %r" % e)


def log(msg):
    print("[novelmgt %s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


# ============================================================
# 数据访问
# ============================================================


def decode_content(v):
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    b = bytes(v)
    if len(b) >= 2 and b[0] == 0x1F and b[1] == 0x8B:
        return zlib.decompress(b, 16 + zlib.MAX_WBITS).decode("utf-8", "replace")
    return b.decode("utf-8", "replace")


def book_row(con, row):
    m = {k: row[k] for k in row.keys()}
    m.pop("coverImage", None)
    bid = m["id"]
    m["tags"] = [
        dict(r)
        for r in con.execute(
            "SELECT t.id, t.name, t.color FROM tags t "
            "INNER JOIN book_tags bt ON t.id = bt.tagId WHERE bt.bookId=? ORDER BY t.name",
            (bid,),
        )
    ]
    m["chapterCount"] = con.execute(
        "SELECT COUNT(*) FROM chapters WHERE bookId=?", (bid,)
    ).fetchone()[0]
    return m


def book_rows(con, rows):
    """批量组装书籍行（tags + chapterCount 各一次 GROUP BY）。

    大库（数万本、章节表千万行）下逐行 book_row 的 2N 次子查询会把
    一页 200 行拖到十几秒；批量化后毫秒级。空结果直接返回。
    """
    out = []
    ids = [r["id"] for r in rows]
    if not ids:
        return out
    ph = ",".join("?" * len(ids))
    chap = dict(con.execute(
        "SELECT bookId, COUNT(*) FROM chapters WHERE bookId IN (%s) GROUP BY bookId" % ph,
        ids,
    ).fetchall())
    tags = {}
    for r in con.execute(
        "SELECT bt.bookId, t.id, t.name, t.color FROM tags t "
        "INNER JOIN book_tags bt ON t.id = bt.tagId WHERE bt.bookId IN (%s) ORDER BY t.name" % ph,
        ids,
    ):
        tags.setdefault(r[0], []).append({"id": r[1], "name": r[2], "color": r[3]})
    for row in rows:
        m = {k: row[k] for k in row.keys()}
        m.pop("coverImage", None)
        bid = m["id"]
        m["tags"] = tags.get(bid, [])
        m["chapterCount"] = chap.get(bid, 0)
        out.append(m)
    return out


SORT_WHITELIST = {
    "title": "b.title",
    "wordCount": "b.wordCount",
    "rating": "b.rating",
    "createdAt": "b.createdAt",
    "updatedAt": "b.updatedAt",
    "chapterCount": "(SELECT COUNT(*) FROM chapters c WHERE c.bookId = b.id)",
}


SEARCH_FIELDS = ("title", "author", "summary", "chapter")


def _search_fields(q):
    """解析搜索字段参数（默认仅书名；旧客户端不传 fields 时行为同默认）。"""
    raw = (q.get("fields", ["title"])[0] or "title").lower()
    fields = tuple(f.strip() for f in raw.split(",") if f.strip() in SEARCH_FIELDS)
    return fields or ("title",)


def _relevance_expr(variants, fields, chapter_ids):
    """搜索相关性分级 SQL（CASE 表达式）：数值越小越靠前。

    0=书名精确等于 1=书名前缀 2=书名包含 3=作者包含 4=简介包含 5=章节标题包含。
    返回 (sql, args)；无可用分级时返回 (None, [])。
    """
    frags = []  # (条件SQL, 参数, 级别)
    if "title" in fields:
        frags.append(("(" + " OR ".join(["b.title = ?"] * len(variants)) + ")",
                      list(variants), 0))
        frags.append(("(" + " OR ".join(["b.title LIKE ?"] * len(variants)) + ")",
                      [v + "%" for v in variants], 1))
        frags.append(("(" + " OR ".join(["b.title LIKE ?"] * len(variants)) + ")",
                      ["%" + v + "%" for v in variants], 2))
    if "author" in fields:
        frags.append(("(" + " OR ".join(["b.author LIKE ?"] * len(variants)) + ")",
                      ["%" + v + "%" for v in variants], 3))
    if "summary" in fields:
        frags.append(("(" + " OR ".join(["b.summary LIKE ?"] * len(variants)) + ")",
                      ["%" + v + "%" for v in variants], 4))
    if chapter_ids:
        frags.append(("b.id IN (%s)" % ",".join("?" * len(chapter_ids)),
                      list(chapter_ids), 5))
    if not frags:
        return None, []
    sql = "CASE WHEN %s ELSE 9 END" % " WHEN ".join(
        "%s THEN %d" % (f, rank) for f, _, rank in frags)
    args = []
    for _, fa, _ in frags:
        args += fa
    return sql, args


def api_books(q):
    page = max(1, int(q.get("page", ["1"])[0] or 1))
    per_page = min(200, max(1, int(q.get("perPage", ["50"])[0] or 50)))
    sort_by = q.get("sortBy", ["createdAt"])[0]
    order = "ASC" if q.get("order", ["desc"])[0].lower() == "asc" else "DESC"
    where, args = [], []
    status = q.get("status", [None])[0]
    if status and status != "全部状态":
        where.append("b.status = ?")
        args.append(status)
    if q.get("tagId", [None])[0]:
        where.append("b.id IN (SELECT bookId FROM book_tags WHERE tagId = ?)")
        args.append(int(q["tagId"][0]))
    if q.get("minRating", [None])[0] and int(q["minRating"][0]) > 0:
        where.append("b.rating >= ?")
        args.append(int(q["minRating"][0]))

    variants = []
    for v in [q.get("search", [None])[0]] + q.get("variants", [""])[0].split(","):
        v = (v or "").strip()
        if v and v not in variants:
            variants.append(v)

    fields = _search_fields(q)
    search_conds = []
    for v in variants:
        like = "%" + v + "%"
        if "title" in fields:
            search_conds.append("b.title LIKE ?")
            args.append(like)
        if "author" in fields:
            search_conds.append("b.author LIKE ?")
            args.append(like)
        if "summary" in fields:
            search_conds.append("b.summary LIKE ?")
            args.append(like)
    chapter_ids = []
    if "chapter" in fields and variants and INDEX_READY:
        try:
            sc = state_conn()
            # 游标迭代去重：命中即停（大库 2167 万行下 DISTINCT 会全表扫描，
            # 迭代到 500 个不同 bookId 即止，速度差数倍）
            conds = " OR ".join(["title LIKE ?"] * len(variants))
            cur = sc.execute(
                "SELECT bookId FROM chapter_title_index WHERE " + conds,
                tuple("%" + v + "%" for v in variants),
            )
            seen = set()
            for (bid,) in cur:
                if bid not in seen:
                    seen.add(bid)
                    if len(seen) >= 500:
                        break
            sc.close()
            chapter_ids = list(seen)
            if chapter_ids:
                search_conds.append("b.id IN (%s)" % ",".join("?" * len(chapter_ids)))
                args += chapter_ids
            elif not search_conds:
                return {"books": [], "total": 0, "page": page, "perPage": per_page}
        except Exception as e:  # noqa: BLE001
            log("章节标题检索失败: %r" % e)
    if search_conds:
        where.append("(" + " OR ".join(search_conds) + ")")

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    order_by = SORT_WHITELIST.get(sort_by, "b.createdAt")
    rel_sql, rel_args = _relevance_expr(variants, fields, chapter_ids) if search_conds else (None, [])
    con = book_conn()
    # count=0 跳过总数（大库下 OR-LIKE 全表扫描约 10s；搜索模式客户端
    # 不使用 total，前端搜索请求固定带 count=0）
    with_count = (q.get("count", ["1"])[0] or "1") != "0"
    if with_count:
        total = con.execute(
            "SELECT COUNT(*) FROM books b " + where_sql, args
        ).fetchone()[0]
    else:
        total = None
    # 搜索结果先按相关性分级排序（书名命中优先），同级内再按用户排序
    if rel_sql:
        order_sql = "%s, %s %s" % (rel_sql, order_by, order)
        list_args = args + rel_args
    else:
        order_sql = "%s %s" % (order_by, order)
        list_args = args
    rows = con.execute(
        "SELECT b.* FROM books b %s ORDER BY %s LIMIT ? OFFSET ?"
        % (where_sql, order_sql),
        list_args + [per_page, (page - 1) * per_page],
    ).fetchall()
    books = book_rows(con, rows)
    con.close()
    return {"books": books, "total": total, "page": page, "perPage": per_page}


def api_book(bid):
    con = book_conn()
    row = con.execute("SELECT * FROM books WHERE id=?", (bid,)).fetchone()
    if row is None:
        con.close()
        return None
    m = book_row(con, row)
    con.close()
    return m


def api_book_chapters(bid):
    con = book_conn()
    rows = con.execute(
        "SELECT id, bookId, chapterNumber, originalOrder, title, sourceFormat, "
        "createdAt, updatedAt FROM chapters WHERE bookId=? ORDER BY chapterNumber",
        (bid,),
    ).fetchall()
    con.close()
    return {"chapters": [dict(r) for r in rows]}


def api_chapter(cid):
    con = book_conn()
    row = con.execute("SELECT * FROM chapters WHERE id=?", (cid,)).fetchone()
    con.close()
    if row is None:
        return None
    m = dict(row)
    m["content"] = decode_content(m.get("content"))
    return m


def api_tags():
    con = book_conn()
    rows = con.execute(
        "SELECT t.id, t.name, t.color, COUNT(bt.bookId) as bookCount FROM tags t "
        "LEFT JOIN book_tags bt ON t.id = bt.tagId GROUP BY t.id ORDER BY t.name"
    ).fetchall()
    con.close()
    return {"tags": [dict(r) for r in rows]}


_STATS_CACHE = {"ts": 0.0, "data": None}
# 统计缓存无 TTL：直到批量导入完成才失效（导入钩子清空）。
# 大库（书库 184GB、章节 2167 万行）COUNT(chapters) 要扫带正文的表，分钟级；
# 缓存命中后统计页即时返回。totalChapters 优先用章节标题索引计数（2.1GB 轻量表，
# 行数与 chapters 一一对应），INDEX_READY=False 时才回退 chapters 表


def _compute_stats():
    con = book_conn()
    g = lambda sql, a=(): con.execute(sql, a).fetchone()[0]  # noqa: E731
    total_books = g("SELECT COUNT(*) FROM books")
    if INDEX_READY:
        try:
            sc = state_conn()
            total_chapters = sc.execute(
                "SELECT COUNT(*) FROM chapter_title_index"
            ).fetchone()[0]
            sc.close()
        except Exception:  # noqa: BLE001
            total_chapters = g("SELECT COUNT(*) FROM chapters")
    else:
        total_chapters = g("SELECT COUNT(*) FROM chapters")
    total_words = g("SELECT COALESCE(SUM(wordCount),0) FROM books")
    total_authors = g(
        "SELECT COUNT(DISTINCT author) FROM books WHERE author IS NOT NULL AND author!=''"
    )
    total_tags = g("SELECT COUNT(*) FROM tags")
    status_dist = {
        r[0] or "未知": r[1]
        for r in con.execute("SELECT status, COUNT(*) FROM books GROUP BY status")
    }
    rating_dist = {
        int(r[0]): r[1]
        for r in con.execute("SELECT rating, COUNT(*) FROM books GROUP BY rating")
    }
    top_tags = [
        {"name": r[0], "color": r[1] or "#1976D2", "c": r[2]}
        for r in con.execute(
            "SELECT t.name, t.color, COUNT(bt.bookId) c FROM tags t "
            "LEFT JOIN book_tags bt ON t.id=bt.tagId GROUP BY t.id ORDER BY c DESC LIMIT 10"
        )
    ]
    top_authors = [
        {"name": r[0], "c": r[1]}
        for r in con.execute(
            "SELECT author, COUNT(*) c FROM books WHERE author IS NOT NULL AND author!='' "
            "GROUP BY author ORDER BY c DESC LIMIT 10"
        )
    ]
    recent = book_rows(
        con,
        con.execute(
            "SELECT b.* FROM reading_progress rp INNER JOIN books b ON b.id=rp.bookId "
            "ORDER BY rp.lastReadAt DESC LIMIT 10"
        ).fetchall(),
    )
    con.close()
    return {
        "totalBooks": total_books,
        "totalChapters": total_chapters,
        "totalWords": total_words,
        "totalAuthors": total_authors,
        "totalTags": total_tags,
        "statusDistribution": status_dist,
        "ratingDistribution": rating_dist,
        "topTags": top_tags,
        "topAuthors": top_authors,
        "recentlyRead": recent,
    }


def api_stats():
    if _STATS_CACHE["data"] is not None:
        return _STATS_CACHE["data"]
    data = _compute_stats()
    _STATS_CACHE.update(ts=time.time(), data=data)
    return data


# ============================================================
# 用户数据（进度/书签/笔记）
# ============================================================


# ============================================================
# 批量入库（扫描 NAS 挂载目录中的 TXT；支持同名合并）
# ============================================================
# 与客户端 lib/services/chapter_parser.dart / import_service.dart 规则一致：
#   - 书名 = 文件名去扩展名，_/- 替换为空格
#   - 编码探测：UTF-8(严格) → GB18030 → Big5 → UTF-8(替换)
#   - 章节识别：第X章/节/回/卷、Chapter N、N.、卷X；标题行 ≤50 字且无句中标点
#   - 排序：有编号按编号、无编号按原文顺序；标题/内容去重后重新编号
#   - 正文：<4096 字明文，否则 gzip blob（读取端自适应）
#   - 单文件 >100MB 跳过（与客户端上限一致）
#   - merge=True 时同名书籍追加新章节（按章节标题去重），否则跳过重复书名

IMPORT_JOB = {
    "running": False, "phase": "idle", "total": 0, "scanned": 0,
    "imported": 0, "merged": 0, "skipped": 0, "errors": 0,
    "current": "", "startedAt": None, "finishedAt": None,
    "message": "", "cancel": False, "path": "", "merge": True,
}
IMPORT_LOCK = threading.Lock()
IMPORT_THREAD = None

_IMP_NUM = r"[一二三四五六七八九十百千万零〇壹贰叁肆伍陆柒捌玖拾佰仟萬億\d]+"
_IMP_PATS = [
    re.compile(r"^第" + _IMP_NUM + r"章\s*.+", re.I),
    re.compile(r"^第" + _IMP_NUM + r"节\s*.+", re.I),
    re.compile(r"^第" + _IMP_NUM + r"回\s*.+", re.I),
    re.compile(r"^第" + _IMP_NUM + r"卷\s*.+", re.I),
    re.compile(r"^[Cc]hapter\s+\d+.*", re.I),
    re.compile(r"^\d+[、.．]\s*\S+"),
    re.compile(r"^卷" + _IMP_NUM + r"\s*.+", re.I),
]
_IMP_EXTRACT = [
    re.compile(r"第(" + _IMP_NUM + r")章"),
    re.compile(r"第(" + _IMP_NUM + r")节"),
    re.compile(r"第(" + _IMP_NUM + r")回"),
    re.compile(r"[Cc]hapter\s+(\d+)"),
    re.compile(r"^(\d+)[、.．]"),
    re.compile(r"^(\d+)$"),
]
_IMP_PUNCT = re.compile(r"[。，！？；、“”‘’「」《》]")
_IMP_CN = {"零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "贰": 2, "三": 3, "叁": 3,
           "四": 4, "肆": 4, "五": 5, "伍": 5, "六": 6, "陆": 6, "七": 7, "柒": 7,
           "八": 8, "捌": 8, "九": 9, "玖": 9, "十": 10, "拾": 10, "百": 100,
           "佰": 100, "千": 1000, "仟": 1000, "万": 10000, "萬": 10000,
           "亿": 100000000, "億": 100000000}


def _imp_cn2int(s):
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    if s in ("十", "拾"):
        return 10
    result, unit, last, has_unit = 0, 1, 0, False
    for ch in reversed(s):
        v = _IMP_CN.get(ch)
        if v is None:
            continue
        if v >= 10:
            has_unit = True
            if v > unit:
                unit = v
                last = 0
            else:
                unit = v
        else:
            result += v * unit
            last = v
    return result


def _imp_extract_num(title):
    for pat in _IMP_EXTRACT:
        m = pat.search(title)
        if m:
            n = _imp_cn2int(m.group(1))
            if n > 0:
                return n
    return 0


def _imp_decode(b):
    sample = b[:65536]
    for enc in ("utf-8", "gb18030", "big5"):
        try:
            sample.decode(enc, "strict")
            return b.decode(enc, "strict" if enc != "utf-8" else "replace")
        except (UnicodeDecodeError, LookupError):
            continue
    return b.decode("utf-8", "replace")


def _imp_parse(text, book_title):
    lines = re.split(r"\r?\n", text)
    chapters = []
    cur = {"title": "", "num": 0, "lines": [], "orig": 0}

    def clean(ls):
        s, e = 0, len(ls) - 1
        while s < len(ls) and not ls[s].strip():
            s += 1
        while e > s and not ls[e].strip():
            e -= 1
        if s > e:
            return ""
        return "\n".join(ls[s:e + 1])

    def flush():
        content = clean(cur["lines"])
        if content:
            chapters.append({"title": cur["title"] or "第%d章" % (len(chapters) + 1),
                             "num": cur["num"] or (len(chapters) + 1),
                             "content": content, "orig": len(chapters) + 1})
        cur["title"], cur["num"], cur["lines"] = "", 0, []

    for raw in lines:
        line = raw.strip()
        if not line:
            cur["lines"].append(raw)
            continue
        if len(line) <= 50 and not _IMP_PUNCT.search(line) and any(p.match(line) for p in _IMP_PATS):
            flush()
            cur["title"] = line
            cur["num"] = _imp_extract_num(line)
        else:
            cur["lines"].append(raw)
    flush()

    if not chapters:
        whole = clean(lines)
        if whole:
            chapters.append({"title": book_title or "全文", "num": 1,
                             "content": whole, "orig": 1})

    withn = [c for c in chapters if c["num"] > 0]
    without = [c for c in chapters if c["num"] <= 0]
    withn.sort(key=lambda c: c["num"])
    without.sort(key=lambda c: c["orig"])
    # 同名标题去重：保留内容最长者。网页抓取的 TXT 常有「目录区 + 正文区」
    # 双标题（先出现的是「回目录/下一回」导航残章，真正文在后），按首现保留
    # 会把正文全丢掉（红楼梦 120 回实测只剩 5 章）。
    by_title, order = {}, []
    for c in withn + without:
        t = c["title"]
        if t not in by_title:
            by_title[t] = c
            order.append(t)
        elif len(c["content"]) > len(by_title[t]["content"]):
            by_title[t] = c
    seen_h, out = set(), []
    for t in order:
        c = by_title[t]
        h = 0
        for ch in c["content"][:1000]:
            h = (h * 31 + ord(ch)) & 0xFFFFFFFF
        key = "%d-%d" % (h, len(c["content"]))
        if key in seen_h:
            continue
        seen_h.add(key)
        out.append(c)
    return out


def _imp_parse_file(path):
    try:
        if os.path.getsize(path) > 100 * 1024 * 1024:
            return {"path": path, "skip": "too_large"}
        b = open(path, "rb").read()
    except OSError as e:
        return {"path": path, "skip": "read:%s" % e}
    text = _imp_decode(b)
    title = os.path.splitext(os.path.basename(path))[0].replace("_", " ").replace("-", " ").strip()
    chapters = _imp_parse(text, title)
    return {"path": path, "title": title, "wordCount": len(text),
            "rows": [(i, c["orig"], c["title"],
                      encode_content(c["content"]) if len(c["content"]) >= COMPRESS_THRESHOLD_CHARS else c["content"],
                      len(c["content"]))
                     for i, c in enumerate(chapters, 1)]}


_IMP_SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, author TEXT,
    summary TEXT, status TEXT DEFAULT '连载中', sourceUrl TEXT, coverImage TEXT,
    coverImagePath TEXT, rating INTEGER DEFAULT 0, notes TEXT,
    wordCount INTEGER DEFAULT 0, lastReadAt TEXT, createdAt TEXT NOT NULL,
    updatedAt TEXT NOT NULL, sourceFormat TEXT, filePath TEXT);
CREATE TABLE IF NOT EXISTS chapters (
    id INTEGER PRIMARY KEY AUTOINCREMENT, bookId INTEGER NOT NULL,
    chapterNumber INTEGER NOT NULL, originalOrder INTEGER, title TEXT NOT NULL,
    content TEXT NOT NULL, sourceUrl TEXT, createdAt TEXT NOT NULL,
    updatedAt TEXT, sourceFormat TEXT);
CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
    color TEXT DEFAULT '#1976D2');
CREATE TABLE IF NOT EXISTS book_tags (
    bookId INTEGER NOT NULL, tagId INTEGER NOT NULL, PRIMARY KEY (bookId, tagId));
CREATE TABLE IF NOT EXISTS reading_progress (
    id INTEGER PRIMARY KEY AUTOINCREMENT, bookId INTEGER NOT NULL UNIQUE,
    chapterId INTEGER NOT NULL, scrollPosition INTEGER DEFAULT 0,
    lastReadAt TEXT, createdAt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bookmarks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, bookId INTEGER NOT NULL,
    chapterId INTEGER NOT NULL, position INTEGER DEFAULT 0, title TEXT,
    note TEXT, createdAt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, bookId INTEGER NOT NULL,
    chapterId INTEGER NOT NULL, position INTEGER DEFAULT 0, content TEXT NOT NULL,
    createdAt TEXT NOT NULL, updatedAt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS import_state (
    path TEXT PRIMARY KEY, status INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_books_title ON books(title);
CREATE INDEX IF NOT EXISTS idx_chapters_bookId ON chapters(bookId);
"""


def _imp_scan(root):
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "#recycle"]
        for fn in filenames:
            if fn.startswith("._") or not fn.lower().endswith(".txt"):
                continue
            out.append(os.path.join(dirpath, fn))
    return out


def _imp_start(path, merge):
    global IMPORT_THREAD
    with IMPORT_LOCK:
        if IMPORT_JOB["running"]:
            return {"error": "已有导入任务在运行"}
        roots = [os.path.realpath(r) for r in ARGS.library_roots]
        if not roots:
            return {"error": "未配置小说目录（安装参数 LIBRARY_PATH）"}
        real = os.path.realpath(path or roots[0])
        if not any(real == r or real.startswith(r + os.sep) for r in roots):
            return {"error": "目录不在允许范围：%s" % " , ".join(roots)}
        if not os.path.isdir(real):
            return {"error": "目录不存在: %s" % real}
        IMPORT_JOB.update({"running": True, "phase": "scanning", "total": 0,
                           "scanned": 0, "imported": 0, "merged": 0, "skipped": 0,
                           "errors": 0, "current": "", "startedAt": now_iso(),
                           "finishedAt": None, "message": "扫描目录…",
                           "cancel": False, "path": real, "merge": bool(merge)})
        IMPORT_THREAD = threading.Thread(target=_imp_run, args=(real, bool(merge)), daemon=True)
        IMPORT_THREAD.start()
        return {"ok": True, "path": real, "merge": bool(merge)}


def _imp_cancel():
    IMPORT_JOB["cancel"] = True
    IMPORT_JOB["message"] = "正在停止…"
    return {"ok": True}


def _imp_status():
    with IMPORT_LOCK:
        return dict(IMPORT_JOB)


def _imp_run(root, merge):
    import concurrent.futures as cf
    job = IMPORT_JOB
    t0 = time.time()
    try:
        con = sqlite3.connect(ARGS.user_db, timeout=60)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA cache_size=-200000")
        con.executescript(_IMP_SCHEMA)
        con.commit()
        done = set(r[0] for r in con.execute("SELECT path FROM import_state WHERE status=1"))
        files = _imp_scan(root)
        todo = [p for p in files if p not in done]
        job["total"] = len(files)
        job["message"] = "发现 %d 个 TXT（已完成 %d），待处理 %d" % (len(files), len(done), len(todo))
        job["phase"] = "importing"

        titles = {r["title"]: r["id"] for r in con.execute("SELECT id,title FROM books")}
        workers = int(os.environ.get("IMPORT_WORKERS", "3"))
        n_commit = 0

        def save_result(res):
            nonlocal n_commit
            now = now_iso()
            if "skip" in res:
                job["skipped"] += 1
                con.execute("INSERT OR REPLACE INTO import_state VALUES (?,1)", (res["path"],))
                return
            title = res["title"]
            rows = res["rows"]
            if title in titles:
                if not merge:
                    job["skipped"] += 1
                    con.execute("INSERT OR REPLACE INTO import_state VALUES (?,1)", (res["path"],))
                    job["message"] = "跳过重复书名: %s" % title
                    return
                bid = titles[title]
                have = set(r[0] for r in con.execute(
                    "SELECT title FROM chapters WHERE bookId=?", (bid,)))
                maxnum = con.execute(
                    "SELECT COALESCE(MAX(chapterNumber),0) FROM chapters WHERE bookId=?",
                    (bid,)).fetchone()[0]
                added = 0
                added_chars = 0
                for r in rows:
                    if r[2] in have:
                        continue
                    added += 1
                    added_chars += r[4]
                    maxnum += 1
                    con.execute(
                        "INSERT INTO chapters (bookId,chapterNumber,originalOrder,title,content,"
                        "sourceUrl,createdAt,updatedAt,sourceFormat) VALUES (?,?,?,?,?,?,?,?,?)",
                        (bid, maxnum, r[1], r[2], r[3], None, now, now, "txt"))
                if added:
                    con.execute(
                        "UPDATE books SET wordCount=wordCount+?, updatedAt=? WHERE id=?",
                        (added_chars, now, bid))
                    job["merged"] += 1
                else:
                    job["skipped"] += 1
            else:
                cur = con.execute(
                    "INSERT INTO books (title,author,summary,status,sourceUrl,coverImage,"
                    "coverImagePath,rating,notes,wordCount,lastReadAt,createdAt,updatedAt,"
                    "sourceFormat,filePath) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (title, None, None, "连载中", None, None, None, 0, None,
                     res["wordCount"], None, now, now, "txt", res["path"]))
                bid = cur.lastrowid
                con.executemany(
                    "INSERT INTO chapters (bookId,chapterNumber,originalOrder,title,content,"
                    "sourceUrl,createdAt,updatedAt,sourceFormat) VALUES (?,?,?,?,?,?,?,?,?)",
                    [(bid, r[0], r[1], r[2], r[3], None, now, now, "txt") for r in rows])
                titles[title] = bid
                job["imported"] += 1
            con.execute("INSERT OR REPLACE INTO import_state VALUES (?,1)", (res["path"],))
            n_commit += 1
            if n_commit % 100 == 0:
                con.commit()
                el = time.time() - t0
                rate = job["scanned"] / el if el else 0
                remain = job["total"] - job["scanned"]
                job["message"] = "进度 %d/%d（约 %.0f 分钟剩余）" % (
                    job["scanned"], job["total"], remain / rate / 60 if rate else 0)

        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            it = iter(todo)
            futs = {}
            for _ in range(12):
                try:
                    p = next(it)
                except StopIteration:
                    break
                futs[ex.submit(_imp_parse_file, p)] = p
            while futs:
                done_set, _ = cf.wait(list(futs), return_when=cf.FIRST_COMPLETED)
                for f in done_set:
                    p = futs.pop(f)
                    job["scanned"] += 1
                    job["current"] = os.path.basename(p)
                    try:
                        save_result(f.result())
                    except Exception as e:  # noqa: BLE001
                        job["errors"] += 1
                        log("导入失败 %s: %r" % (p, e))
                    if job["cancel"]:
                        continue
                    try:
                        np = next(it)
                        futs[ex.submit(_imp_parse_file, np)] = np
                    except StopIteration:
                        pass
                if job["cancel"]:
                    for f in list(futs):
                        f.cancel()
                    futs.clear()
                    break
        con.commit()
        if job["cancel"]:
            job["phase"] = "cancelled"
            job["message"] = "已停止（已完成 %d）" % job["scanned"]
        else:
            job["phase"] = "indexing"
            job["message"] = "导入完成，重建章节标题索引…"
            try:
                if not ARGS.demo:
                    build_title_index()
                job["message"] = "完成。%s" % (
                    "已导入 %d 部 / 合并 %d / 跳过 %d / 失败 %d"
                    % (job["imported"], job["merged"], job["skipped"], job["errors"]))
            except Exception as e:  # noqa: BLE001
                job["message"] = "导入完成，索引重建失败: %r" % e
            job["phase"] = "done"
        job["finishedAt"] = now_iso()
        _STATS_CACHE.update(ts=0.0, data=None)  # 导入改动了书库，统计缓存失效
        log("批量导入结束: %s" % job["message"])
        con.close()
    except Exception as e:  # noqa: BLE001
        job["phase"] = "error"
        job["message"] = "导入任务异常: %r" % e
        log("批量导入异常: %r" % e)
    finally:
        job["running"] = False


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def user_progress_get(book_id):
    con = state_conn()
    row = con.execute("SELECT * FROM reading_progress WHERE bookId=?", (book_id,)).fetchone()
    con.close()
    return dict(row) if row else None


def user_progress_put(body):
    _state_write_lock.acquire()
    try:
        t = now_iso()
        con = state_conn()
        try:
            con.execute(
                "INSERT INTO reading_progress (bookId, chapterId, scrollPosition, lastReadAt, createdAt) "
                "VALUES (?,?,?,?,?) ON CONFLICT(bookId) DO UPDATE SET chapterId=excluded.chapterId, "
                "scrollPosition=excluded.scrollPosition, lastReadAt=excluded.lastReadAt",
                (body["bookId"], body["chapterId"], body.get("scrollPosition", 0), t, t),
            )
            con.commit()
        finally:
            con.close()
        con = state_conn()
        row = con.execute("SELECT * FROM reading_progress WHERE bookId=?", (body["bookId"],)).fetchone()
        con.close()
        return dict(row)
    finally:
        _state_write_lock.release()


def user_list(table, book_id):
    con = state_conn()
    rows = con.execute(
        "SELECT * FROM %s WHERE bookId=? ORDER BY id DESC" % table, (book_id,)
    ).fetchall()
    con.close()
    return {"bookmarks" if table == "bookmarks" else "notes": [dict(r) for r in rows]}


def user_insert(table, body, fields):
    t = now_iso()
    defaults = {
        "createdAt": t, "updatedAt": t,
        "position": 0, "note": "", "content": "",
        "scrollPosition": 0,
    }
    vals = [body.get(f, defaults.get(f)) for f in fields]
    _state_write_lock.acquire()
    try:
        con = state_conn()
        try:
            cur = con.execute(
                "INSERT INTO %s (%s) VALUES (%s)"
                % (table, ",".join(fields), ",".join("?" * len(fields))),
                vals,
            )
            con.commit()
            rid = cur.lastrowid
        finally:
            con.close()
        con = state_conn()
        row = con.execute("SELECT * FROM %s WHERE id=?" % table, (rid,)).fetchone()
        con.close()
        return dict(row)
    finally:
        _state_write_lock.release()


def user_update_note(nid, body):
    _state_write_lock.acquire()
    try:
        con = state_conn()
        try:
            con.execute(
                "UPDATE notes SET content=?, updatedAt=? WHERE id=?",
                (body.get("content"), now_iso(), nid),
            )
            con.commit()
        finally:
            con.close()
        con = state_conn()
        row = con.execute("SELECT * FROM notes WHERE id=?", (nid,)).fetchone()
        con.close()
        return dict(row) if row else None
    finally:
        _state_write_lock.release()


def user_delete(table, rid):
    con = state_conn()
    try:
        cur = con.execute("DELETE FROM %s WHERE id=?" % table, (rid,))
        con.commit()
        return {"deleted": cur.rowcount > 0}
    finally:
        con.close()


# ============================================================
# 导入写入（Web 端远程导入；字段与客户端 Book/Chapter toJson 对齐）
# ============================================================

BOOK_FIELDS = [
    "title", "author", "summary", "status", "sourceUrl", "sourceFormat",
    "filePath", "coverImage", "coverImagePath", "rating", "notes",
    "wordCount", "lastReadAt", "createdAt", "updatedAt",
]


def api_book_by_title(q):
    """导入查重：标题（+作者）精确匹配；无作者时仅匹配作者为空的书"""
    title = (q.get("title", [""])[0] or "").strip()
    author = (q.get("author", [""])[0] or "").strip()
    if not title:
        return None
    con = book_conn()
    try:
        if author:
            row = con.execute(
                "SELECT * FROM books WHERE title=? AND author=?", (title, author)
            ).fetchone()
        else:
            row = con.execute(
                "SELECT * FROM books WHERE title=? AND (author IS NULL OR author='')",
                (title,),
            ).fetchone()
        if row is None:
            return None
        return book_row(con, row)
    finally:
        con.close()


def api_book_create(body):
    title = (body.get("title") or "").strip()
    if not title:
        raise ValueError("title is required")
    now = now_iso()
    _book_write_lock.acquire()
    try:
        con = book_conn_rw()
        try:
            cols, vals = [], []
            for f in BOOK_FIELDS:
                if body.get(f) is not None:
                    cols.append(f)
                    vals.append(body[f])
            for f, v in (("createdAt", now), ("updatedAt", now)):
                if f not in cols:
                    cols.append(f)
                    vals.append(v)
            cur = con.execute(
                "INSERT INTO books (%s) VALUES (%s)"
                % (",".join(cols), ",".join("?" * len(cols))),
                vals,
            )
            bid = cur.lastrowid
            for tag_id in ensure_tags(con, body.get("tags")):
                con.execute(
                    "INSERT OR IGNORE INTO book_tags (bookId, tagId) VALUES (?, ?)",
                    (bid, tag_id),
                )
            con.commit()
            row = con.execute("SELECT * FROM books WHERE id=?", (bid,)).fetchone()
            return book_row(con, row)
        finally:
            con.close()
    finally:
        _book_write_lock.release()


def api_book_update(bid, body):
    now = now_iso()
    _book_write_lock.acquire()
    try:
        con = book_conn_rw()
        try:
            if con.execute("SELECT id FROM books WHERE id=?", (bid,)).fetchone() is None:
                return None
            sets, vals = [], []
            for f in BOOK_FIELDS:
                if f in body and body.get(f) is not None:
                    sets.append(f + "=?")
                    vals.append(body[f])
            if sets and "updatedAt" not in sets:
                sets.append("updatedAt=?")
                vals.append(now)
            if sets:
                con.execute(
                    "UPDATE books SET %s WHERE id=?" % ",".join(sets), vals + [bid]
                )
            if "tags" in body:
                con.execute("DELETE FROM book_tags WHERE bookId=?", (bid,))
                for tag_id in ensure_tags(con, body.get("tags")):
                    con.execute(
                        "INSERT OR IGNORE INTO book_tags (bookId, tagId) VALUES (?, ?)",
                        (bid, tag_id),
                    )
            con.commit()
            row = con.execute("SELECT * FROM books WHERE id=?", (bid,)).fetchone()
            return book_row(con, row)
        finally:
            con.close()
    finally:
        _book_write_lock.release()


def api_book_touch(bid):
    _book_write_lock.acquire()
    try:
        con = book_conn_rw()
        try:
            cur = con.execute(
                "UPDATE books SET updatedAt=? WHERE id=?", (now_iso(), bid)
            )
            con.commit()
            return {"updated": cur.rowcount > 0}
        finally:
            con.close()
    finally:
        _book_write_lock.release()


def api_chapters_create(bid, body):
    """创建单章或批量（body["chapters"] 为列表时批量）。

    返回与请求顺序一致的章节列表（含服务端生成的 id 与时间戳），
    客户端据此 copyWith 回填。正文超阈值 gzip 压缩（见 encode_content）。
    """
    chapters = body.get("chapters")
    if not isinstance(chapters, list):
        chapters = [body]
    now = now_iso()
    _book_write_lock.acquire()
    try:
        con = book_conn_rw()
        try:
            if con.execute("SELECT id FROM books WHERE id=?", (bid,)).fetchone() is None:
                return None
            out = []
            for ch in chapters:
                num = ch.get("chapterNumber") or (out[-1]["chapterNumber"] + 1 if out else 1)
                title = (ch.get("title") or "").strip() or ("第%s章" % num)
                cols, vals = ["bookId", "chapterNumber", "title"], [bid, num, title]
                for f in ("originalOrder", "sourceUrl", "sourceFormat"):
                    if ch.get(f) is not None:
                        cols.append(f)
                        vals.append(ch[f])
                cols += ["content", "createdAt", "updatedAt"]
                vals += [
                    encode_content(ch.get("content")),
                    ch.get("createdAt") or now,
                    ch.get("updatedAt") or now,
                ]
                cur = con.execute(
                    "INSERT INTO chapters (%s) VALUES (%s)"
                    % (",".join(cols), ",".join("?" * len(cols))),
                    vals,
                )
                out.append({
                    "id": cur.lastrowid,
                    "bookId": bid,
                    "chapterNumber": num,
                    "originalOrder": ch.get("originalOrder"),
                    "title": title,
                    "sourceFormat": ch.get("sourceFormat"),
                    "createdAt": ch.get("createdAt") or now,
                    "updatedAt": ch.get("updatedAt") or now,
                })
            con.commit()
            update_title_index_for_book(con, bid)
            return {"chapters": out}
        finally:
            con.close()
    finally:
        _book_write_lock.release()


def api_chapter_update_content(cid, body):
    """更新章节正文。返回 oldLength：-1 章节不存在 / 0 无变化 / >0 更新前字符数
    （与客户端 DatabaseService.updateChapterContent 语义一致）。"""
    content = body.get("content") or ""
    _book_write_lock.acquire()
    try:
        con = book_conn_rw()
        try:
            row = con.execute("SELECT content FROM chapters WHERE id=?", (cid,)).fetchone()
            if row is None:
                return {"oldLength": -1}
            old = decode_content(row["content"])
            if old == content:
                return {"oldLength": 0}
            con.execute(
                "UPDATE chapters SET content=?, updatedAt=? WHERE id=?",
                (encode_content(content), now_iso(), cid),
            )
            con.commit()
            return {"oldLength": len(old)}
        finally:
            con.close()
    finally:
        _book_write_lock.release()


def api_book_delete(bid):
    """删除书籍及其章节/标签关联（进度/书签/笔记在状态库，级联清理）。"""
    _book_write_lock.acquire()
    try:
        con = book_conn_rw()
        try:
            if con.execute("SELECT id FROM books WHERE id=?", (bid,)).fetchone() is None:
                return {"deleted": False}
            con.execute("DELETE FROM book_tags WHERE bookId=?", (bid,))
            con.execute("DELETE FROM chapters WHERE bookId=?", (bid,))
            con.execute("DELETE FROM books WHERE id=?", (bid,))
            con.commit()
        finally:
            con.close()
        sc = state_conn()
        try:
            for table in ("reading_progress", "bookmarks", "notes", "chapter_title_index"):
                sc.execute("DELETE FROM %s WHERE bookId=?" % table, (bid,))
            sc.commit()
        finally:
            sc.close()
        return {"deleted": True}
    finally:
        _book_write_lock.release()


# ============================================================
# HTTP 层
# ============================================================

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".wasm": "application/wasm",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".otf": "font/otf",
    ".ttf": "font/ttf",
    ".bin": "application/octet-stream",
    ".txt": "text/plain; charset=utf-8",
    ".frag": "application/octet-stream",
}



# ============================================================
# 安全加固（2026-11-17，绿联 YYX 安全测试 2 高危 + 1 中危修复）
# - 高危-2 未授权访问：全部 /api/*（除 health/挑战/登录）需口令会话
#   （挑战-应答 sha256(nonce+sha256(PIN))，HttpOnly Cookie 30 天）
# - 高危-1 首次使用：登录后先跳 /consent 隐私政策同意页（留痕状态库 app_consent）
# - 中危-3 隐私政策入口：/privacy 常驻路由 + 登录页/同意页入口
# 口令来源：--pin-file（0600，service-setup/postinst 从向导 WEB_PIN 落盘）；
# WEB_PIN 环境变量启动时迁出进程环境。
# ============================================================

_TOKENS = {}   # 会话 token -> 过期时间戳
_NONCES = {}   # 一次性挑战 -> 过期时间戳
_TOKEN_TTL = 30 * 24 * 3600
_NONCE_TTL = 60


def _load_pin():
    try:
        with open(Handler.pin_file, "r", encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, AttributeError, TypeError):
        # TypeError：未配置 --pin-file 时 Handler.pin_file 为 None
        return ""


def _pin_on():
    return bool(_load_pin())


def _render_privacy_md(md_text):
    lines = []
    for raw in (md_text or "").splitlines():
        line = html.escape(raw.rstrip())
        if not line.strip():
            lines.append("<br>")
            continue
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        line = re.sub(r"\*(.+?)\*", r"<i>\1</i>", line)
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            level = min(len(m.group(1)) + 1, 5)
            lines.append("<h%d>%s</h%d>" % (level, m.group(2), level))
        elif line.startswith("- "):
            lines.append("<li>%s</li>" % line[2:])
        else:
            lines.append("<p>%s</p>" % line)
    return "\n".join(lines)

_PAGE_CSS = """
body{font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;background:#f4f6f8;
     margin:0;padding:24px;display:flex;justify-content:center}
.card{background:#fff;border-radius:12px;box-shadow:0 2px 12px rgba(0,0,0,.08);
      max-width:720px;width:100%;padding:32px;box-sizing:border-box}
h1{font-size:22px;margin:0 0 12px}h2,h3,h4{margin:18px 0 8px}
p,li{line-height:1.7;font-size:14px;color:#333}
.btn{display:inline-block;background:#2f7d5f;color:#fff;border:0;border-radius:8px;
     padding:10px 28px;font-size:15px;cursor:pointer;margin-top:18px}
.btn.secondary{background:#e5e7eb;color:#374151}
input[type=password]{width:100%;box-sizing:border-box;padding:10px;border:1px solid #d1d5db;
     border-radius:8px;font-size:15px;margin:8px 0 4px}
.err{color:#b91c1c;font-size:13px;min-height:18px;margin-top:6px}
a{color:#2f7d5f}
.privacy-body{max-height:52vh;overflow:auto;border:1px solid #e5e7eb;border-radius:8px;padding:16px}
.meta{color:#6b7280;font-size:12px;margin-top:16px}
"""

_SHA256_JS = """
function sha256utf8(s) { return sha256(unescape(encodeURIComponent(s))); }
function sha256(ascii) {
  function rightRotate(value, amount) { return (value >>> amount) | (value << (32 - amount)); }
  var mathPow = Math.pow, maxWord = mathPow(2, 32), lengthProperty = 'length', i, j, result = '';
  var words = [], asciiBitLength = ascii[lengthProperty] * 8;
  var hash = sha256.h = sha256.h || [], k = sha256.k = sha256.k || [];
  var primeCounter = k[lengthProperty];
  var isComposite = {};
  for (var candidate = 2; primeCounter < 64; candidate++) {
    if (!isComposite[candidate]) {
      for (i = 0; i < 313; i += candidate) { isComposite[i] = candidate; }
      hash[primeCounter] = (mathPow(candidate, .5) * maxWord) | 0;
      k[primeCounter++] = (mathPow(candidate, 1 / 3) * maxWord) | 0;
    }
  }
  ascii += '\\x80';
  while (ascii[lengthProperty] % 64 - 56) ascii += '\\x00';
  for (i = 0; i < ascii[lengthProperty]; i++) {
    j = ascii.charCodeAt(i);
    if (j >> 8) return;
    words[i >> 2] |= j << ((3 - i) % 4) * 8;
  }
  words[words[lengthProperty]] = ((asciiBitLength / maxWord) | 0);
  words[words[lengthProperty]] = (asciiBitLength);
  for (j = 0; j < words[lengthProperty];) {
    i = j;
    var w = words.slice(j, j += 16);
    var oldHash = hash;
    hash = hash.slice(0, 8);
    for (i = 0; i < 64; i++) {
      var w15 = w[i - 15], w2 = w[i - 2];
      var a = hash[0], e = hash[4];
      var temp1 = hash[7]
        + (rightRotate(e, 6) ^ rightRotate(e, 11) ^ rightRotate(e, 25))
        + ((e & hash[5]) ^ ((~e & hash[6])))
        + k[i]
        + (w[i] = (i < 16) ? w[i] : (
          w[i - 16]
          + (rightRotate(w15, 7) ^ rightRotate(w15, 18) ^ (w15 >>> 3))
          + w[i - 7]
          + (rightRotate(w2, 17) ^ rightRotate(w2, 19) ^ (w2 >>> 10))
        ) | 0
        );
      var temp2 = (rightRotate(a, 2) ^ rightRotate(a, 13) ^ rightRotate(a, 22))
        + ((a & hash[1]) ^ (a & hash[2]) ^ (hash[1] & hash[2]));
      hash = [(temp1 + temp2) | 0].concat(hash);
      hash[4] = (hash[4] + temp1) | 0;
    }
    for (i = 0; i < 8; i++) { hash[i] = (hash[i] + oldHash[i]) | 0; }
  }
  for (i = 0; i < 8; i++) {
    for (j = 3; j + 1; j--) {
      var b = (hash[i] >> (j * 8)) & 255;
      result += ((b < 16) ? 0 : '') + b.toString(16);
    }
  }
  return result;
}
function sha256utf8(s) { return sha256(unescape(encodeURIComponent(s))); }

"""

_PAGE_TMPL = ("<!doctype html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">\n"
              "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">\n"
              "<title>@TITLE@</title><style>@CSS@</style></head><body>\n"
              "<div class=\"card\">@BODY@</div>\n<script>@JS@</script></body></html>")

def _page_skeleton(title, body_html, extra_js=""):
    return (_PAGE_TMPL
            .replace("@TITLE@", html.escape(title))
            .replace("@CSS@", _PAGE_CSS)
            .replace("@BODY@", body_html)
            .replace("@JS@", extra_js))

def _login_page():
    body = (
        "<h1>YYX书库</h1>"
        "<p>本应用已启用访问口令保护，请输入口令后继续。</p>"
        "<form id=\"f\">"
        "<input type=\"password\" id=\"pin\" placeholder=\"访问口令\" autofocus "
        "autocomplete=\"current-password\">"
        "<div class=\"err\" id=\"err\"></div>"
        "<button class=\"btn\" type=\"submit\">进入书库</button>"
        "</form>"
        "<p class=\"meta\">《隐私政策》已生效，可随时 "
        "<a href=\"/privacy\" target=\"_blank\">查看</a>。</p>"
        "<script>" + _SHA256_JS + """
function doLogin(){
  const err = document.getElementById('err');
  err.textContent = '';
  const pin = document.getElementById('pin').value;
  if (!pin) { err.textContent = '请输入口令'; return false; }
  try {
    const xhr1 = new XMLHttpRequest();
    xhr1.open('GET', '/api/pin-challenge', false);
    xhr1.send();
    const c = JSON.parse(xhr1.responseText);
    if (!c.nonce) { err.textContent = c.error || '获取挑战失败'; return false; }
    const ph = sha256utf8(pin);
    const resp = sha256utf8(c.nonce + ph);
    const xhr2 = new XMLHttpRequest();
    xhr2.open('POST', '/api/pin-login', false);
    xhr2.setRequestHeader('Content-Type', 'application/json');
    xhr2.send(JSON.stringify({nonce: c.nonce, response: resp}));
    if (xhr2.status === 200) { location.href = '/'; return false; }
    err.textContent = JSON.parse(xhr2.responseText).error || '口令不对，再试试';
  } catch (e) { err.textContent = '登录失败：' + e; }
  return false;
}
document.getElementById('f').addEventListener('submit', function(ev){
  // 必须 preventDefault：addEventListener 里 return false 不阻止表单默认提交，
  // 否则错口令时页面会被原生 GET 刷新（URL 变 /?），错误提示瞬间丢失。
  ev.preventDefault();
  doLogin();
});
</script>""")
    return _page_skeleton("YYX书库 · 访问验证", body)

def _consent_page(privacy_html):
    body = (
        "<h1>隐私政策与用户同意</h1>"
        "<p>首次使用 YYX书库 前，请阅读以下隐私政策。书库与阅读数据仅保存在本 NAS 与你的浏览器，"
        "不向开发者或任何第三方上传。</p>"
        "<div class=\"privacy-body\">" + privacy_html + "</div>"
        "<p class=\"meta\">完整政策亦可随时从本页与登录页的链接访问。</p>"
        "<button class=\"btn\" onclick=\"agree()\">同意并继续</button>"
        "<button class=\"btn secondary\" onclick=\"document.getElementById('decline').style.display='block'\">不同意</button>"
        "<div class=\"err\" id=\"decline\" style=\"display:none\">未同意隐私政策时无法使用本应用。</div>"
        "<script>async function agree(){ await fetch('/api/consent', {method:'POST'}); location.href = '/'; }</script>")
    return _page_skeleton("YYX书库 · 隐私政策同意", body)

def _privacy_page(privacy_html):
    body = ("<h1>隐私政策</h1>"
            "<div class=\"privacy-body\">" + privacy_html + "</div>"
            "<p class=\"meta\"><a href=\"/\">返回书库</a></p>")
    return _page_skeleton("YYX书库 · 隐私政策", body)

def _import_page():
    roots = " ".join(ARGS.library_roots) if ARGS.library_roots else "/library"
    default = ARGS.library_roots[0] if ARGS.library_roots else "/library"
    body = (
        "<h1>批量入库</h1>"
        "<p>扫描 NAS 上的小说目录（TXT），自动识别章节并写入书库。"
        "大目录在后台处理，可随时停止；完成后重启应用生效。</p>"
        "<p class=\"meta\">允许的目录：" + html.escape(roots) +
        "（由安装参数 LIBRARY_PATH 指定，只读挂载）</p>"
        "<form id=\"f\" onsubmit=\"return false;\">"
        "<label>小说目录<br><input id=\"path\" type=\"text\" value=\"" +
        html.escape(default) + "\" style=\"width:100%;box-sizing:border-box\"></label>"
        "<label style=\"display:block;margin-top:10px\">"
        "<input id=\"merge\" type=\"checkbox\" checked> 同名书籍合并（追加新章节，按章节标题去重）</label>"
        "<div style=\"margin-top:14px;display:flex;gap:10px\">"
        "<button class=\"btn\" id=\"btnStart\" onclick=\"startImport()\">开始导入</button>"
        "<button class=\"btn secondary\" id=\"btnStop\" onclick=\"cancelImport()\" disabled>停止</button>"
        "</div></form>"
        "<div id=\"box\" style=\"margin-top:18px;display:none\">"
        "<div style=\"background:#e5e7eb;border-radius:6px;height:12px;overflow:hidden\">"
        "<div id=\"bar\" style=\"background:#2f7d5f;height:12px;width:0%\"></div></div>"
        "<p id=\"stat\" class=\"meta\"></p><p id=\"msg\"></p></div>"
        '<script>'
        'function fmt(s){return JSON.stringify(s);}'
        'async function poll(){try{const r=await fetch("/api/import/status");const s=await r.json();'
        'document.getElementById("box").style.display="block";'
        'const pct=s.total?Math.floor(s.scanned*100/s.total):0;'
        'document.getElementById("bar").style.width=pct+"%";'
        'document.getElementById("stat").textContent="进度 "+s.scanned+"/"+s.total+" ("+pct+"%)"'
        '+" · 新增 "+s.imported+" · 合并 "+s.merged+" · 跳过 "+s.skipped+" · 失败 "+s.errors'
        '+(s.current?" · 当前: "+s.current:"");'
        'document.getElementById("msg").textContent=s.message||"";'
        'document.getElementById("btnStart").disabled=!!s.running;'
        'document.getElementById("btnStop").disabled=!s.running;'
        '}catch(e){}}'
        'async function startImport(){const path=document.getElementById("path").value.trim();'
        'const merge=document.getElementById("merge").checked;'
        'const r=await fetch("/api/import/start",{method:"POST",headers:{"Content-Type":"application/json"},'
        'body:JSON.stringify({path:path,merge:merge})}); const j=await r.json();'
        'if(j.error){alert(j.error)} poll();}'
        'async function cancelImport(){await fetch("/api/import/cancel",{method:"POST"}); poll();}'
        'poll(); setInterval(poll,1500);'
        '</script>')
    return _page_skeleton("YYX书库 · 批量入库", body)


def _fallback_privacy():
    return ("<p>本应用为本地 NAS 应用：书库文件与阅读数据（进度/书签/笔记）仅存储在本 NAS 与"
            "你的浏览器中，不向开发者或任何第三方上传。</p>")

class Handler(BaseHTTPRequestHandler):
    server_version = "novelmgt-fnos/2.0"
    protocol_version = "HTTP/1.1"
    pin_file = None      # 访问口令文件（main() 注入）
    privacy_file = None  # 隐私政策 Markdown（main() 注入）

    def log_message(self, fmt, *a):  # 静默访问日志（fnOS 日志只留关键信息）
        pass

    # ---------- helpers ----------
    def _cookies(self):
        out = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, _, v = part.strip().partition("=")
                out[k] = v
        return out

    def _authed(self):
        tok = self._cookies().get("novelmgt_token")
        if not tok:
            return False
        exp = _TOKENS.get(tok)
        if not exp or exp < time.time():
            _TOKENS.pop(tok, None)
            return False
        return True

    def _consented(self):
        return self._cookies().get("novelmgt_consent") == "1"

    def _require_auth(self):
        if not _pin_on() or self._authed():
            return True
        self.send_json({"error": "unauthorized，请先输入访问口令"}, 401)
        return False

    def _send_html(self, body, status=200):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _load_privacy(self):
        try:
            with open(self.privacy_file, "r", encoding="utf-8") as f:
                return _render_privacy_md(f.read())
        except OSError:
            return _fallback_privacy()

    def _handle_pin_challenge(self):
        pin = _load_pin()
        if not pin:
            return self.send_json({"error": "未启用访问口令"}, 404)
        now = time.time()
        for k in [k for k, v in _NONCES.items() if v < now]:
            _NONCES.pop(k, None)
        nonce = secrets.token_hex(16)
        _NONCES[nonce] = now + _NONCE_TTL
        return self.send_json({"nonce": nonce})

    def _handle_pin_login(self, body):
        pin = _load_pin()
        if not pin:
            return self.send_json({"error": "未启用访问口令"}, 404)
        nonce = str(body.get("nonce", ""))
        resp = str(body.get("response", ""))
        now = time.time()
        expected = hashlib.sha256(
            (nonce + hashlib.sha256(pin.encode("utf-8")).hexdigest()).encode("utf-8")
        ).hexdigest()
        exp_nonce = _NONCES.pop(nonce, None)
        if not exp_nonce or exp_nonce < now or not secrets.compare_digest(resp, expected):
            return self.send_json({"error": "口令不对，再试试"}, 401)
        token = secrets.token_hex(32)
        _TOKENS[token] = now + _TOKEN_TTL
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Set-Cookie",
                         "novelmgt_token=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d"
                         % (token, _TOKEN_TTL))
        self.send_header("Content-Length", "8")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def _handle_consent(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Set-Cookie",
                         "novelmgt_consent=1; Path=/; Max-Age=31536000; SameSite=Lax")
        self.send_header("Content-Length", "8")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')
        try:
            con = state_conn()
            con.execute("INSERT INTO app_consent (consentAt, clientIp, userAgent) VALUES (?, ?, ?)",
                        (time.strftime("%Y-%m-%dT%H:%M:%S"),
                         self.client_address[0], self.headers.get("User-Agent", "")))
            con.commit(); con.close()
        except Exception as e:  # noqa: BLE001
            log("consent 留痕失败: %r" % (e,))

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def send_static(self, path):
        # 目录穿越防护
        rel = path.lstrip("/") or "index.html"
        full = os.path.normpath(os.path.join(ARGS.web_dir, rel))
        if not full.startswith(os.path.normpath(ARGS.web_dir)):
            self.send_error(403)
            return
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if not os.path.isfile(full):
            # SPA 回退
            full = os.path.join(ARGS.web_dir, "index.html")
            if not os.path.isfile(full):
                self.send_error(404)
                return
        ext = os.path.splitext(full)[1].lower()
        mtime = os.path.getmtime(full)
        # 协商缓存：带 If-Modified-Since 则比对 mtime，未变返回 304
        ims = self.headers.get("If-Modified-Since")
        if ims:
            try:
                from email.utils import parsedate_to_datetime
                if int(os.path.getmtime(full)) <= parsedate_to_datetime(ims).timestamp():
                    self.send_response(304)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Last-Modified", self.date_time_string(mtime))
                    self.end_headers()
                    return
            except Exception:
                pass
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Last-Modified", self.date_time_string(mtime))
        # 带内容哈希的 assets/ 与字体分片（gstatic 镜像，版本化路径内容永不变）
        # 长缓存；入口与主代码 no-cache（更新即时生效）。字体分片此前 no-cache
        # 导致首帧 120 个分片全部重新请求，偶发失败即豆腐块（2026-11-19）
        if rel.startswith("assets/") or rel.startswith("fonts.gstatic.com/"):
            self.send_header("Cache-Control", "public, max-age=2592000, immutable")
        else:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # ---------- routing ----------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, q = parsed.path, urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/api/pin-challenge":
                return self._handle_pin_challenge()
            if path == "/privacy":
                return self._send_html(_privacy_page(self._load_privacy()))
            if path == "/import":
                if _pin_on() and not self._authed():
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return None
                return self._send_html(_import_page())
            if path == "/consent":
                return self._send_html(_consent_page(self._load_privacy()))
            # 鉴权守卫：/api/*（除 health/挑战）全部需要会话（口令未开启时放行）
            if path.startswith("/api/") and path != "/api/health" and not self._require_auth():
                return None
            # 首次使用：先弹隐私政策同意页（自愿、明确、主动同意——不依赖口令）
            if path in ("/", "/index.html") and not self._consented():
                self.send_response(302)
                self.send_header("Location", "/consent")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            # 同意后再输访问口令（口令开启且未登录 → 登录页）
            if path in ("/", "/index.html") and _pin_on() and not self._authed():
                return self._send_html(_login_page())
                self.send_response(302)
                self.send_header("Location", "/consent")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            if path == "/api/import/status":
                return self.send_json(_imp_status())
            if path == "/api/health":
                con = book_conn()
                n = con.execute("SELECT COUNT(*) FROM books").fetchone()[0]
                con.close()
                return self.send_json({"ok": True, "books": n,
                                       "indexReady": INDEX_READY,
                                       "demo": bool(getattr(ARGS, "demo", False)),
                                       "auth": _pin_on()})
            if path == "/api/books":
                return self.send_json(api_books(q))
            if path == "/api/books/by-title":
                b = api_book_by_title(q)
                return self.send_json(b) if b else self.send_json(None)
            m = _re_match(r"^/api/books/(\d+)$", path)
            if m:
                b = api_book(int(m.group(1)))
                return self.send_json(b) if b else self.send_json({"error": "not found"}, 404)
            m = _re_match(r"^/api/books/(\d+)/chapters$", path)
            if m:
                return self.send_json(api_book_chapters(int(m.group(1))))
            m = _re_match(r"^/api/chapters/(\d+)$", path)
            if m:
                c = api_chapter(int(m.group(1)))
                return self.send_json(c) if c else self.send_json({"error": "not found"}, 404)
            if path == "/api/tags":
                return self.send_json(api_tags())
            if path == "/api/stats":
                return self.send_json(api_stats())
            if path == "/api/user/progress":
                return self.send_json(user_progress_get(int(q.get("bookId", ["0"])[0])))
            if path == "/api/user/bookmarks":
                return self.send_json(user_list("bookmarks", int(q.get("bookId", ["0"])[0])))
            if path == "/api/user/notes":
                return self.send_json(user_list("notes", int(q.get("bookId", ["0"])[0])))
            if path.startswith("/api/"):
                return self.send_json({"error": "unknown endpoint"}, 404)
            return self.send_static(path)
        except Exception as e:  # noqa: BLE001
            log("GET %s 失败: %r" % (path, e))
            return self.send_json({"error": str(e)}, 500)

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/api/health"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(405)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/pin-challenge":
                return self._handle_pin_challenge()
            if path == "/api/pin-login":
                return self._handle_pin_login(self.read_body())
            if path == "/api/consent":
                return self._handle_consent()
            if path.startswith("/api/") and not self._require_auth():
                return None
            body = self.read_body()
            if path == "/api/import/start":
                return self.send_json(_imp_start(body.get("path"), body.get("merge", True)))
            if path == "/api/import/cancel":
                return self.send_json(_imp_cancel())
            if path == "/api/user/progress":
                return self.send_json(user_progress_put(body))
            if path == "/api/user/bookmarks":
                return self.send_json(
                    user_insert(
                        "bookmarks",
                        body,
                        ["bookId", "chapterId", "position", "title", "note", "createdAt"],
                    )
                )
            if path == "/api/user/notes":
                b = dict(body)
                b.setdefault("createdAt", now_iso())
                return self.send_json(
                    user_insert(
                        "notes", b, ["bookId", "chapterId", "position", "content", "createdAt", "updatedAt"]
                    )
                )
            if path == "/api/books":
                return self.send_json(api_book_create(body))
            m = _re_match(r"^/api/books/(\d+)/chapters$", path)
            if m:
                r = api_chapters_create(int(m.group(1)), body)
                return self.send_json(r) if r is not None else self.send_json({"error": "book not found"}, 404)
            m = _re_match(r"^/api/books/(\d+)/touch$", path)
            if m:
                return self.send_json(api_book_touch(int(m.group(1))))
            return self.send_json({"error": "unknown endpoint"}, 404)
        except Exception as e:  # noqa: BLE001
            log("POST %s 失败: %r" % (path, e))
            return self.send_json({"error": str(e)}, 500)

    def do_PUT(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path.startswith("/api/") and not self._require_auth():
                return None
            m = _re_match(r"^/api/user/notes/(\d+)$", path)
            if m:
                n = user_update_note(int(m.group(1)), self.read_body())
                return self.send_json(n) if n else self.send_json({"error": "not found"}, 404)
            m = _re_match(r"^/api/books/(\d+)$", path)
            if m:
                b = api_book_update(int(m.group(1)), self.read_body())
                return self.send_json(b) if b else self.send_json({"error": "not found"}, 404)
            m = _re_match(r"^/api/chapters/(\d+)/content$", path)
            if m:
                return self.send_json(api_chapter_update_content(int(m.group(1)), self.read_body()))
            return self.send_json({"error": "unknown endpoint"}, 404)
        except Exception as e:  # noqa: BLE001
            return self.send_json({"error": str(e)}, 500)

    def do_DELETE(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path.startswith("/api/") and not self._require_auth():
                return None
            m = _re_match(r"^/api/books/(\d+)$", path)
            if m:
                return self.send_json(api_book_delete(int(m.group(1))))
            m = _re_match(r"^/api/user/bookmarks/(\d+)$", path)
            if m:
                return self.send_json(user_delete("bookmarks", int(m.group(1))))
            m = _re_match(r"^/api/user/notes/(\d+)$", path)
            if m:
                return self.send_json(user_delete("notes", int(m.group(1))))
            return self.send_json({"error": "unknown endpoint"}, 404)
        except Exception as e:  # noqa: BLE001
            return self.send_json({"error": str(e)}, 500)



def main():
    global ARGS
    ap = argparse.ArgumentParser()
    ap.add_argument("--web-dir", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--state-db", required=True)
    ap.add_argument("--port", type=int, default=12702)
    ap.add_argument("--demo-db", default="",
                    help="用户书库不可用时退回的示例书库（只读）")
    ap.add_argument("--pin-file", default="",
                    help="访问口令文件（0600）；非空且可读时启用口令鉴权")
    ap.add_argument("--privacy-file", default="",
                    help="隐私政策 Markdown 路径（/privacy 与同意页内容来源）")
    ap.add_argument("--library-roots", default="",
                    help="批量入库允许扫描的目录（冒号分隔；compose 挂载 LIBRARY_PATH）")
    ARGS = ap.parse_args()
    ARGS.demo = False
    ARGS.user_db = ARGS.db
    ARGS.library_roots = [x for x in (ARGS.library_roots or os.environ.get("LIBRARY_ROOTS", "/library")).split(":") if x]
    if _db_usable(ARGS.user_db):
        try:
            _w = sqlite3.connect(ARGS.user_db, timeout=30)
            _w.execute("PRAGMA journal_mode=WAL")
            _w.close()
        except Exception:  # noqa: BLE001
            pass

    # WEB_PIN 环境变量迁移：口令不驻留进程环境（写入 0600 文件后清除）
    env_pin = os.environ.get("WEB_PIN", "").strip()
    if env_pin and ARGS.pin_file and not os.path.isfile(ARGS.pin_file):
        with open(ARGS.pin_file, "w", encoding="utf-8") as f:
            f.write(env_pin)
        os.chmod(ARGS.pin_file, 0o600)
        del os.environ["WEB_PIN"]
        log("WEB_PIN 已迁出环境 → %s (0600)" % ARGS.pin_file)

    ARGS.db, ARGS.demo = resolve_db()
    if ARGS.demo:
        log("当前使用示例书库（放入自有书库后重启即切换）")

    init_state_db()
    log("状态库就绪: %s" % ARGS.state_db)

    threading.Thread(target=build_title_index, daemon=True).start()

    # 统计预计算（后台）：大库 COUNT(chapters) 千万行冷扫数十秒，
    # 预热后统计页首开即命中 TTL 缓存
    def _precompute_stats():
        time.sleep(5)
        try:
            data = _compute_stats()
            _STATS_CACHE.update(ts=time.time(), data=data)
            log("统计缓存预热完成")
        except Exception as e:  # noqa: BLE001
            log("统计预热失败: %r" % e)
    threading.Thread(target=_precompute_stats, daemon=True).start()

    Handler.pin_file = os.path.abspath(ARGS.pin_file) if ARGS.pin_file else None
    Handler.privacy_file = os.path.abspath(ARGS.privacy_file) if ARGS.privacy_file else None
    if Handler.pin_file and not os.path.isfile(Handler.pin_file):
        log("WARNING: 口令文件不存在（%s），鉴权未启用" % Handler.pin_file)

    srv = ThreadingHTTPServer(("0.0.0.0", ARGS.port), Handler)
    log("novelmgt 服务已启动: http://0.0.0.0:%d (db=%s, auth=%s)"
        % (ARGS.port, ARGS.db, bool(Handler.pin_file and os.path.isfile(Handler.pin_file))))
    srv.serve_forever()


if __name__ == "__main__":
    main()
