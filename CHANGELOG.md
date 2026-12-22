# 更新日志

## v3.1.0 (2026-12-22)
- **适配 QwenPaw 2.3.1**：宿主把会话存储从 JSON 文件换成了 SQLite
  （`transcripts/{storage_id}.db` + `transcript_catalog.db`），插件新增
  `backend/store_db.py`（`TranscriptOperator`），自动检测存储后端：
  有 `workspace.transcript_store` 走 SQLite，否则继续走原 JSON 路径
- 读：UI 消息取 `transcript_messages` × `transcript_blocks`（宿主真正渲染的数据源，
  与 agent 内存 context 是两套 id，插件不混用）
- 回退/删除：被删消息打 `superseded_at`，整轮删空的再追加 `turn.excluded`
  事实并移除 turn 行——与宿主「轮次被替换」的投影语义一致，界面即时消失
- 记忆同步：按边界时间戳裁 `agent.state.context`，并对同秒时间戳用
  「角色+文本」从尾部兜底清理，避免"界面删了、模型还记得"
- 快照/还原：改用宿主 `export_session_database` / `restore_session_database`
  （自带完整性校验），快照为 `.db` 文件
- 分叉：优先 `catalog.fork_at_turn`；legacy turn 没有 runtime revision 时
  自动退化为「整库克隆 + 裁到边界轮次」
- **只保证 QwenPaw 2.3+**：`qwenpaw_version` 声明为 `>=2.3.0, <2.4.0`；
  2.2 及更早的 JSON 后端代码保留作降级兜底，但不再做支持承诺与回归验证

## v3.0.5 (2026-10-11)
- 通知弹窗增加自动关闭倒计时提示：右上角显示「Ns 后自动关闭」并每秒递减，
  到点自动消失；倒计时由插件 setInterval 全权接管（antd duration 在悬浮时
  会暂停，与显示不一致），点「撤销」/关闭 X 时清理定时器
- 倒计时剩余 ≤6s 时秒数标红（#ff4d4f 加粗），增加紧迫感


## v3.0.4 (2026-10-11)
- 撤销/结果通知从右下角改到右上角（topRight），不再遮挡输入框操作栏
- 通知弹窗限宽 300px（antd 默认 385px 偏宽），撤销按钮文案精简为「撤销」，
  撤回描述去掉冗余提示，通知高度约 160px → 132px

## v3.0.3 (2026-10-11)
- 修复：回退后旧气泡硬刷新仍复活的真正根因——宿主把待确认的用户消息
  持久化在 localStorage `qwenpaw_pending_user_msg_{chatId}`，reload 后
  恢复成气泡（由用户 DevTools 定位到）。purgeMessageCache 现在刷新前
  同步清除该 key（localStorage + sessionStorage，chatId 与 sessionId
  双 key），React 内存 store 清理保留

## v3.0.2 (2026-10-11)
- 修复：回退/删除/撤回后硬刷新仍可能残留旧气泡（宿主内存消息缓存活过 reload）
  —— 新增 purgeMessageCache：刷新前经 React fiber 遍历找到宿主消息 store，
  调 clearSessionMessages + setMessages([]) 清缓存后再 reload

## v3.0.1 (2026-10-11)
- 新增 `scripts/build_release.py`：构建插件安装包 zip（plugin.json 置于包根，含 README.md / LICENSE / CHANGELOG.md）
- 新增 GitHub Actions：推送 `v*` tag 自动构建 zip 并挂载到 Release
- 仓库规范：`dist/` 加入 .gitignore

## v3.0.0 (2026-10-11) — SessionToolsPro

基于上游 [qwenpaw-plugin-session-tools](https://platform.agentscope.io/plugins/qwenpaw-plugin-session-tools) v2.4.0 增强二开。

### 数据安全
- 破坏性操作前自动快照到 `sessions/.session-tools-pro-backups/`（每会话保留 20 份）
- 新增 `/undo` slash 命令与 `POST /session/{sid}/undo`、`GET /session/{sid}/snapshots` HTTP 端点；撤销操作本身亦有快照（可撤销撤销）
- `_update_content` 增加 `expect_count` 乐观并发校验，冲突返回 409，杜绝操作期间 agent 追加消息被静默覆盖
- `regen` 移除"先删会话文件、再 DOM 模拟点击发送"链路，改为删除+回填输入框由用户确认发送
- fork 的 HTTP 路径删除手写 `chats.json` 分支，与 slash 统一走 `ChatManager.create_chat`

### 前端重写
- `confirm()`/`alert()`/emoji → 宿主 antd Popconfirm / notification / @ant-design/icons，跟随主题
- 按钮经 `item.render` 整体接管，自带 loading 防重复提交
- 操作结果通知带「撤销」按钮；回填文本、撤销通知、分叉跳转经 sessionStorage 跨硬刷新传递
- 用户气泡补齐「撤回/删除」，与助手气泡按钮集与顺序一致（撤回、删除、回退、分叉）
- `message_text` 截断 200 字符，修复长回复分叉时 URL 超请求行上限被 uvicorn 拒 400
- 移除对不存在的 `window.currentUserId/currentChannel` 的依赖，改由后端扫描会话目录反查

### 行为修正
- 删除改为轮次感知：删整轮（user + assistant + system 工具链）
- 回退/撤回一律回填本轮用户提问，不再错误回填 AI 回复文本
- 消息定位三层兜底：original_id → created_at → 文本前缀+角色

### 仓库规范
- 后端文件移入 `backend/`、测试移入 `tests/`（宿主嵌套入口原生支持）
- tag 推送自动触发 GitHub Actions 构建安装包并挂载 Release

## v2.4.0 — 上游基线（one-sixth）
- 初版能力：/rewind /fork /regen /noreply、气泡按钮、created_at/original_id 定位
