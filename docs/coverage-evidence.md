# 覆盖率门槛与 CI 证据

核验某个候选时，使用该提交 SHA 对应的 CI 报告。覆盖率衡量测试执行过的代码范围，授权、并发、恢复和隐私仍由各自的行为测试验收。制定门槛时的采样数据可查[历史基线](https://github.com/neuer/enterprise-sms-platform-public/blob/062253aafd6e84825f1479e44a53fc24c2ca6366/docs/coverage-evidence.md#调查基线)。

## 当前门槛

Python 覆盖范围包括 `backend/app`、`scripts` 和 `deploy/scripts` 中的全部 Python 源文件，含未导入模块及受控子进程执行的代码。前端覆盖 `src/**/*.{ts,vue}`，排除 `src/api/types.gen.ts` 和声明文件 `*.d.ts`。Shell、Compose 与宿主权限通过合同测试和隔离集成测试验收。[Python 收集配置](../scripts/coverage_runtime.py) · [前端收集配置](../frontend/vite.config.ts)

| 范围 | 最低语句覆盖率 | 最低分支覆盖率 |
|---|---:|---:|
| 前端整体 | 85% | 82% |
| 前端 API | 90% | 80% |
| 前端会话 | 90% | 82% |
| 前端 composables | 93% | 87% |
| `scripts/` | 63% | 53% |
| `deploy/scripts/` | 80% | 72% |
| `lifecycle_manager.py`、`release_manager.py`、`restore_drill.py`、`initialize_production_storage.py`、`storage_preflight.py`（每个文件） | 88% | 80% |
| `prepare_runtime_secrets.py`、`bootstrap_authority_secrets.py`（每个文件） | 83% | 72% |
| `secret_primitives.py`、`redis_tls_runtime_contract.py`、`provision_host_baseline.py`（每个文件） | 85% | 75% |

后端应用的最低语句覆盖率为整体 75%、services 80%、auth 80%、pipeline 85%、export 80%、tasks 75%、api 70%。前端及运维各组根据命中数和总数分别计算百分比，每组均须达标。[后端门禁](../scripts/check_coverage_gates.py) · [运维门禁](../scripts/check_operations_coverage.py) · [前端门禁](../scripts/check_frontend_coverage.py)

## 执行与验真

- **前端**使用 Node 24 和 Python 3.12，在 `frontend/` 下运行 `npm run test:coverage`。CI 再运行 `python ../scripts/check_frontend_coverage.py verify --commit "$GITHUB_SHA"`，核对源码与配置摘要、实际执行的测试清单和报告哈希。`coverage/` 中保存 `coverage-summary.json`、`tests.json`、`manifest.json` 和 `lcov.info`。
- **后端与运维**共用 `scripts/run_backend_tests.sh`。本地在隔离测试环境运行 `full <证据目录>`，依次执行 postgres、unit、merge。CI 分别运行 5 个 unit 分片和 4 个 PostgreSQL/Redis 分片，每片写入 `tests.json`、`.coverage` 和 `coverage-manifest.json`。全部成功后以 `merge <证据目录> 5 4` 生成 `coverage.json` 和独立收集的 `inventory.json`。[执行脚本](../scripts/run_backend_tests.sh) · [CI 工作流](../.github/workflows/ci.yml)
- 后端分片与汇总制品名带有提交 SHA 和 `-attempt-<轮次>` 后缀。仅重跑失败任务时，CI 对同一次运行的每个分片分别选择最新轮次，保留未重跑分片的结果。每份制品独立解压，最新轮次不完整时禁止从旧轮次补文件。验收时按汇总任务实际轮次查找 `backend-coverage-<SHA>-attempt-<轮次>`。
- 分片重跑时先废止旧成功回执。汇总核对同一 SHA、输入摘要、覆盖数据摘要及各分片实际执行的测试。分片缺失或重叠、源码清单不全、隔离分片出现 skip、关键用例未通过，均使门禁失败。前端还核对测试文件清单，拒绝重复文件、缺失或跳过的测试断言，以及与提交不匹配的证据。
