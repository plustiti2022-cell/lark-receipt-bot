from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import httpx
import lark_oapi as lark
from PIL import Image

from receipt_bot.api import LarkAPI
from receipt_bot.batches import BatchWorker, create_archives
from receipt_bot.config import Config
from receipt_bot.jobs import Store, Worker
from receipt_bot.main import event_dispatcher


class BatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.work = self.root / 'work'
        self.config = Config('cli_test', 'test', 'https://open.larksuite.com', 'https://model.test/v1', 'test', 'vision', data=self.root)
        self.store = Store(self.root / 'jobs.sqlite3')
        self.worker = Worker(self.config, self.store, {})
        self.batches = BatchWorker(self.config, self.store)
        self.addCleanup(self.worker.api.client.close)
        self.addCleanup(self.batches.api.client.close)
        self.worker.api = Mock()
        self.batches.api = Mock()
        self.worker.model = Mock()
        self.worker.model.recognize.return_value = json.dumps({
            'items': [{'date': '2026-11-12', 'amount': '12.00', 'currency': 'HKD', 'subject': '交通费'}],
        })
        image = BytesIO()
        Image.new('RGB', (30, 30), 'white').save(image, format='PNG')
        self.image = image.getvalue()

        def download(_message, resource, _kind, destination):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b'invalid' if resource == 'bad' else self.image)

        self.worker.api.download.side_effect = download
        self.batches.api.send_private.side_effect = lambda sender, *_: {
            'message_id': 'response-' + sender, 'chat_id': 'chat-' + sender,
        }
        self.batches.api.upload.return_value = 'file-key'
        self.dispatcher = event_dispatcher(lark, self.worker, self.batches)

    def dispatch(self, kind, identity, event):
        envelope = {'schema': '2.0', 'header': {'event_type': kind, 'event_id': identity}, 'event': event}
        return self.dispatcher._do_without_validation(json.dumps(envelope).encode())

    def message(self, sender, identity, kind, value):
        content = {'text': value} if kind == 'text' else {'image_key': value}
        return self.dispatch('im.message.receive_v1', 'event-' + identity, {
            'sender': {'sender_type': 'user', 'sender_id': {'open_id': sender}},
            'message': {'chat_type': 'p2p', 'chat_id': 'chat-' + sender, 'message_id': identity,
                        'message_type': kind, 'content': json.dumps(content)},
        })

    def click(self, batch, sender, action, event_id):
        return self.dispatch('card.action.trigger', event_id, {
            'operator': {'open_id': sender},
            'context': {'open_chat_id': 'chat-' + sender, 'open_message_id': 'response-' + batch['sender']},
            'action': {'tag': 'button', 'value': {'receipt_batch': batch['id'], 'action': action}},
        })

    def test_menu_and_card_keep_two_users_separate(self):
        self.dispatch('application.bot.menu_v6', 'menu-a', {
            'event_key': 'start_batch', 'operator': {'operator_id': {'open_id': 'alice'}},
        })
        alice = self.store.next_card()
        self.batches.update_card(alice)
        card = self.batches.api.send_private.call_args.args[2]
        self.assertEqual(card['body']['elements'][1]['text']['content'], '完成上传')

        self.message('bob', 'start-b', 'text', '开始收件')
        self.message('alice', 'a1', 'image', 'image-a1')
        self.message('bob', 'b1', 'image', 'image-b1')
        self.message('alice', 'a2', 'image', 'image-a2')
        self.message('alice', 'a2', 'image', 'image-a2')
        for _ in range(3):
            self.worker.process(self.store.claim())
        self.assertEqual(self.worker.model.recognize.call_count, 3)
        self.worker.api.reply.assert_not_called()
        self.assertIsNone(self.store.claim_delivery())

        denied = self.click(alice, 'bob', 'finish', 'wrong-owner')
        self.assertIn('无法操作', denied.toast.content)
        self.assertIsNone(self.store.claim_delivery())
        self.assertIsNone(self.click(alice, 'alice', 'finish', 'close-a').toast)
        batch = self.store.claim_delivery()
        self.assertEqual(batch['sender'], 'alice')

        def upload(path):
            with ZipFile(path) as archive:
                self.assertEqual(len(set(archive.namelist())), 2)
                for entry in archive.namelist():
                    self.assertEqual(archive.read(entry), self.image)
            return 'alice-zip'

        self.batches.api.upload.side_effect = upload
        self.batches.deliver(batch)
        self.assertEqual(self.batches.api.send_private.call_args.args[:3],
                         ('alice', 'file', {'file_key': 'alice-zip'}))
        self.assertEqual(self.store.counts(), {'done': 2, 'ready': 1})
        self.assertEqual(len(list(self.work.iterdir())), 1)
        with self.store.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(result) FROM jobs WHERE sender='alice'").fetchone()[0], 0)
        self.assertIsNone(self.store.claim_delivery())

    def test_batch_waits_for_processing_and_supports_partial_delivery(self):
        self.message('alice', 'start', 'text', '开始收件')
        batch = self.store.next_card()
        self.batches.update_card(batch)
        self.message('alice', 'a1', 'image', 'good')
        self.message('alice', 'a2', 'image', 'bad')
        self.message('alice', 'finish', 'text', '完成上传')
        self.assertIsNone(self.store.claim_delivery())

        self.worker.process(self.store.claim())
        self.worker.process(self.store.claim())
        self.assertIsNone(self.store.claim_delivery())
        self.assertIsNone(self.click(batch, 'alice', 'retry', 'retry-bad').toast)
        self.assertEqual(self.store.counts(), {'pending': 1, 'ready': 1})
        self.worker.process(self.store.claim())
        self.assertIsNone(self.click(batch, 'alice', 'partial', 'send-ready').toast)
        self.batches.deliver(self.store.claim_delivery())
        self.assertEqual(self.store.counts(), {'done': 1, 'skipped': 1})
        self.assertEqual(list(self.work.iterdir()), [])
        self.batches.send_receipt(self.store.next_receipt())
        sender, kind, card, _ = self.batches.api.send_private.call_args.args
        self.assertEqual((sender, kind), ('alice', 'interactive'))
        self.assertIn('成功处理 1 个', card['body']['elements'][0]['content'])
        self.assertIn('1 个文件处理失败，未打包', card['body']['elements'][0]['content'])
        self.assertIsNone(self.store.next_receipt())

    def test_completion_card_requires_successful_local_cleanup(self):
        self.message('alice', 'start', 'text', '开始收件')
        self.message('alice', 'receipt', 'image', 'good')
        self.worker.process(self.store.claim())
        self.message('alice', 'finish', 'text', '完成上传')
        batch = self.store.claim_delivery()
        self.assertIsNone(self.store.next_receipt())

        with patch.object(self.store, 'remove_work_folder', side_effect=PermissionError):
            self.batches.deliver(batch)
        self.assertEqual(self.batches.api.send_private.call_args.args[:2], ('alice', 'file'))
        self.assertIsNone(self.store.next_receipt())

        self.batches.store = Store(self.root / 'jobs.sqlite3')
        self.batches.store.cleanup_delivered(self.work)
        self.assertEqual(list(self.work.iterdir()), [])
        receipt = self.batches.store.next_receipt()
        self.batches.send_receipt(receipt)
        sender, kind, card, _ = self.batches.api.send_private.call_args.args
        self.assertEqual((sender, kind), ('alice', 'interactive'))
        self.assertIn('本批文件的本地副本已删除', card['body']['elements'][0]['content'])
        self.assertIsNone(self.batches.store.next_receipt())
        self.assertIsNone(self.batches.store.claim_delivery())

    def test_lark_private_card_send_and_update_contract(self):
        api = LarkAPI(self.config)
        api.client.close()
        self.message('alice', 'start', 'text', '开始收件')
        calls = []

        def respond(request):
            route = request.url.path
            if route.endswith('/tenant_access_token/internal'):
                return httpx.Response(200, json={'code': 0, 'tenant_access_token': 'mock-token'})
            self.assertEqual(request.headers['Authorization'], 'Bearer mock-token')
            body = json.loads(request.content)
            card = json.loads(body['content'])
            self.assertEqual(card['schema'], '2.0')
            self.assertTrue(card['config']['update_multi'])
            calls.append((request.method, route))
            if request.method == 'POST':
                self.assertEqual(request.url.params['receive_id_type'], 'open_id')
                self.assertEqual((body['receive_id'], body['msg_type']), ('alice', 'interactive'))
                return httpx.Response(200, json={'code': 0, 'data': {'message_id': 'card-id', 'chat_id': 'chat-alice'}})
            self.assertIn('已收到 1 个文件', card['body']['elements'][0]['content'])
            return httpx.Response(200, json={'code': 0})

        with httpx.Client(base_url=self.config.domain, transport=httpx.MockTransport(respond)) as client:
            api.client = client
            self.batches.api = api
            self.batches.update_card(self.store.next_card())
            self.message('alice', 'receipt', 'image', 'good')
            self.batches.update_card(self.store.next_card())
        self.assertEqual(calls, [('POST', '/open-apis/im/v1/messages'), ('PATCH', '/open-apis/im/v1/messages/card-id')])

    def test_restart_resumes_remaining_zip_messages(self):
        self.message('alice', 'start', 'text', '开始收件')
        for index in range(2):
            self.message('alice', f'a{index}', 'image', f'good{index}')
            self.worker.process(self.store.claim())
        self.message('alice', 'finish', 'text', '完成上传')
        batch = self.store.claim_delivery()
        files = self.store.ready_files(batch['id'])
        manifest = create_archives(self.work, batch, files, limit=400)
        self.assertEqual(len(manifest), 2)
        manifest[0].update(file_key='first-key', message_id='first-message')
        manifest[1].update(file_key='second-key')
        self.store.save_manifest(batch['id'], manifest)

        self.batches.store = Store(self.root / 'jobs.sqlite3')
        resumed = self.batches.store.claim_delivery()
        self.batches.api.send_private.side_effect = RuntimeError('temporary failure')
        self.batches.deliver(resumed)
        self.assertTrue((self.work / batch['id']).is_dir())
        self.assertEqual(self.batches.store.counts(), {'ready': 2})

        self.batches.store = Store(self.root / 'jobs.sqlite3')
        failed = self.batches.store.next_card()
        self.assertEqual(failed['state'], 'send_failed')
        self.batches.api.send_private.side_effect = None
        self.batches.api.send_private.return_value = {'message_id': 'second-message'}
        self.batches.update_card(failed)
        self.store.batch_action('retry', 'alice', batch_id=batch['id'], card_id='second-message')
        self.batches.api.send_private.reset_mock()
        self.batches.deliver(self.batches.store.claim_delivery())
        self.batches.api.upload.assert_not_called()
        self.batches.api.send_private.assert_called_once_with('alice', 'file', {'file_key': 'second-key'},
                                                               batch['id'] + ':zip:2')
        self.assertEqual(list(self.work.iterdir()), [])
