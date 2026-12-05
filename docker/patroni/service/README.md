# Patroni 服务

容器网络固定为 `patroni-fixed`，默认子网 `10.254.240.0/28`，平台配置 `PT_NETWORK_SUBNET` 可覆盖;库容器固定地址由部署钩子 `pre-deploy.sh` 按子网推导(最后一个可用地址),子网取自平台跑钩子时放进钩子环境的本次部署配置(钩子不解析 `.env`);本机已有网络的子网与配置不同、该地址是网络的网关、或被别的容器占用时,钩子在动容器之前拒绝。必须先比对节点全部 Docker 网络、所有路由表、同名网络归属及地址余量；冲突就拒绝，不删除、重排或改写已有网络，也不依赖默认地址池余量。测试覆盖默认网络为自己的外部网络，tls-init 同样使用测试网络。


完整生成函数与命令入口共用同一实现，按YAML节点/序列化规则保留合法口令等原值。`invalid_password_fields` 为配置生成的判据：`PT_REST_PASSWORD`、`PT_SUPERUSER_PASSWORD`、`PT_REPL_PASSWORD` 只允许ASCII字母数字和 `._-`，长度至少16；其余字符和短口令一律拒绝，只报配置项名、不打印值。超级用户项检查本服务的引用展开值，不能拿引用令牌代替口令通过校验。


库自动选主 = 三台库机器各部署一次本服务(Patroni + etcd 投票成员 + 库入口 HAProxy),`.deploy.patroni.yaml` 是平台部署清单。
加第四台库机器 = 在该机再部署一次(每机配置里不带 `COMPOSE_PROFILES=etcd`,投票组仍是三票);所有库入口里的 confd 盯着 etcd 里 Patroni 的成员表,几秒内自动认识新机器,没有要手工维护的后端表。
证书:`../tls/gen-certs.sh` 生成私有 CA 与每机节点证书,按 base64 填进每机配置(`TLS_CRT_B64` / `TLS_KEY_B64`)和服务配置(`TLS_CA_B64`)。
应急操作(状态 / 设为主库 / 暂停恢复 / 停掉这台 / 重新加入)走 one 的应急系统能力 `supabase.patroni_*`,不在这里。
盯守钥匙安装后实际登录核实,成功指纹存在 one 本机离线密钥库并下发原盯守卷。接管核对卷内私钥指纹与核实记录;目标 SSH 不可达不阻断,可达时只读 check 必须成功。
超级用户口令默认引用 system_config 的正式项;`PT_PGSODIUM_ROOT_KEY` 可选、默认留空,仅显式配置时管理根密钥,可使用 system_config 引用,不抄第二份。
独立单机彩排使用独立 `PT_SCOPE`、全新的 `PT_DATA_DIR` 和配置卷,`PT_SYNC=false`;默认数据目录与默认同步模式保持不变。证书调用 one 的 `scripts/patroni_certs.py --key-prefix PATRONI_REHEARSAL`,CA 只使用该前缀的密钥字段;测试数据与所有测试密钥必须在卸载后精确清理。
部署前逐项核对主库参数。平台清单开放六项容量设置：`PT_MAX_CONNECTIONS`、`PT_MAX_WORKER_PROCESSES`、`PT_MAX_WAL_SENDERS`、`PT_MAX_REPLICATION_SLOTS`、`PT_MAX_PREPARED_TRANSACTIONS`、`PT_MAX_LOCKS_PER_TRANSACTION`；从库不得小于主库；部署快照与投票组 DCS 动态实际值必须一致。`wal_level=logical` 与 `track_commit_timestamp=off` 是模板固定值，必须与主库核对；不一致时停止部署，先调整模板和配置入口。
etcd 使用双向证书,接管不换口令。`db-config` 卷沿用原 supabase 的,全新机器自动创建。未配置根密钥时不读取、不创建、不修改密钥文件,各成员保留原卷中的那把;显式配置时仍校验格式并拒绝覆盖不同密钥。**启用 vault / pgsodium 加密前必须先统一根密钥**,保存旧密钥、验证可取回与已有密文可解密后再启用。
普通连接名单只放在 Patroni 动态 `postgresql.pg_hba`:本机网段(`samenet`)与库机器地址,复制规则不变。本机 `postgresql` 不得覆盖它,`bootstrap` 兼容名单只用于首次初始化。所有服务改连入口并核实后,经 `scripts/patroni_sync_nodes.py --hba-script <node>` 生成首次加固脚本,由平台 `node.run` 执行(内部用原生 `patronictl edit-config`)。此后平台成功部署的新节点由同一步骤现查节点白名单视图的 Patroni 子集、按当前库机器名单整体替换地址(移出的同步删除)、刷新应急离线清单并安装该机盯守专用钥匙,不另跑手工同步。失败恢复启用前保存的完整动态 HBA 名单,不要删除字段代替回退。同出口的库机器仍可绕入口直连,服务必须只经入口。
