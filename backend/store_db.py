# -*- coding: utf-8 -*-
"""QwenPaw 2.3.x 存储后端适配：SQLite transcript store。

2.3.0 起宿主把会话从 ``sessions/{channel}/{uid}_{sid}.json`` 迁到了
``transcripts/{storage_id}.db``（事实日志 event_log + 投影表），插件原来
「读 JSON → 截断列表 → 写回」的做法在新版上完全失效（读不到消息、
写回会对着空文件操作）。本模块用宿主自己的存储契约重做同样的能力：

- 读：``transcript_messages`` × ``transcript_blocks``（UI 真正渲染的数据源，
  与 agent 内存里的 context 是两套 id，不能混用）
- 写（回退/删除）：给被删消息打 ``superseded_at``；整轮都没剩消息的，
  再追加 ``turn.excluded`` 事实并删掉 turn 行 —— 与宿主自己的
  「轮次被替换」投影语义一致，UI 立刻看不到
- 同步 agent 记忆：把 runtime state 里的 ``agent.state.context`` 裁到
  边界时间点，避免"界面删了但模型还记得"
- 快照/还原：直接用宿主的 ``export_session_database`` /
  ``restore_session_database``（带完整性校验），比拷文件安全
- 分叉：``catalog.fork_at_turn``，由宿主重建可独立演进的子会话
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from .session_ops import SessionChangedError, SessionOperator, sanitize_filename

logger = logging.getLogger(__name__)


def _parse_dt(value: Any) -> datetime | None:
    """把 ISO 字符串解析成 aware datetime；无时区按 UTC 处理。"""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class TranscriptOperator(SessionOperator):
    """2.3.x SQLite transcript 后端。

    继承 ``SessionOperator`` 复用消息定位（original_id / created_at /
    文本+时间+邻居三层兜底）与文本提取逻辑，只重写存储读写部分。
    """

    BACKUP_ROOT = ".session-tools-pro-backups"
    BACKUP_KEEP = 20

    def __init__(self, workspace: Any):
        # 不调用 super().__init__：那里会建 SafeJSONSession（2.3.x 用不上）
        self.workspace = workspace
        self.workspace_dir = Path(str(workspace.workspace_dir)).expanduser().resolve()
        # 宿主属性名是 transcript_store（类型 TranscriptCatalog）
        self.catalog = getattr(workspace, "transcript_store", None) or getattr(
            workspace, "transcript_catalog", None,
        )
        self.session = getattr(workspace, "session", None)
        self._identity_cache: dict[str, tuple[str, str, str]] = {}
        if self.catalog is None:
            raise RuntimeError("workspace 没有 transcript_catalog，无法使用 SQLite 后端")

    # ── 身份解析 ────────────────────────────────────────

    def identity(self, session_id: str) -> tuple[str, str, str] | None:
        """session_id → (user_id, channel, storage_id)，来自宿主 catalog。"""
        if session_id in self._identity_cache:
            return self._identity_cache[session_id]
        path = self.workspace_dir / "transcript_catalog.db"
        if not path.is_file():
            return None
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT session_id, user_id, channel, storage_id "
                "FROM transcript_files WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        identity = (row["user_id"], row["channel"], row["storage_id"])
        self._identity_cache[session_id] = identity
        return identity

    def resolve_route(
        self,
        session_id: str,
        user_id: str = "",
        channel: str = "",
    ) -> tuple[str, str]:
        """补齐缺失的 user_id / channel。"""
        if user_id and channel:
            return user_id, channel
        ident = self.identity(session_id)
        if ident is not None:
            return user_id or ident[0], channel or ident[1]
        # 未迁移到 SQLite 的 legacy 会话：从 sessions/*.json 文件名反查
        found = self._scan_legacy(session_id)
        if found is not None:
            return user_id or found[0], channel or found[1]
        return user_id, channel

    def _scan_legacy(self, session_id: str) -> tuple[str, str] | None:
        """sessions/{channel}/{uid}_{sid}.json 反查 (user_id, channel)。"""
        base = self.workspace_dir / "sessions"
        if not base.exists():
            return None
        safe_sid = sanitize_filename(session_id)
        for ch_dir in sorted(base.iterdir()):
            if not ch_dir.is_dir() or ch_dir.name == self.BACKUP_ROOT:
                continue
            for f in ch_dir.glob("*.json"):
                stem = f.stem
                if stem == safe_sid:
                    return "default", ch_dir.name
                if stem.endswith("_" + safe_sid):
                    return stem[: -len(safe_sid) - 1], ch_dir.name
        return None

    async def ensure_session(self, session_id: str, user_id: str, channel: str) -> None:
        """确保会话已迁移到 SQLite（legacy JSON 会话点按钮时也能用）。"""
        if self.identity(session_id) is not None:
            return
        if self.session is None or not hasattr(self.session, "ensure_legacy_migrated"):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        found = self._scan_legacy(session_id)
        user = user_id or (found[0] if found else "default")
        chan = channel or (found[1] if found else "console")
        try:
            await self.session.ensure_legacy_migrated(
                session_id=session_id,
                user_id=user,
                channel=chan,
            )
        except Exception as exc:
            raise FileNotFoundError(f"会话不存在: {session_id}") from exc
        self._identity_cache.pop(session_id, None)
        if self.identity(session_id) is None:
            raise FileNotFoundError(f"会话不存在: {session_id}")

    def _db_path(self, session_id: str) -> Path:
        ident = self.identity(session_id)
        if ident is None:
            raise FileNotFoundError(f"会话不存在: {session_id}")
        return self.workspace_dir / "transcripts" / f"{ident[2]}.db"

    def _connect(self, session_id: str, write: bool = False) -> sqlite3.Connection:
        path = self._db_path(session_id)
        if write:
            conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        else:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    # ── 读消息（UI 渲染源） ─────────────────────────────

    def _rows(self, conn: sqlite3.Connection, session_id: str) -> List[sqlite3.Row]:
        return conn.execute(
            "SELECT m.message_id, m.turn_id, m.ordinal, m.role, m.created_at, "
            "m.finished_at, m.envelope_json, t.turn_seq, t.status AS turn_status "
            "FROM transcript_messages m "
            "JOIN transcript_turns t ON t.session_id = m.session_id "
            "AND t.turn_id = m.turn_id "
            "WHERE m.session_id = ? AND m.superseded_at IS NULL "
            "ORDER BY t.turn_seq, m.ordinal",
            (session_id,),
        ).fetchall()

    def _blocks(self, conn: sqlite3.Connection, session_id: str) -> Dict[str, List[dict]]:
        out: Dict[str, List[dict]] = {}
        for row in conn.execute(
            "SELECT message_id, kind, payload_json FROM transcript_blocks "
            "WHERE session_id = ? ORDER BY message_id, ordinal",
            (session_id,),
        ):
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            block = dict(payload)
            block.setdefault("type", row["kind"])
            out.setdefault(row["message_id"], []).append(block)
        return out

    @staticmethod
    def _to_msg_dict(row: sqlite3.Row, blocks: List[dict]) -> dict:
        """转成插件内部统一的消息 dict（与 JSON 版形状一致）。"""
        name = ""
        try:
            env = json.loads(row["envelope_json"])
            if isinstance(env, dict):
                name = env.get("name") or ""
        except (TypeError, ValueError):
            pass
        return {
            "id": row["message_id"],
            "role": row["role"],
            "name": name,
            "content": blocks,
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
            "turn_id": row["turn_id"],
            "turn_seq": int(row["turn_seq"]),
            "turn_status": row["turn_status"],
        }

    async def get_messages(self, session_id: str, user_id: str, channel: str) -> List[Any]:
        """返回 UI 正在显示的消息列表（未 supersede 的，按轮次排序）。"""
        conn = self._connect(session_id)
        try:
            rows = self._rows(conn, session_id)
            blocks = self._blocks(conn, session_id)
        finally:
            conn.close()
        return [self._to_msg_dict(r, blocks.get(r["message_id"], [])) for r in rows]

    # ── 写：截断（回退 / 删除 / regen 共用） ─────────────

    def _trim(self, session_id: str, kept_ids: set[str], expect_count: int | None) -> int:
        """把 kept_ids 之外的消息删掉，返回删除条数。"""
        conn = self._connect(session_id, write=True)
        try:
            rows = self._rows(conn, session_id)
            if expect_count is not None and len(rows) != expect_count:
                raise SessionChangedError(
                    f"会话在操作期间被修改（{expect_count} → {len(rows)} 条），"
                    "为避免覆盖新消息已中止写入，请重试",
                )
            running = [r for r in rows if r["turn_status"] == "running"]
            if running:
                raise SessionChangedError("会话正在运行中，请等本轮结束再操作")

            doomed = [r for r in rows if r["message_id"] not in kept_ids]
            if not doomed:
                return 0, rows
            now = datetime.now(timezone.utc).isoformat()

            kept_turns = {r["turn_id"] for r in rows if r["message_id"] in kept_ids}
            drop_turns = []
            for row in doomed:
                if row["turn_id"] not in kept_turns and row["turn_id"] not in drop_turns:
                    drop_turns.append(row["turn_id"])

            conn.execute("BEGIN IMMEDIATE")
            try:
                for row in doomed:
                    conn.execute(
                        "UPDATE transcript_messages SET superseded_at = ? "
                        "WHERE session_id = ? AND message_id = ? "
                        "AND superseded_at IS NULL",
                        (now, session_id, row["message_id"]),
                    )
                for turn_id in drop_turns:
                    envelope = {
                        "block_id": None,
                        "event_type": "turn.excluded",
                        "message_id": None,
                        "payload": {},
                        "payload_version": 1,
                        "turn_id": turn_id,
                    }
                    import hashlib

                    payload_json = json.dumps(envelope["payload"], separators=(",", ":"))
                    conn.execute(
                        "INSERT INTO event_log("
                        "event_id, event_type, payload_version, turn_id, "
                        "message_id, block_id, payload_json, payload_hash, "
                        "idempotency_key, recorded_at) "
                        "VALUES (?, 'turn.excluded', 1, ?, NULL, NULL, ?, ?, ?, ?) "
                        "ON CONFLICT(idempotency_key) DO NOTHING",
                        (
                            uuid.uuid4().hex,
                            turn_id,
                            payload_json,
                            hashlib.sha256(
                                json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode(),
                            ).hexdigest(),
                            f"plugin:exclude:{turn_id}",
                            now,
                        ),
                    )
                    conn.execute(
                        "DELETE FROM transcript_turns WHERE session_id = ? AND turn_id = ?",
                        (session_id, turn_id),
                    )
                conn.execute(
                    "UPDATE transcript_sessions SET next_turn_seq = "
                    "COALESCE((SELECT MAX(turn_seq) + 1 FROM transcript_turns "
                    "WHERE session_id = ?), 1) WHERE session_id = ?",
                    (session_id, session_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        return len(doomed), rows

    def _trim_runtime_context(
        self,
        session_id: str,
        kept_ids: set[str],
        rows: List[sqlite3.Row],
    ) -> None:
        """把 agent 记忆裁到边界：只保留边界消息之前（含）的 context。

        直接读写 session_runtime.state_json（agent.state.context），
        再经 catalog.update_runtime_state 落盘（会追加 runtime 事实）。
        """
        ident = self.identity(session_id)
        if ident is None:
            return
        kept = [r for r in rows if r["message_id"] in kept_ids]
        boundary = _parse_dt(kept[-1]["created_at"]) if kept else None

        conn = self._connect(session_id)
        try:
            row = conn.execute(
                "SELECT state_json FROM session_runtime WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return
        try:
            state = json.loads(row["state_json"])
        except (TypeError, ValueError):
            return
        context = ((state.get("agent") or {}).get("state") or {}).get("context")
        if not isinstance(context, list):
            return
        if boundary is None:
            trimmed: list = []
        else:
            trimmed = [
                msg for msg in context
                if (lambda ts: ts is None or ts <= boundary)(
                    _parse_dt((msg or {}).get("created_at")),
                )
            ]
        if len(trimmed) == len(context):
            trimmed = list(context)

        # 时间戳兜底：同一秒内的多条消息时间戳相同，靠时间切不干净。
        # 再从尾部按「角色 + 文本」清掉与已删消息对应的条目（最多删 len(doomed) 条）。
        doomed = [r for r in rows if r["message_id"] not in kept_ids]
        if doomed and trimmed:
            conn = self._connect(session_id)
            try:
                blocks = self._blocks(conn, session_id)
            finally:
                conn.close()
            want = []
            for row in doomed:
                text = ""
                for block in blocks.get(row["message_id"], []):
                    if block.get("type") == "text":
                        text = block.get("text") or ""
                        break
                want.append((row["role"], text.strip()))
            budget = len(want)
            i = len(trimmed) - 1
            while i >= 0 and budget > 0:
                msg = trimmed[i] or {}
                text = ""
                content = msg.get("content")
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text":
                            text = block.get("text") or ""
                            break
                elif isinstance(content, str):
                    text = content
                key = (msg.get("role"), text.strip())
                if key in want:
                    trimmed.pop(i)
                    want.remove(key)
                    budget -= 1
                i -= 1

        if len(trimmed) == len(context):
            return
        try:
            self.catalog.update_runtime_state(
                session_id=session_id,
                user_id=ident[0],
                channel=ident[1],
                path=["agent", "state", "context"],
                value=trimmed,
                create_if_missing=False,
            )
        except Exception:
            logger.warning("同步 agent 记忆失败（界面已更新）", exc_info=True)

    async def _update_content(
        self,
        session_id: str,
        user_id: str,
        channel: str,
        messages: List[Any],
        expect_count: int | None = None,
    ):
        """按传入列表截断：只保留其中的消息，其余打 superseded / 删轮次。"""
        kept_ids = {str(m.get("id")) for m in messages if isinstance(m, dict) and m.get("id")}
        await self._trim_and_sync(session_id, kept_ids, expect_count)

    async def _trim_and_sync(self, session_id: str, kept_ids: set[str],
                             expect_count: int | None) -> int:
        deleted, rows = await self._run_sync(self._trim, session_id, kept_ids, expect_count)
        if deleted:
            await self._run_sync(self._trim_runtime_context, session_id, kept_ids, rows)
        return deleted

    async def _run_sync(self, fn, *args, **kwargs):
        """在事件循环线程外执行同步 DB 操作。"""
        import asyncio
        import functools

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, functools.partial(fn, *args, **kwargs))

    # ── 命令 ────────────────────────────────────────────

    async def rollback(self, session_id: str, user_id: str, channel: str,
                       n_rounds: int = 1) -> int:
        messages = await self.get_messages(session_id, user_id, channel)
        user_indices = [i for i, m in enumerate(messages) if self._get_role(m) == "user"]
        if len(user_indices) < n_rounds:
            raise ValueError(f"只有 {len(user_indices)} 轮对话，无法撤销 {n_rounds} 轮。")
        cutoff = user_indices[-n_rounds]
        kept = messages[:cutoff]
        deleted = await self._trim_and_sync(
            session_id,
            {m["id"] for m in kept},
            None,
        )
        logger.info("rollback(db): 删除 %d 条，保留 %d 条", deleted, len(kept))
        return deleted

    async def trim_last_round(self, session_id: str, user_id: str,
                              channel: str) -> str:
        messages = await self.get_messages(session_id, user_id, channel)
        if not messages:
            raise ValueError("当前会话没有任何消息。")
        user_indices = [i for i, m in enumerate(messages) if self._get_role(m) == "user"]
        if not user_indices:
            raise ValueError("当前没有用户消息，无法重新生成。")
        last_idx = user_indices[-1]
        user_text = self._get_msg_text(messages[last_idx])
        if not user_text:
            raise ValueError("最后一条用户消息没有文本内容，无法重新生成。")
        kept = messages[:last_idx]
        await self._run_sync(self._trim, session_id, {m["id"] for m in kept}, None)
        return user_text

    async def fork(self, source_id: str, user_id: str, channel: str,
                   n_rounds: int = 0, new_id: str | None = None,
                   messages: List[Any] | None = None) -> str:
        """在 turn 边界分叉（走宿主的 fork_at_turn）。"""
        ident = self.identity(source_id)
        if ident is None:
            raise FileNotFoundError(f"会话不存在: {source_id}")
        source_user, source_channel, _storage = ident
        msgs = messages or await self.get_messages(source_id, user_id, channel)
        if not msgs:
            raise ValueError("源会话没有消息，无法分叉。")
        kept = msgs
        if n_rounds > 0:
            user_indices = [i for i, m in enumerate(kept) if self._get_role(m) == "user"]
            if len(user_indices) < n_rounds:
                raise ValueError(f"只有 {len(user_indices)} 轮对话，无法回退 {n_rounds} 轮后分叉。")
            kept = kept[: user_indices[-n_rounds]]
        if not kept:
            raise ValueError("分叉点之前没有消息。")
        boundary = kept[-1]
        turn_id = boundary.get("turn_id")
        if not turn_id:
            raise ValueError("无法确定分叉轮次边界。")
        boundary_seq = int(boundary.get("turn_seq") or 0)
        new_id = new_id or f"fork-{datetime.now().strftime('%Y-%m-%d-%H-%M-%S')}.{uuid.uuid4().hex[:6]}"
        target_storage = str(uuid.uuid4())
        target_user = user_id or source_user
        target_channel = channel or source_channel
        try:
            await self._run_sync(
                self.catalog.fork_at_turn,
                source_session_id=source_id,
                source_user_id=source_user,
                source_channel=source_channel,
                source_chat_id=source_id,
                turn_id=turn_id,
                target_session_id=new_id,
                target_user_id=target_user,
                target_channel=target_channel,
                target_storage_id=target_storage,
            )
            logger.info("fork(db): %s -> %s（fork_at_turn，边界 %s）", source_id, new_id, turn_id)
            return new_id
        except Exception as exc:  # legacy turn 没有 runtime revision 时会拒绝
            logger.info("fork_at_turn 不可用（%s），退化为克隆+截断", exc)

        # 兜底：整库克隆，再在新会话上裁到边界轮次
        await self._run_sync(
            self.catalog.clone_session,
            source_session_id=source_id,
            source_user_id=source_user,
            source_channel=source_channel,
            target_session_id=new_id,
            target_user_id=target_user,
            target_channel=target_channel,
            target_storage_id=target_storage,
        )
        child_msgs = await self.get_messages(new_id, target_user, target_channel)
        kept_ids = {
            m["id"] for m in child_msgs
            if int(m.get("turn_seq") or 0) <= boundary_seq
        }
        await self._trim_and_sync(new_id, kept_ids, None)
        logger.info("fork(db): %s -> %s（克隆+截断，保留 %d 条）", source_id, new_id, len(kept_ids))
        return new_id

    # ── 快照 / 还原 ─────────────────────────────────────

    def _backup_dir(self, session_id: str, user_id: str, channel: str) -> Path:
        return self.workspace_dir / "transcripts" / self.BACKUP_ROOT / sanitize_filename(session_id)

    def snapshot(self, session_id: str, user_id: str, channel: str,
                 op: str = "op") -> str | None:
        ident = self.identity(session_id)
        if ident is None:
            return None
        try:
            blob = self.catalog.export_session_database(
                session_id=session_id,
                user_id=ident[0],
                channel=ident[1],
            )
        except KeyError:
            return None
        d = self._backup_dir(session_id, ident[0], ident[1])
        d.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%dT%H%M%S.%f")
        snap_id = f"{ts}-{sanitize_filename(op)}"
        (d / f"{snap_id}.db").write_bytes(blob)
        self._prune_backups(d)
        logger.info("snapshot(db): %s -> %s (%d bytes)", session_id, snap_id, len(blob))
        return snap_id

    def _prune_backups(self, d: Path) -> None:
        files = sorted(d.glob("*.db"), key=lambda p: p.name)
        for old in files[: max(0, len(files) - self.BACKUP_KEEP)]:
            try:
                old.unlink()
            except OSError:
                pass

    def list_snapshots(self, session_id: str, user_id: str,
                       channel: str) -> list[str]:
        d = self._backup_dir(session_id, user_id, channel)
        if not d.exists():
            return []
        return sorted((p.stem for p in d.glob("*.db")), reverse=True)

    def restore(self, session_id: str, user_id: str, channel: str,
                snap_id: str) -> bool:
        d = self._backup_dir(session_id, user_id, channel)
        if not d.exists():
            raise FileNotFoundError("没有可还原的快照")
        if snap_id:
            target = d / f"{sanitize_filename(snap_id)}.db"
            if not target.exists():
                raise FileNotFoundError(f"快照不存在: {snap_id}")
        else:
            files = sorted(d.glob("*.db"), key=lambda p: p.name, reverse=True)
            if not files:
                raise FileNotFoundError("没有可还原的快照")
            target = files[0]

        ident = self.identity(session_id)
        if ident is None:
            raise FileNotFoundError(f"会话不存在: {session_id}")
        self.snapshot(session_id, ident[0], ident[1], op="pre-restore")
        self.catalog.restore_session_database(
            target.read_bytes(),
            session_id=session_id,
            user_id=ident[0],
            channel=ident[1],
        )
        logger.info("restore(db): %s <- %s", session_id, target.name)
        return True

    def session_path(self, session_id: str) -> str:
        """给用户看的存储位置。"""
        ident = self.identity(session_id)
        if ident is None:
            return f"transcripts/(未找到 {session_id})"
        return str(self.workspace_dir / "transcripts" / f"{ident[2]}.db")
