# 架构笔记与协议速查（against H:\wxbvscode 反编译源码 v2026-08-16）

> 目的：上下文有限，把反复踩坑才确认的结论固定下来，避免下一轮绕路。
> 结论均以 `H:\wxbvscode\app\src\main\java` 源码为准，并经过端到端自测（103 项断言）。

---

## 1. 包地图（backend/）

| 模块 | 职责 |
|---|---|
| `server.py` | 启动入口；多端口监听；登录端口混合 HTTP 嗅探；**dual 7000 双协议分流** |
| `session.py` | WCP 握手、帧拆包（`02 02 len`）、连接类型帧解析、收发日志 |
| `codec.py` | 字节序小端读写（int16/32/64、str、set/map）、帧封装、握手串常量 |
| `commands.py` | 命令号常量（**负数 WCP 命令族**，与 `CMD_PDU_Value.java` 一致） |
| `pdus.py` | 各 PDU encode/decode（GetServerInfoRes / JoinMeeting / 名单 / 点名 / 状态 / 心跳等） |
| `handlers.py` | 登录服（GetServerInfo）+ 会议服（入会/离会/名单/点名/状态位/禁言/统计/心跳） |
| `room.py` / `rooms.py` | 单房间成员表、状态位/点名记账、多会议室管理、名单顺序 |
| `weblogin.py` | Web 登录 INI（courseList.action）生成：严格格式见 §4 |
| `web.py` | 8080 图形设置页 /api/settings /android.ini /replays.json + 浏览器自动打开 |
| `http_update.py` | android.ini 生成（App 更新模块） |
| `admin.py` | 4199 管理控制台（TCP 行命令：成员/禁言/举手/点名/录制/推送） |
| `scenario.py` | 配置加载（环境变量优先级）、计划推送、keepalive 开关 |
| `replay.py` | 回放记录生成（幂等：replays.json 存在且数量一致则复用） |
| `settings.py` | 设置覆盖持久化（settings_overrides.json） |
| `logx.py` | 详细日志：方向标记 [S→C]/[C→S]、hex 转储、字段明细 |

## 2. 协议分层（WCP over TCP，纯字节流）

```
TCP 连接
 └ 握手：客户端发 0x31（CONNECTION_TYPE_CMD），服务端必须回 8 字节 "WCP 200."（GBK）
 └ 连接类型帧：01 <con_type>   （在握手后立即发送，WCPConnection.lenConnect）
     · 65(0x41) = 登录服  LOGINSERVER_CONNECTION_TYPE_CLIENT
     · 49(0x31) = 会议服  CONNECTION_TYPE_CMD
     · 52/53    = 音频/视频
 └ 数据帧：02 02 <len:LE short> <payload>，payload 首字节 01（DATA）
 └ 命令：payload[1:] 以 <cmd:LE short> 开头（负数命令族）
```

- **登录服/会议服同端口 = 原版部署惯例（7000）**。App 握手后按 con_type 决定协议角色，
  所以任一端口的服务端必须按 **连接类型首帧** 分流，而不是按端口猜角色。
- `server.py` 的 `_dual_dispatch(sess, handlers, pdu)`：`con_type==0x41 → dispatch("login")`（GetServerInfo），
  `0x31 → dispatch("meeting")`（JoinMeeting/心跳…），其它关闭连接。
- 7000 同时带 HTTP 回退（首字节 G/P/H/O/D 走 courseList/ini）。
- `on_join` 会把 dual 会话的 `sessions[sess]` 改写为 `"meeting"`，因此成员广播正常（勿“修复”成按端口固定 kind）。

## 3. 命令表（负数命令族，均与 CMD_PDU_Value.java / commands.py 一致）

| 命令 | 数值 | 方向 | 说明 |
|---|---|---|---|
| CMD_GETSERVERINFOEX2_PDU | -32725 | C→S | 登录服查询（含 CODE2/XPP/PAT/LIP/MAC 映射） |
| CMD_GETSERVERINFORESEX_PDU | -32731 | S→C | 应答：response/svrip(反转)/svrport[0..2]/proxyid |
| CMD_JoinMeeting | -32255 | C→S | 入会（字段序=JoinMeetingPDU.encode） |
| CMD_Notify_JoinMeeting | -32254 | S→C | 入会应答 result=0 + uid + meetingid + 角色… |
| CMD_LeaveMeeting / Notify_LeaveMeeting | -32250 / -32249 | C→S / S→C | 离会广播 |
| CMD_KeepAliveData / NOTIFY | -32239 / -32238 | 双向 | 心跳（ACK + 服务端主动推送） |
| CMD_Notify_UserJoinEX / UserJoinExOrder | -32224 / -32217 | S→C | 成员名单（EX / 按序版） |
| CMD_AllowSpeak / Notify | -32247 / -32246 | C→S / S→C | 解除禁言 |
| CMD_DenySpeak / Notify | -32245 / -32244 | C→S / S→C | 禁言 |
| CMD_RequestAllStudentsInfoForClass | -32212 | C→S | 成员统计（服务端回 -32211） |
| CMD_RequestNaming / Res / ReplyNaming / EndNaming / NamingInfo | 见源码常量 | 点名链路 | 点名+签到结果广播 |

- 版本号：`IPDU.SERVER_VERSION = 825569331`（= config.PDU_VERSION）。
- **教训**：命令号是负数 short！自测脚本手写 `10203/10211` 是错的（服务端会打 `unknown cmd`），
  必须 `struct.pack("<h", CMD.CMD_XXX)` 用常量。

## 4. Web 登录 INI 严格格式（VPWebLoginMgr 解析，缺一段就登录失败）

```ini
[result]
result=1
resultend=1
[resultend]          ; 必需！checkINIData 读独立 [resultend] 段（源码 2204/2205 行）
resultend=1
[update]
updatedirurl=http://<ip>:8080/    ; wxbm=0(微信版) 会下 android.ini；失败→登录失败
[MiscInfo]
NeedReplayInfo=LoginAndCourseList
[userinfo1] / [userinfo2]         ; name 非空（checkINIData 判据）
[list]
mtid=1001,1002                    ; 课程索引列表（App 按索引找 [mt1001] 段）
nsmtid=
[mt1001] ... [mt1004]             ; 关键字段见下
[ReplayCourseList] + [ReplayCourse<N>]   ; 回放课
[ReplayFileList] + [ReplayFile<N>]       ; 只读文件分页时返回
```

`[mt<N>]` 段关键字段（踩坑结论）：
- `MeetId` = **入会会议号**（默认 55~58，与 rooms 段同源）
- `ServerIP` = 入会登录服地址（`MeetingMgr.loadLoginInfoFromProperties` 读 `getStartParam("ServerIP")`，
  空串 → `login()` 直接 return false，**不发任何网络**）
- `listenType=0` → role=2（学生）→ **不弹**「仅听课」toast（源码 1605 行只在 role∉{2,4} 时弹）
- `EastimateTime` = **分钟整数**（App 按分钟解析；写日期串会被解析成 0）
- `Meeting-AddTime` = **分钟**（同理；之前写日期串 → 0）
- `MeetStartTime` + `EastimateTime` 要在「现在进行中」→ `checkMeetingEnd` 不拦截点击（当前实现已开场 5~35 分钟）
- 响应 Content-Type 默认 `application/octet-stream`（App 只看字节；可切 text/plain）

## 5. 登录+入会时序（全链路）

```
手机登录页服务器地址：http://<PC-IP>:8080 （或 :4100，混合端口等价）
  1) GET /courseList.action?uid=..&needReplayInfo=LoginAndCourseList
     → INI（§4）→ 课程列表页（会议号=MeetId）
  2) 连接登录服（硬编码端口不存在：由下发地址/GetServerInfo 决定；原版 7000 惯例）
     → 0x31 握手 → con_type 65 → GetServerInfoPDU(-32725)
     → GetServerInfoResPDU(-32731)：response=0, svrip, svrport[0]=4101, proxyid=1
  3) 连接会议服（也可仍在 7000）：con_type 49 → JoinMeetingPDU(-32255)
     → NotifyJoinMeeting(-32254) result=0 → 广播名单 EX(-32224)/EXOrder(-32217)
  4) 心跳 -32239/ACK、点名、状态位、禁言、录制通知、计划推送…
```

## 6. 遇到的坑（不要再走一遍）

1. **端口被旧进程占** → 新实例 bind 失败直接退出（stderr `[Errno 10048]`）。重启前先 `Stop-Process` 旧 PID。
2. **App 连 7000 服务器只听 4101** → 客户端入会被拒。解法：dual 7000 按 con_type 分流（§2）。
3. **命令号正负** → 自测/工具脚本必须用 commands.py 常量（§3 教训）。
4. **INI 缺 [resultend]/[userinfo2].name/ServerIP** → 各自报“登录地址错或服务器应答错误”/登录失败不拨号。
5. **只读沙箱** → 无法重定向日志/跑测试/写笔记；服务器日志会丢。恢复写权限后带 `-RedirectStandardOutput` 重启。
6. **Start-Job 的服务跨 shell 命令会被回收**；要持久服务用 `Start-Process -WindowStyle Hidden`（进程独立存活）。
7. **`asyncio.wait_for` 忘 `await`** → 协程没被等待（test_login_flow 曾因此 TypeError）。
8. **App 会先试 https:// 再回退 http://**；登录端口首字节 0x16(TLS) 应**立即断开**让 App 快速回退（勿挂起）。
9. **课程列表的会议号 = MeetId**；列表索引 [list].mtid 与 [mt<idx>] 段必须一致，App 按 Index_INI 匹配。

## 7. 后端实现 vs 源码对照表（关键结论）

| 功能 | App 侧依据 | 后端 |
|---|---|---|
| 登录失败判定 | `checkINIData`（[resultend]、[userinfo2].name） | §4 |
| 登录不拨号 | `MeetingMgr.login()` 读 ServerIP 空串 return | §4 |
| 仅听课 toast | `loadLoginInfoFromProperties` 1605 行 role∉{2,4} | listenType=0→role2 不触发 |
| 入会端口 | 运行期 GetServerInfoRes svrport / 原版 7000 惯例 | dual 7000 + 4101 |
| 连接类型 | `WCP.lenConnect`（65/49/52/53） | _dual_dispatch |
| 参会者判定 | `(role & 2) == 2` | room.is_attendee |
| 更新弹窗 | `SupportVersionCode > 当前版本` | 默认 1/1 不弹 |

## 10. 「正在登录课堂，请稍候...」卡住的根因与修复（2026-08-16 实测）

现象：手机能入会（收到 Notify_JoinMeeting + 名单）但一直停在登录动画。
日志特征：入会后 App 连发 3 个服务端不认识的命令，无应答：
```
[C→S] UNKNOWN(-32230) 1a82 e9030000 ffffffff     -> CMD_RequestPrivilege (ReqSource=1001, ReqTarget=-1)
[C→S] UNKNOWN(-32210) 2e82 01 e9030000 00000000  -> CMD_Notify_SyncObjectByCMD dwCommand=1 (FUNCTION_GET_SYNCOBJECT)
[C→S] UNKNOWN(-32229) 1b82 ...                   -> CMD_Notify_PrivilegeInfo (App 上报自身权限)
```

根因（源码链路）：
- `SyncMgr.startInital()` -> `getSyncObject()` 发 MeetingControlInfoPDU(dwCommand=1)
- 服务端必须回 `MeetingControlInfoPDU(dwCommand=3, dwFromUser=0, dwTotal=0, dwPos=0, dwCurrentNum=0, 空列表)`
- App `recvSyncObjComplete()` -> `postMsgToMainUIThread(1, 49, 0)` -> `onConnectOK(49)` -> `onLoginOK()` -> 主线程 msg.arg1==3 -> `onMainThreadLoginFinish()` 关掉登录动画
- 判定条件：`dwPos + dwCurrentNum == dwTotal && dwFromUser == 0`（0+0==0 空列表即可触发）
- 另外 `RequestPrivilege(-32230)` 需回 `NotifyPrivilegeInfoEX(-32228)`：
  `cmd + nCount(int) + n×(TargetUserID, UserPrivilege, UserPrivilegeMask)`（学生默认 priv=2=PRIV_MEMBER, mask=-1）

实现位置：
- commands.py 新增 5 个常量（-32230/-32228/-32229/-32210/-32209）
- pdus.py：encode_notify_privilege_info_ex / decode_request_privilege / decode_notify_privilege_info / encode_meeting_control_info / decode_meeting_control_info
- handlers.py：on_request_privilege / on_notify_privilege_info / on_sync_object（dwCommand 4/6 SET 状态记账并以 5 转发同房其它成员）

验证：内存 + 真实服务 7000 全序列通过；103 项回归保持全绿。

## 8. 自测与回归

```bash
PYTHONPATH=. python tests/test_login_flow.py  # 12 断言（含 dual 65/49 分支）
PYTHONPATH=. python tests/test_proto.py       # 18
PYTHONPATH=. python tests/test_features.py    # 25
PYTHONPATH=. python tests/test_settings.py    # 16
PYTHONPATH=. python tests/test_weblogin.py    # 32
PYTHONPATH=. python tests/test_auth.py         # 40（SM4/验签/白名单/角色/教师学生 E2E）
# 合计 143 项，2026-08-16 全绿
```

## 9. 运行/重启（带日志）

```powershell
Stop-Process -Id <PID>
cd C:\Users\wang\Documents\Codex\2026-08-15\h-wxbvscode\outputs\sim_vizpower_backend
Start-Process python run_server.py -WindowStyle Hidden `
  -RedirectStandardOutput server_stdout.log -RedirectStandardError server_stderr.log
# 确认日志出现 listening kind=dual on 0.0.0.0:7000
```

管理台：TCP 4199（help/list/rooms/members/handsup/mute/record/notify/roster/keepalive）。

## 11. 密码认证（courseList.action 服务端验签，2026-08-16）

原版客户端算法（vizpower/weblogin/VPWebLoginMgr.java createURL() 2049-2070 行 + SM4Utils.java）：
```
salt   = Unix 秒时间戳字符串（客户端生成，随请求明文发送）
Plain（App 默认，encodeType 为空或 Plain）：
    pwd2 = md5(uid + md5(明文密码) + salt + "WINUPON")  全部小写
    pwd3 = hex(SM4/CBC/PKCS5Padding(key="ZDSoft_Winupon01", iv=0x00*16,
                                    data=salt + "_" + 明文密码)) 小写
MD5 模式（encodeType=MD5）：
    pwd2 = md5(uid + 明文密码 + salt + "WINUPON")  小写
注意：encodeType 是客户端本地偏好（LoginActivity.java:1035/1588 默认 "Plain"），不由服务器下发。
```

服务器确认方式（backend/auth.py）：
1) 主校验：按 uid 取存储密码重算 pwd2 比对（users 表 / 默认密码 / "md5:<hex>" 预哈希）
2) 交叉证据：pwd3 用内嵌静态密钥 SM4_KEY_VP 可解出 "salt_明文密码"，核对 salt 并复核密码
3) mode=pwd2/pwd3/strict/any；pwd3 模式可 auto_register 未知账号（内存记录）
4) 失败应答：`[result] result=1 resultend=1` + `[error] message=用户名或密码错误`
   （App checkINIData() 2203-2224 行据此显示；errid 非 9/13 走 ResultWithError）

实现位置：
- backend/auth.py：纯 Python SM4（官方向量 + gmssl 独立库交叉验证）+ md5/pwd2/pwd3 + authenticate()
- backend/weblogin.py：error_ini()
- backend/web.py 与 server.py：courseList.action 两个入口先 authenticate 再出 INI
- sim_config.json "auth" 段 + 设置页「密码认证」卡片（mode/encode_type/账号表/默认密码/auto_register）

实测（2026-08-16 真机同网段模拟）：
- GET /courseList.action 正确凭据 -> 200 + [result]+[list] 课程列表（log: auth OK uid=qq mode=pwd2 (plain recovered)）
- 错误密码 -> [error] 用户名或密码错误，无课程列表；4100 迷你 HTTP 同样受控
- test_auth.py 29 项全绿（SM4 标准向量/gmssl 交叉值/pwd2 硬编码值/HTTP E2E/设置页白名单）

默认账号：qq / 123456（sim_config.json auth.users 与 default_password），可在设置页改或切 any 关闭校验。

## 12. 乱码复盘 + 用户白名单 + 教师/学生角色（2026-08-16）

### 乱码根因（INI 编码）
- App 端 checkINIData() 用 IniReader(byte[])（按平台默认解码），但实测入会昵称字节 = UTF-8 表示
  （13B，GBK 应 9B）；结合 IPDU.WriteString/ReadString 均为 GBK，唯一自洽解释是：
  App 把 courseList INI 按 GBK 解码，读 UTF-8 INI 得到乱码串，再写进入会 PDU 形成 UTF-8 外观字节。
- 结论：courseList INI 必须 GBK（原版服务器就是 GBK）。weblogin.charset 默认改为 gbk；
  android.ini 本已 GBK。设置页 INI 编码默认项改为 GBK(原版对齐,推荐)。

### 用户白名单（auth.whitelist_only）
- True 时只有 auth.users 表内账号可登录；表外账号应答 [error] message=账号未注册，请先在设置页登记后重试。
- default_password 不再兜底未注册账号；注意 pwd3 auto_register 仍会写入 users（等于自助登记）。

### 教师/学生（auth.roles + 服务端覆盖）
- 注册用户 webuid 自动 8088+i（auth.webuids 可显式覆盖）；roles[uid]=="teacher" 记教师。
- INI：教师 listenType=-2 且 userId=自身 webuid；学生 listenType=0（App 端直接进教师/学生 UI）。
- 入会：MeetingServerHandler.on_join 经 auth.resolve_role_for_webuid 按注册表覆盖角色
  （teacher=1 / student=2）；实测自称学生(2)的教师 webuid=8089 被覆盖为 1，自称老师(1)的学生
  webuid=8088 被覆盖为 2。
- RequestPrivilege 应答按角色下发：老师 priv=1、学生 priv=2；成员列表老师在前（Room.ordered_members）。

默认账号：qq/123456（学生）、teacher01/123456（教师）；设置页「密码认证」卡片可改/切 any。

## 13. 公聊转发（ChatPDU -32198 / 提问 -32199，2026-08-16）

### 根因
- 原版服务端 ChatMgr.java:199 注册 setPDUReceiver(CMD_Chat_New) → 只需把收到的 ChatPDU 原样转发。
- 旧版模拟后端把 -32198/-32199 当作 UNKNOWN 丢弃，公聊/私聊/撤回全部互不可见。

### ChatPDU(-32198) 线格式（全部小端，字符串 GBK）
```
cmd(short=-32198) + ReqSourceUserID(int) + ReqTargetUserID(int) + bMessageType(byte)
+ PropMap(byte 条数 + 每条[短串键, 短串值]) + ChatList(byte 条数 + 每条[PropMap + 短串内容])
```
msg_type：1=公聊 2=私聊 3=问师 4=答师 98=撤回 99=删除 0=系统通知；公聊 PropMap 里 did=0/dwd=0。

### 转发规则（handlers.py on_chat）
- 公聊/问师/答师/撤回/删除 → broadcast(room, exclude=sender)；发送者本地已显示，不回显。
- 私聊(type=2) → 只给 session_of_uid(ReqTargetUserID, room)；目标不在房间则丢弃并 warning。
- 解码失败（ValueError）只记 warning，不 crash 连接。
- 提问 -32199（AskQuestionPDU）→ 只 PduLog.recv 记账，不回显不转发。

### 实现位置
- commands.py：CMD_Chat_New=-32198 / CMD_ASK_QUESTION=-32199 / CMD_SendUserMessage=-31486
- pdus.py：_gbk_str/_gbk_map/decode_chat_pdu/build_chat_pdu
- handlers.py：on_chat / on_ask_question，build_handlers 注册两命令
- tests/test_chat.py：8 项（公聊逐字节一致+发送者无回显+解码+撤回+私聊定向+提问不回显）
- tests/test_features.py：同步含聊天广播断言

## 回归更新
```bash
PYTHONPATH=. python tests/test_login_flow.py  # 12
PYTHONPATH=. python tests/test_proto.py       # 18
PYTHONPATH=. python tests/test_features.py    # 25
PYTHONPATH=. python tests/test_settings.py    # 16
PYTHONPATH=. python tests/test_weblogin.py    # 32
PYTHONPATH=. python tests/test_auth.py         # 40
PYTHONPATH=. python tests/test_chat.py         # 8（新增）
# 合计 151 项，2026-08-16 全绿；tests/live_chat_verify.py 连真实 4101 在线验证 4 项
```


## WRF 文件头全字段可配置（wrf_gen.py v2）

- WRFHeaderConfig：覆盖 WrfRecordFileHeader 全部 17 字段（file_tag/dw_size/version/attrib/start_time/end_time/primary_interval/audio_codec/audio_sample_rate/audio_channels/video_codec/window_count/video_bit_rate/video_width/video_height/deleted_header_times/deleted_tail_times）
- attrib 位常量：REC_ATTRIB_* 全套（REC_ATTRIB_DOC_MOBILE_USE=2048 必须、REC_ATTRIB_64BIT_FILE=131072 切 64 位）
- 64 位文件：MPI 164B、FrameIndex 56B/条、元素时间 8B；32 位保持 84B/44B
- build_mpi：10 区段（msg/docimg_index/frame_index/docimg/chat/describ/img/vmg/docimg_index_mobile/docimg_mobile）32/64 位自动
- 覆盖方式：build_wrf(..., header={"version":1200,"attrib":2052,"interval_ms":333}, bit64=True) 或 WRFHeaderConfig.from_dict(...)
- CLI：python backend/wrf_gen.py demo|video|info --set key=value --bit64
- 解析校验：parse_wrf_header 60B 头 round-trip；verify_wrf 支持 32/64 位 + 全部 MPI 区段越界检查
- replay.py 修复：generate() 现在写 replays.json（含 file_url 外网地址）；load_records 每次都先 ensure_generated（数量不匹配自动重生成）
- 回归：tests 8 个文件 164 项全 PASS；真机回放链路（登录→ReplayCourseList→ReplayFileList→下载 FRW 二进制）live 验证通过

命令：cd outputs\sim_vizpower_backend && set PUBLIC_SERVER_IP=192.168.3.3 && python run_server.py
