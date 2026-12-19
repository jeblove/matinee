"""订阅存储：sqlite3 单文件，零依赖。

状态机：pending（待邮箱验证）-> active（监测中）-> done（已通知，
一次性订阅结束）/ cancelled（用户取消）/ expired（过了目标日期）。
通知方式 notify_mode：once（一次性，首批匹配场次通知后结束）或
incremental（增量：只通知未通知过的新增匹配场次，订阅保持 active
直到目标日期过完或用户取消；已通知场次标识存 notified_keys_json，
防分批放票时重复通知同一场）。
未验证订阅超过 verify_ttl 直接删除。验证/取消 token 只存 sha256
哈希，原文只出现在发给用户的邮件链接里。

订阅方式 mode：date（指定日期，date_from/date_to 必填）与
release_day（上映首日：按猫眼 movie_id 等定档，release_date 为
已知上映日、空=待定档；上映日进入可订窗口前 date_from/date_to
为空表示等待中，定档后由服务层填成上映首日单日再走普通监测）。

已验证配对 verified_pairs：同一邀请码（只存哈希）+邮箱完成过
邮箱验证后记一行，有效期内再订免验证直接生效，每次使用刷新
last_used_at；订阅行上的 invite_hash 记录提交时用的邀请码，
供验证成功时写入配对。

「查询我的订阅」用独立的 query_tokens 表（CREATE TABLE IF NOT
EXISTS，老库升级自动建表，不用删库）：每行是一次查询链接申请，
同样只存哈希；同邮箱只有最新一行有效（新申请顶掉旧链接），
且须在有效期内。保留历史行是为了按 IP/邮箱做申请限流计数，
过期行在 cleanup 里顺带清掉。

邀请码管理用 invite_codes 表（同样 IF NOT EXISTS 老库自动建）：
一人一码（备注区分用户）、可限次数/有效期、可吊销；用量只在
订阅成功提交时原子 +1（见 try_consume_invite），config 里的
主码不入表、不限量，校验时 DB 码优先、config 码兜底。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

STATUSES = ("pending", "active", "done", "cancelled", "expired")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class Subscription:
    email: str
    cinema_name: str
    sources: list[dict[str, Any]]      # [{provider,label,cinema_id,cinema_name,provider_options}]
    movie_title: str
    date: str = ""                     # YYYY-MM-DD（目标开场日期=范围开始日，
    #                                    保留此字段兼容老数据/旧代码；
    #                                    上映首日等待定档时为空）
    date_from: str = ""                # 日期范围开始（空则同 date）
    date_to: str = ""                  # 日期范围结束（空/同开始=单日）
    mode: str = "date"                 # date=指定日期 / release_day=上映首日
    movie_id: str = ""                 # 猫眼电影 id（上映首日按它查定档）
    release_date: str = ""             # 已知上映日 YYYY-MM-DD，空=待定档
    include_preview: bool = False      # 上映首日含提前点映（目标范围
    #                                    提前到上映日前 13 天起）
    notify_mode: str = "once"          # once=一次性 / incremental=增量
    notified_keys: list[str] = field(default_factory=list)
    #                                    增量模式已通知场次标识（去重用）
    time_from: str = ""                # HH:MM，可选
    time_to: str = ""                  # HH:MM，可选
    version_keywords: list[str] = field(default_factory=list)
    language_keywords: list[str] = field(default_factory=list)
    seat_zone: str = ""                # 预设名或坐标，空=不限（只携带信息）
    status: str = "pending"
    invite_hash: str = ""              # 提交所用邀请码的 sha256（不存原文）
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ip: str = ""
    created_at: str = ""
    verified_at: str = ""
    notified_at: str = ""
    notified_summary: str = ""
    waiting_reminded_at: str = ""  # 等待定档超时提醒已发时刻（只发一次）

    def __post_init__(self):
        if not self.date_from:
            self.date_from = self.date
        if self.date_from and not self.date_to:
            self.date_to = self.date_from
        self.date = self.date_from

    @property
    def waiting_release(self) -> bool:
        """上映首日订阅尚在等定档/等进入可订窗口（无目标日期）。"""
        return self.mode == "release_day" and not self.date_from

    @property
    def date_label(self) -> str:
        """单日显示单日，范围显示「开始 至 结束」；
        上映首日带方式说明，等待中显示预计上映日或待定档。"""
        if self.mode == "release_day":
            suffix = "含提前点映" if self.include_preview else ""
            if self.date_from:
                rel = self.release_date or self.date_to
                return (f"上映首日 {rel}（{suffix}）" if suffix
                        else f"上映首日 {self.date_from}")
            if self.release_date:
                return (f"上映首日（预计 {self.release_date}"
                        f"{'，' + suffix if suffix else ''}）")
            return f"上映首日（待定档{'，' + suffix if suffix else ''}）"
        if self.date_to and self.date_to != self.date_from:
            return f"{self.date_from} 至 {self.date_to}"
        return self.date_from

    def reorder_params(self) -> dict[str, str]:
        """一键再订预填参数（不含邀请码/邮箱/日期）。"""
        params = {"cinema_name": self.cinema_name,
                  "movie_title": self.movie_title,
                  "mode": self.mode,
                  "time_from": self.time_from,
                  "time_to": self.time_to,
                  "version_keywords": "/".join(self.version_keywords),
                  "language_keywords": "/".join(
                      self.language_keywords),
                  "seat_zone": self.seat_zone}
        if self.include_preview:
            params["include_preview"] = "1"
        if self.notify_mode == "incremental":
            params["notify_mode"] = "incremental"
        for src in self.sources:
            if src.get("provider") == "maoyan":
                params["cinema_id"] = str(src.get("cinema_id") or "")
                break
        return {k: v for k, v in params.items() if v}

    def describe(self) -> str:
        bits = [self.cinema_name, f"《{self.movie_title}》",
                self.date_label]
        if self.time_from or self.time_to:
            bits.append(f"{self.time_from or '00:00'}–{self.time_to or '23:59'}开场")
        if self.version_keywords:
            bits.append("版本:" + "/".join(self.version_keywords))
        if self.language_keywords:
            bits.append("语言:" + "/".join(self.language_keywords))
        if self.seat_zone:
            bits.append(f"区域:{self.seat_zone}")
        if self.notify_mode == "incremental":
            bits.append("增量通知")
        return " ".join(bits)


@dataclass
class InviteCode:
    code: str
    label: str = ""                    # 备注，如用户姓名
    max_uses: int | None = None        # None=不限次数
    used_count: int = 0
    expires_at: str = ""               # ISO 时间，空=不过期
    revoked: bool = False
    created_at: str = ""
    last_used_at: str = ""             # 空=还没用过

    def is_valid(self, now: datetime) -> bool:
        if self.revoked:
            return False
        if self.expires_at and self.expires_at <= now.isoformat():
            return False
        if self.max_uses is not None and self.used_count >= self.max_uses:
            return False
        return True

    def status_label(self, now: datetime) -> str:
        if self.revoked:
            return "已吊销"
        if self.expires_at and self.expires_at <= now.isoformat():
            return "已过期"
        if self.max_uses is not None and self.used_count >= self.max_uses:
            return "已用完"
        return "有效"

    @property
    def usage_label(self) -> str:
        return f"{self.used_count}/{self.max_uses or '不限'}"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriptions (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    status TEXT NOT NULL,
    cinema_name TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    movie_title TEXT NOT NULL,
    date TEXT NOT NULL DEFAULT '',
    date_from TEXT NOT NULL DEFAULT '',
    date_to TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'date',
    movie_id TEXT NOT NULL DEFAULT '',
    release_date TEXT NOT NULL DEFAULT '',
    include_preview INTEGER NOT NULL DEFAULT 0,
    notify_mode TEXT NOT NULL DEFAULT 'once',
    notified_keys_json TEXT NOT NULL DEFAULT '[]',
    time_from TEXT NOT NULL DEFAULT '',
    time_to TEXT NOT NULL DEFAULT '',
    version_keywords_json TEXT NOT NULL DEFAULT '[]',
    language_keywords_json TEXT NOT NULL DEFAULT '[]',
    seat_zone TEXT NOT NULL DEFAULT '',
    verify_token_hash TEXT NOT NULL DEFAULT '',
    cancel_token_hash TEXT NOT NULL DEFAULT '',
    invite_hash TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    verified_at TEXT NOT NULL DEFAULT '',
    notified_at TEXT NOT NULL DEFAULT '',
    notified_summary TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_subs_status ON subscriptions(status);
CREATE INDEX IF NOT EXISTS idx_subs_email ON subscriptions(email);
CREATE INDEX IF NOT EXISTS idx_subs_verify ON subscriptions(verify_token_hash);
CREATE INDEX IF NOT EXISTS idx_subs_cancel ON subscriptions(cancel_token_hash);
CREATE TABLE IF NOT EXISTS query_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    ip TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_query_email ON query_tokens(email);
CREATE INDEX IF NOT EXISTS idx_query_token ON query_tokens(token_hash);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'notify',
    status TEXT NOT NULL DEFAULT 'ok',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notif_created ON notifications(created_at);
CREATE TABLE IF NOT EXISTS captchas (
    id TEXT PRIMARY KEY,
    answer_hash TEXT NOT NULL,
    ip TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS invite_codes (
    code TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    max_uses INTEGER,
    used_count INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    revoked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS verified_pairs (
    invite_hash TEXT NOT NULL,
    email TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    PRIMARY KEY (invite_hash, email)
);
CREATE TABLE IF NOT EXISTS release_observations (
    provider TEXT NOT NULL,
    cinema_id TEXT NOT NULL,
    cinema_name TEXT NOT NULL DEFAULT '',
    movie_title TEXT NOT NULL,
    show_date TEXT NOT NULL,
    first_checked_at TEXT NOT NULL DEFAULT '',
    last_checked_at TEXT NOT NULL DEFAULT '',
    first_present_at TEXT NOT NULL DEFAULT '',
    first_on_sale_at TEXT NOT NULL DEFAULT '',
    last_not_on_sale_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (provider, cinema_id, movie_title, show_date)
);
CREATE TABLE IF NOT EXISTS fallback_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    feature TEXT NOT NULL,
    fallback TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_health (
    source_key TEXT PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT '',
    cinema_id TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    last_checked_at TEXT NOT NULL DEFAULT '',
    last_success_at TEXT NOT NULL DEFAULT '',
    alerted INTEGER NOT NULL DEFAULT 0
);
"""


class SubscriptionStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """老库升级：加列 + 回填，不删数据（调用方持有锁）。"""
        cols = {row[1] for row in self._conn.execute(
            "PRAGMA table_info(subscriptions)")}
        for col in ("date_from", "date_to", "movie_id", "release_date",
                    "invite_hash", "waiting_reminded_at"):
            if col not in cols:
                self._conn.execute(
                    f"ALTER TABLE subscriptions ADD COLUMN {col} "
                    "TEXT NOT NULL DEFAULT ''")
        if "include_preview" not in cols:
            self._conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN include_preview "
                "INTEGER NOT NULL DEFAULT 0")
        if "notify_mode" not in cols:
            self._conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN notify_mode "
                "TEXT NOT NULL DEFAULT 'once'")
        if "notified_keys_json" not in cols:
            self._conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN "
                "notified_keys_json TEXT NOT NULL DEFAULT '[]'")
        if "mode" not in cols:
            self._conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN mode "
                "TEXT NOT NULL DEFAULT 'date'")
        # 多日期范围上线前的订阅都是单日：开始=结束=原 date
        self._conn.execute(
            "UPDATE subscriptions SET date_from=date "
            "WHERE date_from=''")
        self._conn.execute(
            "UPDATE subscriptions SET date_to=date_from "
            "WHERE date_to=''")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- 增删改查 ----
    def create(self, sub: Subscription, verify_token: str,
               cancel_token: str, now: datetime) -> Subscription:
        sub.created_at = now.isoformat()
        with self._lock:
            self._conn.execute(
                "INSERT INTO subscriptions (id,email,status,cinema_name,"
                "sources_json,movie_title,date,date_from,date_to,"
                "mode,movie_id,release_date,include_preview,notify_mode,"
                "notified_keys_json,time_from,time_to,"
                "version_keywords_json,language_keywords_json,seat_zone,"
                "verify_token_hash,cancel_token_hash,invite_hash,ip,"
                "created_at,verified_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sub.id, sub.email, sub.status, sub.cinema_name,
                 json.dumps(sub.sources, ensure_ascii=False),
                 sub.movie_title, sub.date_from, sub.date_from,
                 sub.date_to, sub.mode, sub.movie_id, sub.release_date,
                 1 if sub.include_preview else 0, sub.notify_mode,
                 json.dumps(sub.notified_keys, ensure_ascii=False),
                 sub.time_from, sub.time_to,
                 json.dumps(sub.version_keywords, ensure_ascii=False),
                 json.dumps(sub.language_keywords, ensure_ascii=False),
                 sub.seat_zone, hash_token(verify_token),
                 hash_token(cancel_token), sub.invite_hash, sub.ip,
                 sub.created_at, sub.verified_at))
            self._conn.commit()
        return sub

    def _row_to_sub(self, row: sqlite3.Row) -> Subscription:
        return Subscription(
            id=row["id"], email=row["email"], status=row["status"],
            cinema_name=row["cinema_name"],
            sources=json.loads(row["sources_json"]),
            movie_title=row["movie_title"], date=row["date"],
            date_from=row["date_from"] or row["date"],
            date_to=row["date_to"] or row["date_from"] or row["date"],
            mode=row["mode"] or "date", movie_id=row["movie_id"],
            release_date=row["release_date"],
            include_preview=bool(row["include_preview"]),
            notify_mode=row["notify_mode"] or "once",
            notified_keys=json.loads(row["notified_keys_json"] or "[]"),
            invite_hash=row["invite_hash"],
            time_from=row["time_from"], time_to=row["time_to"],
            version_keywords=json.loads(row["version_keywords_json"]),
            language_keywords=json.loads(row["language_keywords_json"]),
            seat_zone=row["seat_zone"], ip=row["ip"],
            created_at=row["created_at"], verified_at=row["verified_at"],
            notified_at=row["notified_at"],
            notified_summary=row["notified_summary"],
            waiting_reminded_at=(row["waiting_reminded_at"]
                                 if "waiting_reminded_at" in row.keys()
                                 else ""))

    def get(self, sub_id: str) -> Subscription | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM subscriptions WHERE id=?",
                (sub_id,)).fetchone()
        return self._row_to_sub(row) if row else None

    def by_token(self, kind: str, token: str) -> Subscription | None:
        column = {"verify": "verify_token_hash",
                  "cancel": "cancel_token_hash"}[kind]
        if not token:
            return None
        with self._lock:
            row = self._conn.execute(
                f"SELECT * FROM subscriptions WHERE {column}=?",
                (hash_token(token),)).fetchone()
        return self._row_to_sub(row) if row else None

    def update(self, sub_id: str, **fields: Any) -> None:
        allowed = {"status", "verified_at", "notified_at",
                   "notified_summary", "date", "date_from", "date_to",
                   "mode", "movie_id", "release_date",
                   "include_preview", "notify_mode",
                   "notified_keys_json", "waiting_reminded_at"}
        items = [(k, v) for k, v in fields.items() if k in allowed]
        if not items:
            return
        sql = ("UPDATE subscriptions SET "
               + ", ".join(f"{k}=?" for k, _ in items) + " WHERE id=?")
        with self._lock:
            self._conn.execute(sql, [v for _, v in items] + [sub_id])
            self._conn.commit()

    def update_fields(self, sub_id: str, *, cinema_name: str,
                      sources: list[dict[str, Any]], movie_title: str,
                      date_from: str, date_to: str, time_from: str,
                      time_to: str, version_keywords: list[str],
                      language_keywords: list[str],
                      seat_zone: str, mode: str = "date",
                      movie_id: str = "",
                      release_date: str = "",
                      include_preview: bool = False,
                      notify_mode: str = "once") -> None:
        """修改订阅内容（状态/邮箱/token 不动）。"""
        with self._lock:
            self._conn.execute(
                "UPDATE subscriptions SET cinema_name=?,sources_json=?,"
                "movie_title=?,date=?,date_from=?,date_to=?,mode=?,"
                "movie_id=?,release_date=?,include_preview=?,"
                "notify_mode=?,"
                "time_from=?,time_to=?,version_keywords_json=?,"
                "language_keywords_json=?,seat_zone=? WHERE id=?",
                (cinema_name,
                 json.dumps(sources, ensure_ascii=False), movie_title,
                 date_from, date_from, date_to, mode, movie_id,
                 release_date, 1 if include_preview else 0,
                 notify_mode, time_from, time_to,
                 json.dumps(version_keywords, ensure_ascii=False),
                 json.dumps(language_keywords, ensure_ascii=False),
                 seat_zone, sub_id))
            self._conn.commit()

    def delete(self, sub_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM subscriptions WHERE id=?",
                               (sub_id,))
            self._conn.commit()

    def list(self, status: str = "") -> list[Subscription]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM subscriptions WHERE status=? "
                    "ORDER BY created_at", (status,)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM subscriptions ORDER BY created_at"
                ).fetchall()
        return [self._row_to_sub(r) for r in rows]

    def active(self) -> list[Subscription]:
        return self.list("active")

    def list_for_email(self, email: str) -> list[Subscription]:
        """某邮箱全部订阅，按创建时间倒序（查询页用）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM subscriptions WHERE email=? "
                "ORDER BY created_at DESC, id DESC", (email,)).fetchall()
        return [self._row_to_sub(r) for r in rows]

    # ---- 查询链接 token ----
    def create_query_token(self, email: str, token: str, ip: str,
                           now: datetime, expires_at: datetime) -> None:
        """记录一次查询链接申请；同邮箱旧链接随即失效（见下）。"""
        with self._lock:
            self._conn.execute(
                "INSERT INTO query_tokens "
                "(email,token_hash,ip,created_at,expires_at) "
                "VALUES (?,?,?,?,?)",
                (email, hash_token(token), ip, now.isoformat(),
                 expires_at.isoformat()))
            self._conn.commit()

    def email_for_query_token(self, token: str,
                              now: datetime) -> str | None:
        """查询 token -> 邮箱；无效/过期/已被新申请顶掉都返回 None。"""
        if not token:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM query_tokens WHERE token_hash=?",
                (hash_token(token),)).fetchone()
            if row is None or row["expires_at"] <= now.isoformat():
                return None
            newer = self._conn.execute(
                "SELECT 1 FROM query_tokens WHERE email=? AND id>? "
                "LIMIT 1", (row["email"], row["id"])).fetchone()
            if newer is not None:
                return None  # 同邮箱已有更新的查询链接，旧的作废
            return row["email"]

    def count_recent_query(self, *, ip: str = "", email: str = "",
                           since: datetime) -> int:
        column, value = ("ip", ip) if ip else ("email", email)
        with self._lock:
            row = self._conn.execute(
                f"SELECT COUNT(*) AS n FROM query_tokens "
                f"WHERE {column}=? AND created_at>=?",
                (value, since.isoformat())).fetchone()
        return int(row["n"])

    # ---- 防滥用计数 ----
    def count_recent(self, *, ip: str = "", email: str = "",
                     since: datetime) -> int:
        column, value = ("ip", ip) if ip else ("email", email)
        with self._lock:
            row = self._conn.execute(
                f"SELECT COUNT(*) AS n FROM subscriptions "
                f"WHERE {column}=? AND created_at>=?",
                (value, since.isoformat())).fetchone()
        return int(row["n"])

    def count_open_for_email(self, email: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM subscriptions WHERE email=? "
                "AND status IN ('pending','active')", (email,)).fetchone()
        return int(row["n"])

    # ---- 管理统计 ----
    def count_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM subscriptions "
                "GROUP BY status").fetchall()
        counts = {s: 0 for s in STATUSES}
        counts.update({r["status"]: int(r["n"]) for r in rows})
        return counts

    def recent(self, limit: int = 20) -> list[Subscription]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM subscriptions "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (limit,)).fetchall()
        return [self._row_to_sub(r) for r in rows]

    # ---- 通知日志（管理页用）----
    def log_notification(self, *, subscription_id: str = "",
                         email: str = "", kind: str = "notify",
                         status: str = "ok", detail: str = "",
                         now: datetime) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO notifications (subscription_id,email,kind,"
                "status,detail,created_at) VALUES (?,?,?,?,?,?)",
                (subscription_id, email, kind, status, detail[:500],
                 now.isoformat()))
            self._conn.commit()

    def recent_notifications(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notifications ORDER BY id DESC LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]

    def daily_counts(self, since_date: str) -> dict[str, dict]:
        """since_date（YYYY-MM-DD）起每日新订阅数与通知成败数。

        created_at 是带时区偏移的 ISO 串，取前 10 位即本地日期，
        不能用 sqlite date()（会按 UTC 换算错位一天）。
        返回 {日期: {"subs": n, "notif_ok": n, "notif_err": n}}，
        无数据的日期不在结果里，由调用方补零。
        """
        out: dict[str, dict] = {}
        with self._lock:
            for row in self._conn.execute(
                    "SELECT substr(created_at,1,10) AS d, COUNT(*) AS n "
                    "FROM subscriptions WHERE substr(created_at,1,10)>=? "
                    "GROUP BY d", (since_date,)):
                out.setdefault(row["d"], {"subs": 0, "notif_ok": 0,
                                          "notif_err": 0})
                out[row["d"]]["subs"] = int(row["n"])
            for row in self._conn.execute(
                    "SELECT substr(created_at,1,10) AS d, status, "
                    "COUNT(*) AS n FROM notifications "
                    "WHERE substr(created_at,1,10)>=? "
                    "GROUP BY d, status", (since_date,)):
                out.setdefault(row["d"], {"subs": 0, "notif_ok": 0,
                                          "notif_err": 0})
                key = "notif_ok" if row["status"] == "ok" else "notif_err"
                out[row["d"]][key] += int(row["n"])
        return out

    # ---- 放票观测（有订阅才记录，供日后探索影院放票规律）----
    def record_observation(self, *, provider: str, cinema_id: str,
                           cinema_name: str, movie_title: str,
                           show_date: str, state: str,
                           now: datetime) -> None:
        """记录一次「某源某影院某片某日」的观测状态。

        state: absent（查了、该日无此片场次）/ present（有场次
        但不可购）/ on_sale（可购）。first_on_sale_at 只记首次，
        last_not_on_sale_at 记开票前最后一次未开票观测，两者
        夹出实际放票时刻的区间（精度取决于轮询间隔）。
        只存影院/电影/日期/时刻，不含任何用户信息。
        """
        now_iso = now.isoformat()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM release_observations WHERE provider=? "
                "AND cinema_id=? AND movie_title=? AND show_date=?",
                (provider, cinema_id, movie_title, show_date)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO release_observations (provider,"
                    "cinema_id,cinema_name,movie_title,show_date,"
                    "first_checked_at,last_checked_at,first_present_at,"
                    "first_on_sale_at,last_not_on_sale_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (provider, cinema_id, cinema_name, movie_title,
                     show_date, now_iso, now_iso,
                     now_iso if state != "absent" else "",
                     now_iso if state == "on_sale" else "",
                     now_iso if state != "on_sale" else ""))
            else:
                first_present = row["first_present_at"] or (
                    now_iso if state != "absent" else "")
                first_on_sale = row["first_on_sale_at"] or (
                    now_iso if state == "on_sale" else "")
                last_not = row["last_not_on_sale_at"]
                if state != "on_sale" and not row["first_on_sale_at"]:
                    last_not = now_iso
                self._conn.execute(
                    "UPDATE release_observations SET cinema_name=?,"
                    "last_checked_at=?,first_present_at=?,"
                    "first_on_sale_at=?,last_not_on_sale_at=? "
                    "WHERE provider=? AND cinema_id=? "
                    "AND movie_title=? AND show_date=?",
                    (cinema_name or row["cinema_name"], now_iso,
                     first_present, first_on_sale, last_not,
                     provider, cinema_id, movie_title, show_date))
            self._conn.commit()

    def count_observations(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM release_observations"
            ).fetchone()
        return int(row["n"])

    def list_observations(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM release_observations "
                "ORDER BY show_date DESC, movie_title LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---- 算术验证码（答案只存哈希，一次性）----
    def create_captcha(self, captcha_id: str, answer_hash: str, ip: str,
                       now: datetime, expires_at: datetime) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO captchas (id,answer_hash,ip,created_at,"
                "expires_at) VALUES (?,?,?,?,?)",
                (captcha_id, answer_hash, ip, now.isoformat(),
                 expires_at.isoformat()))
            self._conn.commit()

    def consume_captcha(self, captcha_id: str, answer_hash: str,
                        now: datetime) -> bool:
        """校验并消费验证码：无论对错，尝试一次即作废（答案空间小，
        防逐个猜）。过期/已用/不存在都返回 False。"""
        if not captcha_id:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM captchas WHERE id=?",
                (captcha_id,)).fetchone()
            if row is None or row["used_at"]:
                return False
            self._conn.execute(
                "UPDATE captchas SET used_at=? WHERE id=?",
                (now.isoformat(), captcha_id))
            self._conn.commit()
            if row["expires_at"] <= now.isoformat():
                return False
            return row["answer_hash"] == answer_hash

    def count_recent_captchas(self, ip: str, since: datetime) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM captchas "
                "WHERE ip=? AND created_at>=?",
                (ip, since.isoformat())).fetchone()
        return int(row["n"])

    # ---- 数据源健康（连续失败/告警状态，重启不丢）----
    def get_source_health(self, source_key: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM source_health WHERE source_key=?",
                (source_key,)).fetchone()
        return dict(row) if row else None

    def upsert_source_health(self, source_key: str, **fields: Any) -> None:
        allowed = {"provider", "cinema_id", "label",
                   "consecutive_failures", "last_error",
                   "last_checked_at", "last_success_at", "alerted"}
        items = [(k, v) for k, v in fields.items() if k in allowed]
        with self._lock:
            self._conn.execute(
                "INSERT INTO source_health (source_key) VALUES (?) "
                "ON CONFLICT(source_key) DO NOTHING", (source_key,))
            if items:
                self._conn.execute(
                    "UPDATE source_health SET "
                    + ", ".join(f"{k}=?" for k, _ in items)
                    + " WHERE source_key=?",
                    [v for _, v in items] + [source_key])
            self._conn.commit()

    def list_source_health(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM source_health "
                "ORDER BY provider, cinema_id").fetchall()
        return [dict(r) for r in rows]

    # ---- 降级/备用启用记录（admin 依赖状态面板）----
    def log_fallback(self, feature: str, fallback: str,
                     now: datetime) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO fallback_log (feature, fallback,"
                "created_at) VALUES (?,?,?)",
                (feature, fallback, now.isoformat()))
            # 只保留最近 200 条，避免无限增长
            self._conn.execute(
                "DELETE FROM fallback_log WHERE id NOT IN "
                "(SELECT id FROM fallback_log ORDER BY id DESC "
                "LIMIT 200)")
            self._conn.commit()

    def recent_fallbacks(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM fallback_log ORDER BY id DESC "
                "LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---- 邀请码管理（一人一码/限次/过期/吊销）----
    @staticmethod
    def _row_to_invite(row: sqlite3.Row) -> InviteCode:
        return InviteCode(
            code=row["code"], label=row["label"],
            max_uses=row["max_uses"], used_count=int(row["used_count"]),
            expires_at=row["expires_at"] or "",
            revoked=bool(row["revoked"]),
            created_at=row["created_at"],
            last_used_at=row["last_used_at"])

    def create_invite(self, code: str, label: str,
                      max_uses: int | None, expires_at: str,
                      now: datetime) -> InviteCode:
        """新建邀请码；code 重复抛 sqlite3.IntegrityError。"""
        with self._lock:
            self._conn.execute(
                "INSERT INTO invite_codes (code,label,max_uses,"
                "expires_at,created_at) VALUES (?,?,?,?,?)",
                (code, label, max_uses, expires_at or None,
                 now.isoformat()))
            self._conn.commit()
        invite = self.get_invite(code)
        assert invite is not None
        return invite

    def get_invite(self, code: str) -> InviteCode | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM invite_codes WHERE code=?",
                (code,)).fetchone()
        return self._row_to_invite(row) if row else None

    def list_invites(self) -> list[InviteCode]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM invite_codes ORDER BY created_at, code"
            ).fetchall()
        return [self._row_to_invite(r) for r in rows]

    def set_invite_revoked(self, code: str, revoked: bool) -> bool:
        """吊销/恢复；码不存在返回 False。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE invite_codes SET revoked=? WHERE code=?",
                (1 if revoked else 0, code))
            self._conn.commit()
            return cur.rowcount > 0

    def try_consume_invite(self, code: str, now: datetime) -> bool:
        """原子占用一次用量：未吊销/未过期/未达上限才 +1。

        单条 UPDATE 带全部条件，并发提交同一码也不会超扣；
        返回 False 表示该码此刻不可用（原因不区分，防枚举）。
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE invite_codes SET used_count=used_count+1, "
                "last_used_at=? WHERE code=? AND revoked=0 "
                "AND (expires_at IS NULL OR expires_at>?) "
                "AND (max_uses IS NULL OR used_count<max_uses)",
                (now.isoformat(), code, now.isoformat()))
            self._conn.commit()
            return cur.rowcount > 0

    def release_invite(self, code: str) -> None:
        """回退一次用量（订阅落库后验证邮件发送失败时用）。"""
        with self._lock:
            self._conn.execute(
                "UPDATE invite_codes SET "
                "used_count=MAX(used_count-1, 0) WHERE code=?", (code,))
            self._conn.commit()

    # ---- 已验证配对（邀请码+邮箱免验证）----
    def remember_verified_pair(self, invite_hash: str, email: str,
                               now: datetime) -> None:
        """记录/刷新一对已验证的邀请码+邮箱（邀请码只存哈希）。"""
        if not invite_hash or not email:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO verified_pairs "
                "(invite_hash,email,verified_at,last_used_at) "
                "VALUES (?,?,?,?) ON CONFLICT(invite_hash,email) "
                "DO UPDATE SET last_used_at=excluded.last_used_at",
                (invite_hash, email, now.isoformat(), now.isoformat()))
            self._conn.commit()

    def verified_pair_valid(self, invite_hash: str, email: str,
                            now: datetime, ttl_days: int) -> bool:
        """配对是否在有效期内（以 last_used_at 计，每次使用刷新）。"""
        if not invite_hash or not email or ttl_days <= 0:
            return False
        from datetime import timedelta
        with self._lock:
            row = self._conn.execute(
                "SELECT last_used_at FROM verified_pairs "
                "WHERE invite_hash=? AND email=?",
                (invite_hash, email)).fetchone()
        if row is None:
            return False
        try:
            last = datetime.fromisoformat(row["last_used_at"])
        except ValueError:
            return False
        return now - last <= timedelta(days=ttl_days)

    # ---- 过期清理 ----
    def list_verified_pairs(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT invite_hash, email, verified_at, last_used_at "
                "FROM verified_pairs ORDER BY last_used_at DESC "
                "LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def set_verify_token(self, sub_id: str, token: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE subscriptions SET verify_token_hash=? "
                "WHERE id=?", (hash_token(token), sub_id))
            self._conn.commit()

    def set_tokens(self, sub_id: str, verify_token: str,
                   cancel_token: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE subscriptions SET verify_token_hash=?,"
                "cancel_token_hash=? WHERE id=?",
                (hash_token(verify_token), hash_token(cancel_token),
                 sub_id))
            self._conn.commit()

    def cleanup(self, now: datetime, verify_ttl_hours: int,
                verified_pair_ttl_days: int = 180,
                retention_days: int = 365) -> dict:
        """删除超时未验证订阅；活跃订阅过了目标日期标 expired；
        过期的已验证配对一并清掉。"""
        from datetime import timedelta
        pending_deadline = (now - timedelta(hours=verify_ttl_hours)).isoformat()
        today = now.date().isoformat()
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM subscriptions WHERE status='pending' "
                "AND created_at<?", (pending_deadline,))
            deleted_pending = cur.rowcount
            # 上映首日等待定档的订阅 date_to 为空，不算过期
            cur = self._conn.execute(
                "UPDATE subscriptions SET status='expired' "
                "WHERE status='active' AND "
                "COALESCE(NULLIF(date_to,''),NULLIF(date,''))<?",
                (today,))
            expired_active = cur.rowcount
            # 查询 token 历史行只为限流计数，过期一天后清掉
            self._conn.execute(
                "DELETE FROM query_tokens WHERE expires_at<?",
                ((now - timedelta(days=1)).isoformat(),))
            self._conn.execute(
                "DELETE FROM captchas WHERE expires_at<?",
                ((now - timedelta(days=1)).isoformat(),))
            if verified_pair_ttl_days > 0:
                self._conn.execute(
                    "DELETE FROM verified_pairs WHERE last_used_at<?",
                    ((now - timedelta(
                        days=verified_pair_ttl_days)).isoformat(),))
            # 数据保留：已结束订阅与通知记录保留 retention_days
            # （默认一年，用户量小宁可留长）；放票观测长期保留
            # 供规律分析，不在此清理。
            purged = 0
            if retention_days > 0:
                cutoff = (now - timedelta(
                    days=retention_days)).isoformat()
                cur = self._conn.execute(
                    "DELETE FROM subscriptions WHERE status IN "
                    "('done','cancelled','expired') AND created_at<?",
                    (cutoff,))
                purged += cur.rowcount
                cur = self._conn.execute(
                    "DELETE FROM notifications WHERE created_at<?",
                    (cutoff,))
                purged += cur.rowcount
            self._conn.commit()
        return {"deleted_pending": deleted_pending,
                "expired_active": expired_active, "purged_old": purged}
