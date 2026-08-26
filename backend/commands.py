"""PDU 命令号常量（取自原版 CMD_PDU_Value，short LE）。"""
CMD_JoinMeeting = -32255
CMD_Notify_JoinMeeting = -32254
CMD_LeaveMeeting = -32250
CMD_Notify_LeaveMeeting = -32249
CMD_KeepAliveData = -32239
CMD_NOTIFY_KeepAliveData = -32238
CMD_Notify_UserJoin = -32251
CMD_Notify_UserJoinEX = -32224
CMD_Notify_UserJoinExOrder = -32217
CMD_SearchUser = -32221
CMD_Notify_UserStatusInfo = -32219
CMD_Notify_UserStatusInfoEX = -32218
CMD_Notify_UserStatusInfoMass = -32180
CMD_AllowSpeak = -32247
CMD_Notify_AllowSpeak = -32246
CMD_DenySpeak = -32245
CMD_Notify_DenySpeak = -32244
CMD_AllowVideo = -32243
CMD_Notify_AllowVideo = -32242
CMD_DenyVideo = -32241
CMD_Notify_DenyVideo = -32240
CMD_RequestAllStudentsInfoForClass = -32212
CMD_Notify_RequestAllStudentsInfoForClass = -32211
CMD_RequestNaming = -32207
CMD_RequestNamingRes = -32203
CMD_ReplyNaming = -32206
CMD_ReplyNamingRes = -32161
CMD_NotifyNamingInfo = -32205
CMD_RequestEndNaming = -32204
CMD_REQUEST_NAMINGINFO = -32183
CMD_GETSERVERINFOEX2_PDU = -32725
CMD_GETSERVERINFORESEX_PDU = -32731
CMD_SERVER_NOTIFY_PDU = -32663
CMD_SERVER_NOTIFY_CLIENT_PDU = -32737
CMD_ChangeMeetingMode = -32214

CMD_RequestPrivilege = -32230
CMD_Notify_PrivilegeInfoEX = -32228
CMD_Notify_PrivilegeInfo = -32229
CMD_Notify_SyncObjectByCMD = -32210
CMD_Notify_SyncControlByCMD = -32209

# ---- 聊天 / 提问（2026-08-16 补：公聊转发必需）----
CMD_Chat_New = -32198         # ChatPDU：公聊(1)/私聊(2)/问师(3)/答师(4)/撤回(98)/删除(99)
CMD_ASK_QUESTION = -32199     # AskQuestionPDU：提问（暂记账不转发）
CMD_SendUserMessage = -31486  # 遗留 SendUserMessagePDU（部分旧流程仍会发）

# ---- 原版会议通用转发 / NetObj / 桌面共享 ----
CMD_ForwardMessage = -31487   # 外层：broadcast/source/target + 内层 PDU
CMD_DS = -31742               # 桌面共享控制请求
CMD_Notify_DS = -31741        # 服务端允许/停止桌面共享通知
CMD_SendBulkData = -31743     # Bulk channel 1=白板/文档，2=桌面共享
CMD_SERVERDOC_QUERY_STATUS_PDU = -32173
CMD_SERVERDOC_QUERY_STATUS_RES_PDU = -32172
CMD_SERVERDOC_CONVERT_OPERATOR_PDU = -32175
CMD_SERVERDOC_CONVERT_OPERATOR_RES_PDU = -32174
CMD_StatComputeInfo = -32208

# ---- 会议角色/状态（2026-08-16 主讲/助教 + 提问权限）----
CMD_Notify_MeetingPrivilegeInfo = -32227  # 会议级状态：托管 MeetingMode/HostUserID(主讲)/SyncUserID/BigVideo
CMD_UserRoleChange = -32220               # 角色变更（主讲/助教切换）
CMD_USERCOUNTS_NOTIFY_PDU = -32728        # 在线人数通知
CMD_Call_Host = -31475                    # 呼叫主讲
CMD_Call_Presenter = -31474               # 主讲呼叫协助
