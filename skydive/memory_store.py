"""Persistent SQLite long-term memory + bilingual hybrid search (v4.0).

Pure stdlib (`sqlite3` + FTS5 BM25 + character bigram/trigram cosine similarity).
Zero external dependencies; handles English and Chinese seamlessly.
Stores data under `~/.skydive/memory.db` (`0700` dir, `0600` file).
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Optional

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}"), "Bearer [REDACTED]"),
    (
        re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|token)\s*[:=]\s*([^\s,;'\"]{4,})"),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"\b(?:\d[ -]?){13,19}\b"), "[REDACTED_CARD]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED_SSN]"),
)

_TOKEN_CLEAN_RE = re.compile(r"[\s\u3000,.;:!?()\[\]{}<>'\"/\\|_~`@#$%^&*+=，。！？；：（）【】《》、—…]+")


def redact_sensitive(text: str) -> str:
    """Mask likely API keys, passwords, tokens, and card/SSN strings before persisting."""
    out = str(text or "")
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _char_ngrams(text: str) -> Counter[str]:
    """Build bilingual word + char bigram/trigram term frequencies for cosine scoring."""
    low = (text or "").lower().strip()
    if not low:
        return Counter()
    counts: Counter[str] = Counter()
    parts = [p for p in _TOKEN_CLEAN_RE.split(low) if p]
    for p in parts:
        if p.isascii() and len(p) >= 2:
            counts[f"w:{p}"] += 1
        n = len(p)
        if n == 1:
            counts[f"c1:{p}"] += 1
        for k in (2, 3):
            if n >= k:
                for i in range(n - k + 1):
                    counts[f"g{k}:{p[i:i + k]}"] += 1
    return counts


def _cosine_sim(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(val * b[tok] for tok, val in a.items() if tok in b)
    if dot <= 0:
        return 0.0
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


def _fts_query(raw: str) -> str:
    parts = [p for p in _TOKEN_CLEAN_RE.split((raw or "").strip()) if len(p) >= 1]
    safe = [p.replace('"', "") for p in parts[:8] if p.replace('"', "")]
    if not safe:
        return ""
    return " OR ".join(f'"{t}"' for t in safe)


class MemoryStore:
    """Thread-safe SQLite store for user profile, memories, task history, and schedules."""

    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        if db_path is None:
            data_dir = Path.home() / ".skydive"
            db_path = data_dir / "memory.db"
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.db_path.parent, 0o700)
        except OSError:
            pass

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass
        self._fts_enabled = False
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS profile (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL DEFAULT 'fact',
                    content TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '',
                    importance INTEGER NOT NULL DEFAULT 3,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS task_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'planner',
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    steps INTEGER NOT NULL DEFAULT 0,
                    total_ms REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schedules (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    fire_at REAL NOT NULL,
                    interval_s REAL NOT NULL DEFAULT 0.0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_fired_at REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL
                )
                """
            )
            try:
                cur.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                        content,
                        tags,
                        content='memories',
                        content_rowid='id'
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                        INSERT INTO memories_fts(rowid, content, tags)
                        VALUES (new.id, new.content, new.tags);
                    END
                    """
                )
                cur.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                        INSERT INTO memories_fts(memories_fts, rowid, content, tags)
                        VALUES ('delete', old.id, old.content, old.tags);
                    END
                    """
                )
                cur.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
                        INSERT INTO memories_fts(memories_fts, rowid, content, tags)
                        VALUES ('delete', old.id, old.content, old.tags);
                        INSERT INTO memories_fts(rowid, content, tags)
                        VALUES (new.id, new.content, new.tags);
                    END
                    """
                )
                self._fts_enabled = True
            except sqlite3.OperationalError:
                self._fts_enabled = False
            self._conn.commit()

    def set_profile(self, key: str, value: str) -> dict[str, Any]:
        clean_k = str(key or "").strip()[:80]
        if not clean_k:
            return {"ok": False, "error": "Empty profile key."}
        clean_v = redact_sensitive(str(value or "").strip()[:500])
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO profile(key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (clean_k, clean_v, now),
            )
            self._conn.commit()
        return {"ok": True, "key": clean_k, "value": clean_v}

    def get_profile(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM profile ORDER BY key ASC").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}

    def remember(
        self,
        content: str,
        category: str = "fact",
        tags: str | list[str] = "",
        importance: int = 3,
    ) -> dict[str, Any]:
        clean = redact_sensitive(str(content or "").strip())
        if not clean:
            return {"ok": False, "error": "Empty memory content."}
        clean = clean[:1200]
        cat = str(category or "fact").strip().lower()[:40]
        tag_str = ",".join(str(t).strip() for t in tags if str(t).strip()) if isinstance(tags, list) else str(tags or "").strip()
        imp = max(1, min(5, int(importance or 3)))
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO memories(category, content, tags, importance, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (cat, clean, tag_str[:240], imp, now, now),
            )
            mid = int(cur.lastrowid or 0)
            self._conn.commit()
        return {
            "ok": True,
            "id": mid,
            "category": cat,
            "content": clean,
            "tags": tag_str[:240],
            "importance": imp,
            "created_at": round(now, 2),
        }

    def forget(self, memory_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM memories WHERE id = ?", (int(memory_id),))
            self._conn.commit()
            return cur.rowcount > 0

    def list_memories(self, limit: int = 30, category: str = "") -> list[dict[str, Any]]:
        n = max(1, min(200, int(limit or 30)))
        with self._lock:
            if category:
                rows = self._conn.execute(
                    "SELECT * FROM memories WHERE category = ? ORDER BY importance DESC, updated_at DESC LIMIT ?",
                    (category.strip().lower(), n),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM memories ORDER BY importance DESC, updated_at DESC LIMIT ?",
                    (n,),
                ).fetchall()
        return [dict(r) for r in rows]

    def search(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        """Hybrid search combining FTS5 BM25 (or LIKE) with char n-gram cosine similarity."""
        q = (query or "").strip()
        n = max(1, min(50, int(limit or 8)))
        if not q:
            return self.list_memories(limit=n)

        q_vec = _char_ngrams(q)
        fts_scores: dict[int, float] = {}
        with self._lock:
            if self._fts_enabled:
                expr = _fts_query(q)
                if expr:
                    try:
                        rows = self._conn.execute(
                            """
                            SELECT rowid, bm25(memories_fts) AS rank
                            FROM memories_fts
                            WHERE memories_fts MATCH ?
                            ORDER BY rank LIMIT 40
                            """,
                            (expr,),
                        ).fetchall()
                        for r in rows:
                            # SQLite bm25() returns smaller/more negative values for better hits.
                            raw_rank = float(r["rank"] or 0.0)
                            fts_scores[int(r["rowid"])] = 1.0 / (1.0 + max(0.0, -raw_rank)) if raw_rank > 0 else min(1.0, abs(raw_rank) / 10.0 + 0.35)
                    except sqlite3.OperationalError:
                        pass
            if not fts_scores:
                like_pat = f"%{q}%"
                rows = self._conn.execute(
                    "SELECT id FROM memories WHERE content LIKE ? OR tags LIKE ? ORDER BY importance DESC LIMIT 40",
                    (like_pat, like_pat),
                ).fetchall()
                for r in rows:
                    fts_scores[int(r["id"])] = 0.65

            all_rows = self._conn.execute(
                "SELECT * FROM memories ORDER BY updated_at DESC LIMIT 300"
            ).fetchall()

        scored: list[tuple[float, dict[str, Any]]] = []
        q_low = q.lower()
        for r in all_rows:
            item = dict(r)
            mid = int(item["id"])
            hay = f"{item.get('content', '')} {item.get('tags', '')}"
            cos = _cosine_sim(q_vec, _char_ngrams(hay))
            fts = fts_scores.get(mid, 0.0)
            substr_bonus = 0.35 if q_low in hay.lower() else 0.0
            imp_bonus = 0.04 * float(item.get("importance", 3))
            score = round(0.55 * cos + 0.45 * fts + substr_bonus + imp_bonus, 4)
            if fts > 0 or cos >= 0.08 or substr_bonus > 0:
                item["score"] = score
                scored.append((score, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:n]]

    def record_task(
        self,
        task_id: str,
        goal: str,
        mode: str,
        status: str,
        summary: str = "",
        steps: int = 0,
        total_ms: float = 0.0,
    ) -> int:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO task_history(task_id, goal, mode, status, summary, steps, total_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(task_id)[:64],
                    redact_sensitive(goal)[:240],
                    str(mode)[:32],
                    str(status)[:32],
                    redact_sensitive(summary)[:400],
                    int(steps or 0),
                    round(float(total_ms or 0.0), 1),
                    now,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def recent_tasks(self, limit: int = 12) -> list[dict[str, Any]]:
        n = max(1, min(100, int(limit or 12)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM task_history ORDER BY id DESC LIMIT ?", (n,)
            ).fetchall()
        return [dict(r) for r in rows]

    def add_schedule(
        self,
        kind: str,
        payload: dict[str, Any],
        fire_at: float,
        interval_s: float = 0.0,
        schedule_id: str = "",
    ) -> dict[str, Any]:
        sid = schedule_id or f"sch_{uuid.uuid4().hex[:8]}"
        clean_kind = str(kind or "reminder").strip().lower()
        clean_interval = float(interval_s or 0.0)
        if clean_interval > 0 and clean_interval < 30.0:
            clean_interval = 30.0
        now = time.time()
        safe_payload = json.dumps(payload or {}, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO schedules(id, kind, payload, fire_at, interval_s, enabled, last_fired_at, created_at)
                VALUES (?, ?, ?, ?, ?, 1, 0.0, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind=excluded.kind, payload=excluded.payload, fire_at=excluded.fire_at,
                    interval_s=excluded.interval_s, enabled=1
                """,
                (sid, clean_kind, safe_payload, float(fire_at), clean_interval, now),
            )
            self._conn.commit()
        return {
            "ok": True,
            "id": sid,
            "kind": clean_kind,
            "payload": payload or {},
            "fire_at": round(float(fire_at), 2),
            "interval_s": clean_interval,
            "enabled": True,
        }

    def remove_schedule(self, schedule_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM schedules WHERE id = ?", (str(schedule_id),))
            self._conn.commit()
            return cur.rowcount > 0

    def list_schedules(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if enabled_only:
                rows = self._conn.execute(
                    "SELECT * FROM schedules WHERE enabled = 1 ORDER BY fire_at ASC"
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM schedules ORDER BY fire_at ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["enabled"] = bool(item.get("enabled"))
            try:
                item["payload"] = json.loads(str(item.get("payload") or "{}"))
            except Exception:
                item["payload"] = {}
            out.append(item)
        return out

    def mark_schedule_fired(self, schedule_id: str, fired_at: float, next_fire_at: float = 0.0) -> None:
        with self._lock:
            if next_fire_at > 0:
                self._conn.execute(
                    "UPDATE schedules SET last_fired_at = ?, fire_at = ?, enabled = 1 WHERE id = ?",
                    (float(fired_at), float(next_fire_at), str(schedule_id)),
                )
            else:
                self._conn.execute(
                    "UPDATE schedules SET last_fired_at = ?, enabled = 0 WHERE id = ?",
                    (float(fired_at), str(schedule_id)),
                )
            self._conn.commit()

    def build_foreground_profile(self, max_chars: int = 900) -> str:
        """Compact profile + top memories block injected into MiniCPM-o 5.5 system context."""
        profile = self.get_profile()
        mems = self.list_memories(limit=6)
        tasks = self.recent_tasks(limit=3)
        if not profile and not mems and not tasks:
            return ""
        lines: list[str] = ["[USER_MEMORY_CONTEXT]"]
        if profile:
            prof_parts = [f"{k}={v}" for k, v in list(profile.items())[:8]]
            lines.append("Profile: " + "; ".join(prof_parts))
        if mems:
            lines.append("Key memories:")
            for m in mems:
                lines.append(f"- ({m['category']}) {str(m['content'])[:120]}")
        if tasks:
            lines.append("Recent background tasks:")
            for t in tasks:
                lines.append(f"- [{t['status']}] {str(t['goal'])[:80]} -> {str(t['summary'])[:80]}")
        block = "\n".join(lines)
        return block[:max_chars]

    def status(self) -> dict[str, Any]:
        with self._lock:
            mem_cnt = int(self._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
            prof_cnt = int(self._conn.execute("SELECT COUNT(*) FROM profile").fetchone()[0])
            task_cnt = int(self._conn.execute("SELECT COUNT(*) FROM task_history").fetchone()[0])
            sch_cnt = int(self._conn.execute("SELECT COUNT(*) FROM schedules WHERE enabled = 1").fetchone()[0])
        return {
            "db_path": str(self.db_path),
            "fts_enabled": self._fts_enabled,
            "memories": mem_cnt,
            "profile_keys": prof_cnt,
            "task_history": task_cnt,
            "active_schedules": sch_cnt,
        }

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
