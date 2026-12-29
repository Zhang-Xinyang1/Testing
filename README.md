# XMC 测试排产

网页使用 Testing 界面，Excel 导入、校验、排产与诊断使用 `xmc_cp/` 内的 XMC-CP 生产包。运行时读取 `config/xmc-cp/config.json`，默认使用随包的 v3 生产导入校准版模拟工作簿，计划月为 2026-09。该副本独立运行。

## 服务器一键部署

上传整个 Testing 文件夹。Windows 可双击 `一键启动.py`（`.py` 已关联 Python 时）或执行 `py -3 一键启动.py`；macOS 双击 `一键启动.command`；Linux 在终端执行 `python3 一键启动.py`。脚本会先校验后端文件、前端入口与静态资源、Excel 数据和端口，再后台启动服务，并确认 `/api/health`、首页和 `/api/data` 均可用；桌面环境自动打开本机浏览器。启动后访问 `http://服务器IP:8080`。详细说明见 [部署说明](部署说明.md)。Windows 后端使用随包的 Python，macOS 和 Linux 首次安装请按下方说明准备环境。

| 操作 | Windows | Linux / macOS |
|---|---|---|
| 启动 | 双击 `一键启动.py` 或 `py -3 一键启动.py` | macOS 双击 `一键启动.command`；Linux `python3 一键启动.py` |
| 停止 | 双击 `停止服务.py` 或 `py -3 停止服务.py` | `python3 停止服务.py` |
| 重启 | 双击 `重启服务.py` 或 `py -3 重启服务.py` | `python3 重启服务.py` |
| 状态 | `py -3 deploy.py status` | `python3 deploy.py status` |
| 检查 | `py -3 deploy.py check` | `python3 deploy.py check` |
| 日志 | `py -3 deploy.py logs` | `python3 deploy.py logs` |

Windows 与带图形界面的 Linux/macOS 启动成功会自动打开本机浏览器；SSH/无界面服务器只打印访问地址。前端与 API 由同一个 Python 服务同源提供，排产通过 `POST /api/schedule` 在 Python 后端执行，无需 Node.js、npm 或前端构建。更新后端或配置后请执行重启；只更新前端静态资源时刷新页面即可。关闭启动窗口后服务继续运行，但普通后台模式不保证退出登录或重启后恢复。Linux systemd 开机自启为可选操作，Windows 暂未集成开机自启。

macOS 和 Linux 新环境可在 Testing 目录执行以下命令。启动器优先使用项目的 .venv，设置 PYTHON_BIN 可以指定其他解释器。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## 开发启动

```bash
python3 run.py
# 打开 http://127.0.0.1:8080
```

用浏览器打开服务地址。前端通过同源 API 读取当前工作簿、排程和诊断。

## 使用

1. 首页显示 XMC-CP 已通过生产校验的排程。服务对照求解器版本和输入指纹复用结果，输入包括月份、Lot、工艺、设备、针卡、预约和约束。
2. “重新排产”调用完整 CP-SAT，并将同一输入已有的排程作为求解提示。“排产设置”可修改本次网页会话的求解时限，默认 180 秒。
3. “Excel 导入”上传只读副本。核对月份与字段映射后点击“保存并排产”。导入新工作簿时按表内机台和预约读取。缺少 OVEN 行时填写实际台数和每台可用腔数。
4. “MPS 结果”显示月内达成、换线和末批完工。“排产甘特”可筛选机台组或 PPN，点击任务查看工序、换线准备和逐片续做分段。“排产诊断”显示 XMC-CP 校验记录。

FEASIBLE 表示得到可行排程，OPTIMAL 表示已证明最优。UNKNOWN 表示时限内尚未找到解，INFEASIBLE 表示已证实无解。网页的 Excel 入口用于月初待排计划，含在制进度或实际完工事件的滚动排产见 [JSON 排产接口](xmc_cp/JSON排产接口.md)。生产规则见 [XMC-CP 使用说明](xmc_cp/使用说明.txt)。

## 项目资料

- [部署说明](部署说明.md)。
- [品牌素材来源](frontend/assets/brand/README.md)。

## 验证

```bash
python3 deploy.py check
python3 -m unittest discover -s tests -v
```
