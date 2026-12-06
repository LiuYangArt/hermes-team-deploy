# 安装说明

安装步骤在仓库首页，不在这份内部记录里。

把 https://github.com/LiuYangArt/hermes-team-deploy 发给 IT。他克隆这一个仓库，按首页做即可。

## 2026-10-03 已有云服务器接续配置

独立 Linux x86_64 容器已启用，使用部署交接时的固定镜像。运行配置和 SOUL.md 与本机受管 Docker 的文件哈希一致；同时复制实际使用的 `DEEPSEEK_API_KEY` 到服务器受保护的 `data/.env`。仅复制 config.yaml 内的模型密钥不足以供该内置模型提供商鉴权。

管理员必须使用目标 Lark 应用识别的用户标识，通过该应用读取群主和群成员核对。管理员名单负责团队工具权限；消息接入允许名单另设在 bot.env。当时只将指定管理员加入 `FEISHU_ALLOWED_USERS`，群策略为 `allowlist`。这会在自动登记前拒绝其他成员，已于 2026-10-11 修正。

Lark 已有长连接但没有订阅 `im.message.receive_v1` 时，@机器人也不会进入处理。本次补充消息事件并发布应用 1.0.4，发布页面确认权限变更为 None，可用范围沿用原设置。

验证结果：

- `hermesctl preflight` 通过；`hermes chat -Q --oneshot --max-turns 2 --run-budget 90` 实际模型调用退出 0。
- 授权测试群的第一条成功请求得到“云端收发正常，代号已记住”；容器重启后原话题收到 `CEDAR103`，网关日志确认同一持久会话恢复且历史长度为 2。
- 真实回复由目标应用发出，话题保持一致；证据在本地忽略目录 `artifacts/issue-11/thread-final.json`，配置哈希及管理员核对在 `aws-config-verification.json`。
- 启动与重启日志中出现过连接超时及关闭连接时的错误；之后已连接且实际回复成功。当前健康脚本会受历史错误影响，不能仅凭该脚本判断当前不可用，须结合本次启动时间后的连接日志及真实请求回读。
- 未执行多成员权限对照、业务任务写入、完整 Linux 执行隔离验证；这些不计为本次已通过。Issue #11 保持待验收。

当前配置备份在服务器独立状态目录的 `data/backups/`，不进入 Git。日常入口仍为服务器现有 `hermesctl`，不将管理员身份或真实凭据写入文档。

## 2026-10-11 普通成员 @ 无响应（#15）

根因是云端群聊接入只允许管理员。`auto_enroll=true` 位于接入检查之后，普通成员到不了自动登记。原消息正确 @ 了当前机器人；运行中的适配器复现 `group_policy_rejected`。此前管理员对话通过，不能证明普通成员入口可用。

团队群聊在受保护的 `bot.env` 设置 `FEISHU_GROUP_POLICY=open`，由 `lark-access` 登记成员并限制管理操作。管理员仍保存在 `data/lark-access/config.json`。`FEISHU_ALLOW_ALL_USERS` 保持空，已有接入名单保留。新增安装采用同一群策略；已有安装先备份，再按团队实际接入约定修改。

云端仅修改这一项并执行 `hermesctl recreate`，管理员与模型配置哈希保持不变。验证产物位于忽略目录 `artifacts/issue-15-regression/`。

`my bots` 真实请求已收到 ASTRA 的“接入正常 ACK151011”，并回读同话题的请求和回复编号。普通成员接入、自动登记、认可名单和管理权限拒绝，在云端实际代码与临时状态中验证通过。临时状态已清理。2026-10-11 用户确认恢复正常并同意关闭 #15。未重放原建单请求。

排查同类问题时，先看 `bot.env` 的群策略，再检查 `lark-access` 的登记开关。管理员能对话不代表同事能对话；历史日志中的模型报错也不能替代具体消息的接入检查。

## 2026-10-12 广播门控发布回退（#34）

症状：群通知只提及所有人和同事，ASTRA 仍读取文档并回复。运行镜像、持久插件和云端构建目录中的话题适配器，都与 10 月 5 日版本一致，缺少 `022cd76` 的广播门控。启动脚本会把镜像内的扩展复制到持久目录；仅修补持久插件，下一次重建仍会退回。现有证据不能确定最早在哪次发布丢失了修复。

本次保留当时运行镜像的全部基础层和配置，只增加广播门控所在文件。补丁同时写回云端构建目录，后续正常构建仍会带上它。没有用本地主线整体覆盖服务器。后续的 PM 代办、普通成员接入、个人授权、建单批准规则均保留。

发布前后核对 77 个文件：除话题适配器的构建副本和运行副本，其他扩展、模型与权限配置、任务代码文件均一致。调度器持续更新的 `cron/jobs.json` 哈希发生变化，不把动态运行状态宣称为逐字节不变；本次发布没有写入任务状态。重建时存在一个运行中的定时任务，旧网关未完成正常退出，后续需按该任务自己的运行记录判断结果，不能用机器人回复成功代替任务验收。

排查与发布要求：先保存运行镜像 ID，再比较云端构建源码、镜像内扩展、持久插件三个位置。只发布已审查的差异，并同时更新构建来源；禁止用旧安装包或本地主线覆盖未审查的文件。发布后回读文件指纹并在测试群验证行为。恢复前镜像标签为 `hermes-team-official:before-issue-34-recovery`，受保护备份位于状态目录 `data/backups/issue-34-recovery-20261012/`。

本地验证：广播门控 10 项、话题 19 项、回复 24 项、批准 4 项、文档 hook 15 项通过。云端实际适配器验证广播拒绝、明确点名放行，以及普通成员仍可接入但不能管理。证据保存在忽略目录 `artifacts/issue-34-recovery/`，不提交内部聊天或配置。

`my bots` 实测：群顶层和已有话题的广播均已到达网关，持久会话中没有对应输入；同时点名机器人收到 `ACK341012B`。以机器人身份回读请求、回复与话题。现有定时任务仍启用，最近已完成记录为 `ok`，下一次运行时间仍存在；不主动重放业务任务。

## 2026-10-12 ASTRA 默认模型调整（#37）

云端当时默认模型改为 `gpt-5.6-sol`，`agent.reasoning_effort` 为 `medium`，没有按模型覆盖思考强度。仅修改持久 `data/config.yaml` 的这两项，文件权限保持 0640；供应商、凭据和其余配置保持不变。原配置保存在受保护的 `data/backups/config-model-20261012T120314Z.yaml`。

执行 `hermesctl restart` 后预检通过，单次 `hermes chat` 返回指定口令。等待日志确认 Lark websocket 已连接后，my bots 真实 @ 收到 ASTRA 回答并回读应用身份与同话题回复。启动重连前的一条测试没有形成话题，因此未计入成功验收。证据：`artifacts/astra-model-20261012/`。Core、本机 hermi 与任务包均未修改。

## 2026-11-07 ASTRA 开放私聊（#38）

用户要求开放团队成员私聊。云端受保护 `bot.env` 的 `FEISHU_ALLOW_ALL_USERS` 已设为 `true`。允许名单保留，群策略仍为 `open`，管理员名单和个人授权规则不变。本次没有改变 Lark 应用的可用范围；开关放行能够向该应用发送私聊的真人，不额外按团队花名册筛选。

修改前已备份到服务器 `data/backups/astra-dm-20261107T082336Z/`，备份目录权限为 0700，`bot.env` 保持 0600。执行 `hermesctl recreate` 后，运行镜像 ID 不变；68 个受保护配置、任务代码和扩展文件的哈希一致。未发布 Core、扩展或任务，也未修改本机 hermi。动态会话和调度状态不作为静态文件哈希保证。

`hermesctl preflight` 通过，实际网关进程的私聊开关已回读。运行代码与临时状态验证：名单外成员的私聊通过接入和网关授权；普通成员仍不能修改技能、长期记忆、模型或定时任务；新群聊请求仍须点名，只提及所有人仍拒绝，已有话题接话规则不变。Lark 长连接重新建立，单次模型调用返回验收口令。证据保存在忽略目录 `artifacts/astra-dm-20261107/`。

真实普通成员私聊尚未验收，未获得具体私聊测试授权，未主动给成员发消息。本机用户登录已过期，现有浏览器没有 Lark 页面，也未发现运行中的 Lark 客户端；本轮没有重做真实群聊回归。配置生效与运行规则验证不替代真实收发，Issue #38 保持 Open / Pending Verification。

PM 权限按本人账号识别，不依赖群或话题。云端实际身份与角色规则在临时状态中验证：没有话题编号的私聊仍识别已配置 PM，本人账号及已有别名均通过；PM 业务修改权限保留，普通成员不获得该权限，PM 与管理员仍是独立角色。新增私聊回归测试后，`python3 -m unittest discover -s tests -p test_team_meegle.py -v` 共 20 项通过。没有修改角色配置或运行代码，也没有实际写入 Meegle；真实 PM 私聊收发仍待验收。

## 2026-11-08 ASTRA 默认模型调整（#39）

云端默认模型已改为 `gpt-6.1-sol`，思考强度保持 `medium`。本次只改受保护 `data/config.yaml` 的 `model.default`。其他配置逐项比对不变，文件权限保持 0640，另有 33 个受保护文件哈希不变。修改前的备份在服务器 `data/backups/astra-model-20261108T140205Z/`。Core、扩展、任务包和本机 hermi 未改。

执行 `hermesctl restart` 后，`hermesctl preflight` 通过。网关日志已确认新模型；`hermes chat -Q --oneshot --max-turns 2 --run-budget 90` 返回验收口令，退出码为 0。Lark 首次连接超时，自动重连后已确认 websocket 连接成功，未修改连接超时或权限设置。

11 月 8 日因本机用户登录过期，真实群聊回归暂未完成。11 月 9 日用户反馈授权页面报 `20001`，但后台轮询已收到授权成功，用户登录状态为有效，实际用户接口调用也成功。页面错误的具体原因未证实；没有因此改权限、更新 CLI 或再次要求用户扫码。

随后在已授权 my bots 群发送一条点名测试。ASTRA 返回指定口令，已核对应用身份、请求和回复编号及同一话题。云端日志确认这次群聊实际使用 `gpt-6.1-sol`，配置回读的思考强度仍为 `medium`。#39 的验收已完成。证据在本机忽略目录 `artifacts/astra-model-20261108/`，本次补验未改服务器配置或重启服务。

## 2026-12-03 ASTRA 默认模型调整（#45）

云端原默认模型为 `gpt-6.1-sol`（因平台暂停 Codex 相关模型，直接探测已返回 HTTP 401）。按平台 `/models` 列表及实测路由结果，云端默认模型已改为 `deepseek/deepseek-flash`（后端路由至 DeepSeek Flash），思考强度保持 `medium`。本次只改受保护 `data/config.yaml` 的 `model.default`。其他配置逐项比对不变，文件权限保持 0640，另有 551 个受保护文件哈希不变。修改前的备份在服务器 `data/backups/astra-model-20261203T093358Z/`。Core、扩展、任务包（含 `cron/jobs.json` 历史任务配置）和本机 hermi 未改。

执行 `hermesctl restart` 后，`hermesctl preflight` 通过，容器镜像保持不变。网关日志已确认加载 `deepseek/deepseek-flash`（1000000 tokens）且 Lark websocket 连接成功；`hermes chat -Q --oneshot --max-turns 2 --run-budget 90 -q` 返回验收口令，退出码为 0。

随后在已授权 my bots 群发送一条点名测试。ASTRA 返回指定口令，已核对应用身份、请求和回复编号及同一话题。云端日志确认这次群聊实际使用 `deepseek/deepseek-flash`，配置回读的思考强度仍为 `medium`。#45 的验收已完成。证据在本机忽略目录 `artifacts/astra-model-20261203/`。

## 2026-12-06 ASTRA 升级 Lark Card 2.0 易读样式（#47）

以云端原运行镜像 `sha256:92772311678073f7ec2491f8ad61bc51cf8f94f2f489aa50420ea5ae933055ef` 为基底构建增量层，仅更新 `extensions/lark-topics/` 中的 `__init__.py`、`adapter.py`、`cards.py`、`replies.py`、`README.md` 五个文件并同步写入服务器构建目录 `/opt/hermes-team-deploy/extensions/lark-topics/`，新镜像 ID 为 `sha256:a51bbed4d35c7aebabbe7513d4f7f6bc8a9bf4d4eb7ed6c2f5e54b81fec01d5a`（同时打标 `hermes-team-official:issue-47-cards`）。Core、任务包、其余扩展与运行配置均未改。

发布前已将旧镜像打标为 `hermes-team-official:before-issue-47`，并将构建及运行目录中的旧版 `lark-topics` 备份至服务器受保护目录 `data/backups/issue-47-20261206T064747Z/`（权限 0700）。`hermesctl preflight`、`hermesctl recreate` 与 `hermes gateway start` 通过，网关以 `hermes` 用户运行并重连 Lark WebSocket；构建目录、镜像内插件与运行目录三处 5 个文件哈希与本地一致，发布前后比对 561 个受保护文件（`bot.env`、`config.yaml`、`SOUL.md`、`lark-access`、`personal-auth`、`skills` 等）哈希逐字节一致。

在已授权 my bots 群完成云端 ASTRA 真实端到端回读：短问答直答保持轻量 `text`（`om_x100b7e641926b4a4ff43f27aef6b0d1`）；工具执行回合首发进度气泡并原地 `patch` 更新为含原生表格与 `<details>` 折叠代码块（`▶ 展开查看细节`）的 Card 2.0（`om_x100b7e64197034a4ffe03fbfd464fa0`，同话题仅 1 条回复且 `updated=true`）；同话题内验证 `standalone_send`（`om_x100b7e6415b968a0ff33d5b9b7f1b48`）与锁卡回执保留原命令明细 Card 2.0（`om_x100b7e64154a78a4ffa70f3743d1efb`）均由 `cli_aa2206054ca2ded3` 发出并回读成功。证据保存至本机忽略目录 `artifacts/issue-47/`。
