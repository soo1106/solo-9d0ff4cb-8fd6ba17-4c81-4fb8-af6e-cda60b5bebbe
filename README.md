# ZIP 复现对齐 · 最少环境变量实验台

同一份源码换台机器打包，ZIP 字节就变了。本应用让发布员通过受控试跑，
找出**要对齐的最少环境变量**：每轮把基准机的一组变量值覆盖到复现机重新打包，
与基准 ZIP 逐字节对照；按"改动变量数"升序枚举候选，第一个成功配置即改动最少的
成功配置，只有当所有更小的改法都验证失败后，才标记为 **已证最少**。

## 1. 目录结构

```
.
├── docker-compose.yml          # 一键启动（单副本，状态在进程内存）
├── Dockerfile                  # python:3.11-slim + gunicorn
├── docker-entrypoint.sh        # 生成样例源码 -> 启动 gunicorn
├── requirements.txt            # 依赖版本全部锁定
├── packager/
│   ├── zip_packager.py         # 内置可运行样例打包器（仅标准库、确定性）
│   ├── make_sample_src.py      # 确定性生成内置样例源码
│   └── sample-src/             # 5 个样例源文件（构建/启动时生成）
├── web/
│   ├── app.py                  # Flask 路由与 ZIP 下载
│   ├── experiment.py           # 实验引擎：候选枚举、试跑调度、最少性判定
│   └── templates/index.html    # 单页界面（无外部 CDN 依赖）
└── tests/e2e_test.py           # 端到端测试（45 项断言）
```

## 2. 样例打包器与六个环境变量

`packager/zip_packager.py` 是真实可运行的 ZIP 打包器（`python -I` 隔离模式可用），
固定 ZIP 的 DOS 时间、UNIX 属主属性、条目顺序与注释，使**同配置必然逐字节相同**。
六个变量中五个会真实改变 ZIP 字节，一个只影响日志：

| 变量 | 含义 | 对 ZIP 字节的影响 |
| --- | --- | --- |
| `PACK_COMPRESS` | 压缩开关 0/1 | 0=STORE，1=DEFLATE |
| `PACK_COMPRESS_LEVEL` | 压缩级别 1..9 | **仅开关=1 时生效**；开关=0 时级别 1 与 9 产物完全一致 |
| `PACK_TIMESTAMP` | 固定 UNIX 秒 | 写入每个条目的 DOS 日期时间 |
| `PACK_SORT` | `name`/`reverse` | 条目写入顺序 |
| `PACK_OWNER` | `uid:gid` | 写入自定义 ZIP 扩展字段 |
| `PACK_LOG_LEVEL` | DEBUG/INFO/WARN/ERROR | 只改 stdout 日志，不进 ZIP |

命令行直跑：

```bash
PACK_COMPRESS=1 PACK_COMPRESS_LEVEL=6 PACK_TIMESTAMP=1700000000 \
PACK_SORT=name PACK_OWNER=1000:1000 PACK_LOG_LEVEL=INFO \
python -I packager/zip_packager.py --src packager/sample-src --out /tmp/demo.zip
```

变量非法时进程以退出码 2 失败并打印原因；Web 层会在建实验前统一校验。

## 3. 实验调度规则（对应需求）

1. 填两台机器最多六个变量的值，建实验时**各打一次原始 ZIP** 并展示哈希/大小/下载。
2. 再设试跑次数。候选 = 两台机器**值不同**变量的非空子集，按子集大小升序枚举
   （k 个差异变量共 2ᵏ−1 个候选）；值相同的变量无需对齐，不产生候选。
3. 每轮取一组基准机变量值替换复现机对应值，重新打包并与基准 ZIP **逐字节对照**
   （整文件 `bytes` 比较，不一致时记录首个差异偏移）。
4. 成功配置 = 已完成比对且一致的组合中**改动最少**的一个；仅当所有更小的子集都
   已完成比对且不一致，才置 `proven_minimal=true`（页面显示"已证最少"）。
5. 次数用完可追加：沿用原输入与全部历史结果，从上次断点继续。**每次打包尝试
   （含写盘失败）都计一次次数**；已完成逐字节比对的组合只跑一次，绝不重跑。
6. **写盘故障续跑**：试跑写盘失败（如无空间/无权限）的组合不算"已比对"——
   本轮剩余次数照常推进其他组合，失败组合留到下次追加时**优先自动补跑**
   （与首次试跑共用次数上限）。补跑若跑出改动更少的成功组合，页面结论与
   展示的 ZIP 随之切换；失败组合未补出结果前，不会标记"已证最少"；
   没有成功配置且仍有组合待比对时，页面显示"待续跑"。
7. 页面列出原始 ZIP、最少成功配置及其 ZIP（可下载）、每轮试跑的子集/结果/日志；
   写盘失败且尚未补跑的组合在明细中标注"待补跑"。

## 4. 用 Docker Compose 启动

```bash
docker compose up --build -d
# 打开 http://localhost:8000
docker compose logs -f
docker compose down          # 加 -v 同时清空试跑产物卷
```

产物 ZIP 落在命名卷 `zip-workdata`（容器内 `/data/workdata`）。
实验状态保存在单进程内存中，因此 Compose 固定 `replicas: 1`，请勿水平扩容；
重启容器会开始一个新实验（产物目录在卷中保留）。

## 5. 本地不使用 Docker 的运行方式

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python packager/make_sample_src.py
EXPERIMENT_WORKDIR=./workdata gunicorn --workers 1 --threads 4 \
    --chdir . "web.app:app"
# 或：python -m web.app
```

## 6. 测试

```bash
python tests/e2e_test.py
```

覆盖：初始化与非法输入、候选升序枚举与去重、追加试跑断点续跑、
组合改动（单改/双改全失败、三变量组合才成功并已证最少）、单变量即成功、
原始包已一致的零改动情形、磁盘字节与结论一致性、HTTP API 与 ZIP 下载、
**写盘故障与补跑**（故障注入：失败组合留待下次追加、补跑与首跑共用次数、
已完成比对的组合不重跑、故障未排除时补跑仍失败并计次、排除故障后补跑成功）、
**成功组合切换**（补跑跑出更小成功组合时结论与展示 ZIP 切换、切换前不标已证最少）、
**HTTP 层续跑**（故障经 API 复现，排除后追加补跑成功，状态接口暴露待补跑组合）。

## 7. 验证结果摘要（本次交付实测）

- 打包器：同配置两次打包 SHA-256 完全一致；五个变量改动均产生字节差异，
  `PACK_LOG_LEVEL` 不影响字节；STORE 模式下压缩级别 1 与 9 产物一致（门控生效）；
  非法变量退出码 2。
- 引擎/HTTP：`tests/e2e_test.py` 77 项断言全部通过；另用 gunicorn 起真实服务做
  黑盒验证，预算 4 次未证最少 → 追加 3 次后三变量组合成功并标记已证最少，
  下载的成功 ZIP 与基准 ZIP `cmp` 逐字节一致，未知 ID 返回 404。
- 写盘故障续跑（本次修复的实测，gunicorn 真实服务 + 真实文件系统故障）：
  - 场景 A（目录去写权限模拟盘满/只读）：两组试跑均写盘失败，每次尝试都计次，
    失败组合标为待补跑且本轮不重试；故障未排除时追加，补跑仍失败、次数照计、
    组合继续留待下次；恢复写权限后追加，补跑 `{PACK_SORT}` 成功，
    立即"已证最少"，成功 ZIP 与基准 ZIP `cmp` 逐字节一致。
  - 场景 B（占位目录挡住单个产物路径）：`{PACK_SORT}` 写盘失败、`{PACK_LOG_LEVEL}`
    不一致、`{PACK_SORT,PACK_LOG_LEVEL}` 成功 → 结论为 2 变量组合但**未证最少**
    （更小组合尚未比对）；清除故障后追加 1 次，补跑 `{PACK_SORT}` 成功，
    结论自动切换为 1 变量组合并标记已证最少，首页内嵌状态与下载 ZIP 同步切换。

## 8. 已知余项

- 本环境未安装 Docker，无法实际执行 `docker compose up`；Compose/Dockerfile 已做
  YAML 与指令静态核对，并用等价的 gunicorn 命令完成运行时验证（含上述故障演练）。
- 实验状态为内存态且设计为单副本；如需跨重启保留或多实例部署，需引入外部存储。
- 候选数随差异变量数指数增长（六个变量最多 63 个候选），页面会显示剩余候选数，
  发布员可分批追加试跑次数。
- 已证最少后引擎即停止消耗次数；尚未跑过的更大组合不影响结论，如需留存证据
  可在结论之外另行人工核对。
