# docker/patroni

库自动选主的镜像与配置:`Dockerfile`(一次性发布管理程序，数据库直接用锁定摘要的原版镜像)、`Dockerfile.haproxy`(库入口 / 盯守 / 证书落地)、`service/`(平台标准部署用的 compose,清单见仓库根 `.deploy.patroni.yaml`)、`tls/gen-certs.sh`(私有 CA 与节点证书)、`guard.py`(两机房同时坏接管后的盯守)、`clients/` + `Dockerfile.clients`(演练用持续写入客户端)。
部署顺序见 [发布与停库](service/README.md#发布与停库)。切换前先检查主库并发布，成功后才换容器。单独启动编排不会发布。

方案与演练结果见 one 仓 `docs/outage-resilience-progress.md`。应急操作走 one 的应急系统能力 `supabase.patroni_*`。

## 入口与跟随

每台入口用一份固定配置。写口只有一个位置。读口首选本机，其余七个位置共同分摊备用流量。读口每成员上限 270 条，合计 800 条，写口上限 4000 条。超过七名远端成员时保留已有位置，新成员按名称顺序填空位，写口不受此限制。

投票组 → 跟随程序 → 入口。跟随程序由入口主进程启动。每秒用节点证书向投票组发一次多数读，同一次取出主库与成员。第一次连接从部署名单起步，之后每 30 秒向投票组取一次最新名单。读失败就换下一台。没有多数、主库登记消失或主库自身登记不全时保留上一次的地址与连接。其他成员登记不全或地址无效时只跳过该成员。

主库人选只认登记的持锁者。换人时立即停用旧写口，关闭它的会话。拿锁早于提升完成，因此等同一份登记里持锁者的角色变为主库才开放写口。写口不探测成员。写口每次建连最多等 900 毫秒，赶在内核向旧地址重发首个建连包前重新选址。最多尝试 15 次，每次只取当时可用的地址。建连期间客户侧超时为 14 秒，已接通的连接仍允许空闲一小时。写口没有地址时，健康口返回 503，有地址后返回 200。

本机成员直连固定网络上的库容器地址和内部端口，避免端口转发程序在库停掉时仍接受连接。其他成员用登记的机器地址。读口先连数据库端口并正常关闭，再带证书请求同一成员的 `/read-only?lag=<ENTRY_READ_LAG_BYTES>`，得到 200 才算一次成功。连续两次成功才接流，连续四次失败才断开该位置的读连接。本机恢复后已有备用连接保留。跟随程序启动时通过管理套接字向 HAProxy 查询 `pg_read` 的位置名单。位置只在 `haproxy.cfg` 定义，`ports.map` 初始为空，跟随程序在内存中填入各位置的检查端口。

成员改变时只更新受影响的位置。每次地址或投票机名单变化，跟随程序在本机卷内原子替换 `/var/lib/entry/state.json`。重启时先恢复同一集群、同一本机成员的快照。文件中的 `slots` 按位置名索引，每项依次为成员名、地址、库端口，读口另有检查端口。未分配位置没有记录。写口统计中的 `no check` 表示已启用且不做检查，平台换算时应按原格式显示为 `UP`。

## 本地提交检查

在子仓根运行 `scripts/install-hooks.sh`，只安装本仓提交前钩子，不动父仓或分支保护钩子；重复运行安全。若检测到自定义 `core.hooksPath`，为避免覆盖共享目录而拒绝安装。在 one 中保留共享钩子的前端、分支及部署配置检查，独立克隆直接执行后端门禁。父仓重新安装共享钩子后，仍会经约定入口调用 `scripts/oosp-lint.sh --staged`。

检查依赖 Python 3.9+、ShellCheck 和支持 `!override` 的 Docker Compose 2.24.4+（或 5.x）。只执行 `compose config`，无需启动 Docker 引擎，不构建镜像、不启动容器。Python 依次使用显式 `PYTHON`、本仓 `.venv/bin/python`、父仓 `.venv/bin/python`、系统 `python3`；选中的解释器缺依赖即阻断，不自动安装或跳过检查。独立克隆的安装示例：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r scripts/requirements-hooks.txt
brew install shellcheck docker-compose
scripts/install-hooks.sh
```

Docker Compose 插件须能由 `docker compose version` 调用；Docker Desktop 已包含。`.venv/` 是本地工具环境，不提交。需要复查时运行：

```sh
scripts/oosp-lint.sh --staged
LINT_SCOPE=full scripts/oosp-lint.sh
```

暂存模式遇到 `docker/patroni/`、`scripts/`、`.deploy.patroni.yaml` 的新增、修改、删除或重命名，就检查整片后端；其它提交跳过。检查语法、Ruff 的 F/E9 规则（含未定义变量）、ShellCheck 全部级别、YAML 语法、生产 Compose 及沙箱叠加配置，并运行全部本仓离线测试。Compose 只用 `scripts/tests/compose.env` 的假数据，清空宿主环境，不读取生产凭证。全量模式检查主线工作区的同一范围，包含尚未跟踪且未被忽略的文件；不扫描上游 Supabase 代码。

测试在主线工作区原地运行；提交检查只扫描已跟踪文件并加载已纳入提交的测试,不把其它会话未跟踪的半成品纳入本次提交或测试。已跟踪的被测范围若与暂存版本不一致,先阻断并列出路径,避免工作区修复掩盖暂存错误。全量检查仍包含全部未跟踪文件。生成目录和已有 `__pycache__` 不参与。请勿跳过钩子。

OOSP 规则覆盖 Python 内部时钟/随机调用、空异常处理、约定缩写、数值单位，源文件图形符号及 SQL 迁移幂等。`scripts/oosp-baseline.json` 逐行登记存量偏离，按路径、规则、内容及次数精确匹配；新增或复制违规不能借存量登记放行。它不是整文件豁免；修掉存量时同步删除对应登记，不扩充登记来放过新增问题。

有意偏离：本片是容器脚本与命令行工具，不提供业务 HTTP API，公开 API 覆盖率不适用；测试类继承标准库测试框架。运行外壳必需的文件、环境和进程操作不迁成业务层。依平台部署规范的明确约定，持续集成在本地执行，不新增 GitHub Actions；因此不声称已完整自动执行 OOSP 的全部架构语义与远端持续集成要求。
