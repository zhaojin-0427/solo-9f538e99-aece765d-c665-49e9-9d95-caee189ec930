# 断连回收开关：两笔挂起 / 一路全断 / 一路半关 的修复与实测

> 配套脚本：`scripts/reclaim_demo.py`（仅标准库）、`scripts/reclaim_demo.sh`、
> `scripts/local-run.sh reclaim`；Compose 服务 `reclaim-demo`（profile `demo`）。
> 原始实测报告：[`reclaim-report.json`](reclaim-report.json)（最终规范轮）、
> [`selftest-summary.json`](selftest-summary.json)（A–J 全量自测）。

## 1. 题目场景与根因

看板点读报 **`ERR FULL CHANNELS=2`**：被测仪表每台最多 2 路连接，而早先
「可挂一笔读数」的陪测程序早已退出。用项目自带的行协议看仪表侧实现，泄漏
根因在 `meters/meter_sim.py` 的挂起等待：

```python
# 旧实现（回收关闭时仍保留为对照基线）
while time.monotonic() < deadline:
    if os.path.exists(release_file):      # 只轮询控制目录里的放行文件
        self._send(f, "OK ... HELD_RELEASED=1")
        return
    time.sleep(0.02)                       # 每 20ms 醒一次
```

挂起线程**只轮询放行文件、完全不看 socket**。陪测程序退出后其 socket 已
`close()`（内核发 FIN，仪表读侧早已 EOF），但挂起线程对此一无所知，信号量
通道位要一直占满到 `HOLD_MAX_SECONDS=120s` 保护超时才释放。两笔这样的死挂起
正好占满两路，看板新点读在 accept 阶段被回 `ERR FULL` → HTTP 503。

题目要求的两笔会话是两种不同的「离场」，修复必须区别对待：

| 笔 | 脚本动作 | 仪表 socket 侧观测（本机 AF_UNIX 实测） | 处置 |
| --- | --- | --- | --- |
| 第一笔 A | 发 `HOLD` 后 **完全断开** `close()`（模拟陪测退出） | `poll` 置 `POLLHUP`（实测 `revents=0x11/0x15`），写方向 `EPIPE` | **判死，立即回收通道** |
| 第二笔 B | 发 `HOLD` 后只 `shutdown(SHUT_WR)` 关写端，读端保留等答复 | `poll` 仅 `POLLIN|POLLOUT`（`0x5`），**无 HUP**，写仍成功（探针字节对端能收到） | **视为半开正常等待，保留**，放行后照常答复 |

> 关键判别不能用「`recv` 返回 EOF」：客户端 `close()` 与 `shutdown(SHUT_WR)`
> 在仪表读侧都会表现为 EOF。真正稳定的区别是 **`POLLHUP`（对端整体消失）**
> 与写方向是否 `EPIPE`；半关闭时连接的仪表→客户端方向仍然通。

## 2. 做成的行为（对照需求逐条）

1. **看板新增「挂起通道回收开关」**：页面读数卡片内有开关（checkbox+滑块）、
   头部状态徽标（`回收：开/关`）、统计表格新增「仪表 PID / 回收 / 回收死路」
   三列；后端 `POST /api/reclaim {"enabled": bool}` 把开关持久化进
   `state.json` 并写入变更留痕，再经行协议新命令 `RECLAIM ON|OFF` 逐台下发
   两台仪表（`MeterClient.set_reclaim`）。
2. **切换不重启任何进程，PID 不变**：开关只改 web 状态与仪表进程内的
   `threading.Event`。实测切换前后 `web PID=850`、`M-OLD PID=844`、
   `M-NEW PID=617` 全部不变（脚本内 `PID-1/PID-2` 断言、curl 前后比对均通过）。
   看板重启时若 `state.json` 中开关为开，后台线程会等仪表就绪后补发一次。
3. **本地脚本在同一台表挂两笔**：`scripts/reclaim_demo.py` 直接连
   `meter-old.sock`（`--meter M-NEW` 可换新机），沿用 `HOLD <token>` 行协议；
   A 全断、B 半关写端并由后台线程读答复。
4. **回收开启 + A 断开后 500ms 内新点读取到本台读数**：脚本在 `A.close()`
   后立即经看板 `GET /api/read?kind=FORCE`（与「读一次力值」按钮同端点）
   轮询，时限 500ms。多轮实测**首次尝试即成功，耗时 107–108ms**（含仪表
   建连后 100ms 就绪窗口与一次 `NOT_READY` 退避），读数仪表号为目标表。
   仪表侧日志留证：
   `[M-OLD] HOLD token=demo-...-A 对端完全断开（poll revents=0x11），立即回收一路通道`，
   `STAT.reclaimed_total` 由 0 变 1。
   另在 accept 路径加了 150ms 槽位交接等待（回收开启时），消除「回收线程
   释放槽位前的几毫秒内新连接吃到 `ERR FULL`」的竞态；脚本自身也在 500ms
   内对瞬时 `FULL` 重试。
5. **第二笔继续挂起，看板放行后仍收到原表力值**：放行走看板
   `POST /api/hold/release {"token": <B token>}`（与页面「放行挂起读数」
   按钮同一端点；外部脚本 token 返回 `"external": true`，看板仍写共享控制
   目录的 `release-<token>` 标志）。仪表回收等待用 **inotify 监视控制目录 +
   `poll([conn, inotify_fd])`**，放行文件一出现立即唤醒，B 的读线程收到
   `OK METER=M-OLD KIND=FORCE VALUE=120.024 HELD_RELEASED=1`（M-NEW 轮为
   `METER=M-NEW ... VALUE=240.021`），确属**原表**力值。
6. **5 秒线程自愿上下文切换对照，开启后 ≤ 关闭时一半**：脚本分别在回收
   OFF/ON 下各建两笔等待会话，窗口恰好 5s，读取
   `/proc/<仪表PID>/task/<tid>/status` 的 `voluntary_ctxt_switches`，
   对**所有线程**求增量之和并逐线程记录。实测比值 **0.029–0.048**，远优于
   `≤0.5` 的硬性要求（见下表）。
7. **Docker Compose 路径**：`docker-compose.yml` 新增 `reclaim-demo`
   服务（`profiles: ["demo"]`），挂载 `force-sockets` 卷、以
   `pid: "service:meter-old"` 共享旧表 PID 命名空间（容器内即可读仪表各线程
   `/proc` 计数），命令即本脚本的 Compose 版参数。原 `selftest` 服务新增
   阶段 J 覆盖同一功能。
8. **回归不破坏既有演示**：原 A–I 九阶段自测在最终代码上全量通过
   （41 项中 40 PASS、1 SKIP——本沙箱无 `strace`，阶段 C 跳过；0 失败）。

## 3. 实测结果（本机沙箱，真实进程与 /proc 计数）

环境：Linux 7.0 容器内，Python 3.11.2（系统解释器 + 用户站点 Flask 3.1.3），
无 Docker 守护进程；用 `scripts/local-run.sh up` 起两台仪表 + Flask 看板，
socket 目录 `/tmp/force-rt/sockets`。下列数字均由脚本直接读
`/proc/<meter_pid>/task/*/status` 得到，报告原文见 `reclaim-report.json`。

### 3.1 5 秒自愿上下文切换增量之和（题目验收指标）

| 轮次 | 回收 OFF Σ（各线程增量） | 回收 ON Σ（各线程增量） | ON/OFF | 判定(≤0.5) |
| --- | --- | --- | --- | --- |
| 最终规范轮（web=850 / M-OLD=844） | **666**（主线程 844:+10；挂起线程 1013:+324、1015:+332） | **23**（844:+10；1022:+7、1024:+6） | **0.035** | PASS |
| 包装器复跑（web=622 / M-OLD=616） | **678**（+10 / +324 / +344） | **20**（+10 / +5 / +5） | **0.029** | PASS |
| 修复 inotify 后首跑 | **544**（+10 / +267 / +267） | **21**（+10 / +5 / +6） | **0.039** | PASS |

方法学校准：独立程序起 2 个纯 `time.sleep(0.02)` 线程跑 5s，每线程
`voluntary_ctxt_switches` 增量恰为 **249**（49.8 次/s），证明旧路径每 20ms
一次阻塞睡眠约产生 1 次自愿切换、两笔挂起仅挂起线程就贡献 ≈500/5s；开启
回收后挂起线程阻塞在 `poll(1000ms 兜底超时)` 上，5s 仅 5–7 次。OFF 轮
挂起线程实测 267–344（略高于纯睡眠校准值，含共享沙箱里 GIL/条件变量唤醒的
调度噪声），但**同一轮 OFF/ON 配对求和**的比值稳定在 0.05 以内。

### 3.2 断连功能时序（每轮均为首次点读成功）

| 场景 | A 断开→新点读成功 | 点读仪表/力值 | B 放行应答 | PID 稳定 |
| --- | --- | --- | --- | --- |
| 最终规范轮 M-OLD | **107.5ms**（1 次尝试，限 500ms） | M-OLD 120.014 N | `METER=M-OLD VALUE=120.024 HELD_RELEASED=1` | web 850→850，M-OLD 844 |
| 包装器复跑 M-OLD | 108.3ms | M-OLD 120.042 N | M-OLD 120.052 N | web 622，M-OLD 616 |
| 首跑 M-OLD | 108.2ms | M-OLD 120.053 N | M-OLD 120.063 N | web 622，M-OLD 616 |
| `--meter M-NEW` | 108.3ms | M-NEW 240.011 N | `METER=M-NEW VALUE=240.021 HELD_RELEASED=1` | M-NEW 617 |
| 全量自测阶段 J（全新栈） | **107.3ms** | M-OLD 120.024 N | M-OLD 120.034 N | web 850，M-OLD 844；`reclaimed_total 0→1` |

点读耗时 ~107ms 的构成：Unix socket 建连 + 仪表「建连后 100ms 就绪窗口」
（首条 `READ` 回 `NOT_READY WAIT_MS≈100`，客户端按提示退避一次）+ HTTP。
回收判死本身在 `POLLHUP` 事件唤醒后毫秒级完成，不占 500ms 预算。

### 3.3 回归与静态核对

* `scripts/selftest.py` 扩展阶段 J 后全量：**41 项结果，40 PASS / 1 SKIP /
  0 FAIL**（SKIP 为阶段 C strace attach——本镜像外沙箱无 strace；Docker
  镜像内已装 strace 且 web/selftest 授 `SYS_PTRACE`）。原有 A–I 行为
  （错读复现、strace 证据、挂起/修复连读 20 次、回退、PID 不变、校准、
  两路限制）全部保持通过。
* `python3 -m py_compile` 全部 Python 文件通过；`bash -n` 全部 shell 脚本
  通过；看板内联 JS 抽出后 `node --check` 通过。
* `docker compose` v2.32.4 二进制对 `docker-compose.yml` 执行
  `config --quiet` 与 `--profile demo config` 均通过，
  `reclaim-demo.pid = service:meter-old`、profile/command/volume/depends_on
  解析正确。

### 3.4 过程中抓到并修掉的一个真 bug

第一版回收等待用阻塞式 inotify fd，`_drain_inotify()` 排空事件后再次
`os.read()` 会在无新事件时**永久阻塞**，导致 ON 轮对照后的清理收不到放行
应答、两个回收线程卡在 `wait_woken` 并继续占满两路（功能演示的开关下发因此
吃到 `ERR FULL`）。端到端脚本立即暴露了该问题；改为
`inotify_init1(IN_CLOEXEC | IN_NONBLOCK)` 并在 drain 中捕获
`BlockingIOError(EAGAIN)` 后，连续多轮全部通过、演示后仪表仅剩主线程。
这也是要求「跑一遍断连演示」的价值所在。

## 4. 怎么复现

### 4.1 Docker Compose（题目指定路径）

```bash
cd force-platform
docker compose up --build -d                 # meter-old / meter-new / web(:8080)
# 浏览器打开 http://localhost:8080：
#   1) 打开「挂起通道回收开关」（头部徽标变“回收：开”，统计表出现 ON/回收死路）
#   2) 用「读一次力值」做点读；用挂起卡片的 token +「放行挂起读数」放行
# 跑两笔断连演示 + 5s 对照（一次性容器，共享 meter-old PID 命名空间）：
docker compose --profile demo run --rm reclaim-demo
# 原有全量自测（含新增阶段 J，容器内有 strace）：
docker compose run --rm selftest
```

`reclaim-demo` 容器内脚本以 `BASE_URL=http://web:8080`、
`SOCKET_DIR=/var/run/force`、`--proc-root /proc` 运行；报告写到共享卷
`/var/run/force/reclaim-report.json`（可 `docker compose exec web cat ...`
查看）。想在看板页面手动走 A/B 两笔，可在任一挂载同一 `force-sockets` 卷的
容器里运行 `python3 scripts/reclaim_demo.py --mode demo`（脚本本身也会经
看板 API 完成切换/点读/放行）。

### 4.2 无 Docker 本机联调（本报告实测路径）

```bash
python3 -m pip install --user flask==3.1.3   # 或按 requirements 建 venv
scripts/local-run.sh up                      # 两台仪表 + 看板，:8080
scripts/local-run.sh reclaim all             # 等价 scripts/reclaim_demo.sh all
#   也可：scripts/reclaim_demo.py --meter M-NEW --mode demo
scripts/local-run.sh selftest                # A–J 41 项
scripts/local-run.sh down
```

脚本退出码：全部断言通过为 0，否则为 1；`--report` 输出逐线程计数与全部
时序。单用对照可 `--mode bench`（两轮 5s）或 `--mode demo`（仅断连功能）。

## 5. 改动清单

| 文件 | 改动 |
| --- | --- |
| `meters/meter_sim.py` | 新增 `RECLAIM ON/OFF` 命令与内存开关；挂起等待分双路径：OFF 保留 20ms 文件轮询（对照基线），ON 走 inotify+poll 事件等待、`POLLHUP/POLLERR` 死路回收、150ms 槽位交接等待；STAT/INFO 增加 `pid/reclaim_enabled/reclaimed_total`；inotify 不可用回退 100ms 轮询 |
| `app/server.py` | `state.json` 增加 `reclaim`；`POST /api/reclaim`（持久化+留痕+逐台下发+逐台结果）；`/api/state` 返回 `reclaim`；启动后补发开关；`/api/hold/release` 对外部 token 返回 `external:true` 仍写放行标志 |
| `app/meter_client.py` | 新增 `MeterClient.set_reclaim()`（`RECLAIM` 行协议） |
| `app/templates/index.html` | 回收开关滑块 + 状态徽标 + 说明卡 + 命令面板；统计表加 PID/回收/回收死路列；JS 增 `toggleReclaim/copyReclaimCmd` 并渲染新字段 |
| `scripts/reclaim_demo.py` | **新增**：两笔 A/B 会话、5s 逐线程自愿切换对照、500ms 点读断言、看板放行 B 核对原表力值、PID 稳定性、JSON 报告；纯标准库 |
| `scripts/reclaim_demo.sh` | **新增**：演示入口包装（环境变量 `BASE_URL/SOCKET_DIR/METER/WINDOW/REPORT/PY`） |
| `scripts/selftest.py` | 新增阶段 J（7 项断言）覆盖开关下发、500ms 恢复、半开 B 原表答复、回收计数与 PID 不变 |
| `scripts/local-run.sh` | `PY` 可覆盖/回退系统 python3；新增 `reclaim` 子命令 |
| `docker-compose.yml` | 新增 `reclaim-demo` profile 服务（共享 `meter-old` PID 命名空间） |
| `docs/RECLAIM.md`、`docs/reclaim-report.json`、`docs/selftest-summary.json` | 本报告与实测证据 |
| `README.md`、`docs/SELFTEST.md` | 功能/API/命令与新阶段索引更新 |

## 6. 待补项 / 已知边界

1. **本沙箱无 Docker 守护进程**（无 `docker` CLI/daemon、非 root），Compose
   栈未在本机真正 `up` 运行；已用 Compose v2.32.4 二进制做 `config` 校验，
   并以 `scripts/local-run.sh` 跑**完全相同的 server/meter/脚本代码与 HTTP
   端点**取得全部实测数字。有 Docker 的环境按 §4.1 可直接复现；Compose 内
   `/proc` 计数依赖 `pid: service:meter-old`（已通过配置解析校验，未实跑）。
2. 未做浏览器真实点击的 E2E（环境无浏览器驱动）；页面经 JS 语法检查与元素
   核对，所有交互由后端 API 自测/演示脚本等价覆盖（按钮与脚本同一端点）。
3. 上下文切换绝对值随宿主机调度负载波动（OFF 三轮 544/609/666/678），验收
   采用**同轮 OFF/ON 配对比值**，三轮比值 0.029–0.048，裕量约 10 倍；
   脚本内置 `on <= 0.5*off` 硬断言，换机重跑会自行判定。
4. 回收开关为**两台表全局**下发，未提供按表独立开关（题目只要求一个开关）。
5. inotify 依赖 Linux 文件系统事件支持（Docker 命名卷/ext4/xfs/tmpfs 均
   支持）；若 `inotify_init/add_watch` 失败自动回退 100ms `poll` 轮询，
   该模式下理论比值仍约 0.2 量级，满足一半阈值。
6. 沿用项目既有生产化边界：Flask 内置服务器、socket `0666`、仅内网演示；
   上生产应换 gunicorn 并收紧 socket 目录权限/鉴权。挂起 120s 保护上限不变。
7. 按惯例未执行 git commit；全部改动位于工作树 `force-platform/` 内，
   供交付核对与提交。
