# -*- coding: utf-8 -*-
"""本地文档分块与检索：SQLite FTS5 优先，关键词打分兜底，不出网。"""
from __future__ import annotations

from pai import paths

import datetime
import hashlib
import os
import pathlib
import re
import sqlite3
import uuid

CAPABILITY = {
    "name": "文档分块检索",
    "switch_env": "NONE",
    "default_on": True,
    "stores_user_text": True,
    "text_hosts_ref": "pai/memory.py:_TEXT_HOSTS",
    "network": False,
    "degrade": "FTS5 不可用时退回本地关键词打分；空文档/超限文档明确报错",
    "approval": "ADR-046：本地单用户检索登记，不发明新开关",
}

ROOT = paths.DATA_DIR
CHUNK = 1200
OVERLAP = 200
MAX_TEXT_CHARS = 1_200_000
MAX_CHUNKS = 1200
MAX_QUERY_TOKENS = 64


def _db():
    return pathlib.Path(os.environ.get("PAI_DOC_DB") or ROOT / "doc_index.db")


def _ensure_fts(c):
    """建立 FTS5 辅助索引并补齐旧 chunks；不可用时返回 False。"""
    try:
        c.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
            "doc_id UNINDEXED, seq UNINDEXED, tokens, tokenize='unicode61')"
        )
        # 幂等迁移：旧版 chunks 仍是权威数据源，FTS 只作为可重建索引。
        c.execute(
            "INSERT INTO chunks_fts(doc_id,seq,tokens) "
            "SELECT c.doc_id,c.seq,? FROM chunks c "
            "WHERE NOT EXISTS (SELECT 1 FROM chunks_fts f "
            "WHERE f.doc_id=c.doc_id AND CAST(f.seq AS INTEGER)=c.seq)",
            ("",),
        )
        rows = c.execute(
            "SELECT rowid,doc_id,seq FROM chunks_fts WHERE tokens=''"
        ).fetchall()
        for row in rows:
            source = c.execute(
                "SELECT text FROM chunks WHERE doc_id=? AND seq=?",
                (row["doc_id"], int(row["seq"])),
            ).fetchone()
            if source:
                c.execute(
                    "UPDATE chunks_fts SET tokens=? WHERE rowid=?",
                    (" ".join(_tokens(source["text"])), row["rowid"]),
                )
        c.commit()
        return True
    except sqlite3.OperationalError:
        return False


def _conn():
    p = _db()
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(p), timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=10000")
    c.executescript("""
    create table if not exists documents(
      id text primary key, profile text not null, name text not null,
      sha256 text not null, created_at text not null);
    create table if not exists chunks(
      id integer primary key autoincrement, doc_id text not null,
      seq integer not null, text text not null);
    create index if not exists ix_chunks_doc on chunks(doc_id, seq);
    create index if not exists ix_documents_profile_sha
      on documents(profile, sha256);
    """)
    _ensure_fts(c)
    return c


def _tokens(text):
    s = str(text or "").lower()
    words = re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}", s)
    out = []
    for word in words:
        if word.isascii():
            out.append(word)
        else:
            out.extend(word[i:i + 2] for i in range(len(word) - 1))
    return out


def _chunks(text):
    value = str(text or "").strip()
    if not value:
        return []
    if len(value) > MAX_TEXT_CHARS:
        raise ValueError("文档超过索引上限（%d 字符）" % MAX_TEXT_CHARS)
    step = max(1, CHUNK - OVERLAP)
    out = [value[i:i + CHUNK] for i in range(0, len(value), step)
           if value[i:i + CHUNK].strip()]
    if len(out) > MAX_CHUNKS:
        raise ValueError("文档分块数量超过上限")
    return out


def _limit(k, maximum=20):
    try:
        return max(1, min(maximum, int(k)))
    except (TypeError, ValueError):
        return 5


def _match_query(query):
    tokens = list(dict.fromkeys(_tokens(query)))[:MAX_QUERY_TOKENS]
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def _fallback_search(rows, query, k):
    q = set(_tokens(query))
    scored = []
    for row in rows:
        tokens = _tokens(row["text"])
        if not tokens:
            continue
        hits = sum(1 for token in tokens if token in q)
        score = hits / max(1, len(tokens)) ** 0.5
        if score > 0:
            item = dict(row)
            item["score"] = round(score, 4)
            scored.append(item)
    scored.sort(key=lambda item: -item["score"])
    return scored[:k]


def index(profile, name, text):
    chunks = _chunks(text)
    if not chunks:
        raise ValueError("文档为空")
    profile = str(profile or "default")
    doc_name = str(name or "文档")[:200]
    doc_id = uuid.uuid4().hex[:12]
    ts = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    raw_text = str(text)
    sha = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    c = _conn()
    try:
        old = c.execute(
            "select id from documents where profile=? and sha256=? limit 1",
            (profile, sha),
        ).fetchone()
        if old:
            c.execute("update documents set name=? where id=?", (doc_name, old["id"]))
            c.commit()
            return {"doc_id": old["id"], "chunks": 0, "name": doc_name, "skipped": True}
        c.execute(
            "insert into documents(id,profile,name,sha256,created_at) values(?,?,?,?,?)",
            (doc_id, profile, doc_name, sha, ts),
        )
        c.executemany(
            "insert into chunks(doc_id,seq,text) values(?,?,?)",
            [(doc_id, seq, chunk) for seq, chunk in enumerate(chunks)],
        )
        try:
            c.executemany(
                "insert into chunks_fts(doc_id,seq,tokens) values(?,?,?)",
                [(doc_id, seq, " ".join(_tokens(chunk)))
                 for seq, chunk in enumerate(chunks)],
            )
        except sqlite3.OperationalError:
            # FTS5 is an optimization; chunks remains the source of truth.
            pass
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()
    return {"doc_id": doc_id, "chunks": len(chunks), "name": doc_name}


def list_docs(profile):
    c = _conn()
    try:
        rows = c.execute(
            "select d.id,d.name,d.created_at,count(ch.id) as chunks "
            "from documents d left join chunks ch on ch.doc_id=d.id "
            "where d.profile=? group by d.id order by d.created_at desc",
            (str(profile),),
        ).fetchall()
    finally:
        c.close()
    return [dict(row) for row in rows]


def delete_doc(profile, doc_id):
    """仅删除当前 profile 拥有的文档及其索引，防止跨 profile 删除。"""
    c = _conn()
    try:
        row = c.execute(
            "select id from documents where id=? and profile=?",
            (str(doc_id), str(profile)),
        ).fetchone()
        if not row:
            return False
        try:
            c.execute("delete from chunks_fts where doc_id=?", (str(doc_id),))
        except sqlite3.OperationalError:
            pass
        c.execute("delete from chunks where doc_id=?", (str(doc_id),))
        c.execute("delete from documents where id=? and profile=?",
                  (str(doc_id), str(profile)))
        c.commit()
        return True
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def _search(profile, query, doc_id=None, k=5):
    match = _match_query(query)
    if not match:
        return []
    limit = _limit(k, 20 if doc_id is None else 10)
    c = _conn()
    try:
        params = [str(profile)]
        scope = "d.profile=?"
        if doc_id is not None:
            scope += " and d.id=?"
            params.append(str(doc_id))
        try:
            rows = c.execute(
                "select d.id as doc_id,d.name,ch.seq,ch.text,bm25(chunks_fts) as rank "
                "from chunks_fts join chunks ch "
                "on ch.doc_id=chunks_fts.doc_id and ch.seq=cast(chunks_fts.seq as integer) "
                "join documents d on d.id=ch.doc_id "
                "where chunks_fts match ? and " + scope +
                " order by rank limit ?",
                [match] + params + [limit],
            ).fetchall()
            return [{"doc_id": row["doc_id"], "name": row["name"],
                     "seq": row["seq"], "text": row["text"],
                     "score": round(-float(row["rank"]), 6)}
                    for row in rows]
        except sqlite3.OperationalError:
            sql = (
                "select d.id as doc_id,d.name,ch.seq,ch.text from chunks ch "
                "join documents d on d.id=ch.doc_id where " + scope +
                " order by ch.doc_id,ch.seq"
            )
            return _fallback_search(c.execute(sql, params).fetchall(), query, limit)
    finally:
        c.close()


def search_all(profile, query, k=5):
    return _search(profile, query, doc_id=None, k=k)


def search(profile, doc_id, query, k=5):
    return _search(profile, query, doc_id=doc_id, k=k)


def purge_text(pattern):
    """按遗忘正则删除命中的文档及其分块/FTS，覆盖独立文档数据库。"""
    rx = re.compile(pattern)
    if not _db().exists():
        return 0
    c = _conn()
    try:
        rows = c.execute("select id,name from documents").fetchall()
        doomed = []
        for row in rows:
            if rx.search(row["name"] or ""):
                doomed.append(row["id"])
                continue
            chunks = c.execute(
                "select text from chunks where doc_id=?", (row["id"],)
            ).fetchall()
            if any(rx.search(chunk["text"] or "") for chunk in chunks):
                doomed.append(row["id"])
        for doc_id in doomed:
            try:
                c.execute("delete from chunks_fts where doc_id=?", (doc_id,))
            except sqlite3.OperationalError:
                pass
            c.execute("delete from chunks where doc_id=?", (doc_id,))
            c.execute("delete from documents where id=?", (doc_id,))
        c.commit()
        return len(doomed)
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()
