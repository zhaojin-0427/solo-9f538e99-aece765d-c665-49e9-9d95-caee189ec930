# 自测报告：错读复现 / 换机修复 / 回退

测试环境：本机无 Docker（沙箱），用 `scripts/local-run.sh up-strace` 启动
两台模拟仪表 + Flask 看板，web 进程由 strace 包裹以获得系统调用日志。
Docker Compose 路径已配置同等环境（`SYS_PTRACE` + 预装 strace）。

## 做成的功能

1. **两台常驻 Linux 模拟仪表**（`M-OLD` 基线 120N、`M-NEW` 基线 240N），
   各自 Unix socket，**每台最多 2 路**，第 3 路回 `ERR FULL`；
   **建连后 100ms 内不可读**（回 `NOT_READY`，客户端退避重试）。
2. **共享可改指向入口** `entry.sock`：符号链接 + 原子换链，
   `/api/point` 一键在新旧机间切换；已建立连接不受换链影响。
3. **Flask 看板网页**：力值/零点读数旁直接标仪表号（M-OLD 橙、M-NEW 绿），
   提供改指向、启用修复、回退、校准、挂起/放行按钮与自动连读、连接统计。
4. **故障模式 legacy**：进程缓存一条长连接复用，复现「入口改指后仍读旧机」。
5. **修复模式 fixed**：每请求新建连接、建连时才解析入口、读完即关；
   修复后新请求只读新机。
6. **一键回退**：入口指回旧机并恢复 legacy 长连接，回落后只读旧机。
7. **strace 证据链**：抓到经 `entry.sock` 的 connect 与同一 fd 上持续
   `recvfrom` 回 `M-OLD` 数据，坐实旧连接仍在供数。
8. **挂起/放行**：挂起一笔旧机读数并长期占用一路；放行后仍由原仪表答复。
9. **校准端**：停读后 2 秒内并发连当前机两路，分别取力值与零点并报告等待时间。
10. 全程**服务 PID 不变**、持续读数零失败、状态持久化到 `state.json`。

## 实测结果（最近一轮 37/37 通过，0 跳过 0 失败；连续三轮稳定）

| 阶段 | 验证点 | 结果 |
| --- | --- | --- |
| A/B | legacy 初始读旧机；入口改指 M-NEW 后仍读 M-OLD（120N 基线）、走缓存长连接 | PASS ×6 |
| C | strace 抓到 entry.sock connect（仅 1 条 inode）+ 同 fd 持续 recvfrom 回 `METER=M-OLD` | PASS ×4 |
| D | 挂起读数建立并 pending，占用一路 | PASS ×2 |
| E | 修复后连读 20 次全部 M-NEW、均 per-request；新机业务建连 20、旧机零业务新增；放行后挂起读数仍由 M-OLD 答复（120N） | PASS ×9 |
| F | 回退后模式 legacy + 入口 M-OLD，读数均 M-OLD 且复用同一长连接 | PASS ×3 |
| G | 全程 PID 不变；持续 10 次读数零失败 | PASS ×2 |
| H | 停读后业务连接归零；校准 2 路并发取 FORCE+ZERO 均 M-NEW，新增 2 路；读完即关 | PASS ×7 |
| I | 占满两路后第 3 路 `ERR FULL`；统计接口满员时优雅降级；释放后计数正确回落 | PASS ×4 |

### 关键实测数值
* **连读 20 次**：新机业务建连 **20**，总耗时 **≈2.34s**，平均 **≈117ms/次**
  （含每连接 100ms 就绪窗口，串行）。
* **校准双路**：两路并发建连，就绪窗口等待 **≈99ms**，总耗时 **≈105ms**
  （限值 2000ms），分别取得 FORCE 与 ZERO，对端均为 M-NEW。
* **PID**：自测全程 `pid` 恒定；无重启。
* **挂起读数**：放行后应答 `METER=M-OLD ... VALUE≈120.03`，确认在途请求
  仍由原仪表答复，不受入口改指与模式切换影响。

### strace 证据样例（故障阶段）
```
connect(4<UNIX-STREAM:[43671121]>, {sa_family=AF_UNIX,
        sun_path="/tmp/force-rt/sockets/entry.sock"}, 35) = 0     # 仅一条入口长连接
recvfrom(4<UNIX-STREAM:[43671121->43671820]>,
        "OK METER=M-OLD KIND=FORCE VALUE=120.022\n", ...)         # 改指后同一旧 fd 回旧机数据
```
改指 M-NEW 后该阶段无新增 connect，读数仍从 inode `43671121` 的旧 fd 回来。

## 待补项 / 已知边界

1. **本机沙箱无法 attach strace**：`kernel.yama.ptrace_scope=1` 且无
   `CAP_SYS_PTRACE`，不能 attach 非子进程。已用「strace 包裹启动 web」
   （trace 自己的子进程，scope=1 允许）拿到等价日志；Docker 下 `web`
   服务已授 `SYS_PTRACE`，`docker compose run selftest` 可直接 attach。
   该 Compose 路径因当前环境无 Docker 守护进程，**未在本机实跑**，仅做了
   配置与语法核对。
2. **生产化**：当前用 Flask 内置开发服务器（threaded），上生产应换
   gunicorn/uwsgi；Unix socket 目录应限制权限并加 TLS/鉴权（现仅用于内网演示）。
3. **legacy 长连接故障转移**：仪表重启导致旧连接断开时会自动重建一次，
   但真实历史系统未必有此逻辑；这里为演示健壮性而保留。
4. **统计探针自身占连接**：`/api/meters` 取计数需各开一条短连接，自测断言
   已扣除该探针连接（每机 1 路）；满两路时探针连不上，接口降级返回 FULL。
5. 挂起保护上限 120s，超时回 `ERR HOLD_TIMEOUT`，避免异常 token 永久占路。
6. 未做前端自动化（E2E 浏览器）测试，看板交互由后端 API 自测覆盖。

---

## 2026-12-08 追加：断连回收开关 + 阶段 J

新增「挂起通道回收」特性与专项报告 [RECLAIM.md](RECLAIM.md)、
`scripts/reclaim_demo.py`（两笔 A 全断 / B 半关 + 5s 线程自愿切换对照）。
`scripts/selftest.py` 在 A~I 之后新增**阶段 J（7 项断言）**，在全新本机栈
（web PID=850、M-OLD PID=844，无 strace 故阶段 C 仍 SKIP）上全量结果为
**41 项：40 PASS / 1 SKIP / 0 FAIL**（证据 `selftest-summary.json`）：

| 检查 | 实测 |
| --- | --- |
| J0 开关经 `/api/reclaim` 下发两台仪表均 OK | M-NEW/M-OLD `ok=true` |
| J1 `state.reclaim=true` 且看板 PID 不变 | pid=850 |
| J2 A 完全断开后 500ms 内新点读从 M-OLD 取到 | **107.3ms**，首次尝试成功 |
| J3 点读为旧机基线 | VALUE=120.024 |
| J4 半关写端的 B 经看板放行后仍收原表力值 | `OK METER=M-OLD VALUE=120.034 HELD_RELEASED=1` |
| J5 死路回收计数累加 | `reclaimed_total 0 → 1` |
| J6 演示后业务通道回落且仪表 PID 不变 | active=1（探针自身），pid=844 |

专项 5s 对照（`reclaim_demo.py`，读 `/proc/<pid>/task/*/status` 汇总）：
回收关闭 Σ 自愿切换增量 **666**（主线程 +10、两挂起线程 +324/+332），
开启 **23**（+10/+7/+6），比值 **0.035 ≤ 0.5**；三轮复跑比值
0.029–0.048。Compose 新增 `reclaim-demo` profile 服务（`pid:
service:meter-old`），`docker compose config` 经 Compose v2.32.4 校验通过；
本沙箱无 Docker 守护进程，容器实跑仍待有 Docker 的环境补做（本机同代码
路径已实测）。
