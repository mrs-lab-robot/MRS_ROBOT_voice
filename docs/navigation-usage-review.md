> 更新：2026-12-14 起导航已接入语音，当前实现见 [navigation-integration.md](navigation-integration.md)。本文保留为 2026-11-26 的主仓入口评估记录。

# 导航入口与使用评估

核对日期：2026-11-26。仅检查主仓源码，未启动硬件、GUI 或导航，也未验证地图与实机导航效果。

## GUI 现状

主仓控制台的传感器页有“定位”，可选“导航定位”和“建图模式”。`SensorMixin._sensor_localization_command()` 实际运行 `fast_livo` 的 `swerve_lio.launch.py`，根据模式选择 LIO 与兼容桥接参数。

这个入口启动的是定位前端，未启动完整 Nav2、地图服务、全局规划与目标执行。当前所核对 GUI 源码未发现真机完整导航页面、地图选择器或目标点发送入口。GUI 内的侧边“导航栏”与本体导航无关；仿真任务里的导航也不能视为真机导航入口。

源码依据：

- `openflex_gui/workflow_ui.py`：`sensorLocalizationCard`。
- `openflex_gui/sensor_mixin.py`：`_sensor_localization_command()`。

## 已有完整导航链路

主入口为 `swerve_navigation/launch/full_system.launch.py`，包括：

- 底盘描述与 ros2_control。
- Livox 点云和 FAST-LIO 兼容桥接。
- ICP 地图定位与里程计切换。
- Nav2 地图服务、导航节点。
- 点云转扫描、碰撞监控和速度门控。
- RViz 导航界面。

启动需要匹配的两类地图：3D PCD 用于 ICP 定位，2D 栅格地图 YAML 用于 Nav2。初始位姿使用六元素 `[x,y,z,roll,pitch,yaw]`，也可通过 RViz 设置。两类地图应来自一致的建图坐标基准。

现有 `navigation_debug.rviz` 已配置 Navigation 2 面板、初始位姿工具与 Nav2 `GoalTool`，可以复用，无需先自行编写地图界面。

## 建议的调试使用顺序

1. 通过既有建图流程准备 3D 地图，并生成对应 2D 地图；已有地图可直接核对后使用。
2. 使用单独的完整导航入口启动链路。该 launch 已包含底盘、雷达与定位，启动前应停止控制台中重复占用这些资源的进程，避免两个入口重复管理。
3. 在 RViz 查看地图、扫描与定位，设置初始位姿，确认本体在地图中的位置与朝向一致。
4. 使用 RViz 的 Nav2 目标工具选择近处目标；检查规划、执行、到达结果和取消行为，再扩大验证范围。

导入主仓 ROS 环境后，命令形式如下。地图变量需由本机配置提供，初始位姿必须与实际摆放对应；此处仅展示入口，不自动执行：

```bash
ros2 launch swerve_navigation full_system.launch.py \
  pcd_path:="$MRS_NAV_PCD_MAP" \
  map_yaml:="$MRS_NAV_GRID_MAP" \
  initial_pose:="$MRS_NAV_INITIAL_POSE"
```

源码依据：`swerve_navigation/README-CN.md`、`launch/full_system.launch.py`、`rviz/navigation_debug.rviz`。

## 后续 GUI 的建议边界

若后续需要日常使用入口，可在主仓单独增加导航工作流：选择地图、启动／停止、打开 RViz、显示定位与导航状态、取消目标。先沿用 RViz 设置目标点；根据实际使用需要，再增加命名地点和路线。

GUI 负责操作入口与状态显示，Nav2 继续承担导航执行。本轮不修改 GUI，也不将导航接入语音。人体跟随不是设定单个导航目标，仍需独立的人体感知与跟踪能力。
