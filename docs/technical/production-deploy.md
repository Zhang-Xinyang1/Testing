# 武汉新芯排程现场上机

## 启动

解压 ZIP 后进入 `Testing` 文件夹。在 Windows 执行 `py -3 一键启动.py`，在 Linux 或 macOS 执行 `python3 一键启动.py`。默认地址为 `http://127.0.0.1:8080`。首次启动显示「待导入」，选择本机 `.xlsx` 和计划月份后点击「保存并排产」。

运行需要 Python 3.9 或以上版本和支持 JavaScript 的现代浏览器。排产、Excel 读取和诊断使用 Python 标准库，无需安装 pip 包、Node.js 或 Docker，也无需联网下载资源。Windows 的后台进程管理使用系统 PowerShell 和 CIM。后台启动条件受限时可用 `py -3 run.py` 直接前台运行，Linux/macOS 对应 `python3 run.py`。上机电脑尚无 Python 时，请用现场批准的离线安装介质安装。

需要停止或重启时，执行相应的 `停止服务.py` 或 `重启服务.py`。直接前台运行时用 Ctrl+C 停止。

## 导入

- 基础表包含 MPS、EQP、针卡和工序工时。表名和列名可在首次导入页调整。系统识别「生产Lot」「Lot明细」「Lot」和「Lots」。实际批号可以与 PPN 无关，使用单独的 PPN 列关联流程，使用 Release Time 表示各批放行时刻。
- 在 EQP 中提供实际 OVEN 机台。无 OVEN 表项时在导入页填实际 BAKE 台数和每台腔体数。计划月份由现场选择，跨月工序和诊断依据该窗口计算。
- 网页和 `POST /api/schedule` 统一采用种子 73129、上限 16 的现场遗传排产。选定方案后，系统试移同配方同针卡的 CP 连续批次，保留每个 PPN 的月内出片和资源约束。完整候选、最终诊断回放及局部工序图评估分别记录。
- 月初已开工的 CP 在制按实际结束时间和剩余 Recipe、针卡状态衔接后续排程。BAKE 在制保留工作簿指定的腔体和占用时段。有关联不全的在制记录或不完整的 Lot 路线时，成组重排保留解码结果并报告原因。有后续实际 CP 占用的机台保留原派工，其余机台可继续优化。

## 数据位置

工作簿上传副本写入 `config/uploads/`，保存后的配置为 `config/config.json`，运行诊断在 `config/runs/`。日志位于 `.runtime/server.log`。Excel 原文件供只读导入。浏览器和服务之间使用同源接口，现场服务默认只监听本机回环地址。

升级前备份现场 `config/`。保留已有的 `config/config.json`、上传副本及诊断，使用新的上机文件更新程序。上机 ZIP 使用 `config/production-defaults.json` 提供空配置启动。该模板与现场保存的配置是不同文件。
