# unstructured-dataset-map

**为已经落盘的文本数据集建立一张可搜索、可抽样、可理解的地图。**

`unstructured-dataset-map` 是基于 NiceGUI 和 SQLite 的 Python 数据集探查平台。它面向保存在 Linux 本地磁盘或 NFS 上的大量 Hugging Face、ModelScope 及自建数据集：无需先把原始数据导入平台，就能识别目录层级、查看样本、搜索标签、比较候选数据集，并借助 OpenAI 兼容的 LLM 接口生成数据集介绍与画像。

> 当前重点是**文本数据集**。原始数据目录按只读方式访问；SQLite 保存目录索引、识别结果和用户配置。

## 为什么做这个项目

当数据集分散在多个大目录中，且目录深度、文件格式、README 和字段命名各不相同时，单靠 `find`、`du` 和临时脚本很难回答：有哪些可用数据集？某个子集实际包含什么？它适合哪个训练阶段？不同候选之间有什么区别？

本项目把这些日常探查动作集中在一个网页中。普通路径扫描主要读取目录项和文件元信息；样本、README、压缩文件及 Parquet 内容在预览或识别任务中按需、有界读取，避免为了看几条记录而全量加载大文件。

## 主要能力

| 场景 | 能力 |
| --- | --- |
| 发现与注册 | 扫描多个根目录，识别实际数据集目录及 L1–L4 父子关系；支持白名单、黑名单、手动注册、结果导入导出、跳过已有与断点续算。 |
| 浏览与抽样 | 切换原始目录树和数据集树；按名称、路径、层级及标签筛选；预览文件或抽取 8、20、100 条样本，查看格式化记录。 |
| 文本格式 | 读取 JSON、JSONL/NDJSON、TXT、Parquet，以及相应的 gzip 或 Zstandard 压缩文本格式；大文件采用有界预览或抽样。 |
| 元数据画像 | 结合 README、目录结构和样本，生成介绍、任务类型、训练阶段、领域、语言、来源、内容形态等多选标签；保留识别记录与快照。 |
| 分析与选数 | 总览容量、数量、格式和标签分布；查看质量识别与内容字段画像；使用只读 SQL 探查样本数据，对比候选数据集并整理到个人 Group。 |
| 运维与协作 | 配置多个 LLM Endpoint Group 并轮询/并发调用；扫描和识别任务提供进度、暂停、继续、终止及自动化配置；按账号授权根路径，共享数据集及识别结果。 |

LLM 功能需要另行配置可访问的 Endpoint Group；基础目录扫描、浏览、搜索和有界样本预览不依赖 LLM。质量识别依赖与项目预期输出兼容的 Propella 模型；未配置时仍可使用其他探查功能。

### 平台界面

数据总览按层级展示数据集数量、存储占用、文件数量，以及模态和语言等标签分布。

![数阁平台的数据总览页面](<docs/media/数据总览 · 数阁平台.png>)

## 快速开始

### 环境要求

- Python 3.12，推荐 Linux 部署；NFS 数据目录需在运行服务的机器上挂载且可读。
- 数据集目录与平台的数据库、快照、产物目录分开存放。
- 单实例运行。部署到其他机器时，确保配置中的数据根路径和本地数据库路径有效。

### 从源码安装

在包含 `main.py` 和 `requirements.txt` 的目录执行：

```bash
cd dataset_detect_platform
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp -n config.example.yaml config.yaml
```

已有 Conda 环境也可以直接使用：

```bash
conda activate jzl_py312_nicegui_env
cd dataset_detect_platform
python -m pip install -r requirements.txt
cp -n config.example.yaml config.yaml
```

编辑 `config.yaml`，把 `dataset_roots` 改成真实的绝对路径，设置一个仅自己知道的 `auth.management_password`。示例配置默认使用项目内 SQLite 文件，适合本地试用。部署到 NFS 环境时，可按[运维指南](docs/advanced-guide.md)配置本地运行库与项目快照。

```yaml
dataset_roots:
  - /data/slm_dataset
auth:
  login_only: false
  management_password: "请替换为自己的管理密码"
```

启动服务：

```bash
python main.py --config config.yaml
```

在浏览器打开 `http://127.0.0.1:8790`。首次使用先注册账号；登录时填写管理密码，进入 **运维管理 → 用户管理** 给账号授予根路径，再到 **识别注册** 扫描目录。普通账号只能看到已授权根路径下的数据集和统计信息；全局扫描与识别结果的修改需要管理员会话。

### 配置 LLM（可选）

可以在 **运维管理 → 配置** 创建 Endpoint Group，填写模型名称、API Key 和一个或多个 OpenAI 兼容的 `/v1/chat/completions` 地址。也可以在 YAML 的 `vllm.endpoint_groups` 中预置。配置后在扫描辅助判断、元数据生成、内容识别等页面选择对应 Group。

```yaml
vllm:
  endpoint_groups:
    - name: local-vllm
      model: your-model-name
      api_key: ""
      endpoints:
        - http://127.0.0.1:8000/v1/chat/completions
```

## 页面与工作流

1. **识别注册**：配置根路径与扫描规则，启动扫描，核对自动识别的数据集；需要时手动补充目录。
2. **目录探索 / 数据集探索**：用目录树、搜索和标签筛选缩小范围，抽样查看实际文本。
3. **元数据生成**：选择 Endpoint Group，生成可搜索的介绍和标签。
4. **数据总览 / 数据集详情 / 数据集对比**：查看规模、分布、来源说明、识别结果及候选差异。
5. **SQL 探查 / Group**：对选定文件或叶子目录运行有界只读查询，保存个人选数集合。

下面的动图展示平台的操作过程：

![数阁平台操作预览](docs/media/预览.gif)

### 视频演示

- [观看数据探查演示（YouTube）](https://youtu.be/uKtt_t4JLaQ)：了解数据集的浏览与探查。
- [观看数据识别演示（YouTube）](https://youtu.be/w4av8-Qzc7U)：了解数据集识别相关操作。
- [观看数据工具演示（YouTube）](https://youtu.be/fq1H-6DlGS8)：了解平台工具的使用。

详细的扫描规则、任务恢复、质量和内容画像、自动化、NFS 快照及故障排查见[运维指南](docs/advanced-guide.md)。[SQL 示例](docs/sql-exploration-examples.md)和[数据集探索助手设计](docs/discovery-agent.md)提供进一步用法。

## 数据与部署边界

- 扫描时间主要取决于目录项数量和 NFS 元信息延迟，**100 TB 并不意味着扫描常数时间**。首次全量扫描仍需遍历目录；黑名单和白名单定向扫描有助于缩小范围。
- 抽样、内容画像和 SQL 查询均有范围、时间或内存限制；页面展示的样本统计不自动代表全量数据分布。
- 平台不会修改原始数据文件。数据集注册信息、标签、质量和内容结果由授权账号共享；个人 Group、收藏、Endpoint Group 和配置按账号保存。
- 配置文件可能包含管理密码与 API Key，数据库、快照及日志可能包含样本或识别信息。公开仓库请使用 `config.example.yaml`，不要提交真实配置、`data/`、产物、快照和日志。
- 从旧的按账号隔离版本升级时，请先备份数据库或快照。新版首次启动会清空旧数据集及识别结果、旧任务、Group 和收藏，再由管理员重新扫描；细节见[运维指南](docs/advanced-guide.md)。

## SQLite 备份与项目搬迁

**先停止服务，等待进程完全退出，再备份或移动项目。** 示例配置的 `storage.mode: disk` 使用 `data/platform.sqlite3`；请同时保存项目的整个 `data/` 目录，其中还可能有会话状态和识别产物。若启用了 `local_snapshot`，本机 `storage.local_database` 只是运行库；停服后应确认日志出现“本地数据库最终快照完成”，再保存项目目录内 `storage.snapshot` 指向的快照文件。

```bash
# 在包含 main.py 的目录执行；服务已停止
cp -a data /path/to/backup/data
```

重新部署时，先把代码、原有 `config.yaml` 和备份的 `data/` 放到新机器，再检查 `dataset_roots` 的挂载路径和 `storage.local_database` 的本机路径，随后启动服务并核对账号与数据集数量。不要只复制源码而漏掉 `data/`；不要在服务仍写入 SQLite 时直接复制单个数据库文件。两种存储模式之间切换的操作见[运维指南中的备份与搬迁步骤](docs/advanced-guide.md#备份与搬迁步骤)。

## 开发与测试

```bash
python -m unittest discover -s tests -v
```

应用入口是 `main.py`；核心模块位于 `app/`，配置和提示词位于 `config/`，测试位于 `tests/`。项目目前以单进程 NiceGUI + SQLite 运行，不需要单独构建前端。
