import fs from 'node:fs/promises';
import path from 'node:path';
import { SpreadsheetFile, Workbook } from '@oai/artifact-tool';

const sourceRoot = '/Users/nero/workingDir/devtools/dataset_detect_platform/reference/samp_dataset_dir';
const outputPath = '/Users/nero/workingDir/devtools/dataset_detect_platform/reference/开发机数据集血缘导入测试.xlsx';
const previewDir = '/tmp/codex-lineage-workbook-preview';
const p = relative => path.join(sourceRoot, relative);
const s = (category, language, dataset, version, subset, dir, source = '', flags = {}, note = '') =>
  ({ category, language, dataset, version, subset, dir, source, flags, note });

// These are illustrative processing chains over real local directories, not actual run logs.
// The dataset field names each chain's original input and intentionally does not match registry names.
const independentSpecs = [
  s('预训练语料', '中文', '采集批次-F', '原始入库', '全量', '01_fineweb_edu_zh', '', {}, '演示性处理链，非实际任务运行记录。'),
  s('预训练语料', '中文', '采集批次-F', '原始入库->教育网页分片', 'data',
    '01_fineweb_edu_zh/data', '01_fineweb_edu_zh', { base: '是' },
    '当前目录存在，但未注册为独立数据集，用于验证未命中和人工创建入口。'),
  s('预训练语料', '英文', '采集批次-D', '原始入库', '全量', '02_dclm_baseline_shards'),
  s('后训练语料', '多语言', '对话原始包-S', '原始入库', '全量', '08_dialogue_sft_flat'),
];

const compositeSpecs = [
  s('指令数据', '多语言', '指令原始包-I', '原始入库', '全量', '03_opendatalab_instruction_mix', '', {}, '演示性处理链，非实际任务运行记录。'),
  s('指令数据', '英文', '指令原始包-I', '原始入库->英文子集整理', 'en',
    '03_opendatalab_instruction_mix/data/en', '03_opendatalab_instruction_mix', { base: '是' }),
  s('指令数据', '英文', '指令原始包-I', '原始入库->英文子集整理->难度 level_1', 'en / level_1',
    '03_opendatalab_instruction_mix/data/en/level_1', '03_opendatalab_instruction_mix/data/en', { base: '是' }),
  s('指令数据', '英文', '指令原始包-I', '原始入库后先整理英文，再挑选 level_2 难度', 'en / level_2',
    '03_opendatalab_instruction_mix/data/en/level_2', '03_opendatalab_instruction_mix/data/en', { base: '是' },
    '版本说明为自然语言，但来源目录仍精确指向英文子集这一步的产出。'),
  s('指令数据', '中文', '指令原始包-I', '原始入库->中文子集整理', 'zh',
    '03_opendatalab_instruction_mix/data/zh', '03_opendatalab_instruction_mix', { base: '是' }),
  s('指令数据', '中文', '指令原始包-I', '原始入库->中文子集整理->难度 level_3', 'zh / level_3',
    '03_opendatalab_instruction_mix/data/zh/level_3', '03_opendatalab_instruction_mix/data/zh', { base: '是' }),

  s('数学推理', '多语言', '数学原始包-M', '原始入库', '全量', '04_math_reasoning_levels'),
  s('数学推理', '英文', '数学原始包-M', '原始入库->英文代数归集', 'en / algebra',
    '04_math_reasoning_levels/subsets/en/algebra', '04_math_reasoning_levels', { base: '是' },
    '保存路径是注册数据集的上级目录，用于测试向下钻取关联。'),
  s('数学推理', '英文', '数学原始包-M', '原始入库->英文代数归集->难度 level_2', 'en / algebra / level_2',
    '04_math_reasoning_levels/subsets/en/algebra/level_2', '04_math_reasoning_levels/subsets/en/algebra', { ppl: '是' }),

  s('法律语料', '中文', '法律原始包-L', '原始入库', '全量', '05_legal_corpus_zh_zstd'),
  s('法律语料', '中文', '法律原始包-L', '原始入库->案件类型归档', 'cases',
    '05_legal_corpus_zh_zstd/data/cases', '05_legal_corpus_zh_zstd', { base: '是' }),
  s('法律语料', '中文', '法律原始包-L', '原始入库->案件类型归档->问答抽取', 'qa',
    '05_legal_corpus_zh_zstd/data/qa', '05_legal_corpus_zh_zstd/data/cases', { trace: '是' }),

  s('新闻分类', '多语言', '新闻原始包-N', '原始入库', '全量', '06_multilingual_news_topics'),
  s('新闻分类', '英文', '新闻原始包-N', '原始入库->英文科技主题归集', 'en / technology',
    '06_multilingual_news_topics/data/en/technology', '06_multilingual_news_topics', { base: '是' }),
  s('新闻分类', '中文', '新闻原始包-N', '原始入库->中文金融主题归集', 'zh / finance',
    '06_multilingual_news_topics/data/zh/finance', '06_multilingual_news_topics', { base: '是' }),

  s('代码指令', '多语言', '代码原始包-C', '原始入库', '全量', '07_code_instruction_languages'),
  s('代码指令', 'Python', '代码原始包-C', '原始入库->Python 困难题筛选', 'python / hard',
    '07_code_instruction_languages/python/hard', '07_code_instruction_languages', { trace: '是' }),
  s('代码指令', 'JavaScript', '代码原始包-C', '原始入库->JavaScript 简单题筛选', 'javascript / easy',
    '07_code_instruction_languages/javascript/easy', '07_code_instruction_languages', { base: '是' }),

  s('学术语料', '多语言', '论文原始包-A', '原始入库', '全量', '09_academic_abstracts_by_year'),
  s('学术语料', '英文', '论文原始包-A', '原始入库->计算机学科归档->2024 年分片', 'computer_science / 2024',
    '09_academic_abstracts_by_year/corpus/computer_science/2024', '09_academic_abstracts_by_year', { trace: '是' }),

  s('网页语料', '多语言', '网页抓取批次-W', '原始入库', 'raw / news', '10_messy_web_crawl_snapshot/raw/news'),
  s('网页语料', '多语言', '网页抓取批次-W', '原始入库->基础清洗->中等质量保留', 'cleaned / medium_quality',
    '10_messy_web_crawl_snapshot/cleaned/medium_quality', '10_messy_web_crawl_snapshot/raw/news', { base: '是' }),
  s('网页语料', '多语言', '网页抓取批次-W', '原始入库->基础清洗->高质量筛选', 'cleaned / high_quality',
    '10_messy_web_crawl_snapshot/cleaned/high_quality', '10_messy_web_crawl_snapshot/raw/news', { base: '是', ppl: '是' }),
];

const allSpecs = [...independentSpecs, ...compositeSpecs];
const outputDirs = new Set(allSpecs.map(spec => spec.dir));
for (const spec of allSpecs) {
  if (spec.source && !outputDirs.has(spec.source)) throw new Error(`Missing direct predecessor: ${spec.source}`);
  const storage = await fs.stat(p(spec.dir));
  if (!storage.isDirectory()) throw new Error(`Not a directory: ${spec.dir}`);
}

async function dirStats(dir) {
  let bytes = 0;
  let files = 0;
  const formats = new Set();
  const pending = [dir];
  while (pending.length) {
    const current = pending.pop();
    for (const entry of await fs.readdir(current, { withFileTypes: true })) {
      const target = path.join(current, entry.name);
      if (entry.isDirectory()) pending.push(target);
      else if (entry.isFile()) {
        files += 1;
        bytes += (await fs.stat(target)).size;
        const lower = entry.name.toLowerCase();
        for (const suffix of ['jsonl.zst', 'jsonl.zsd', 'parquet', 'jsonl', 'json', 'txt']) {
          if (lower.endsWith(`.${suffix}`)) { formats.add(suffix); break; }
        }
      }
    }
  }
  const units = ['B', 'KB', 'MB', 'GB'];
  let number = bytes;
  let unit = 0;
  while (number >= 1024 && unit < units.length - 1) { number /= 1024; unit += 1; }
  return { size: `${number.toFixed(unit ? 1 : 0)} ${units[unit]}`, files,
           format: [...formats].join(' / ') || '其他' };
}

async function materialize(spec) {
  const stats = await dirStats(p(spec.dir));
  return [spec.category, spec.language, spec.dataset, spec.version, spec.subset,
          stats.format, stats.size, p(spec.dir), spec.source ? p(spec.source) : '',
          spec.flags.base || '', spec.flags.ppl || '', spec.flags.minhash || '', '',
          spec.flags.exact || '', spec.flags.trace || '', spec.flags.orgHash || '',
          spec.flags.xxhash || '', spec.flags.fingerprint || '', spec.flags.minhashFingerprint || '',
          `${spec.note ? `${spec.note} ` : ''}当前目录统计：${stats.files} 个文件。`];
}

const headers1 = ['分类', '语言', '数据集名', '版本说明', '子数据集说明', '格式', '文件大小',
  '保存路径（开发机目录）', '原始来源目录', '质量评分', '', '去重计算', '', '',
  '追踪标签', '', '', '是否抽取指纹', '', '备注'];
const headers2 = ['', '', '', '', '', '', '', '', '', '是否“常规op评分”', '是否计算ppl',
  '是否“minhash去重”', 'minhash去重留存比', '是否精确去重', 'traceid', 'org_doc_hash',
  'strnormal_xxhash64', 'strnormal_xxhash64指纹', 'minhash指纹', ''];

function mergeGroups(sheet, rows) {
  let start = 0;
  while (start < rows.length) {
    let end = start;
    while (end + 1 < rows.length && rows[end + 1][2] === rows[start][2]) end += 1;
    if (end > start) {
      for (const col of ['A', 'C']) sheet.mergeCells(`${col}${start + 3}:${col}${end + 3}`);
    }
    start = end + 1;
  }
}

function buildSheet(workbook, name, rows) {
  const sheet = workbook.worksheets.add(name);
  sheet.showGridLines = false;
  sheet.getRange('A1:T2').values = [headers1, headers2];
  if (rows.length) sheet.getRange(`A3:T${rows.length + 2}`).values = rows;
  for (const region of ['J1:K1', 'L1:N1', 'O1:Q1', 'R1:S1']) sheet.mergeCells(region);
  mergeGroups(sheet, rows);
  const used = sheet.getRange(`A1:T${rows.length + 2}`);
  used.format.font = { name: 'Arial', size: 10, color: '#26384C' };
  used.format.verticalAlignment = 'center';
  sheet.getRange('A1:T2').format = {
    fill: '#DCE8F8',
    font: { name: 'Arial', size: 10, bold: true, color: '#203A5F' },
    horizontalAlignment: 'center', verticalAlignment: 'center', wrapText: true,
    borders: { preset: 'all', style: 'thin', color: '#AFC2D8' },
  };
  sheet.getRange(`A3:T${rows.length + 2}`).format.borders = {
    insideHorizontal: { style: 'thin', color: '#E3E9F0' },
    bottom: { style: 'thin', color: '#C9D5E2' },
  };
  sheet.getRange(`D3:E${rows.length + 2}`).format.wrapText = true;
  sheet.getRange(`H3:I${rows.length + 2}`).format.wrapText = true;
  sheet.getRange(`T3:T${rows.length + 2}`).format.wrapText = true;
  sheet.getRange(`A3:C${rows.length + 2}`).format.font = { name: 'Arial', size: 10, bold: true, color: '#26384C' };
  sheet.getRange(`J3:S${rows.length + 2}`).format.horizontalAlignment = 'center';
  for (const row of rows.keys()) sheet.getRange(`A${row + 3}:T${row + 3}`).format.rowHeight = 40;
  sheet.getRange('A1:T2').format.rowHeight = 28;
  const widths = [14, 10, 28, 46, 30, 16, 12, 52, 52, 14, 12, 14, 14, 14, 10, 14, 18, 18, 14, 38];
  widths.forEach((width, index) => sheet.getRangeByIndexes(0, index, rows.length + 2, 1).format.columnWidth = width);
  sheet.freezePanes.freezeRows(2);
  sheet.freezePanes.freezeColumns(3);
  sheet.tabColor = name === '独立数据集' ? '#356FAE' : '#6593C4';
  return sheet;
}

await fs.mkdir(previewDir, { recursive: true });
const independentRows = await Promise.all(independentSpecs.map(materialize));
const compositeRows = await Promise.all(compositeSpecs.map(materialize));
const workbook = Workbook.create();
buildSheet(workbook, '独立数据集', independentRows);
buildSheet(workbook, '复合数据集', compositeRows);
workbook.recalculate();
for (const [name, rows] of [['独立数据集', independentRows], ['复合数据集', compositeRows]]) {
  const preview = await workbook.render({ sheetName: name, range: `A1:T${rows.length + 2}`, scale: 1, format: 'png' });
  await fs.writeFile(path.join(previewDir, `${name}.png`), new Uint8Array(await preview.arrayBuffer()));
}
const inspect = await workbook.inspect({ kind: 'workbook,sheet,table', maxChars: 3500,
  tableMaxRows: 5, tableMaxCols: 20, tableMaxCellChars: 100 });
console.log(inspect.ndjson);
const errors = await workbook.inspect({ kind: 'match',
  searchTerm: '#REF!|#DIV/0!|#VALUE!|#NAME\\?|#N/A|#NUM!|#NULL!|#SPILL!|#CALC!',
  options: { useRegex: true, maxResults: 100 }, summary: 'final formula error scan' });
console.log(errors.ndjson);
const output = await SpreadsheetFile.exportXlsx(workbook);
await output.save(outputPath);
console.log(outputPath);
