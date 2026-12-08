# 测力台换表修复演示（Flask + Unix socket 模拟仪表）

## 背景与故障
测力台更换仪表后，共享入口 socket 已改指新机，但旧版看板进程把**首次建立的
仪表长连接缓存复用**，于是入口虽改指，看板仍通过旧连接读旧机读数。本项目用
两台常驻 Linux 模拟仪表 + 一个 Flask 看板，完整复现该故障，并提供「修复 /
回退」开关与系统调用级（strace）证据。

## 架构
```
浏览器看板 ──HTTP──▶ Flask(web, PID 全程不变)
                      │  AF_UNIX SOCK_STREAM
                      ▼
              entry.sock（符号链接，可原子改指）
                 ┌────────────┴────────────┐
                 ▼                          ▼
          meter-old.sock             meter-new.sock
          仪表 M-OLD (基线120N)       仪表 M-NEW (基线240N)
          最多2路 / 建连后100ms可读    最多2路 / 建连后100ms可读
```

* **两台常驻仪表**：`meters/meter_sim.py`，各监听独立 Unix socket，最多接受
  2 路并发连接（第 3 路回 `ERR FULL`），建连后 100ms 内 `READ` 返回
  `NOT_READY`，满窗口后才供数。
* **共享入口**：`entry.sock` 是指向某台仪表 socket 的符号链接，
  `/api/point` 通过 `symlink + os.replace` 原子改指；已建立的旧连接不受影响。
* **两种读模式**：
  * `legacy`（故障版）：进程内缓存一条长连接永久复用 → 改指后仍读旧机；
  * `fixed`（修复版）：每次读请求新建连接，建连时才解析入口，读完即关。

## 目录
```
app/server.py          Flask 服务：读/改指/修复/回退/挂起/校准/统计
app/meter_client.py    仪表行协议客户端（每请求新连接、NOT_READY 重试）
app/templates/index.html  看板页面（读数旁标仪表号）
meters/meter_sim.py    模拟仪表（两路限制、100ms 就绪窗口、挂起/放行）
scripts/selftest.py    端到端自测（A~I 九阶段断言）
scripts/selftest.sh    Compose 自测入口
scripts/trace_connection.sh  手动 strace 追踪脚本
scripts/local-run.sh   无 Docker 本机联调（up/up-strace/down/selftest）
Dockerfile, docker-compose.yml, requirements.txt
```

## 用 Docker Compose 启动
```bash
docker compose up --build
# 浏览器打开 http://localhost:8080
# 一键自测（容器内已装 strace 并授 SYS_PTRACE）
docker compose run --rm selftest
```
Compose 服务：`meter-old`、`meter-new`、`web`（8080）、`selftest`（test profile）。
`web` 带 `SYS_PTRACE` + `seccomp:unconfined`，可在容器内 strace 看板进程。

## 无 Docker 本机联调
```bash
scripts/local-run.sh up-strace   # strace 包裹启动（受限环境也能拿到追踪日志）
scripts/local-run.sh selftest    # 跑 37 项断言
scripts/local-run.sh logs
scripts/local-run.sh down
```

## HTTP API
| 方法 路径 | 作用 |
| --- | --- |
| `GET /` | 看板页面（力值/零点旁标 M-OLD/M-NEW） |
| `GET /api/state` | 模式、入口指向、legacy 对端、PID、变更留痕 |
| `GET /api/read?kind=FORCE\|ZERO` | 读一次，返回仪表号、值、连接方式、耗时 |
| `POST /api/point` `{target}` | 改入口指向 `M-OLD`/`M-NEW` |
| `POST /api/fix` | 启用修复：丢旧长连接，切每请求新连接 |
| `POST /api/rollback` | 回退：入口指回 M-OLD，恢复 legacy 长连接 |
| `GET /api/meters` | 两机建连/在读/被拒/读数/挂起统计 |
| `POST /api/hold` `{token}` | 挂起一笔读数，连接保持打开占一路 |
| `POST /api/hold/release` `{token}` | 放行，原仪表答复 |
| `GET /api/hold/<token>` | 挂起状态 |
| `POST /api/calibrate` | 2 秒内并发连当前机两路，取力值+零点，报等待时间 |
| `GET /healthz` | 健康检查 |

## 行协议（Unix socket，换行分隔）
`INFO` / `READ FORCE` / `READ ZERO` / `STAT` / `HOLD <token>` / `PING`；
应答形如 `OK METER=M-NEW KIND=FORCE VALUE=240.013`，窗口内回
`NOT_READY WAIT_MS=..`，满两路回 `ERR FULL CHANNELS=2`。

详见 [docs/SELFTEST.md](docs/SELFTEST.md) 的实测结果与待补项。
