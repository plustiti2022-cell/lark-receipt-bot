from datetime import datetime, timedelta, timezone
import json
import logging
import queue
import threading
import time
from zipfile import ZipFile

from .api import LarkAPI
from .files import UserError
from .jobs import FINISH_BATCH


LOG = logging.getLogger('receipt_bot')
MAX_ARCHIVE_BYTES = 30_000_000
CARD_ACTIONS = {'finish', 'retry', 'partial'}


def interactive_card(title, color, elements):
    return {
        'schema': '2.0', 'config': {'update_multi': True},
        'header': {'template': color, 'title': {'tag': 'plain_text', 'content': title}},
        'body': {'elements': elements},
    }


def batch_card(batch):
    counts = batch['counts']
    state = batch['state']
    received = sum(counts.values())
    ready = counts.get('ready', 0) + counts.get('done', 0)
    failed = counts.get('failed', 0)
    waiting = counts.get('pending', 0) + counts.get('processing', 0)
    statuses = {
        'open': '收件中，请继续发送票据图片或 PDF。',
        'sealed': '已完成上传，正在等待本批文件处理完毕。',
        'sending': '正在打包并回传。',
        'send_failed': '压缩包回传失败，请重试。',
        'done': '压缩包已回传到此对话。',
    }
    status = statuses[state]
    if state == 'sealed' and not waiting and failed and not batch['partial']:
        status = '本批有文件处理失败。可以重试，或打包已完成的文件并结束本批。'
    summary = f'已收到 {received} 个文件 · 已处理 {ready} 个'
    if waiting:
        summary += f' · 待处理 {waiting} 个'
    if failed:
        summary += f' · 失败 {failed} 个'
    if counts.get('skipped'):
        summary += f' · 未打包 {counts["skipped"]} 个'

    elements = [{'tag': 'markdown', 'content': f'**{summary}**\n{status}'}]
    actions = []
    if state == 'open':
        actions.append(('finish', FINISH_BATCH, 'primary'))
    if state in ('open', 'sealed') and failed and not batch['partial']:
        actions.append(('retry', '重试失败文件', 'default'))
    if state == 'sealed' and failed and ready and not waiting and not batch['partial']:
        actions.append(('partial', '打包已完成并结束', 'default'))
    if state == 'send_failed':
        actions.append(('retry', '重试回传', 'primary'))
    for action, label, style in actions:
        elements.append({
            'tag': 'button', 'type': style, 'text': {'tag': 'plain_text', 'content': label},
            'behaviors': [{'type': 'callback', 'value': {'receipt_batch': batch['id'], 'action': action}}],
        })
    return interactive_card('票据收件', 'blue', elements)


def completion_card(batch):
    counts = batch['counts']
    packages = len(json.loads(batch['manifest']))
    lines = [f'共收到 {sum(counts.values())} 个文件，**成功处理 {counts.get("done", 0)} 个**。']
    if counts.get('skipped'):
        lines.append(f'有 {counts["skipped"]} 个文件处理失败，未打包。')
    lines.extend([
        f'已回传 {packages} 个 ZIP 压缩包。',
        '**本批文件的本地副本已删除**，包括原始附件、改名副本和压缩包。',
    ])
    return interactive_card('本批处理结果', 'green', [{'tag': 'markdown', 'content': '\n'.join(lines)}])


def create_archives(work, batch, files, limit=MAX_ARCHIVE_BYTES):
    # Store entries uncompressed so the size can be bounded before creating a ZIP.
    groups = [[]]
    used_names = set()
    size = 22  # ZIP end-of-central-directory record.
    for index, job in enumerate(files, 1):
        path = work / job['id'] / job['output_name']
        name = path.name
        while name.casefold() in used_names:
            name = f'{index}_{name}'
        used_names.add(name.casefold())
        entry_size = path.stat().st_size + 76 + 2 * len(name.encode('utf-8'))
        if entry_size + 22 > limit:
            raise UserError('单个文件超过压缩包上传上限，请拆分后重发。')
        if size + entry_size > limit:
            groups.append([])
            size = 22
        groups[-1].append((path, name))
        size += entry_size

    destination = work / batch['id']
    destination.mkdir(parents=True, exist_ok=True)
    day = datetime.fromtimestamp(batch['created'], timezone(timedelta(hours=8))).date().isoformat()
    manifest = []
    for number, group in enumerate(groups, 1):
        suffix = f'_{number:02d}' if len(groups) > 1 else ''
        name = f'{day}_报销票据{suffix}.zip'
        path = destination / name
        temporary = path.with_suffix('.part')
        with ZipFile(temporary, 'w') as archive:
            for source, entry in group:
                archive.write(source, entry)
        temporary.replace(path)
        manifest.append({'name': name})
    return manifest


class BatchWorker(threading.Thread):
    def __init__(self, config, store):
        super().__init__(name='receipt-batches', daemon=True)
        self.config, self.store = config, store
        self.api = LarkAPI(config)
        self.stop_event = threading.Event()
        self.notices = queue.SimpleQueue()

    def receive_menu(self, event, event_id):
        key = event.get('event_key')
        sender = ((event.get('operator') or {}).get('operator_id') or {}).get('open_id')
        actions = {self.config.batch_start_menu_key: 'start', self.config.batch_finish_menu_key: 'finish'}
        action = actions.get(key)
        if not sender or not action:
            return
        notice = self.store.batch_action(action, sender, event_id='menu:' + event_id if event_id else None)
        if notice:
            self.notices.put((sender, notice, 'menu:' + (event_id or str(time.time_ns()))))

    def receive_card(self, event, event_id):
        value = (event.get('action') or {}).get('value') or {}
        context = event.get('context') or {}
        sender = (event.get('operator') or {}).get('open_id')
        card = context.get('open_message_id')
        batch = value.get('receipt_batch')
        action = value.get('action')
        if not all(isinstance(field, str) and field for field in (sender, card, batch, action)) or action not in CARD_ACTIONS:
            return
        return self.store.batch_action(action, sender, chat_id=context.get('open_chat_id'), batch_id=batch,
                                       card_id=card, event_id='card:' + event_id if event_id else None)

    def update_card(self, batch):
        card = batch_card(batch)
        try:
            if batch['card_id']:
                self.api.update_card(batch['card_id'], card)
                self.store.record_card(batch, batch['card_id'], batch['chat_id'])
            else:
                message = self.api.send_private(batch['sender'], 'interactive', card, batch['id'] + ':card')
                self.store.record_card(batch, message['message_id'], message.get('chat_id'))
        except Exception as exc:
            self.store.defer_card(batch['id'])
            LOG.warning('Batch card update failed (%s)', type(exc).__name__)

    def deliver(self, batch):
        identity = batch['id']
        work = self.config.data / 'work'
        try:
            if batch['manifest']:
                manifest = json.loads(batch['manifest'])
            else:
                manifest = create_archives(work, batch, self.store.ready_files(identity))
                self.store.save_manifest(identity, manifest)
            for index, part in enumerate(manifest, 1):
                if part.get('message_id'):
                    continue
                if not part.get('file_key'):
                    part['file_key'] = self.api.upload(work / identity / part['name'])
                    self.store.save_manifest(identity, manifest)
                response = self.api.send_private(batch['sender'], 'file', {'file_key': part['file_key']},
                                                 f'{identity}:zip:{index}')
                part['message_id'] = response['message_id']
                self.store.save_manifest(identity, manifest)
        except Exception as exc:
            LOG.error('Batch delivery failed (%s)', type(exc).__name__)
            self.store.finish_delivery(identity, success=False)
            return
        self.store.finish_delivery(identity, success=True)
        self.store.cleanup_delivered(work)

    def send_receipt(self, batch):
        identity = batch['id']
        try:
            message = self.api.send_private(batch['sender'], 'interactive', completion_card(batch), identity + ':receipt')
            self.store.record_receipt(identity, message['message_id'])
        except Exception as exc:
            self.store.defer_receipt(identity)
            LOG.warning('Batch completion card failed (%s)', type(exc).__name__)

    def run(self):
        next_cleanup = 0
        while not self.stop_event.is_set():
            try:
                if time.monotonic() >= next_cleanup:
                    next_cleanup = time.monotonic() + 60
                    self.store.cleanup_delivered(self.config.data / 'work')
                try:
                    sender, notice, phase = self.notices.get_nowait()
                    self.api.send_private(sender, 'text', {'text': notice}, phase)
                except queue.Empty:
                    pass
                batch = self.store.next_card()
                if batch:
                    self.update_card(batch)
                batch = self.store.claim_delivery()
                if batch:
                    self.deliver(batch)
                receipt = self.store.next_receipt()
                if receipt:
                    self.send_receipt(receipt)
            except Exception as exc:
                LOG.warning('Batch worker failed (%s)', type(exc).__name__)
            self.stop_event.wait(.5)
