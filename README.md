# 租约调度网关

接收执行请求，按任务类型分配带过期时间的租约并核对抗体回执与超时回收。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/routers/handover.py  交班授权核对与队列接收入口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/handover.py          交班授权单（授权范围/在岗归属核对）
│   ├── app/services/routing_approval.py  路由切换批准台账（租约/原批准者/重送规则）
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 接收端点 | `endpoint` | 接收端点 | 端点地址、协议类型、认证方式 |
| 租约分配 | `lease` | 租约 | 租约编号、任务类型、分配时间 |
| 回执核验 | `callback` | 回执 | 回执编号、关联租约、回执状态 |
| 超时回收 | `timeout` | 超时回收 | 租约编号、超时时长、回收时间 |
| 队列管理 | `queue` | 队列 | 队列名称、最大长度、当前积压 |
| 重试策略 | `retry` | 重试策略 | 策略名称、最大次数、退避间隔 |
| 流量控制 | `throttle` | 流量控制 | 控制名称、窗口时长、请求上限 |
| 执行器状态 | `worker` | 执行器 | 执行器编号、运行状态、当前任务 |
| 路由规则 | `routing` | 路由规则 | 规则名称、匹配条件、目标队列 |
| 交班授权单 | `handover` | 交班授权单 | 授权单号、接班人、授权范围、在岗归属 |
| 路由切换批准 | `routing_approval` | 路由切换批准 | 请求编号、任务类型、目标队列、租约状态、原批准者 |
| 审计日志 | `audit` | 审计日志 | 事件时间、事件类型、租约编号 |
| 黑名单 | `blacklist` | 黑名单 | 来源标识、封禁原因、封禁时间 |
| 配额配置 | `quota` | 配额 | 配额名称、周期类型、最大调用 |
| 定时任务 | `schedule` | 定时任务 | 任务名称、cron表达式、上次执行 |
| 依赖检查 | `dependency` | 依赖检查 | 检查名称、前置任务、超时阈值 |
| 优雅停服 | `drain` | 优雅停服 | 停服时间、排空窗口、未完成任务 |
| 告警规则 | `alert` | 告警规则 | 规则名称、监控指标、告警阈值 |
| 检查点 | `checkpoint` | 检查点 | 检查点名称、快照时间、恢复位置 |
| 死信队列 | `deadletter` | 死信 | 死信编号、原始队列、失败原因 |
| 命名空间 | `namespace` | 命名空间 | 空间名称、隔离级别、资源限制 |
| 熔断规则 | `circuit` | 熔断规则 | 规则名称、失败阈值、半开探测 |

## 交班授权

路由规则本身不带交班权限，临时调班后由「交班授权单」界定批准权限：

- **交班授权单（handover）**：记录批准权限的**授权范围**（可批准的任务类型）、**接班人**
  及其**在岗归属**（班组）和生效时段。授权确认（状态进入「生效中」）后才对接收资格生效。
- **路由切换批准（routing_approval，批准台账）**：每次任务请求切换队列的批准记录，
  批准号为 `AP-<id>`，永久保留**原批准者**与**关联批准号**，换班后仍可按原号核到批准人。
- 登记批准时若带交班授权号，必须命中该授权单且授权范围覆盖任务类型、在岗归属匹配，
  否则拒绝；**跨班组提交不在授权范围的切换一律拒绝**。
- 同一请求编号只允许持有一份**有效租约**：迟到的同号重送不再发有效租约；执行端回绝后
  租约失效，接班人可凭同一请求与新授权纠正去向，旧批准无法夺回已受理的请求。
- 队列管理在现有**队列确认**入口核对接收资格：带 `ref`（批准号）和 `receiver`（接班人）
  时先验交班授权单，通过后接收结果回写批准台账并关联原批准号；不带 `ref` 的普通队列确认
  仍走通用骨架。
- 前任已实际交付的请求仍按其批准办理，重送只作失效重放处理。

专用接口：

- `GET /api/handover/approvals/{批准号}`：按原批准号核对批准人与授权链。
- `POST /api/queues/{队列id}/receive`：队列确认入口的交班授权接收，body 为
  `{ "approval_no": "AP-2", "receiver": "接班人" }`。
- 也可直接调用通用动作 `POST /api/queue/{id}/actions`，body 带
  `{ "action": "队列确认", "ref": "AP-2", "receiver": "接班人" }`。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
