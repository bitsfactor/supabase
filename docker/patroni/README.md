# docker/patroni

库自动选主的镜像与配置:`Dockerfile`(supabase postgres + Patroni)、`Dockerfile.haproxy`(库入口 / 盯守 / 证书落地)、`service/`(平台标准部署用的 compose,清单见仓库根 `.deploy.patroni.yaml`)、`tls/gen-certs.sh`(私有 CA 与节点证书)、`guard.py`(两机房同时坏接管后的盯守)、`clients/` + `Dockerfile.clients`(演练用持续写入客户端)。
方案与演练结果见 one 仓 `docs/db-switchover-smooth-progress.md`;应急操作走 one 的应急系统能力 `supabase.patroni_*`。

## 入口启动与重载

入口两个口:写口(`ENTRY_PORT`)只通主库(`/primary`);读口(`ENTRY_READ_PORT`)首选本机成员(`ENTRY_LOCAL_MEMBER`),本机不合格时在其余合格成员间分摊。读口三个参数由编排文件传入,缺了入口不启动。

读口判一个成员合格要两条都过:它的数据库端口连得上(只建连、不发数据、正常关闭,不登录,库不为它记日志);它的 `/read-only?lag=<ENTRY_READ_LAG_BYTES>` 答 200。头一条兜住「数据库进程挂了、Patroni 仍持有主身份照答可用」的主库。HAProxy 2.8 的检查步骤按后端写死端口,所以每个成员一个只做检查的后端 `read_check_<成员>`,读口里的成员跟随它(`track`)。写口判据不变。

本机成员在写口、读口、读口检查三处一律连库容器在固定网络 `patroni-fixed` 上的地址与容器内端口(`ENTRY_LOCAL_ADDRESS` / `ENTRY_LOCAL_DB_PORT` / `ENTRY_LOCAL_API_PORT`)。固定地址只有子网一项配置 `PT_NETWORK_SUBNET`,地址按约定取子网最后一个可用地址:部署钩子 `service/pre-deploy.sh`(`service/fixed-address.py`)在 compose 动任何容器之前推导它、核对本机已有的固定网络就是这个子网且地址没被别的容器占用,通过后写进 `.env` 的 `PT_DB_ADDRESS`,编排文件里库容器的固定地址与入口的本机地址都取它;不过就报错退出,旧容器原样在跑。容器内的库端口与选主组件端口只在编排文件开头定义一次,库的监听、发布端口与入口共用,其余成员用登记的机器地址。原因:经本机发布端口时由 docker 的端口转发程序代接,库死了也「连得上」,入口既判不出本机库挂了,也不会换一台重试。不用容器名:库容器不在时名字解析不了,入口会起不来。取成员地址的逻辑在模板里只写一处(`member`),三处共用;这三个参数同样缺了入口不启动。

HAProxy 2.8 的初始 UP 状态不能证明成员合格。`ha-startup-state.py` 在初次启动时为写口每个受检成员和读口每个成员的检查后端写原生版本 1 状态文件:DOWN、健康计数零、检查启用;之后由 HAProxy 的原有检查决定上线。无检查的迁移期旧主备用后端保持原策略。

confd 渲染出新配置后由同一脚本决定要不要重载,并保存每次实际载入的配置作比对:

- 新配置与运行中的配置相比只是少了成员(或完全相同)时不重载。一台机器失联、登记过期,不会让全舰队的入口重载、30 秒后掐断全部已建连接;消失的成员留在运行配置里由检查判下线,原样回来也不重载。真正移除的成员在下一次需要重载或入口重建时消失。
- 新增成员、成员地址或端口变化、模板或启动参数变化时重载。重载前先从运行中的进程(管理套接字 `show servers state`)取各后端当前状态写进状态文件,同名、同地址、同端口的后端沿用,只有新出现或变了的后端从 DOWN 起步,所以重载前后写口不会没有主、读口不会不可用。取不到运行状态时退回全部 DOWN 起步。新增成员时的重载仍会在 30 秒后掐断旧连接(`hard-stop-after`),服务会重连。
- 发重载信号后,等管理套接字答出新的工作进程号才把新配置记为副本。等不到(新配置起不来)算失败:副本不变,confd 的目标文件换回运行中的配置,下一次渲染(任一成员登记变化)confd 看到差异会再调一次重试。

不重载、重载、退回与重载失败都在入口容器日志里留一行 `entry: ...`。没有新增选主逻辑或循环任务。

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

OOSP 规则覆盖 Python 内部时钟/随机调用、空异常处理、约定缩写、数值单位，源文件图形符号及 SQL 迁移幂等。`scripts/oosp-baseline.json` 逐行登记 24 处存量偏离（含两处 ShellCheck 提示），按路径、规则、内容及次数精确匹配；新增或复制违规不能借存量登记放行。它不是整文件豁免；修掉存量时同步删除对应登记，不扩充登记来放过新增问题。本轮不改变运行代码。

有意偏离：本片是容器脚本与命令行工具，不提供业务 HTTP API，公开 API 覆盖率不适用；测试类继承标准库测试框架。运行外壳必需的文件、环境和进程操作不迁成业务层。依平台部署规范的明确约定，持续集成在本地执行，不新增 GitHub Actions；因此不声称已完整自动执行 OOSP 的全部架构语义与远端持续集成要求。
