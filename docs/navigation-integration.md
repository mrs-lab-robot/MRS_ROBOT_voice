# 语音导航接入

更新日期：2026-12-14

语音仓通过 `nav_actions.py` 调用独立导航仓的
`openflex_nav_service`，由后者调用 Nav2 `navigate_to_pose`。语音进程不导入
ROS，也不发布 `/cmd_vel`。

## 链路

```text
用户语音
  → Qwen3-ASR
  → Ollama qwen3:4b-instruct 选择工具
  → nav_actions.py（Unix socket HTTP JSON）
  → openflex_nav_service
  → Nav2 navigate_to_pose
```

导航服务 socket 默认：

```text
~/openflex_all/.runtime/nav-service.sock
```

语音配置：

```toml
[navigation]
enabled = true
socket_path = "../../.runtime/nav-service.sock"
timeout_secs = 5.0
```

## 工具

| 工具 | 作用 | 典型说法 |
| --- | --- | --- |
| `go_to` | 提交地点导航任务 | 去门口、去工作台、去师兄工位 |
| `nav_status` | 查询当前任务、剩余距离 | 到哪了、还有多远、到了吗 |
| `nav_pause` | 暂停当前导航任务并保留目标 | 暂停导航、先停一下 |
| `nav_resume` | 继续已暂停的导航任务 | 继续导航、接着走 |
| `nav_cancel` | 取消当前任务 | 取消导航、别去了、不用去了 |

工具只接受地点名，不接受坐标。地点表由导航服务维护，语音启动时读取，
之后通过 `/status` 和后台刷新更新。

## 地点表为空时的行为

如果语音比导航服务先启动，地点表可能暂时为空。此时：

- 系统提示词会说明“地点表暂未加载”；
- 模型仍被允许调用 `go_to`，由导航服务判断地点；
- 语音后台每 8 秒重试加载地点表，最多约 4 分钟；
- 不会直接回答“没有配置地点表”。

导航服务晚启动时，先启动服务即可；语音无需重启。

## 地点别名与近似名称

导航仓 `places.yaml` 已配置别名：

- 门口：出口、大门、门口那边
- 工作台：操作台、实验台、工作桌
- 起点：出发位置、初始位置、出发点
- 师兄工位：师兄的位置、师兄那里

语音侧会把近似识别结果对齐到地点表，例如“师兄公位”按“师兄工位”处理；
无法确定时保留原文，由导航服务返回“我还没有记住这个地方”。

每个地点还可以配置 `description`，例如“工作台：机械臂调试和操作区”。
语音会把说明加入提示词，用户问“工作台是做什么的”时可以据此回答；到达后
会播报“到工作台了。机械臂调试和操作区。”

## 异常与停止

| 情况 | 语音回复 |
| --- | --- |
| 导航服务未启动 | 导航服务没有启动。 |
| Nav2 未就绪 | 定位或地图还没准备好，现在不能导航。 |
| 地点不存在 | 我还没有记住这个地方。 |
| 已有任务 | 现在已经有导航任务了，先等它完成或者取消。 |
| 导航失败 | 导航没有完成，前面可能被挡住了。 |
| 无任务时取消 | 现在没有正在进行的导航。 |
| 状态连续 5 秒查询不到 | 导航状态暂时查询不到，我先停止跟踪这个任务。 |

会话内说“停止”会先停止播报，再取消当前导航任务；待机时不会误触发。
导航中说出暂停/继续词时，KWS 与 ASR 文本门控都会直通
`/pause`、`/resume`；也支持通过 LLM 调用 `nav_pause`/`nav_resume`。
到达播报由后台状态监听完成，不依赖用户再次询问。

## 导览播报与导航卡片

导航卡片的导览在欢迎词和每站讲解播报结束后才会前往下一站；语音控制的
`speak` 命令会在 `speak_and_wait` 播放完成后才返回结果。语音未启动时按
讲解字数估算停留时间。点击“停止导航”后卡片显示“正在结束导航…”并在
导航栈/服务退出后显示“导航已结束”，不会把旧服务应答显示成“导航启动中”。

## 单实例与控制 socket

`start_voice.sh` 使用 `flock` 单实例锁。第二次启动会直接退出并提示已有实例，
避免第二个实例抢占 `voice-control.sock` 导致 GUI 的待机/暂停按钮失效。

`control_server.py`：

- 启动时如果发现同一路径已有活跃 server，拒绝启动；
- 只清理连不上的残留 socket；
- 停止时按 inode 判断，只删除自己创建的 socket，不会误删新实例的 socket。

## 联调顺序

```bash
# 1. 主仓整机控制
# 2. 导航栈
ros2 launch openflex_rtabmap navigation.launch.py \
  map_id:=map_cli_02 maps_root:=$HOME/openflex_all/openflex_maps
# 3. 导航服务
~/openflex_all/MRS_ROBOT_NAV/scripts/start_nav.sh
~/openflex_all/MRS_ROBOT_NAV/scripts/check_nav.sh
# 4. 语音
~/openflex_all/MRS_ROBOT_voice/start_voice.sh
```

现场按以下顺序验证：

1. “天智，去门口” → 应调用 `go_to`，播报“好，正在去门口。”
2. “天智，到哪了” → 播报剩余距离；
3. 到达后自动播报“到门口了。”
4. 再启动一次 → “天智，去工作台”，导航中再说“天智，取消导航”；
5. 说一个不存在的地点 → “我还没有记住这个地方。”
6. 导航服务未启动时说“去门口” → “导航服务没有启动。”
7. 会话中说“停止” → 停止播报并取消导航。

## 故障排查

- `/places` 没有四个地点：检查导航服务 `places_file` 和 YAML 格式；
- `/status` 一直 `unavailable`：检查 Nav2、定位和 `map → base_link`；
- 语音说“没有地点表”：看日志中“导航地点表已加载”是否出现；
- GUI 待机/暂停按钮灰色：确认 `MRS_ROBOT_voice/.runtime/voice-control.sock`
  存在且只有一个语音进程；
- 重复启动语音：先停止旧实例，单实例锁会拒绝第二次启动。
