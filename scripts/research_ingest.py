"""Validate evidence-backed batches and merge them into the SQLite model library."""

from contextlib import closing
import json
from urllib.parse import urlsplit

from model_research_sync import FIELDS, LINKS, MULTI, dump, open_database, strings, text_value
from research_sources import channel_url, https_url


MODALITIES = '文本 图像 音频 视频'
VOCABULARY = {field: set(values.split()) for field, values in {
    'channel_types': '官方 聚合 评测 论文', 'collection_targets': '原生模型 模型变体 Benchmark',
    'variant_type': '量化 微调 继续训练 偏好对齐 蒸馏 剪枝 适配器 合并 格式转换',
    'input_modalities': MODALITIES, 'output_modalities': MODALITIES + ' 向量 分数',
    'runtimes': ('Transformers llama.cpp vLLM SGLang TensorRT-LLM Diffusers '
                 'DiffSynth-Studio LiteRT PyTorch PaddlePaddle ESPnet'),
    'precisions': 'FP32 BF16 FP16 FP8 FP4 TF32 INT8 INT4 Q8_0 Q6_K Q5_K_M Q4_K_M NVFP4 MXFP4',
    'task_types': ('基座 通用 推理 代码 数学 Agent 翻译 向量 重排序 分类与决策 评测与安全 '
                   'OCR 视觉感知 图像生成 图像编辑 视频生成 语音识别 语音合成'),
    'license': ('Apache-2.0 MIT BSD-2-Clause BSD-3-Clause CC-BY-4.0 CC-BY-NC-4.0 '
                'CC-BY-NC-SA-4.0 Llama-3.1 Llama-3.2 Llama-3.3 专有 未声明'),
}.items()}
VOCABULARY['runtimes'].add('ONNX Runtime')


def required_text(row, key):
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{key} 应为非空文本。')
    return value.strip()


def values_for(table, row):
    values = {}
    for column in FIELDS[table]:
        if column not in row or column in LINKS or row[column] is None:
            continue
        if column in MULTI:
            value = strings(row[column])
            options = set(value)
        else:
            value = text_value(column, row[column])
            options = {value} if value else set()
        if column in VOCABULARY and options - VOCABULARY[column]:
            raise ValueError(f'{FIELDS[table][column]} 有词表外取值：{sorted(options - VOCABULARY[column])}')
        if value:
            values[column] = https_url(value) if column == 'url' else value
    return values


def find(db, table, key):
    if table == 'models':
        return db.execute('SELECT * FROM models WHERE name = ? AND version = ?', key).fetchone()
    return db.execute(f'SELECT * FROM {table} WHERE name = ?', key).fetchone()


def key_for(table, row):
    name = required_text(row, 'name')
    return (name, required_text(row, 'version')) if table == 'models' else (name,)


def insert(db, table, values):
    placeholders = ', '.join('?' for _ in values)
    data = [dump(value) if column in MULTI else value for column, value in values.items()]
    return db.execute(f'INSERT INTO {table} ({", ".join(values)}) VALUES ({placeholders})', data).lastrowid


def report_issue(report, table, key, source, **details):
    report['issues'].append({'table': table, 'key': key, 'source_url': source, **details})


def resolved_limitations(existing, patch):
    labels = {FIELDS['models'][column] for column in patch if column in FIELDS['models']}
    lines = []
    for line in existing.splitlines():
        fields, separator, reason = line.partition('｜')
        if separator:
            remaining = [field for field in fields.split('、') if field not in labels]
            if remaining:
                lines.append('、'.join(remaining) + separator + reason)
        else:
            lines.append(line)
    return '\n'.join(lines) or None


def equivalent_urls(current, proposed):
    previous, incoming = urlsplit(current), urlsplit(proposed)
    return (previous._replace(netloc=previous.netloc.lower(), path=previous.path or '/')
            == incoming._replace(netloc=incoming.netloc.lower(), path=incoming.path or '/'))


def merge_row(db, table, key, values, source, report):
    existing = find(db, table, key)
    if not existing:
        row_id = insert(db, table, values)
        report['created'][table] += 1
        return row_id
    patch = {}
    for column, value in values.items():
        current = existing[column]
        if column in MULTI and current:
            current = strings(json.loads(current))
        if not current:
            patch[column] = value
        elif current != value and not (column == 'url' and equivalent_urls(current, value)):
            report_issue(report, table, key, source, field=column, stored=current, proposed=value)
    if table == 'models' and existing['limitations'] and patch:
        shortened = resolved_limitations(existing['limitations'], patch)
        if shortened != existing['limitations']:
            patch['limitations'] = shortened
    if patch:
        arguments = [dump(value) if column in MULTI else value for column, value in patch.items()]
        db.execute(f'UPDATE {table} SET ' + ', '.join(f'{column} = ?' for column in patch)
                   + ' WHERE id = ?', (*arguments, existing['id']))
        report['updated'][table] += 1
    return existing['id']


def model_values(db, row, source, report):
    values = values_for('models', row)
    publisher = row.get('publisher')
    if publisher is None:
        return values
    if isinstance(publisher, str):
        name = required_text({'name': publisher}, 'name')
        existing = find(db, 'publishers', (name,))
        if not existing:
            raise ValueError(f'发布方「{name}」未入库。可使用包含 name 和可选 url 的发布方对象。')
        values['publisher_id'] = existing['id']
    else:
        validate_object(publisher, {'name', 'url'})
        key = key_for('publishers', publisher)
        values['publisher_id'] = merge_row(db, 'publishers', key, values_for('publishers', publisher), source, report)
    return values


def validate_object(row, allowed):
    if not isinstance(row, dict):
        raise ValueError('入库批次的每条记录应为 JSON 对象。')
    if row.keys() - allowed:
        raise ValueError(f'批次含未知字段：{sorted(row.keys() - allowed)}')


def batch_records(batch, table):
    validate_object(batch, {'channels', 'models'})
    rows = batch.get(table, [])
    if not isinstance(rows, list):
        raise ValueError(f'{table} 应为数组。')
    for row in rows:
        allowed = set(FIELDS[table]) - LINKS.keys() | {'source_url'}
        if table == 'models':
            allowed |= {'channel', 'publisher', 'parents'}
        validate_object(row, allowed)
        yield key_for(table, row), https_url(required_text(row, 'source_url')), row


def add_parents(db, key, model_id, parent_keys, source, report):
    current = {row['parent_model_id'] for row in db.execute(
        'SELECT parent_model_id FROM model_parents WHERE model_id = ?', (model_id,))}
    parent_ids = set()
    for parent_key in parent_keys:
        parent = find(db, 'models', parent_key)
        if not parent or parent['id'] == model_id:
            report_issue(report, 'models', key, source, field='parents', unresolved=parent_key)
            return
        parent_ids.add(parent['id'])
    if current and current != parent_ids:
        report_issue(report, 'models', key, source, field='parents', stored=sorted(current), proposed=parent_keys)
    elif not current:
        db.executemany('INSERT INTO model_parents VALUES (?, ?)', ((model_id, parent_id) for parent_id in parent_ids))
        report['links']['parents'] += len(parent_ids)


def merge_batches(db, reviewed, automatic):
    report = {'created': dict.fromkeys(FIELDS, 0), 'updated': dict.fromkeys(FIELDS, 0),
              'links': {'channels': 0, 'parents': 0}, 'issues': []}
    for key, source, row in batch_records(reviewed, 'channels'):
        url_key = channel_url(row.get('url'))
        existing = find(db, 'channels', key)
        if not existing and url_key and any(channel_url(other['url']) == url_key for other in db.execute(
                'SELECT url FROM channels')):
            report_issue(report, 'channels', key, source, field='url', reason='该入口已在渠道表登记，请核对名称。')
            continue
        merge_row(db, 'channels', key, values_for('channels', row), source, report)

    model_urls = {}
    for stored in db.execute('SELECT name, version, url FROM models WHERE url IS NOT NULL'):
        model_urls.setdefault(channel_url(stored['url']), set()).add((stored['name'], stored['version']))
    pending_parents = []
    for batch, auto in ((reviewed, False), (automatic, True)):
        for key, source, row in batch_records(batch, 'models'):
            channel = required_text(row, 'channel')
            channel_record = find(db, 'channels', (channel,))
            if not channel_record:
                raise ValueError(f'渠道「{channel}」未入库。')
            url_key = channel_url(row.get('url'))
            known_keys = model_urls.get(url_key, set())
            if auto and known_keys - {key}:
                report_issue(report, 'models', key, source, field='url', stored=sorted(known_keys),
                             reason='同一模型链接在库内已有其他名称或版本，请核对。')
                continue
            values = model_values(db, row, source, report)
            existing = find(db, 'models', key)
            if auto and existing and values.get('limitations'):
                filled = {column for column in FIELDS['models'] if column not in ('channels', 'parents')
                          and (existing[column] or values.get(column))}
                remaining = resolved_limitations(values.pop('limitations'), filled)
                if remaining:
                    values['limitations'] = remaining
            model_id = merge_row(db, 'models', key, values, source, report)
            if url_key:
                model_urls.setdefault(url_key, set()).add(key)
            report['links']['channels'] += db.execute(
                'INSERT INTO model_channels VALUES (?, ?) ON CONFLICT DO NOTHING',
                (model_id, channel_record['id'])).rowcount
            if row.get('parents'):
                if not isinstance(row['parents'], list):
                    raise ValueError('parents 应为名称和版本组成的记录数组。')
                for parent in row['parents']:
                    validate_object(parent, {'name', 'version'})
                pending_parents.append((key, model_id, [key_for('models', parent) for parent in row['parents']], source))
    for args in pending_parents:
        add_parents(db, *args, report)
    return report


def ingest(path, reviewed, automatic=None, dry_run=False):
    with closing(open_database(path, 'rw')) as db, db:
        db.execute('BEGIN IMMEDIATE')
        result = merge_batches(db, reviewed, automatic or {})
        if dry_run:
            db.rollback()
        return result
