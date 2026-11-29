---
name: feibi-hat-switch
description: 控制已安装的 Windows 菲比 / 菲八 F8 切换服务，执行戴帽、摘帽、切换或查询状态。
---

使用环境变量 `FEIBI_PET_SWITCH_HOME` 定位安装目录。未配置时询问安装目录，勿猜测用户路径或扫描其全部文件。

版本化安装目录有 `current.json`，通过 `.venv/Scripts/python.exe launcher.py control status` 查询；用同样入口把status替换为take-off、put-on、toggle或quit。普通源码安装目录通过 `.venv/Scripts/python.exe app/bridge_control.py` 控制。将路径作为单独参数传递。不要直接启动 player.py，CG 不是常驻宠物。

动作前先查状态。运行中且 `connection_state=ready` 时发送请求。缺少辅助连接时，在 Codex 主窗口按一次当前快捷键，等待本次连接和换装结果。连接失败时查看 `runtime/bridge-status.json` 的 `error` 和 `runtime/native-bridge.log`。确实未运行且用户要求开启或切换时，可运行启动脚本，通过当前用户计划任务 FeibiFeibaPetSwitch 启动服务。

回执 `result=completed` 才代表完成。`cancelled` 表示未执行；`in_progress` 表示已开始，按 command_id 查询运行数据目录中的bridge-acks，不要重发 toggle。

报告切换完成前确认 `phase=idle`、`native_switch_confirmed=true`、`native_visible=true`、`cg_visible=false`、目标form及selected_id与本地映射一致。快捷键就绪还需 `hotkey_registered=true`，当前生效按键由hotkey字段读回，不假定一直是F8。版本化安装的运行数据在根目录runtime；普通安装在app/runtime。映射不存在时使用当前版本app/pet-roles.json默认值。

程序只手动更新。检查版本时，将安装根目录 `current.json` 的 `version` 与 GitHub 最新正式发行版比较。用户要求升级时，从发行页下载 Windows ZIP，解压后运行新版目录中的「更新程序.cmd」。控制室的「更新与诊断」→「打开下载页」可进入发行页。升级复用已有两只宠物、角色绑定和配置。完成后核对 `current.json` 和运行状态中的版本。[最新正式发行版](https://github.com/kekekecola/feibi-feiba-pet-switch/releases/latest)

失效时读取状态中的 error 和本地日志。不要调用云端选宠冒充本机切换，不改客户端程序，不把原生 MSAA 失败替换为可能抢焦点的 UIA 选择包装或指针点击。首次准备辅助窗口可能短暂激活客户端；日常切换走后台。
