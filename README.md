# TopK-NetSHA v3

针对不可变分片执行精确 Top-K 查询。v3 根据每源 RTT、带宽和每 KiB 通信价格制订首轮发送额度，再根据各源未发送候选的首尾排名证据决定向哪些源继续取数。查询完成时使用实际接收记录判定精确性。

```powershell
python build.py
python -m unittest discover -s tests -v
python -m topk.v3 simulate --distribution dominant --profile configs/v3/low-bandwidth.json
python -m topk.v3 bench --config configs/v3/matrix.json --out runs/v3-model
```

Python 3.10+，C++17 编译器。主实验和测试使用标准库。作图依赖见 `requirements-plot.txt`。

- [协议、算法证明及 v2 复审](docs/v3/design.md)
- [独立 TCP 服务、Compose、netem、BMv2 与复现命令](docs/v3/reproduce.md)
- [技术评估、实测数据与负面结果](docs/v3/report.md)

---

## Top-K NetSHa v2 入口

给每个分片上的记录一个已经算好的整数分数，从所有分片返回分数最高的 K 条。C++17 实现选择算法，Python 标准库实现查询、网络协议和实验。支持独立进程的 TCP 软件交换机，以及可复现的 UDP 故障实验。

历史实现保存在 [master 分支](https://github.com/qqyc/topk-netsha/tree/master)。

## 快速运行

环境需要 **Python 3.10+** 和 **GCC 或 Clang 的 C++17 编译器**。Windows 可使用 64 位 MinGW-w64 的 `g++`。默认通过 PATH 找编译器，也可传 `python build.py --cxx clang++`。无需安装 Python 第三方包、下载数据或启动 Docker。

在仓库目录执行：

```powershell
python build.py
python -m unittest discover -s tests -v
python -m topk solve --input data/sample.csv --k 4 --mode progressive
python -m topk legacy-demo
```

样例应按顺序返回 `(source,id,score)` 为 `(1,1,100)`、`(0,1,13)`、`(0,2,13)`、`(2,1,13)` 的四条记录。查询输出 JSON。失败退出码为 2。网络测试需要进程能通过本机回环地址收发数据。

## 使用自己的数据

CSV 表头为 `source,id,score`。`source` 和 `id` 是无符号 32 位整数，`score` 是有符号 64 位整数。同一个 `(source,id)` 只能出现一次。分数相同时，按 `source`、`id` 升序排列。少于 K 条时返回全部，K 为 0 时返回空列表。仓库自带小型、人造的 [CSV 样例](data/sample.csv)，也可按固定随机种子生成 `uniform`、`skewed`、`ties` 和 `increasing` 四类数据。

| 模式 | 源端发送 | 查询端收到 |
| --- | --- | --- |
| `central` | 全量 | 全量，在查询端选出 Top-K |
| `switch` | 全量 | 交换机选出的 Top-K |
| `tree` | 每个源的局部 Top-K | 交换机合并后的 Top-K |
| `progressive` | 每源先发前缀，再按全局阈值补发合格项 | 交换机合并后的 Top-K |

`progressive` 的默认前缀长度为 `ceil(K / 源数)`，可用 `--seed-size` 覆盖。初始前缀合计不足 K 条时，交换机发送空阈值，源端补发各自局部 Top-K 的剩余项。`--seed-size 0` 可保留协议交互并关闭阈值剪枝，适合作消融。

## 独立进程 TCP

在三个终端启动源，等各源打印 `READY`。样例共用一个 CSV，每个源进程只提供自身分片。

```powershell
python -m topk source --input data/sample.csv --id 0 --bind 127.0.0.1:9101
python -m topk source --input data/sample.csv --id 1 --bind 127.0.0.1:9102
python -m topk source --input data/sample.csv --id 2 --bind 127.0.0.1:9103
```

在第四个终端启动交换机，在第五个终端发起查询：

```powershell
python -m topk switch --bind 127.0.0.1:9100 --upstream 127.0.0.1:9101 --upstream 127.0.0.1:9102 --upstream 127.0.0.1:9103
python -m topk request --connect 127.0.0.1:9100 --mode progressive --k 4 --verify data/sample.csv
```

TCP 每次查询独立连接，源端数据由各自进程持有。用唯一的源 ID 和各自的 CSV 可以在不同机器运行相同命令，并将回环地址换成对应的实验网地址。TCP 查询的 K 上限为 1,000,000，`--timeout` 默认是 10 秒。该接口面向受信任实验网络，身份认证和加密尚未实现。用 Ctrl+C 停止服务。

## UDP 实验和基准

```powershell
python -m topk solve --mode progressive --backend udp --sources 8 --rows 1024 --k 100 --seed 42 --loss 0.10 --duplicate 0.03 --attempts 8
python -m topk bench --config configs/benchmark.json --out runs/reproduce
```

`sim` 和 `udp` 共用报文编码、确认、选择性重传、去重和统计。前者在内存中运行，后者在单进程中为每个角色绑定真实的本机 UDP 端口。丢包和重复由程序按种子注入。每轮按确定性顺序打乱窗口内的报文，数据帧和 ACK 均可丢失。重试耗尽时整次查询报错。TCP 独立进程演示使用系统 TCP 传输。

基准要求 `--out` 指向一个新目录。输出 `network.csv`、`cpu.csv` 和 `run.json`。预设包含输入分布、K 与源数变化、前缀消融、独立丢包和重试消融，以及本机 UDP 和 C++ 核心微基准。已执行的参数、原始结果和限制见 [v2 实验报告](docs/evaluation.md)。
