import hashlib
from contextlib import contextmanager
import json
import logging
import queue
from pathlib import Path
import shutil
import sqlite3
import threading
import time
import uuid

from .api import LarkAPI, Model
from .files import UserError, process_file, receipt_summary

LOG = logging.getLogger('receipt_bot')
START_BATCH = '开始收件'
FINISH_BATCH = '完成上传'
HELP = '请直接发送票据图片或 PDF。我会识别日期、金额、事项，按新名称返回原文件。\n需要集中打包时，请在单聊发送“开始收件”，传完后发送“完成上传”。\n识别不清的字段会标记“待确认”；一个 PDF 含多张票据时保留整份 PDF。\n处理单个文件失败可发送“重试”。'


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('''CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, message_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                sender TEXT NOT NULL, kind TEXT NOT NULL, resource TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', created REAL NOT NULL, updated REAL NOT NULL,
                result TEXT, file_key TEXT, reply_id TEXT, error TEXT)''')
            db.execute('CREATE TABLE IF NOT EXISTS controls (id TEXT PRIMARY KEY, created REAL NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY, sender TEXT NOT NULL, chat_id TEXT,
                state TEXT NOT NULL DEFAULT 'open', created REAL NOT NULL, updated REAL NOT NULL,
                card_id TEXT, revision INTEGER NOT NULL DEFAULT 1, card_revision INTEGER NOT NULL DEFAULT 0,
                card_retry_at REAL NOT NULL DEFAULT 0, partial INTEGER NOT NULL DEFAULT 0,
                manifest TEXT, cleaned INTEGER NOT NULL DEFAULT 0,
                receipt_id TEXT, receipt_retry_at REAL NOT NULL DEFAULT 0)''')
            columns = {column['name'] for column in db.execute('PRAGMA table_info(jobs)')}
            for column in ('batch_id', 'output_name'):
                if column not in columns:
                    db.execute(f'ALTER TABLE jobs ADD COLUMN {column} TEXT')
            db.execute('CREATE INDEX IF NOT EXISTS jobs_batch_state ON jobs(batch_id, state)')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS batches_open_sender ON batches(sender) WHERE state='open'")
            # The listening port prevents a second local instance from owning this database.
            db.execute("UPDATE jobs SET state='pending' WHERE state='processing'")
            db.execute("UPDATE batches SET state='sealed', revision=revision+1 WHERE state='sending'")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, message_id, chat_id, sender, kind, resource):
        return bool(self.enqueue_attachments(message_id, chat_id, sender, [(kind, resource)]))

    def enqueue_attachments(self, message_id, chat_id, sender, refs, *, private=False):
        now = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            batch = db.execute("SELECT id FROM batches WHERE sender=? AND state='open' AND (chat_id IS NULL OR chat_id=?)",
                               (sender, chat_id)).fetchone() if private else None
            batch_id = batch['id'] if batch else None
            added = 0
            for kind, resource in refs:
                identity = hashlib.sha256((message_id + ':' + resource).encode()).hexdigest()[:24]
                added += db.execute('''INSERT OR IGNORE INTO jobs
                    (id,message_id,chat_id,sender,kind,resource,created,updated,batch_id) VALUES(?,?,?,?,?,?,?,?,?)''',
                    (identity, message_id, chat_id, sender, kind, resource, now, now, batch_id)).rowcount
            if batch_id and added:
                db.execute('UPDATE batches SET chat_id=?, revision=revision+1, updated=? WHERE id=?',
                           (chat_id, now, batch_id))
            return added

    def claim(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM jobs WHERE state='pending' ORDER BY created LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE jobs SET state='processing', updated=? WHERE id=?", (time.time(), row['id']))
                return dict(row)

    def update(self, identity, **values):
        allowed = {'state', 'result', 'file_key', 'reply_id', 'error', 'output_name'}
        if not set(values) <= allowed:
            raise ValueError('Unsupported job field')
        values['updated'] = time.time()
        with self.connect() as db:
            db.execute('UPDATE jobs SET ' + ','.join(k + '=?' for k in values) + ' WHERE id=?', [*values.values(), identity])
            if values.get('state') in ('ready', 'failed'):
                db.execute('UPDATE batches SET revision=revision+1 WHERE id=(SELECT batch_id FROM jobs WHERE id=?)', (identity,))

    def accept_control(self, message_id):
        with self.connect() as db:
            return db.execute('INSERT OR IGNORE INTO controls VALUES(?,?)', (message_id, time.time())).rowcount == 1

    def retry_last(self, chat_id, sender):
        with self.connect() as db:
            row = db.execute("SELECT id FROM jobs WHERE state='failed' AND batch_id IS NULL AND chat_id=? AND sender=? ORDER BY updated DESC LIMIT 1", (chat_id, sender)).fetchone()
            if row:
                db.execute("UPDATE jobs SET state='pending',error=NULL,updated=? WHERE id=?", (time.time(), row['id']))
                return True
            return False

    def counts(self):
        with self.connect() as db:
            return dict(db.execute('SELECT state,COUNT(*) FROM jobs GROUP BY state').fetchall())

    @staticmethod
    def batch_counts(db, identity):
        return dict(db.execute('SELECT state,COUNT(*) FROM jobs WHERE batch_id=? GROUP BY state', (identity,)))

    def batch_action(self, action, sender, *, chat_id=None, batch_id=None, card_id=None, event_id=None):
        now = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if event_id and not db.execute('INSERT OR IGNORE INTO controls VALUES(?,?)', (event_id, now)).rowcount:
                return
            if batch_id:
                batch = db.execute('SELECT * FROM batches WHERE id=? AND sender=? AND card_id=?',
                                   (batch_id, sender, card_id)).fetchone()
                if not batch or (chat_id and batch['chat_id'] and batch['chat_id'] != chat_id):
                    return '无法操作这个收件批次。'
            else:
                batch = db.execute("SELECT * FROM batches WHERE sender=? AND state='open'", (sender,)).fetchone()
                if batch and chat_id and batch['chat_id'] and batch['chat_id'] != chat_id:
                    return '请在原单聊中操作这批票据。'

            if action == 'start':
                if batch:
                    return '已有一批正在收件，请继续上传图片或 PDF。'
                db.execute('INSERT INTO batches(id,sender,chat_id,created,updated) VALUES(?,?,?,?,?)',
                           (uuid.uuid4().hex, sender, chat_id, now, now))
                return
            if not batch:
                return '当前没有正在收件的批次，请先选择“开始收件”。'

            identity = batch['id']
            state = batch['state']
            counts = self.batch_counts(db, identity)
            if action == 'finish':
                if state != 'open':
                    return '本批已结束收件。'
                if not counts:
                    return '请先上传至少一个票据文件。'
                db.execute("UPDATE batches SET state='sealed', revision=revision+1, updated=? WHERE id=?", (now, identity))
            elif action == 'retry' and state == 'send_failed':
                db.execute("UPDATE batches SET state='sealed', revision=revision+1, updated=? WHERE id=?", (now, identity))
            elif action == 'retry' and state in ('open', 'sealed') and not batch['partial'] and counts.get('failed'):
                db.execute("UPDATE jobs SET state='pending',error=NULL,updated=? WHERE batch_id=? AND state='failed'", (now, identity))
                db.execute('UPDATE batches SET revision=revision+1, updated=? WHERE id=?', (now, identity))
            elif (action == 'partial' and state == 'sealed' and counts.get('ready') and counts.get('failed')
                  and not (counts.get('pending') or counts.get('processing'))):
                db.execute('UPDATE batches SET partial=1, revision=revision+1, updated=? WHERE id=?', (now, identity))
            else:
                return '当前状态无法执行此操作。'

    def next_card(self):
        with self.connect() as db:
            db.execute('BEGIN')
            batch = db.execute('''SELECT * FROM batches WHERE revision>card_revision AND card_retry_at<=?
                                ORDER BY updated LIMIT 1''', (time.time(),)).fetchone()
            if batch:
                return {**dict(batch), 'counts': self.batch_counts(db, batch['id'])}

    def record_card(self, batch, card_id, chat_id):
        with self.connect() as db:
            db.execute('''UPDATE batches SET card_id=?, chat_id=COALESCE(chat_id,?), card_revision=?, card_retry_at=0
                          WHERE id=?''', (card_id, chat_id, batch['revision'], batch['id']))

    def defer_card(self, identity):
        with self.connect() as db:
            db.execute('UPDATE batches SET card_retry_at=? WHERE id=?', (time.time() + 30, identity))

    def claim_delivery(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            batch = db.execute('''SELECT * FROM batches b WHERE b.state='sealed'
                AND EXISTS (SELECT 1 FROM jobs j WHERE j.batch_id=b.id AND j.state='ready')
                AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.batch_id=b.id
                    AND (j.state IN ('pending','processing') OR (j.state='failed' AND b.partial=0)))
                ORDER BY b.updated LIMIT 1''').fetchone()
            if batch:
                db.execute("UPDATE batches SET state='sending', revision=revision+1 WHERE id=?", (batch['id'],))
                return dict(batch)

    def ready_files(self, identity):
        with self.connect() as db:
            return db.execute("SELECT id,output_name FROM jobs WHERE batch_id=? AND state='ready' ORDER BY created,id",
                              (identity,)).fetchall()

    def save_manifest(self, identity, manifest):
        with self.connect() as db:
            db.execute('UPDATE batches SET manifest=? WHERE id=?', (json.dumps(manifest, ensure_ascii=False), identity))

    def finish_delivery(self, identity, *, success):
        now = time.time()
        with self.connect() as db:
            state = 'done' if success else 'send_failed'
            db.execute('UPDATE batches SET state=?, revision=revision+1, updated=? WHERE id=?', (state, now, identity))
            if success:
                db.execute("""UPDATE jobs SET state=CASE WHEN state='ready' THEN 'done' ELSE 'skipped' END,
                              result=NULL, output_name=NULL, error=NULL, updated=? WHERE batch_id=?""", (now, identity))

    def cleanup_delivered(self, root):
        with self.connect() as db:
            batches = db.execute("SELECT id FROM batches WHERE state='done' AND cleaned=0").fetchall()
        for batch in batches:
            identity = batch['id']
            with self.connect() as db:
                jobs = db.execute('SELECT id FROM jobs WHERE batch_id=?', (identity,)).fetchall()
                try:
                    for job in jobs:
                        self.remove_work_folder(root, job['id'])
                    self.remove_work_folder(root, identity)
                except OSError as exc:
                    LOG.warning('Batch local cleanup failed (%s)', type(exc).__name__)
                    continue
                db.execute('UPDATE batches SET cleaned=1 WHERE id=?', (identity,))

    def next_receipt(self):
        with self.connect() as db:
            db.execute('BEGIN')
            batch = db.execute("""SELECT * FROM batches WHERE state='done' AND cleaned=1 AND receipt_id IS NULL
                                  AND receipt_retry_at<=? ORDER BY updated LIMIT 1""", (time.time(),)).fetchone()
            if batch:
                return {**dict(batch), 'counts': self.batch_counts(db, batch['id'])}

    def record_receipt(self, identity, message_id):
        with self.connect() as db:
            db.execute('UPDATE batches SET receipt_id=? WHERE id=?', (message_id, identity))

    def defer_receipt(self, identity):
        with self.connect() as db:
            db.execute('UPDATE batches SET receipt_retry_at=? WHERE id=?', (time.time() + 30, identity))

    @staticmethod
    def remove_work_folder(root, identity):
        path = root / identity
        if path.parent.resolve() != root.resolve():
            raise OSError('Invalid receipt work directory')
        if path.is_dir():
            shutil.rmtree(path)
        if path.exists() or path.is_symlink():
            raise OSError('Receipt work directory could not be removed')

    def cleanup(self, root, hours):
        cutoff = time.time() - hours * 3600
        with self.connect() as db:
            rows = db.execute("SELECT id FROM jobs WHERE batch_id IS NULL AND state IN ('done','failed') AND updated<?", (cutoff,)).fetchall()
            for row in rows:
                self.remove_work_folder(root, row['id'])
                db.execute('DELETE FROM jobs WHERE id=?', (row['id'],))
            expired_batches = "SELECT id FROM batches WHERE state='done' AND cleaned=1 AND receipt_id IS NOT NULL AND updated<?"
            db.execute(f'DELETE FROM jobs WHERE batch_id IN ({expired_batches})', (cutoff,))
            db.execute(f'DELETE FROM batches WHERE id IN ({expired_batches})', (cutoff,))
            db.execute('DELETE FROM controls WHERE created<?', (cutoff,))


def attachments(kind, content):
    if kind == 'image' and content.get('image_key'):
        return [('image', content['image_key'])]
    if kind == 'file' and content.get('file_key'):
        return [('file', content['file_key'])]
    found = []
    def walk(value):
        if isinstance(value, dict):
            if value.get('tag') == 'img' and value.get('image_key'):
                pair = ('image', value['image_key'])
                if pair not in found:
                    found.append(pair)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    if kind == 'post':
        walk(content)
    return found


class Worker(threading.Thread):
    def __init__(self, config, store, runtime):
        super().__init__(name='receipt-worker', daemon=True)
        self.config, self.store, self.runtime = config, store, runtime
        self.stop_event = threading.Event()
        self.controls = queue.Queue(maxsize=100)
        self.api, self.model = LarkAPI(config), Model(config)

    def receive(self, event):
        # This callback only commits to the local queue; all API calls happen off the event loop.
        sender = event.get('sender', {})
        if sender.get('sender_type') != 'user':
            return
        message = event.get('message', {})
        mid, chat = message.get('message_id'), message.get('chat_id')
        uid = sender.get('sender_id', {}).get('open_id', '')
        if not mid or not chat or not uid:
            return
        try:
            content = json.loads(message.get('content', '{}'))
        except (ValueError, TypeError):
            return
        if not isinstance(content, dict):
            return
        private = message.get('chat_type') == 'p2p'
        refs = attachments(message.get('message_type'), content)
        if refs:
            added = self.store.enqueue_attachments(mid, chat, uid, refs, private=private)
            LOG.info('Attachment event queued (%d resources)', added)
        elif message.get('message_type') == 'text':
            text = str(content.get('text', '')).strip()
            action = {START_BATCH: 'start', FINISH_BATCH: 'finish'}.get(text) if private else None
            notice = None
            if action:
                notice = self.store.batch_action(action, uid, chat_id=chat, event_id=mid)
                if not notice:
                    return
            elif not self.store.accept_control(mid):
                return
            try:
                self.controls.put_nowait((mid, chat, uid, text, notice))
            except queue.Full:
                LOG.warning('Control queue is full')

    def run(self):
        last_cleanup = 0
        while not self.stop_event.is_set():
            self.runtime['worker_alive'] = True
            try:
                if time.time() - last_cleanup > 600:
                    self.store.cleanup(self.config.data / 'work', self.config.retention_hours)
                    last_cleanup = time.time()
                try:
                    mid, chat, uid, text, notice = self.controls.get_nowait()
                    if notice:
                        self.api.text(mid, notice)
                    elif text.lower() in ('retry', '重试'):
                        queued = self.store.retry_last(chat, uid)
                        self.api.text(mid, '已重新排队。' if queued else '没有找到你的失败任务，请重新发送票据。')
                    else:
                        self.api.text(mid, HELP)
                except queue.Empty:
                    pass
                job = self.store.claim()
                if job:
                    self.process(job)
                else:
                    self.stop_event.wait(.5)
            except Exception as exc:
                LOG.error('Worker loop error (%s)', type(exc).__name__)
                self.runtime['last_error'] = '后台任务循环异常，请检查运行日志。'
                self.stop_event.wait(2)
        self.runtime['worker_alive'] = False

    def process(self, job):
        identity = job['id']
        folder = self.config.data / 'work' / identity
        source = folder / 'source'
        try:
            self.runtime['processing'] = identity
            if not source.exists():
                self.api.download(job['message_id'], job['resource'], job['kind'], source)
            if job['result']:
                result = json.loads(job['result'])
                from .files import output_name, prepare
                _, _, extension = prepare(source, self.config.max_bytes, self.config.max_pages)
                target = folder / output_name(result, extension)
                if not target.exists():
                    shutil.copyfile(source, target)
            else:
                target, result = process_file(source, folder, self.model, self.config)
                self.runtime['last_used_model'] = self.model.used_model
                self.store.update(identity, result=json.dumps(result, ensure_ascii=False))
            if job['batch_id']:
                self.store.update(identity, state='ready', output_name=target.name, error=None)
                return
            key = job['file_key'] or self.api.upload(target)
            self.store.update(identity, file_key=key)
            reply_id = self.api.reply(job['message_id'], 'file', {'file_key': key}, identity + ':file')
            self.store.update(identity, reply_id=reply_id, state='done', error=None)
            self.runtime['last_error'] = None
            LOG.info('Receipt completed: %s (%d invoices)', identity, len(result['items']))
            # File delivery is the required result; a summary failure must not retry the file.
            try:
                summary = receipt_summary(result)
                if summary:
                    self.api.text(job['message_id'], summary, identity + ':summary')
            except Exception:
                LOG.warning('Optional summary delivery failed: %s', identity)
        except Exception as exc:
            error = str(exc) if isinstance(exc, UserError) else '处理失败，请检查网络或发送“重试”。'
            self.store.update(identity, state='failed', error=error)
            self.runtime['last_error'] = error
            LOG.error('Receipt failed: %s (%s)', identity, type(exc).__name__)
            if job['batch_id']:
                return
            try:
                self.api.text(job['message_id'], error, identity + ':error')
            except Exception:
                LOG.error('Could not deliver error notice: %s', identity)
        finally:
            self.runtime['processing'] = None
