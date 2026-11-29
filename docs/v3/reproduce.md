# 复现实验与部署

运行目录是仓库根目录。v2 的代码和报告原样保留。本版入口是 `topk.v3`。

## 本机

需要 Python 3.10 或更新版本以及可用的 C++17 编译器。实验报告记录了实际使用的工具链。无需下载业务数据或安装 Python 第三方库即可构建、测试、运行和复核合成实验。

```powershell
python build.py
python -m unittest discover -s tests -v
python -m topk.v3 simulate --distribution dominant --profile configs/v3/low-bandwidth.json
python -m topk.v3 bench --config configs/v3/matrix.json --out runs/v3-model
```

矩阵保留每个种子、模式以及成功或失败状态。同一场景的不同模式使用同一个数据集，并轮换执行次序。`--limit-seeds 1` 可用于快速预检。输出路径必须是新目录，例如另选 `runs/v3-model-repeat`。

```powershell
python -m topk.v3 bench --config configs/v3/certificate-ablation.json --out runs/v3-ablation
```

## TCP 部署

下面三条源端命令分别在不同终端运行。各连接传输完整的 32 位源 ID。样例文件保存在本地，每个源只服务给定的分片。

```powershell
python -m topk.v3 source --id 0 --input data/sample.csv --bind 127.0.0.1:9201
python -m topk.v3 source --id 1 --input data/sample.csv --bind 127.0.0.1:9202
python -m topk.v3 source --id 2 --input data/sample.csv --bind 127.0.0.1:9203
```

启动协调器，待出现 READY 后用另一个终端发起查询。

```powershell
python -m topk.v3 coordinator --bind 127.0.0.1:9200 --upstream 0=127.0.0.1:9201 --upstream 1=127.0.0.1:9202 --upstream 2=127.0.0.1:9203
python -m topk.v3 query --connect 127.0.0.1:9200 --mode hybrid --k 4 --verify data/sample.csv
```

`--profile` 指定协调器的路由估计。可在 `peers` 段按源 ID 覆盖链路属性。实际链路用 Linux netem 控制，可用 `--workers 1` 做串行连接对照。没有本地编译器时，源端可用 `--python-selector` 执行纯 Python 选择，按同一排序契约输出。该服务用于可信实验网络，TCP 报文语义验证不提供身份认证或加密。 [链路配置](../../configs/v3/low-bandwidth.json)

## Docker Compose

```bash
docker compose -f compose.v3.yml up -d --build --wait
docker compose -f compose.v3.yml run --rm query
docker compose -f compose.v3.yml down
```

Compose 使用独立的源、协调器和客户端容器。系统默认不映射主机端口。构建清单只包含代码、配置和合成样例。CI 工作流提供构建、测试、短矩阵和 Compose 冒烟。按需工作流还提供 real netem 和 BMv2 作业。

## Linux 的实际网络条件

需要 Linux 的 `ip`、`tc netem`、veth 与网络命名空间权限。脚本为协调器与源创建两套临时网络命名空间，向两个 veth 方向分别施加延迟、速率和丢包，退出时清理。运行目录内含本机 C++ 动态库时运行原生命令：

```bash
python3 build.py
sudo python3 -m scripts.netem_v3 --config configs/v3/live.json --out runs/v3-netem
```

可加 `--limit 1` 预检或加 `--python-selector` 使用兼容选择器。脚本按轮次交替执行所有选中策略，对每条成功查询与全排序核对，保存 qdisc 统计、请求轮次和吞吐。Linux `/proc` 给出服务进程 CPU 时间和驻留内存。配置里面的 `workers` 是协调器最多允许同时访问的源数。

## 可编程数据平面

`p4/topk_gate.p4` 是 v1model/BMv2 参考程序。它按查询 epoch 查找控制面安装的截止线，用有符号得分和两个无符号 ID 排序。匹配后可标记或丢弃严格落后于该线的独立候选帧。未安装规则、版本不匹配的完整帧和其他 EtherType 可按双端口实验拓扑转发。

```bash
mkdir -p build
p4c-bm2-ss --std p4-16 -o build/topk_gate.json p4/topk_gate.p4
sudo python3 -m scripts.p4_smoke --json build/topk_gate.json
```

依赖官方 `p4lang-p4c` 和 `p4lang-bmv2` 包中的编译器、`simple_switch` 和 `simple_switch_CLI`。测试脚本通过临时 veth 传输合成二层帧，校验安装规则后的标记、丢弃和旁路位。控制面函数 `certified_rule` 从已经收到的 K 条以上不同记录生成可安装规则。分布式排序、可靠传输与查询结果集由宿主和控制面管理。P4 实验在独立 EtherType 上运行，TCP 和需要可靠确认的批帧应继续交给宿主处理。 [BMv2 官方说明](https://github.com/p4lang/behavioral-model)

## 作图

```bash
python -m pip install -r requirements-plot.txt
python -m scripts.plot_v3 --out runs/v3-figures
```

可给 `--model` 和 `--live` 指定其他复跑结果。提交的基准数据来自实际运行，详见 [技术评估](report.md)。
