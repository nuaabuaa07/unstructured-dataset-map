# SLM 数据 SQL 探查样例

平台将当前选中的叶子目录或文件映射为只读 `records` 视图。以下字段名仅作示例，运行前需替换为目标样例中的真实字段。查询结果最多展示 50 行；若目标文件超过输入预算，统计仅覆盖页面标明的选取范围。

## 语言、领域或任务分布及占比

```sql
WITH counts AS (
  SELECT language, COUNT(*) AS n
  FROM records GROUP BY language
)
SELECT language, n,
       ROUND(100.0 * n / NULLIF(SUM(n) OVER (), 0), 2) AS pct
FROM counts ORDER BY n DESC LIMIT 20;
```

## 空值、空文本、字符长度和近似唯一数

```sql
SELECT COUNT(*) AS total,
       COUNT_IF(content IS NULL OR TRIM(content) = '') AS missing,
       ROUND(AVG(LENGTH(content)), 1) AS avg_chars,
       QUANTILE_CONT(LENGTH(content), 0.5) AS median_chars,
       APPROX_COUNT_DISTINCT(content) AS approx_unique
FROM records;
```

`LENGTH` 计算字符数，不等于模型 tokenizer 的 token 数。需要精确唯一数时改用 `COUNT(DISTINCT content)`。

## 分数十分位：等记录数分桶

```sql
WITH ranked AS (
  SELECT score, NTILE(10) OVER (ORDER BY score) AS decile
  FROM records WHERE score IS NOT NULL
)
SELECT decile, COUNT(*) AS n, MIN(score) AS low, MAX(score) AS high
FROM ranked GROUP BY decile ORDER BY decile;
```

样本不足 10 条时，不会产生全部十个桶；相同分数可能分到相邻桶。

若分数在 JSON 字段中，先提取并转换为数值，再分桶、聚合。下面的字段和键名需按目标样例替换；窗口函数 `NTILE` 与 `GROUP BY decile` 必须位于不同查询层：

```sql
WITH scored AS (
  SELECT TRY_CAST(__mx_propella4b__ ->> '$.content_quality_score' AS DOUBLE) AS score
  FROM records WHERE __mx_propella4b__ IS NOT NULL AND JSON_VALID(__mx_propella4b__)
), ranked AS (
  SELECT score, NTILE(10) OVER (ORDER BY score) AS decile
  FROM scored WHERE score IS NOT NULL
)
SELECT decile, COUNT(*) AS n, MIN(score) AS low, MAX(score) AS high
FROM ranked GROUP BY decile ORDER BY decile;
```

只关心分位点边界时：

```sql
SELECT QUANTILE_CONT(score, 0.1) AS p10,
       QUANTILE_CONT(score, 0.5) AS p50,
       QUANTILE_CONT(score, 0.9) AS p90
FROM records;
```

## `llm_perplexity` 分值分布：每 20 分一档

```sql
WITH scored AS (
  SELECT TRY_CAST(__dj__stats__.llm_perplexity AS DOUBLE) AS score
  FROM records WHERE __dj__stats__ IS NOT NULL
), buckets AS (
  SELECT FLOOR(score / 20) * 20 AS bucket
  FROM scored WHERE score IS NOT NULL
)
SELECT bucket AS range_start, COUNT(*) AS cnt
FROM buckets GROUP BY bucket ORDER BY bucket;
```

`range_start` 是区间下界，例如 `40` 表示 `[40, 60)`。这是固定宽度分桶；需要等记录数的十分位时使用上面的 `NTILE(10)` 示例。字段路径和桶宽应按实际样例与查询意图调整。

## 月度入库量

```sql
WITH monthly AS (
  SELECT DATE_TRUNC('month', TRY_CAST(event_time AS TIMESTAMP)) AS month
  FROM records
)
SELECT month, COUNT(*) AS n FROM monthly
WHERE month IS NOT NULL GROUP BY month ORDER BY month;
```

若日期文本为 `2026/03/15`，使用 `TRY_STRPTIME(event_time, '%Y/%m/%d')` 代替 `TRY_CAST`。

## 嵌套字段和 JSON 字符串

```sql
SELECT json_extract_string(inconsistency_details, '$.inconsistency_type') AS type,
       COUNT(*) AS n
FROM records
WHERE __dj__stats__.has_inconsistency = true
GROUP BY 1 ORDER BY n DESC;
```

结构体可用 `scores.semantic_completeness` 这样的点号访问。若字段本身是 JSON 字符串，使用 `JSON_EXTRACT_STRING`；不确定字符串是否有效时可先以 `JSON_VALID` 过滤。

## 标签列表包含指定值

```sql
SELECT COUNT(*) AS n FROM records
WHERE LIST_CONTAINS(tags, 'math');
```

此写法需要 `tags` 是列表字段；若它是 JSON 字符串，须按实际结构改用 JSON 函数。

## 重复内容排行

```sql
SELECT content, COUNT(*) AS copies FROM records
WHERE content IS NOT NULL
GROUP BY content HAVING COUNT(*) > 1
ORDER BY copies DESC LIMIT 20;
```

此查询比较完整文本，可能消耗较多内存。只需估计唯一内容数量时使用 `APPROX_COUNT_DISTINCT(content)`。

## 每个来源的最高分样例

```sql
WITH ranked AS (
  SELECT source, score, content,
         ROW_NUMBER() OVER (PARTITION BY source ORDER BY score DESC) AS rank
  FROM records WHERE score IS NOT NULL
)
SELECT source, score, content FROM ranked WHERE rank = 1 LIMIT 20;
```

## SQL 执行边界

只允许一条只读 `SELECT`，可使用非递归 `WITH`、当前 `records` 视图和查询内的 CTE。文件读取函数、外部表、`COPY`、写操作、递归查询和未列入平台函数白名单的函数会被拒绝；文件范围应通过页面的查询目标选择，而不是写入 SQL。
