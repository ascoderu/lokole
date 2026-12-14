from base64 import b64decode
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from hashlib import sha256
from io import BytesIO
from os import getenv
from random import choice
from string import ascii_letters
from unittest import TestCase
from unittest import skipUnless
from unittest.mock import Mock, patch, call

from cached_property import cached_property
from kombu import Connection
from kombu import Exchange
from kombu import Queue

from opwen_email_server import config
from opwen_email_server.mailers import AI_ADDRESS
from opwen_email_server.mailers.ai import AIEmailFormatter
from opwen_email_server.utils.pdf_generator import PDFGenerator
from opwen_email_server.config import QUEUE_BROKER
from libcloud.storage.types import ObjectDoesNotExistError

from opwen_email_server.services.ai_processing import AIProcessingLedger
from opwen_email_server.services.ai_delivery import AIDeliveryLedger
from opwen_email_server.integration.celery import celery as app
from opwen_email_server.integration.celery import send
from opwen_email_server.integration.celery import process_service_email
from opwen_email_server.integration.celery import enqueue_ai_reply
from opwen_email_server.integration.celery import send_ai_reply
from opwen_email_server.integration.celery import recover_ai_deliveries
from opwen_email_server.integration.celery import recover_ai_mailbox_indexing
from opwen_email_server.integration.celery import recover_ai_processing
from opwen_email_server.integration.celery import index_ai_reply_sent_for_mailbox
from opwen_email_server.integration.celery import index_ai_reply_received_for_mailbox
from opwen_email_server.integration.celery import _validated_ai_failure_recipient
from opwen_email_server.integration.celery import cleanup_sendgrid_webhook_receipts
from opwen_email_server.integration.celery import mark_stale_ai_workers
from opwen_email_server.integration.celery import task_routes
from opwen_email_server.integration import celery as celery_integration


class TransportTests(TestCase):
    exchange_name = getenv('KOMBU_EXCHANGE', 'testexchange')
    queue_name = getenv('KOMBU_QUEUE', 'testqueue')
    routing_key = getenv('KOMBU_ROUTING_KEY', 'testkey')

    @cached_property
    def exchange(self) -> Exchange:
        return Exchange(self.exchange_name, 'direct', durable=True)

    @cached_property
    def queue(self) -> Queue:
        return Queue(self.queue_name, exchange=self.exchange, routing_key=self.routing_key, durable=True)

    @skipUnless(QUEUE_BROKER, 'no celery broker configured')
    def test_send_message(self):
        random_message = ''.join(choice(ascii_letters)  # nosec
                                 for _ in range(30))

        with Connection(QUEUE_BROKER) as connection:
            producer = connection.Producer()
            producer.publish(
                {'message': random_message, 'test': True},
                exchange=self.exchange,
                routing_key=self.routing_key,
                declare=[self.queue],
            )

    def test_all_celery_tasks_are_routed(self):
        registered_celery_tasks = [
            task_name for task_name in app.tasks.keys() if task_name.startswith('opwen_email_server.')
        ]

        for task_name in registered_celery_tasks:
            self.assertIn(task_name, task_routes)


class SendTaskTests(TestCase):

    @patch('opwen_email_server.integration.celery.get_email_storage')
    @patch('opwen_email_server.integration.celery.SendSendgridEmail')
    @patch('opwen_email_server.integration.celery.SendOutboundEmails')
    def test_send_succeeds(
            self, outbound_action, sendgrid_sender, email_storage):
        resource_id = 'test-email-123'
        outbound_action.return_value.return_value = ('OK', 200)

        send.run(resource_id)

        outbound_action.assert_called_once_with(
            email_storage=email_storage.return_value,
            send_email=sendgrid_sender.return_value,
        )
        outbound_action.return_value.assert_called_once_with(resource_id)


class AIDeliveryTaskTests(TestCase):

    result_ref = 'stored-ai-reply-123'

    def test_accepted_delivery_records_success(self):
        email = {'_uid': self.result_ref}
        outcome = {
            'outcome': 'ACCEPTED',
            'status_code': 202,
            'retry_after_seconds': None,
            'error': None,
        }

        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ), patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch(
            'opwen_email_server.integration.celery.SendAIDeliveryEmail'
        ) as sender_factory, patch(
            'opwen_email_server.integration.celery.get_email_storage'
        ) as email_storage:
            ledger = ledger_factory.return_value
            ledger.acquire_lease.return_value = {'lease_token': 'lease-123'}
            ledger.complete_attempt.return_value = {'state': 'ACCEPTED'}
            email_storage.return_value.fetch_object.return_value = email
            sender_factory.return_value.return_value = outcome

            send_ai_reply.run(self.result_ref)

        email_storage.return_value.fetch_object.assert_called_once_with(
            self.result_ref
        )
        sender_factory.assert_called_once()
        sender_factory.return_value.assert_called_once_with(
            email,
            result_ref=self.result_ref,
            attempt_id='lease-123',
        )
        ledger.complete_attempt.assert_called_once_with(
            self.result_ref,
            lease_token='lease-123',
            outcome='ACCEPTED',
            status_code=202,
            retry_after_seconds=None,
            error=None,
        )

    def test_retry_wait_schedules_delivery_retry(self):
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=60)
        outcome = {
            'outcome': 'RETRYABLE',
            'status_code': 429,
            'retry_after_seconds': 60,
            'error': 'Rate limited',
        }
        retry_record = {
            'state': 'RETRY_WAIT',
            'next_attempt_at': retry_at.isoformat(),
        }

        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ), patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch(
            'opwen_email_server.integration.celery.SendAIDeliveryEmail'
        ) as sender_factory, patch(
            'opwen_email_server.integration.celery.get_email_storage'
        ) as email_storage, patch.object(
            send_ai_reply, 'apply_async'
        ) as schedule:
            ledger = ledger_factory.return_value
            ledger.acquire_lease.return_value = {'lease_token': 'lease-456'}
            ledger.complete_attempt.return_value = retry_record
            email_storage.return_value.fetch_object.return_value = {
                '_uid': self.result_ref
            }
            sender_factory.return_value.return_value = outcome

            send_ai_reply.run(self.result_ref)

        schedule.assert_called_once()
        self.assertEqual(
            schedule.call_args.kwargs['args'],
            [self.result_ref],
        )
        self.assertGreater(schedule.call_args.kwargs['countdown'], 0)
        self.assertLessEqual(schedule.call_args.kwargs['countdown'], 60)

    def test_missing_lease_does_not_send(self):
        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ), patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch(
            'opwen_email_server.integration.celery.SendAIDeliveryEmail'
        ), patch(
            'opwen_email_server.integration.celery.get_email_storage'
        ) as email_storage:
            ledger_factory.return_value.acquire_lease.return_value = None

            send_ai_reply.run(self.result_ref)

        email_storage.assert_not_called()
        ledger_factory.return_value.complete_attempt.assert_not_called()

    def test_enqueue_queues_delivery_without_indexing_pending_reply(self):
        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ), patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            send_ai_reply, 'delay'
        ) as send_task, patch.object(
            index_ai_reply_sent_for_mailbox, 'delay'
        ) as index_sent, patch.object(
            index_ai_reply_received_for_mailbox, 'delay'
        ) as index_received:
            ledger = ledger_factory.return_value
            ledger.ensure_mailbox_indexing.return_value = {
                'sent': {'state': 'PENDING'},
                'received': {'state': 'PENDING'},
            }
            ledger.reserve_indexing_enqueue.return_value = False

            enqueue_ai_reply(self.result_ref)

        ledger.ensure_delivery.assert_called_once_with(self.result_ref)
        ledger.ensure_mailbox_indexing.assert_called_once_with(self.result_ref)
        self.assertEqual(
            ledger.reserve_indexing_enqueue.call_args_list,
            [
                ((self.result_ref, 'sent'), {'cooldown_seconds': 300}),
                ((self.result_ref, 'received'), {'cooldown_seconds': 300}),
            ],
        )
        send_task.assert_called_once_with(self.result_ref)
        index_sent.assert_not_called()
        index_received.assert_not_called()

    def test_enqueue_reserves_sent_and_received_independently(self):
        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ), patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            send_ai_reply, 'delay'
        ), patch.object(
            index_ai_reply_sent_for_mailbox, 'delay'
        ) as index_sent, patch.object(
            index_ai_reply_received_for_mailbox, 'delay'
        ) as index_received:
            ledger = ledger_factory.return_value
            ledger.ensure_mailbox_indexing.return_value = {
                'sent': {'state': 'PENDING'},
                'received': {'state': 'PENDING'},
            }
            ledger.reserve_indexing_enqueue.side_effect = [True, False]

            enqueue_ai_reply(self.result_ref)

        index_sent.assert_called_once_with(self.result_ref)
        index_received.assert_not_called()

    def test_sent_mailbox_indexing_marks_folder_after_action_succeeds(self):
        with patch(
            'opwen_email_server.integration.celery.get_email_storage'
        ), patch(
            'opwen_email_server.integration.celery.get_mailbox_storage'
        ), patch(
            'opwen_email_server.integration.celery.IndexSentEmailForMailbox'
        ) as action_factory, patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ), patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory:
            action_factory.return_value.return_value = ('OK', 200)
            ledger_factory.return_value.mark_indexed.return_value = True

            index_ai_reply_sent_for_mailbox.run(self.result_ref)

        action_factory.return_value.assert_called_once_with(self.result_ref)
        ledger_factory.return_value.mark_indexed.assert_called_once_with(
            self.result_ref, 'sent'
        )

    def test_received_mailbox_indexing_marks_folder_after_action_succeeds(self):
        with patch(
            'opwen_email_server.integration.celery.get_email_storage'
        ), patch(
            'opwen_email_server.integration.celery.get_mailbox_storage'
        ), patch(
            'opwen_email_server.integration.celery.IndexReceivedEmailForMailbox'
        ) as action_factory, patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ), patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory:
            action_factory.return_value.return_value = ('OK', 200)
            ledger_factory.return_value.mark_indexed.return_value = True

            index_ai_reply_received_for_mailbox.run(self.result_ref)

        action_factory.return_value.assert_called_once_with(self.result_ref)
        ledger_factory.return_value.mark_indexed.assert_called_once_with(
            self.result_ref, 'received'
        )

    def test_mailbox_indexing_raises_if_completion_cannot_be_recorded(self):
        with patch(
            'opwen_email_server.integration.celery.get_email_storage'
        ), patch(
            'opwen_email_server.integration.celery.get_mailbox_storage'
        ), patch(
            'opwen_email_server.integration.celery.IndexSentEmailForMailbox'
        ) as action_factory, patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ), patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory:
            action_factory.return_value.return_value = ('OK', 200)
            ledger_factory.return_value.mark_indexed.return_value = False

            with self.assertRaises(RuntimeError):
                index_ai_reply_sent_for_mailbox.run(self.result_ref)

    def test_mailbox_recovery_skips_unaccepted_delivery(self):
        refs = ['pending-reply', 'failed-reply']

        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            index_ai_reply_sent_for_mailbox, 'apply_async'
        ) as enqueue_sent, patch.object(
            index_ai_reply_received_for_mailbox, 'apply_async'
        ) as enqueue_received, patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ):
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.get.side_effect = [
                {'state': 'PENDING'},
                {'state': 'FAILED'},
            ]

            recovered = recover_ai_mailbox_indexing.run()

        self.assertEqual(recovered, 0)
        ledger.ensure_mailbox_indexing.assert_not_called()
        ledger.reserve_indexing_enqueue.assert_not_called()
        enqueue_sent.assert_not_called()
        enqueue_received.assert_not_called()

    def test_mailbox_recovery_continues_after_record_read_fails(self):
        refs = ['problem-reply', 'healthy-reply']

        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            index_ai_reply_sent_for_mailbox, 'apply_async'
        ) as enqueue_sent, patch.object(
            index_ai_reply_received_for_mailbox, 'apply_async'
        ) as enqueue_received, patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ):
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.get.side_effect = [
                RuntimeError('simulated record read failure'),
                {'state': 'ACCEPTED'},
            ]
            ledger.ensure_mailbox_indexing.return_value = {
                'sent': {'state': 'PENDING'},
                'received': {'state': 'PENDING'},
            }
            ledger.reserve_indexing_enqueue.return_value = True

            recovered = recover_ai_mailbox_indexing.run()

        self.assertEqual(recovered, 2)
        self.assertEqual(ledger.get.call_count, 2)
        ledger.ensure_mailbox_indexing.assert_called_once_with(refs[1])
        self.assertEqual(
            ledger.reserve_indexing_enqueue.call_args_list,
            [
                ((refs[1], 'sent'), {'cooldown_seconds': 300}),
                ((refs[1], 'received'), {'cooldown_seconds': 300}),
            ],
        )
        enqueue_sent.assert_called_once_with(
            args=[refs[1]],
            queue=config.MAILBOX_SENT_QUEUE,
        )
        enqueue_received.assert_called_once_with(
            args=[refs[1]],
            queue=config.MAILBOX_RECEIVED_QUEUE,
        )

    def test_mailbox_recovery_reserves_folders_independently(self):
        refs = ['reply-one', 'reply-two']

        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            index_ai_reply_sent_for_mailbox, 'apply_async'
        ) as enqueue_sent, patch.object(
            index_ai_reply_received_for_mailbox, 'apply_async'
        ) as enqueue_received, patch.object(
            send_ai_reply, 'apply_async'
        ) as enqueue_reply, patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ):
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.get.return_value = {'state': 'ACCEPTED'}
            ledger.reserve_indexing_enqueue.side_effect = [
                True, False,
                False, True,
            ]

            recovered = recover_ai_mailbox_indexing.run()

        self.assertEqual(recovered, 2)
        self.assertEqual(
            ledger.reserve_indexing_enqueue.call_args_list,
            [
                ((refs[0], 'sent'), {'cooldown_seconds': 300}),
                ((refs[0], 'received'), {'cooldown_seconds': 300}),
                ((refs[1], 'sent'), {'cooldown_seconds': 300}),
                ((refs[1], 'received'), {'cooldown_seconds': 300}),
            ],
        )
        enqueue_sent.assert_called_once_with(
            args=[refs[0]],
            queue=config.MAILBOX_SENT_QUEUE,
        )
        enqueue_received.assert_called_once_with(
            args=[refs[1]],
            queue=config.MAILBOX_RECEIVED_QUEUE,
        )
        enqueue_reply.assert_not_called()

    def test_mailbox_recovery_initializes_indexing_metadata(self):
        refs = ['missing-indexing-metadata']

        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            index_ai_reply_sent_for_mailbox, 'apply_async'
        ) as enqueue_sent, patch.object(
            index_ai_reply_received_for_mailbox, 'apply_async'
        ) as enqueue_received, patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ):
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.get.return_value = {'state': 'ACCEPTED'}
            ledger.ensure_mailbox_indexing.return_value = {
                'sent': {'state': 'PENDING'},
                'received': {'state': 'PENDING'},
            }
            ledger.reserve_indexing_enqueue.side_effect = [True, True]

            recovered = recover_ai_mailbox_indexing.run()

        self.assertEqual(recovered, 2)
        ledger.ensure_mailbox_indexing.assert_called_once_with(refs[0])
        enqueue_sent.assert_called_once_with(
            args=[refs[0]],
            queue=config.MAILBOX_SENT_QUEUE,
        )
        enqueue_received.assert_called_once_with(
            args=[refs[0]],
            queue=config.MAILBOX_RECEIVED_QUEUE,
        )

    def test_mailbox_recovery_skips_record_when_initialization_fails(self):
        refs = ['broken-record', 'healthy-record']

        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            index_ai_reply_sent_for_mailbox, 'apply_async'
        ) as enqueue_sent, patch.object(
            index_ai_reply_received_for_mailbox, 'apply_async'
        ) as enqueue_received, patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ):
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.get.return_value = {'state': 'ACCEPTED'}
            ledger.ensure_mailbox_indexing.side_effect = [
                None,
                {
                    'sent': {'state': 'PENDING'},
                    'received': {'state': 'PENDING'},
                },
            ]
            ledger.reserve_indexing_enqueue.return_value = True

            recovered = recover_ai_mailbox_indexing.run()

        self.assertEqual(recovered, 2)
        self.assertEqual(
            ledger.ensure_mailbox_indexing.call_args_list,
            [((refs[0],), {}), ((refs[1],), {})],
        )
        self.assertEqual(
            ledger.reserve_indexing_enqueue.call_args_list,
            [
                ((refs[1], 'sent'), {'cooldown_seconds': 300}),
                ((refs[1], 'received'), {'cooldown_seconds': 300}),
            ],
        )
        enqueue_sent.assert_called_once_with(
            args=[refs[1]],
            queue=config.MAILBOX_SENT_QUEUE,
        )
        enqueue_received.assert_called_once_with(
            args=[refs[1]],
            queue=config.MAILBOX_RECEIVED_QUEUE,
        )

    def test_mailbox_recovery_continues_after_one_folder_fails(self):
        refs = ['problem-reply', 'healthy-reply']

        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            index_ai_reply_sent_for_mailbox, 'apply_async'
        ) as enqueue_sent, patch.object(
            index_ai_reply_received_for_mailbox, 'apply_async'
        ) as enqueue_received, patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ):
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.get.return_value = {'state': 'ACCEPTED'}
            ledger.reserve_indexing_enqueue.side_effect = [
                RuntimeError('storage error'), True,
                True, False,
            ]

            recovered = recover_ai_mailbox_indexing.run()

        self.assertEqual(recovered, 2)
        enqueue_sent.assert_called_once_with(
            args=[refs[1]],
            queue=config.MAILBOX_SENT_QUEUE,
        )
        enqueue_received.assert_called_once_with(
            args=[refs[0]],
            queue=config.MAILBOX_RECEIVED_QUEUE,
        )

    def test_mailbox_recovery_continues_after_folder_publish_fails(self):
        refs = ['problem-reply', 'healthy-reply']

        with patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            index_ai_reply_sent_for_mailbox, 'apply_async'
        ) as enqueue_sent, patch.object(
            index_ai_reply_received_for_mailbox, 'apply_async'
        ) as enqueue_received, patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ) as complete_monitoring:
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.get.return_value = {'state': 'ACCEPTED'}
            ledger.ensure_mailbox_indexing.return_value = {
                'sent': {'state': 'PENDING'},
                'received': {'state': 'PENDING'},
            }
            ledger.reserve_indexing_enqueue.return_value = True
            enqueue_sent.side_effect = [
                RuntimeError('simulated task publish failure'),
                None,
            ]

            recovered = recover_ai_mailbox_indexing.run()

        self.assertEqual(recovered, 3)
        self.assertEqual(
            enqueue_sent.call_args_list,
            [
                call(args=[refs[0]], queue=config.MAILBOX_SENT_QUEUE),
                call(args=[refs[1]], queue=config.MAILBOX_SENT_QUEUE),
            ],
        )
        self.assertEqual(
            enqueue_received.call_args_list,
            [
                call(args=[refs[0]], queue=config.MAILBOX_RECEIVED_QUEUE),
                call(args=[refs[1]], queue=config.MAILBOX_RECEIVED_QUEUE),
            ],
        )
        complete_monitoring.assert_called_once_with(
            None,
            'recover_ai_mailbox_indexing',
            None,
            'FAILED',
            counts={'scanned': 2, 'recovered': 3, 'failed': 1},
        )

    def test_recovery_enqueues_reserved_deliveries(self):
        refs = ['old-pending', 'due-retry', 'active-sending']

        with patch(
            'opwen_email_server.integration.celery.config.SENDGRID_KEY',
            'test-sendgrid-key',
        ), patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            send_ai_reply, 'apply_async'
        ) as enqueue:
            storage = storage_factory.return_value
            storage.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.expire_stale_lease.return_value = False
            ledger.reserve_recovery_enqueue.side_effect = [
                True,
                True,
                False,
            ]

            recovered = recover_ai_deliveries.run()

        self.assertEqual(recovered, 2)
        self.assertEqual(
            ledger.reserve_recovery_enqueue.call_args_list,
            [
                ((refs[0],), {'cooldown_seconds': 300}),
                ((refs[1],), {'cooldown_seconds': 300}),
                ((refs[2],), {'cooldown_seconds': 300}),
            ],
        )
        self.assertEqual(enqueue.call_count, 2)
        enqueue.assert_any_call(
            args=[refs[0]],
            queue=config.AI_DELIVERY_QUEUE,
        )
        enqueue.assert_any_call(
            args=[refs[1]],
            queue=config.AI_DELIVERY_QUEUE,
        )

    def test_recovery_expires_stale_leases_without_sendgrid_key(self):
        refs = ['stale-sending', 'pending-delivery']

        with patch(
            'opwen_email_server.integration.celery.config.SENDGRID_KEY',
            '',
        ), patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            send_ai_reply, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.expire_stale_lease.side_effect = [True, False]

            recovered = recover_ai_deliveries.run()

        self.assertEqual(recovered, 0)
        ledger.expire_stale_lease.assert_any_call(refs[0])
        ledger.expire_stale_lease.assert_any_call(refs[1])
        ledger.reserve_recovery_enqueue.assert_not_called()
        enqueue.assert_not_called()

    def test_recovery_does_not_enqueue_newly_expired_unknown_lease(self):
        refs = ['expired-sending', 'pending-delivery']

        with patch(
            'opwen_email_server.integration.celery.config.SENDGRID_KEY',
            'test-sendgrid-key',
        ), patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            send_ai_reply, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.expire_stale_lease.side_effect = [True, False]
            ledger.reserve_recovery_enqueue.return_value = True

            recovered = recover_ai_deliveries.run()

        self.assertEqual(recovered, 1)
        ledger.reserve_recovery_enqueue.assert_called_once_with(
            refs[1],
            cooldown_seconds=300,
        )
        enqueue.assert_called_once_with(
            args=[refs[1]],
            queue=config.AI_DELIVERY_QUEUE,
        )

    def test_expired_delivery_lease_becomes_unknown_without_resend(self):
        result_ref = 'crashed-delivery'
        storage = InMemoryAIProcessingStorage()
        now = datetime.now(timezone.utc) - timedelta(seconds=301)

        ledger = AIDeliveryLedger(
            storage=storage,
            lease_seconds=300,
            max_attempts=5,
            now=lambda: now,
        )
        ledger.ensure_delivery(result_ref)
        first_attempt = ledger.acquire_lease(result_ref, 'worker-1')
        old_token = first_attempt['lease_token']

        with patch(
            'opwen_email_server.integration.celery.config.SENDGRID_KEY',
            'test-sendgrid-key',
        ), patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage',
            return_value=storage,
        ), patch.object(
            send_ai_reply,
            'apply_async',
        ) as enqueue:
            recovered = recover_ai_deliveries.run()

        record = ledger.get(result_ref)

        self.assertEqual(recovered, 0)
        self.assertEqual(record['state'], 'UNKNOWN')
        self.assertEqual(record['attempts'], 1)
        self.assertIsNone(record['lease_token'])
        self.assertEqual(record['attempt_history'][0]['attempt_id'], old_token)
        self.assertEqual(record['attempt_history'][0]['outcome'], 'UNKNOWN')
        enqueue.assert_not_called()

    def test_recovery_continues_after_one_record_fails(self):
        refs = ['problem-record', 'recoverable-record']

        with patch(
            'opwen_email_server.integration.celery.config.SENDGRID_KEY',
            'test-sendgrid-key',
        ), patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            send_ai_reply, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.expire_stale_lease.return_value = False
            ledger.reserve_recovery_enqueue.side_effect = [
                RuntimeError('simulated storage failure'),
                True,
            ]

            recovered = recover_ai_deliveries.run()

        self.assertEqual(recovered, 1)
        self.assertEqual(
            ledger.reserve_recovery_enqueue.call_count,
            2,
        )
        enqueue.assert_called_once_with(
            args=[refs[1]],
            queue=config.AI_DELIVERY_QUEUE,
        )

    def test_publish_failure_keeps_reservation_until_cooldown_expires(self):
        result_ref = 'publish-failure-delivery'
        now = datetime.now(timezone.utc)
        clock = {'now': now - timedelta(seconds=601)}
        storage = InMemoryAIProcessingStorage()

        ledger = AIDeliveryLedger(
            storage=storage,
            now=lambda: clock['now'],
        )
        ledger.ensure_delivery(result_ref)
        clock['now'] = now

        def make_ledger(storage):
            return AIDeliveryLedger(
                storage=storage,
                now=lambda: clock['now'],
            )

        with patch(
            'opwen_email_server.integration.celery.config.SENDGRID_KEY',
            'test-sendgrid-key',
        ), patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage',
            return_value=storage,
        ), patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger',
            side_effect=make_ledger,
        ), patch.object(
            send_ai_reply,
            'apply_async',
            side_effect=[
                RuntimeError('simulated broker publish failure'),
                None,
            ],
        ) as enqueue:
            first_recovery = recover_ai_deliveries.run()
            reserved_record = ledger.get(result_ref)

            self.assertEqual(first_recovery, 0)
            self.assertEqual(
                reserved_record['last_recovery_enqueued_at'],
                now.isoformat(),
            )

            immediate_recovery = recover_ai_deliveries.run()

            self.assertEqual(immediate_recovery, 0)
            self.assertEqual(enqueue.call_count, 1)

            clock['now'] = now + timedelta(seconds=301)
            later_recovery = recover_ai_deliveries.run()

        self.assertEqual(later_recovery, 1)
        self.assertEqual(enqueue.call_count, 2)
        enqueue.assert_called_with(
            args=[result_ref],
            queue=config.AI_DELIVERY_QUEUE,
        )


class AIDeliveryMonitoringTests(TestCase):

    def test_successful_scan_records_success_and_counts(self):
        refs = ['delivery-one', 'delivery-two']

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=('monitor', 'run-token'),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ) as complete, patch(
            'opwen_email_server.integration.celery.config.SENDGRID_KEY',
            'test-sendgrid-key',
        ), patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            send_ai_reply, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.expire_stale_lease.return_value = False
            ledger.reserve_recovery_enqueue.side_effect = [True, False]

            recovered = recover_ai_deliveries.run()

        self.assertEqual(recovered, 1)
        complete.assert_called_once_with(
            'monitor',
            'recover_ai_deliveries',
            'run-token',
            'SUCCESS',
            counts={'scanned': 2, 'recovered': 1, 'failed': 0},
        )
        enqueue.assert_called_once_with(
            args=[refs[0]],
            queue=config.AI_DELIVERY_QUEUE,
        )

    def test_partial_recovery_failure_records_failed_with_counts(self):
        refs = ['problem-record', 'recoverable-record']

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=('monitor', 'run-token'),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ) as complete, patch(
            'opwen_email_server.integration.celery.config.SENDGRID_KEY',
            'test-sendgrid-key',
        ), patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            send_ai_reply, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter(refs)
            ledger = ledger_factory.return_value
            ledger.expire_stale_lease.return_value = False
            ledger.reserve_recovery_enqueue.side_effect = [
                RuntimeError('simulated storage failure'),
                True,
            ]

            recovered = recover_ai_deliveries.run()

        self.assertEqual(recovered, 1)
        complete.assert_called_once_with(
            'monitor',
            'recover_ai_deliveries',
            'run-token',
            'FAILED',
            counts={'scanned': 2, 'recovered': 1, 'failed': 1},
        )
        enqueue.assert_called_once_with(
            args=[refs[1]],
            queue=config.AI_DELIVERY_QUEUE,
        )

    def test_monitoring_unavailable_does_not_interrupt_recovery(self):
        result_ref = 'recoverable-delivery'

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ) as complete, patch(
            'opwen_email_server.integration.celery.config.SENDGRID_KEY',
            'test-sendgrid-key',
        ), patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIDeliveryLedger'
        ) as ledger_factory, patch.object(
            send_ai_reply, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter([result_ref])
            ledger = ledger_factory.return_value
            ledger.expire_stale_lease.return_value = False
            ledger.reserve_recovery_enqueue.return_value = True

            recovered = recover_ai_deliveries.run()

        self.assertEqual(recovered, 1)
        complete.assert_called_once_with(
            None,
            'recover_ai_deliveries',
            None,
            'SUCCESS',
            counts={'scanned': 1, 'recovered': 1, 'failed': 0},
        )
        enqueue.assert_called_once_with(
            args=[result_ref],
            queue=config.AI_DELIVERY_QUEUE,
        )


class AIProcessingMonitoringTests(TestCase):

    def test_successful_scans_record_success_and_combined_counts(self):
        ledger_ref = 'ledger-job'
        orphan_ref = 'orphan-email'

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=('monitor', 'run-token'),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ) as complete, patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger'
        ) as ledger_factory, patch(
            'opwen_email_server.integration.celery.parse_mime_email',
            return_value={'to': [AI_ADDRESS]},
        ), patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter([ledger_ref])
            raw_storage = raw_storage_factory.return_value
            raw_storage.iter.return_value = iter([orphan_ref])
            raw_storage.fetch_text.return_value = 'raw-email'

            ledger = ledger_factory.return_value
            ledger.reserve_recovery_enqueue.side_effect = [True, True]
            ledger.get.side_effect = [{'state': 'PENDING'}, None]
            ledger.ensure_job_with_status.return_value = ('record', True)

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 2)
        complete.assert_called_once_with(
            'monitor',
            'recover_ai_processing',
            'run-token',
            'SUCCESS',
            counts={'scanned': 2, 'recovered': 2, 'failed': 0},
        )
        self.assertEqual(enqueue.call_count, 2)

    def test_partial_failure_records_failed_and_continues(self):
        refs = ['problem-job', 'recoverable-job']

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=('monitor', 'run-token'),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ) as complete, patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger'
        ) as ledger_factory, patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter(refs)
            raw_storage_factory.return_value.iter.return_value = iter([])

            ledger = ledger_factory.return_value
            ledger.reserve_recovery_enqueue.side_effect = [
                RuntimeError('simulated storage failure'),
                True,
            ]

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 1)
        complete.assert_called_once_with(
            'monitor',
            'recover_ai_processing',
            'run-token',
            'FAILED',
            counts={'scanned': 2, 'recovered': 1, 'failed': 1},
        )
        enqueue.assert_called_once_with(
            args=[refs[1]],
            queue=config.PROCESS_SERVICE_QUEUE,
        )

    def test_monitoring_unavailable_does_not_interrupt_recovery(self):
        resource_id = 'recoverable-job'

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ) as complete, patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger'
        ) as ledger_factory, patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter([resource_id])
            raw_storage_factory.return_value.iter.return_value = iter([])
            ledger_factory.return_value.reserve_recovery_enqueue.return_value = True

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 1)
        complete.assert_called_once_with(
            None,
            'recover_ai_processing',
            None,
            'SUCCESS',
            counts={'scanned': 1, 'recovered': 1, 'failed': 0},
        )
        enqueue.assert_called_once_with(
            args=[resource_id],
            queue=config.PROCESS_SERVICE_QUEUE,
        )

    def test_initialization_failure_records_failed(self):
        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=('monitor', 'run-token'),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ) as complete, patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage',
            side_effect=RuntimeError('simulated initialization failure'),
        ), patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 0)
        complete.assert_called_once_with(
            'monitor',
            'recover_ai_processing',
            'run-token',
            'FAILED',
            counts={'scanned': 0, 'recovered': 0, 'failed': 1},
        )
        enqueue.assert_not_called()


class ProcessServiceEmailTaskTests(TestCase):

    resource_id = 'test-ai-email-123'

    def _execute(self, record, result=('deferred', 202), error=None):
        from unittest.mock import Mock, patch

        ledger = Mock()
        ledger.get.return_value = record
        action = Mock()
        action.return_value = result

        if error is not None:
            action.side_effect = error

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ), patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ), patch(
            'opwen_email_server.integration.celery.get_email_storage'
        ), patch(
            'opwen_email_server.integration.celery.AIProcessingLedger',
            return_value=ledger,
        ), patch(
            'opwen_email_server.integration.celery.ProcessServiceEmail',
            return_value=action,
        ), patch.object(
            process_service_email,
            'apply_async',
        ) as schedule:
            if error is not None:
                with self.assertRaisesRegex(RuntimeError, str(error)):
                    process_service_email.run(self.resource_id)
            else:
                process_service_email.run(self.resource_id)

        return ledger, action, schedule

    def test_success_does_not_schedule_retry(self):
        ledger, action, schedule = self._execute(
            None, result=('OK', 200),
        )
        action.assert_called_once()
        ledger.get.assert_not_called()
        schedule.assert_not_called()

    def test_retry_wait_schedules_at_next_attempt_time(self):
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=90)
        ledger, action, schedule = self._execute({
            'state': 'RETRY_WAIT',
            'next_attempt_at': retry_at.isoformat(),
        })
        ledger.get.assert_called_once_with(self.resource_id)
        schedule.assert_called_once()
        args = schedule.call_args.kwargs
        self.assertEqual(args['args'], [self.resource_id])
        self.assertGreater(args['countdown'], 0)
        self.assertLessEqual(args['countdown'], 90)

    def test_active_processing_lease_schedules_after_expiry(self):
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=120)
        ledger, action, schedule = self._execute({
            'state': 'PROCESSING',
            'lease_expires_at': expires_at.isoformat(),
        })
        schedule.assert_called_once()
        self.assertEqual(
            schedule.call_args.kwargs['args'],
            [self.resource_id],
        )
        self.assertGreater(schedule.call_args.kwargs['countdown'], 0)

    def test_failed_job_does_not_schedule_retry(self):
        ledger, action, schedule = self._execute({
            'state': 'FAILED',
            'error': 'Maximum processing attempts exceeded',
        })
        ledger.get.assert_called_once_with(self.resource_id)
        schedule.assert_not_called()

    def test_missing_inbound_email_does_not_schedule_retry(self):
        ledger, action, schedule = self._execute(
            None, result=('skipped', 202),
        )
        ledger.get.assert_not_called()
        schedule.assert_not_called()

    def test_exception_with_retry_wait_schedules_then_propagates(self):
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=60)
        ledger, action, schedule = self._execute(
            {
                'state': 'RETRY_WAIT',
                'next_attempt_at': retry_at.isoformat(),
            },
            error=RuntimeError('Research service unavailable'),
        )
        schedule.assert_called_once()
        self.assertEqual(
            schedule.call_args.kwargs['args'],
            [self.resource_id],
        )

    def test_delivery_queued_job_does_not_schedule_retry(self):
        ledger, action, schedule = self._execute({
            'state': 'DELIVERY_QUEUED',
            'result_ref': 'stored-ai-reply-123',
        })
        ledger.get.assert_called_once_with(self.resource_id)
        schedule.assert_not_called()

    def test_reply_stored_job_schedules_short_follow_up(self):
        ledger, action, schedule = self._execute({
            'state': 'REPLY_STORED',
            'result_ref': 'stored-ai-reply-123',
        })
        ledger.get.assert_called_once_with(self.resource_id)
        schedule.assert_called_once_with(
            args=[self.resource_id],
            countdown=5,
        )

    def test_reply_stored_job_respects_retry_deadline(self):
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=90)
        ledger, action, schedule = self._execute({
            'state': 'REPLY_STORED',
            'result_ref': 'stored-ai-reply-123',
            'next_attempt_at': retry_at.isoformat(),
        })
        ledger.get.assert_called_once_with(self.resource_id)
        schedule.assert_called_once()
        args = schedule.call_args.kwargs
        self.assertEqual(args['args'], [self.resource_id])
        self.assertGreater(args['countdown'], 0)
        self.assertLessEqual(args['countdown'], 90)


class AIEmailJourneyIntegrationTests(TestCase):

    resource_id = 'integration-ai-email-123'

    def test_inbound_ai_email_generates_pdf_and_is_accepted_by_sendgrid(self):
        message = EmailMessage()
        message['From'] = 'researcher@example.org'
        message['To'] = AI_ADDRESS
        message['Subject'] = 'Research request'
        message.set_content('Research the history of Lokole.')

        raw_storage = Mock()
        raw_storage.fetch_text.return_value = message.as_string()

        stored_emails = {}
        email_storage = Mock()
        email_storage.store_object.side_effect = (
            lambda resource_id, email: stored_emails.update({
                resource_id: email,
            })
        )

        def fetch_stored_email(resource_id):
            if resource_id not in stored_emails:
                raise ObjectDoesNotExistError(None, None, None)
            return stored_emails[resource_id]

        email_storage.fetch_object.side_effect = fetch_stored_email

        processing_storage = InMemoryAIProcessingStorage()
        delivery_storage = InMemoryAIProcessingStorage()

        provider = Mock()
        provider.research.return_value = {
            'answer': 'Lokole provides offline email access.',
            'sources': [{
                'title': 'Lokole project',
                'url': 'https://ascoderu.ca/',
            }],
        }
        formatter = AIEmailFormatter(
            provider=provider,
            pdf_generator=PDFGenerator(),
        )

        result_ref = sha256(
            ('lokole-ai-reply:' + self.resource_id).encode('utf-8')
        ).hexdigest()

        with patch.object(
            celery_integration,
            'get_raw_email_storage',
            return_value=raw_storage,
        ), patch.object(
            celery_integration,
            'get_email_storage',
            return_value=email_storage,
        ), patch.object(
            celery_integration,
            'get_ai_processing_storage',
            return_value=processing_storage,
        ), patch.object(
            celery_integration,
            'get_ai_delivery_storage',
            return_value=delivery_storage,
        ), patch.dict(
            celery_integration.REGISTRY,
            {AI_ADDRESS: formatter},
        ), patch.object(
            send_ai_reply,
            'delay',
        ) as enqueue_delivery, patch.object(
            celery_integration.index_sent_email_for_mailbox,
            'delay',
        ), patch.object(
            celery_integration.index_ai_reply_sent_for_mailbox,
            'delay',
        ) as enqueue_sent_index, patch.object(
            celery_integration.index_ai_reply_received_for_mailbox,
            'delay',
        ) as enqueue_received_index, patch(
            'opwen_email_server.services.ai_sendgrid.SendGridAPIClient'
        ) as sendgrid_factory, patch.object(
            config,
            'SENDGRID_KEY',
            'test-sendgrid-key',
        ):
            sendgrid_client = sendgrid_factory.return_value
            sendgrid_client.client = Mock()
            sendgrid_client.send.return_value.status_code = 202

            process_service_email.run(self.resource_id)

            provider.research.assert_called_once()
            self.assertIn(
                'Research the history of Lokole.',
                provider.research.call_args.args[0],
            )

            enqueue_delivery.assert_called_once_with(result_ref)
            enqueue_sent_index.assert_not_called()
            enqueue_received_index.assert_not_called()

            self.assertEqual(len(stored_emails), 1)
            stored_email = stored_emails[result_ref]
            self.assertEqual(stored_email['_uid'], result_ref)
            self.assertEqual(stored_email['to'], ['researcher@example.org'])
            self.assertEqual(stored_email['from'], AI_ADDRESS)
            self.assertIn('Lokole AI:', stored_email['subject'])

            attachments = stored_email['attachments']
            self.assertEqual(len(attachments), 1)
            pdf_content = attachments[0]['content']
            self.assertTrue(pdf_content.startswith(b'%PDF-'))

            from pypdf import PdfReader

            pdf = PdfReader(BytesIO(pdf_content))
            pdf_text = '\\n'.join(
                page.extract_text() or '' for page in pdf.pages
            )
            self.assertIn('Lokole', pdf_text)
            self.assertIn('Lokole project', pdf_text)
            self.assertIn('https://ascoderu.ca/', pdf_text)

            processing_ledger = AIProcessingLedger(
                storage=processing_storage,
            )
            processing_record = processing_ledger.get(self.resource_id)
            self.assertEqual(
                processing_record['state'],
                'DELIVERY_QUEUED',
            )
            self.assertEqual(processing_record['result_ref'], result_ref)

            delivery_ledger = AIDeliveryLedger(
                storage=delivery_storage,
            )
            delivery_record = delivery_ledger.get(result_ref)
            self.assertEqual(delivery_record['state'], 'PENDING')

            send_ai_reply.run(result_ref)

            sendgrid_client.send.assert_called_once()
            payload = sendgrid_client.send.call_args.args[0]

            self.assertEqual(
                payload['personalizations'][0]['custom_args'][
                    'lokole_ai_result_ref'
                ],
                result_ref,
            )
            self.assertTrue(
                payload['personalizations'][0]['custom_args'][
                    'lokole_ai_attempt_id'
                ]
            )

            sendgrid_attachments = payload['attachments']
            self.assertEqual(len(sendgrid_attachments), 1)
            delivered_pdf = b64decode(
                sendgrid_attachments[0]['content']
            )
            self.assertTrue(delivered_pdf.startswith(b'%PDF-'))
            self.assertEqual(delivered_pdf, pdf_content)

            final_record = delivery_ledger.get(result_ref)
            self.assertEqual(final_record['state'], 'ACCEPTED')
            self.assertEqual(final_record['attempts'], 1)
            self.assertEqual(
                final_record['attempt_history'][-1]['outcome'],
                'ACCEPTED',
            )

            raw_storage.delete.assert_called_once_with(self.resource_id)


    def test_retry_after_delivery_enqueue_failure_reuses_reply_without_duplicate_send(self):
        message = EmailMessage()
        message['From'] = 'researcher@example.org'
        message['To'] = AI_ADDRESS
        message['Subject'] = 'Research request'
        message.set_content('Research the history of Lokole.')

        raw_storage = Mock()
        raw_storage.fetch_text.return_value = message.as_string()

        stored_emails = {}
        email_storage = Mock()
        email_storage.store_object.side_effect = (
            lambda resource_id, email: stored_emails.update({
                resource_id: email,
            })
        )

        def fetch_stored_email(resource_id):
            if resource_id not in stored_emails:
                raise ObjectDoesNotExistError(None, None, None)
            return stored_emails[resource_id]

        email_storage.fetch_object.side_effect = fetch_stored_email

        processing_storage = InMemoryAIProcessingStorage()
        delivery_storage = InMemoryAIProcessingStorage()
        clock = [datetime.now(timezone.utc)]

        def processing_ledger_factory(storage):
            return AIProcessingLedger(
                storage=storage,
                now=lambda: clock[0],
            )

        provider = Mock()
        provider.research.return_value = {
            'answer': 'Lokole provides offline email access.',
            'sources': [{
                'title': 'Lokole project',
                'url': 'https://ascoderu.ca/',
            }],
        }
        formatter = AIEmailFormatter(
            provider=provider,
            pdf_generator=PDFGenerator(),
        )

        result_ref = sha256(
            ('lokole-ai-reply:' + self.resource_id).encode('utf-8')
        ).hexdigest()

        with patch.object(
            celery_integration,
            'get_raw_email_storage',
            return_value=raw_storage,
        ), patch.object(
            celery_integration,
            'get_email_storage',
            return_value=email_storage,
        ), patch.object(
            celery_integration,
            'get_ai_processing_storage',
            return_value=processing_storage,
        ), patch.object(
            celery_integration,
            'get_ai_delivery_storage',
            return_value=delivery_storage,
        ), patch.object(
            celery_integration,
            'AIProcessingLedger',
            new=processing_ledger_factory,
        ), patch.dict(
            celery_integration.REGISTRY,
            {AI_ADDRESS: formatter},
        ), patch.object(
            send_ai_reply,
            'delay',
            side_effect=[
                RuntimeError('simulated delivery task publish failure'),
                None,
            ],
        ) as enqueue_delivery, patch.object(
            celery_integration.index_ai_reply_sent_for_mailbox,
            'delay',
        ) as enqueue_sent_index, patch.object(
            celery_integration.index_ai_reply_received_for_mailbox,
            'delay',
        ) as enqueue_received_index, patch.object(
            process_service_email,
            'apply_async',
        ) as schedule_retry, patch(
            'opwen_email_server.services.ai_sendgrid.SendGridAPIClient'
        ) as sendgrid_factory, patch.object(
            config,
            'SENDGRID_KEY',
            'test-sendgrid-key',
        ):
            sendgrid_client = sendgrid_factory.return_value
            sendgrid_client.client = Mock()
            sendgrid_client.send.return_value.status_code = 202

            with self.assertRaises(RuntimeError):
                process_service_email.run(self.resource_id)

            first_record = AIProcessingLedger(
                storage=processing_storage,
                now=lambda: clock[0],
            ).get(self.resource_id)
            self.assertEqual(first_record['state'], 'REPLY_STORED')
            self.assertEqual(first_record['result_ref'], result_ref)
            self.assertEqual(len(stored_emails), 1)
            enqueue_delivery.assert_called_once_with(result_ref)
            schedule_retry.assert_called_once()
            enqueue_sent_index.assert_not_called()
            enqueue_received_index.assert_not_called()

            clock[0] += timedelta(seconds=31)
            process_service_email.run(self.resource_id)

            # The retry must reuse the stored reply, not call the AI provider
            # or generate and store another PDF.
            provider.research.assert_called_once()
            email_storage.store_object.assert_called_once()
            self.assertEqual(len(stored_emails), 1)

            self.assertEqual(enqueue_delivery.call_count, 2)
            self.assertEqual(
                [call.args for call in enqueue_delivery.call_args_list],
                [(result_ref,), (result_ref,)],
            )
            # Indexing must wait until the delivery is accepted.
            enqueue_sent_index.assert_not_called()
            enqueue_received_index.assert_not_called()

            processing_record = AIProcessingLedger(
                storage=processing_storage,
                now=lambda: clock[0],
            ).get(self.resource_id)
            self.assertEqual(
                processing_record['state'],
                'DELIVERY_QUEUED',
            )
            self.assertEqual(processing_record['result_ref'], result_ref)

            delivery_ledger = AIDeliveryLedger(
                storage=delivery_storage,
            )
            self.assertEqual(
                delivery_ledger.get(result_ref)['state'],
                'PENDING',
            )

            # Even if the queued delivery task runs twice, only one
            # provider submission should occur.
            send_ai_reply.run(result_ref)
            send_ai_reply.run(result_ref)

            sendgrid_client.send.assert_called_once()
            final_record = delivery_ledger.get(result_ref)
            self.assertEqual(final_record['state'], 'ACCEPTED')
            self.assertEqual(final_record['attempts'], 1)
            self.assertEqual(
                final_record['attempt_history'][-1]['outcome'],
                'ACCEPTED',
            )
            raw_storage.delete.assert_called_once_with(self.resource_id)

class InMemoryAIProcessingStorage:

    def __init__(self):
        self.records = {}

    def iter(self):
        return iter(self.records)

    def create_if_absent(self, resource_id, content):
        if resource_id in self.records:
            return False
        self.records[resource_id] = (content, 1)
        return True

    def read_with_etag(self, resource_id):
        result = self.records.get(resource_id)
        if result is None:
            return None
        content, version = result
        return content, str(version)

    def replace_if_match(self, resource_id, content, etag):
        existing = self.records.get(resource_id)
        if existing is None or str(existing[1]) != etag:
            return False
        self.records[resource_id] = (content, existing[1] + 1)
        return True


class AIFailureRecipientValidationTests(TestCase):

    def test_accepts_plain_email_address(self):
        self.assertEqual(
            _validated_ai_failure_recipient('person@example.org'),
            'person@example.org',
        )

    def test_accepts_display_name_with_one_email_address(self):
        self.assertEqual(
            _validated_ai_failure_recipient('Researcher <person@example.org>'),
            'person@example.org',
        )

    def test_rejects_multiple_addresses(self):
        self.assertIsNone(
            _validated_ai_failure_recipient(
                'person@example.org, other@example.org'
            )
        )

    def test_rejects_missing_or_malformed_address(self):
        for sender in ('', None, 'not-an-email', '@example.org', 'person@'):
            self.assertIsNone(_validated_ai_failure_recipient(sender))

    def test_rejects_header_control_characters(self):
        self.assertIsNone(
            _validated_ai_failure_recipient(
                'person@example.org\\r\\nBcc: other@example.org'
            )
        )

    def test_rejects_ai_service_as_recipient(self):
        self.assertIsNone(
            _validated_ai_failure_recipient(AI_ADDRESS)
        )


class AIProcessingRecoveryTaskTests(TestCase):

    def test_failed_job_queues_one_failure_notification(self):
        resource_id = 'failed-notification-job'
        processing_storage = InMemoryAIProcessingStorage()
        processing_ledger = AIProcessingLedger(
            storage=processing_storage,
            max_attempts=1,
        )
        processing_ledger.ensure_job(resource_id)
        worker = processing_ledger.acquire_lease(
            resource_id,
            'worker-1',
        )
        processing_ledger.mark_retry(
            resource_id,
            worker['lease_token'],
            'simulated provider failure',
        )
        failed_record = processing_ledger.get(resource_id)
        notification_ref = failed_record['failure_notification_ref']

        raw_storage = Mock()
        raw_storage.iter.return_value = iter([])
        raw_storage.fetch_text.return_value = 'raw MIME'
        email_storage = Mock()
        delivery_storage = InMemoryAIProcessingStorage()

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage',
            return_value=processing_storage,
        ), patch(
            'opwen_email_server.integration.celery.get_raw_email_storage',
            return_value=raw_storage,
        ), patch(
            'opwen_email_server.integration.celery.get_email_storage',
            return_value=email_storage,
        ), patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage',
            return_value=delivery_storage,
        ), patch(
            'opwen_email_server.integration.celery.parse_mime_email',
            return_value={'from': 'Researcher <person@example.org>'},
        ), patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring',
        ), patch.object(
            send_ai_reply,
            'apply_async',
        ) as send_notification, patch.object(
            process_service_email,
            'apply_async',
        ) as process_job:
            first_recovery = recover_ai_processing.run()
            second_recovery = recover_ai_processing.run()

        self.assertEqual(first_recovery, 1)
        self.assertEqual(second_recovery, 0)
        self.assertEqual(email_storage.store_object.call_count, 1)
        email_storage.store_object.assert_called_once()
        stored_ref, notification = email_storage.store_object.call_args[0]
        self.assertEqual(stored_ref, notification_ref)
        self.assertEqual(notification['_uid'], notification_ref)
        self.assertEqual(notification['to'], ['person@example.org'])
        self.assertEqual(notification['from'], AI_ADDRESS)
        self.assertEqual(notification['attachments'], [])
        send_notification.assert_called_once_with(
            args=[notification_ref],
            queue=config.AI_DELIVERY_QUEUE,
        )
        process_job.assert_not_called()

        final_record = AIProcessingLedger(
            storage=processing_storage,
        ).get(resource_id)
        self.assertEqual(
            final_record['failure_notification_state'],
            'QUEUED',
        )
        delivery_record = AIDeliveryLedger(
            storage=delivery_storage,
        ).get(notification_ref)
        self.assertEqual(delivery_record['state'], 'PENDING')

    def test_failed_job_with_invalid_sender_is_marked_skipped(self):
        resource_id = 'failed-invalid-sender-job'
        processing_storage = InMemoryAIProcessingStorage()
        processing_ledger = AIProcessingLedger(
            storage=processing_storage,
            max_attempts=1,
        )
        processing_ledger.ensure_job(resource_id)
        worker = processing_ledger.acquire_lease(
            resource_id,
            'worker-1',
        )
        processing_ledger.mark_retry(
            resource_id,
            worker['lease_token'],
            'simulated provider failure',
        )

        raw_storage = Mock()
        raw_storage.iter.return_value = iter([])
        raw_storage.fetch_text.return_value = 'raw MIME'

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage',
            return_value=processing_storage,
        ), patch(
            'opwen_email_server.integration.celery.get_raw_email_storage',
            return_value=raw_storage,
        ), patch(
            'opwen_email_server.integration.celery.parse_mime_email',
            return_value={
                'from': 'person@example.org, attacker@example.net',
            },
        ), patch(
            'opwen_email_server.integration.celery.get_email_storage',
        ) as email_storage_factory, patch(
            'opwen_email_server.integration.celery.get_ai_delivery_storage',
        ) as delivery_storage_factory, patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring',
        ), patch.object(
            send_ai_reply,
            'apply_async',
        ) as send_notification, patch.object(
            process_service_email,
            'apply_async',
        ) as process_job:
            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 0)
        final_record = AIProcessingLedger(
            storage=processing_storage,
        ).get(resource_id)
        self.assertEqual(
            final_record['failure_notification_state'],
            'SKIPPED',
        )
        email_storage_factory.assert_not_called()
        delivery_storage_factory.assert_not_called()
        send_notification.assert_not_called()
        process_job.assert_not_called()

    def test_expired_worker_lease_is_recovered_and_reacquired(self):
        resource_id = 'crashed-worker-job'
        storage = InMemoryAIProcessingStorage()
        crash_time = datetime.now(timezone.utc) - timedelta(seconds=301)

        crashed_ledger = AIProcessingLedger(
            storage=storage,
            now=lambda: crash_time,
        )
        crashed_ledger.ensure_job(resource_id)
        crashed_worker = crashed_ledger.acquire_lease(
            resource_id,
            'worker-1',
        )
        old_token = crashed_worker['lease_token']

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage',
            return_value=storage,
        ), patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch.object(
            process_service_email,
            'apply_async',
        ) as enqueue:
            raw_storage_factory.return_value.iter.return_value = iter([])

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 1)
        enqueue.assert_called_once_with(
            args=[resource_id],
            queue=config.PROCESS_SERVICE_QUEUE,
        )

        replacement_ledger = AIProcessingLedger(storage=storage)
        replacement_worker = replacement_ledger.acquire_lease(
            resource_id,
            'worker-2',
        )

        self.assertIsNotNone(replacement_worker)
        self.assertNotEqual(
            replacement_worker['lease_token'],
            old_token,
        )
        self.assertEqual(replacement_worker['attempts'], 2)

        stale_update = replacement_ledger.mark_reply_stored(
            resource_id,
            old_token,
            'stale-reply',
        )
        self.assertIsNone(stale_update)

    def test_recovery_enqueues_reserved_processing_jobs(self):
        refs = ['pending-job', 'expired-processing-job', 'active-job']

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger'
        ) as ledger_factory, patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter(refs)
            raw_storage_factory.return_value.iter.return_value = iter([])
            ledger_factory.return_value.reserve_recovery_enqueue.side_effect = [
                True,
                True,
                False,
            ]

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 2)
        self.assertEqual(
            ledger_factory.return_value.reserve_recovery_enqueue.call_args_list,
            [
                ((refs[0],), {'cooldown_seconds': 300}),
                ((refs[1],), {'cooldown_seconds': 300}),
                ((refs[2],), {'cooldown_seconds': 300}),
            ],
        )
        self.assertEqual(enqueue.call_count, 2)
        enqueue.assert_any_call(
            args=[refs[0]],
            queue=config.PROCESS_SERVICE_QUEUE,
        )
        enqueue.assert_any_call(
            args=[refs[1]],
            queue=config.PROCESS_SERVICE_QUEUE,
        )

    def test_publish_failure_keeps_reservation_until_cooldown_expires(self):
        resource_id = 'publish-failure-processing'
        now = datetime.now(timezone.utc)
        clock = {'now': now - timedelta(seconds=601)}
        storage = InMemoryAIProcessingStorage()

        ledger = AIProcessingLedger(
            storage=storage,
            now=lambda: clock['now'],
        )
        ledger.ensure_job(resource_id)
        clock['now'] = now

        def make_ledger(storage):
            return AIProcessingLedger(
                storage=storage,
                now=lambda: clock['now'],
            )

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage',
            return_value=storage,
        ), patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger',
            side_effect=make_ledger,
        ), patch.object(
            process_service_email,
            'apply_async',
            side_effect=[
                RuntimeError('simulated broker publish failure'),
                None,
            ],
        ) as enqueue:
            raw_storage_factory.return_value.iter.return_value = iter([])

            first_recovery = recover_ai_processing.run()
            reserved_record = ledger.get(resource_id)

            self.assertEqual(first_recovery, 0)
            self.assertEqual(
                reserved_record['last_recovery_enqueued_at'],
                now.isoformat(),
            )

            immediate_recovery = recover_ai_processing.run()

            self.assertEqual(immediate_recovery, 0)
            self.assertEqual(enqueue.call_count, 1)

            clock['now'] = now + timedelta(seconds=301)
            later_recovery = recover_ai_processing.run()

        self.assertEqual(later_recovery, 1)
        self.assertEqual(enqueue.call_count, 2)
        enqueue.assert_called_with(
            args=[resource_id],
            queue=config.PROCESS_SERVICE_QUEUE,
        )

    def test_orphaned_ai_email_is_created_and_enqueued_immediately(self):
        resource_id = 'orphaned-ai-email'

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger'
        ) as ledger_factory, patch(
            'opwen_email_server.integration.celery.parse_mime_email',
            return_value={'to': ['ai@bot.lokole.ca']},
        ), patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter([])
            raw_storage_factory.return_value.iter.return_value = iter([resource_id])
            raw_storage_factory.return_value.fetch_text.return_value = 'raw MIME'
            ledger = ledger_factory.return_value
            ledger.get.return_value = None
            ledger.ensure_job_with_status.return_value = (
                {'state': 'PENDING'},
                True,
            )
            ledger.reserve_recovery_enqueue.return_value = True

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 1)
        ledger.ensure_job_with_status.assert_called_once_with(resource_id)
        ledger.reserve_recovery_enqueue.assert_called_once_with(
            resource_id,
            cooldown_seconds=300,
            allow_fresh_pending=True,
        )
        enqueue.assert_called_once_with(
            args=[resource_id],
            queue=config.PROCESS_SERVICE_QUEUE,
        )

    def test_raw_email_scan_ignores_non_ai_email(self):
        resource_id = 'ordinary-email'

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger'
        ) as ledger_factory, patch(
            'opwen_email_server.integration.celery.parse_mime_email',
            return_value={'to': ['echo@bot.lokole.ca']},
        ), patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter([])
            raw_storage_factory.return_value.iter.return_value = iter([resource_id])
            raw_storage_factory.return_value.fetch_text.return_value = 'raw MIME'
            ledger_factory.return_value.get.return_value = None

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 0)
        ledger_factory.return_value.ensure_job.assert_not_called()
        ledger_factory.return_value.reserve_recovery_enqueue.assert_not_called()
        enqueue.assert_not_called()

    def test_raw_email_scan_skips_existing_processing_record(self):
        resource_id = 'existing-ai-job'

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger'
        ) as ledger_factory, patch(
            'opwen_email_server.integration.celery.parse_mime_email'
        ) as parse_email, patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter([])
            raw_storage_factory.return_value.iter.return_value = iter([resource_id])
            ledger_factory.return_value.get.return_value = {'state': 'PROCESSING'}

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 0)
        parse_email.assert_not_called()
        ledger_factory.return_value.ensure_job.assert_not_called()
        enqueue.assert_not_called()

    def test_concurrently_created_pending_job_respects_cooldown(self):
        resource_id = 'concurrent-ai-job'

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger'
        ) as ledger_factory, patch(
            'opwen_email_server.integration.celery.parse_mime_email',
            return_value={'to': ['ai@bot.lokole.ca']},
        ), patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter([])
            raw_storage_factory.return_value.iter.return_value = iter([resource_id])
            raw_storage_factory.return_value.fetch_text.return_value = 'raw MIME'
            ledger = ledger_factory.return_value
            ledger.get.return_value = None
            ledger.ensure_job_with_status.return_value = (
                {'state': 'PENDING'},
                False,
            )
            ledger.reserve_recovery_enqueue.return_value = False

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 0)
        ledger.ensure_job_with_status.assert_called_once_with(resource_id)
        ledger.reserve_recovery_enqueue.assert_called_once_with(
            resource_id,
            cooldown_seconds=300,
            allow_fresh_pending=False,
        )
        enqueue.assert_not_called()

    def test_orphaned_ai_email_is_not_enqueued_without_reservation(self):
        resource_id = 'unreserved-orphan'

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger'
        ) as ledger_factory, patch(
            'opwen_email_server.integration.celery.parse_mime_email',
            return_value={'to': ['ai@bot.lokole.ca']},
        ), patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter([])
            raw_storage_factory.return_value.iter.return_value = iter([resource_id])
            raw_storage_factory.return_value.fetch_text.return_value = 'raw MIME'
            ledger = ledger_factory.return_value
            ledger.get.return_value = None
            ledger.ensure_job_with_status.return_value = (
                {'state': 'PENDING'},
                True,
            )
            ledger.reserve_recovery_enqueue.return_value = False

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 0)
        ledger.ensure_job_with_status.assert_called_once_with(resource_id)
        enqueue.assert_not_called()

    def test_initialization_failure_is_logged_without_exception_details(self):
        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage',
            side_effect=RuntimeError('sensitive storage detail'),
        ), patch(
            'opwen_email_server.integration.celery.logger'
        ) as logger, patch.object(
            process_service_email, 'apply_async'
        ) as enqueue, patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring'
        ):
            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 0)
        logger.error.assert_called_once_with(
            'Unable to initialize AI processing recovery (exception_type=%s)',
            'RuntimeError',
        )
        logger.exception.assert_not_called()
        enqueue.assert_not_called()

    def test_recovery_continues_after_one_record_fails(self):
        refs = ['problem-job', 'recoverable-job']

        with patch(
            'opwen_email_server.integration.celery.get_ai_processing_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.get_raw_email_storage'
        ) as raw_storage_factory, patch(
            'opwen_email_server.integration.celery.AIProcessingLedger'
        ) as ledger_factory, patch.object(
            process_service_email, 'apply_async'
        ) as enqueue:
            storage_factory.return_value.iter.return_value = iter(refs)
            raw_storage_factory.return_value.iter.return_value = iter([])
            ledger_factory.return_value.reserve_recovery_enqueue.side_effect = [
                RuntimeError('sensitive storage detail'),
                True,
            ]

            recovered = recover_ai_processing.run()

        self.assertEqual(recovered, 1)
        self.assertEqual(
            ledger_factory.return_value.reserve_recovery_enqueue.call_count,
            2,
        )
        enqueue.assert_called_once_with(
            args=[refs[1]],
            queue=config.PROCESS_SERVICE_QUEUE,
        )

    def test_task_is_routed_to_processing_queue(self):
        self.assertEqual(
            task_routes[recover_ai_processing.name],
            {'queue': config.PROCESS_SERVICE_QUEUE},
        )

    def test_recovery_is_scheduled_every_60_seconds(self):
        entry = app.conf.beat_schedule['recover-ai-processing']

        self.assertEqual(entry['task'], recover_ai_processing.name)
        self.assertEqual(entry['schedule'], 60.0)
        self.assertEqual(
            entry['options']['queue'],
            config.PROCESS_SERVICE_QUEUE,
        )


class SendgridReceiptCleanupTaskTests(TestCase):

    def test_cleanup_runs_and_logs_counts(self):
        counts = {
            'scanned': 12,
            'deleted': 5,
            'skipped': 6,
            'failed': 1,
        }

        with patch(
            'opwen_email_server.integration.celery.get_sendgrid_receipt_storage'
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.SendgridWebhookReceiptLedger'
        ) as ledger_factory, patch(
            'opwen_email_server.integration.celery.logger'
        ) as logger:
            ledger_factory.return_value.cleanup.return_value = counts

            result = cleanup_sendgrid_webhook_receipts.run()

        self.assertEqual(result, counts)
        ledger_factory.assert_called_once_with(
            storage=storage_factory.return_value,
        )
        ledger_factory.return_value.cleanup.assert_called_once_with()
        logger.info.assert_called_once_with(
            'SendGrid webhook receipt cleanup: scanned=%d deleted=%d skipped=%d failed=%d',
            12,
            5,
            6,
            1,
        )

    def test_successful_cleanup_records_monitoring_counts(self):
        task_name = 'cleanup_sendgrid_webhook_receipts'
        monitor = object()
        counts = {
            'scanned': 12,
            'deleted': 5,
            'skipped': 7,
            'failed': 0,
        }

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(monitor, 'run-success'),
        ) as begin, patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring',
        ) as complete, patch(
            'opwen_email_server.integration.celery.SendgridWebhookReceiptLedger',
        ) as ledger_factory:
            ledger_factory.return_value.cleanup.return_value = counts

            result = cleanup_sendgrid_webhook_receipts.run()

        self.assertEqual(result, counts)
        begin.assert_called_once_with(task_name)
        complete.assert_called_once_with(
            monitor,
            task_name,
            'run-success',
            'SUCCESS',
            counts=counts,
        )

    def test_cleanup_with_record_failures_records_failed_outcome(self):
        task_name = 'cleanup_sendgrid_webhook_receipts'
        monitor = object()
        counts = {
            'scanned': 12,
            'deleted': 4,
            'skipped': 6,
            'failed': 2,
        }

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(monitor, 'run-failed'),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring',
        ) as complete, patch(
            'opwen_email_server.integration.celery.get_sendgrid_receipt_storage',
        ), patch(
            'opwen_email_server.integration.celery.SendgridWebhookReceiptLedger',
        ) as ledger_factory:
            ledger_factory.return_value.cleanup.return_value = counts

            result = cleanup_sendgrid_webhook_receipts.run()

        self.assertEqual(result, counts)
        complete.assert_called_once_with(
            monitor,
            task_name,
            'run-failed',
            'FAILED',
            counts=counts,
        )

    def test_initialization_failure_records_failed_monitoring_outcome(self):
        task_name = 'cleanup_sendgrid_webhook_receipts'
        monitor = object()
        expected_counts = {
            'scanned': 0,
            'deleted': 0,
            'skipped': 0,
            'failed': 1,
        }

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(monitor, 'run-init-failed'),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring',
        ) as complete, patch(
            'opwen_email_server.integration.celery.get_sendgrid_receipt_storage',
            side_effect=RuntimeError('sensitive storage detail'),
        ), patch(
            'opwen_email_server.integration.celery.logger',
        ):
            result = cleanup_sendgrid_webhook_receipts.run()

        self.assertEqual(result, expected_counts)
        complete.assert_called_once_with(
            monitor,
            task_name,
            'run-init-failed',
            'FAILED',
            counts=expected_counts,
        )

    def test_monitoring_unavailable_does_not_interrupt_cleanup(self):
        counts = {
            'scanned': 8,
            'deleted': 3,
            'skipped': 5,
            'failed': 0,
        }

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring',
        ) as complete, patch(
            'opwen_email_server.integration.celery.get_sendgrid_receipt_storage',
        ), patch(
            'opwen_email_server.integration.celery.SendgridWebhookReceiptLedger',
        ) as ledger_factory:
            ledger_factory.return_value.cleanup.return_value = counts

            result = cleanup_sendgrid_webhook_receipts.run()

        self.assertEqual(result, counts)
        ledger_factory.return_value.cleanup.assert_called_once_with()
        complete.assert_called_once_with(
            None,
            'cleanup_sendgrid_webhook_receipts',
            None,
            'SUCCESS',
            counts=counts,
        )

    def test_initialization_failure_is_logged_and_reported(self):
        with patch(
            'opwen_email_server.integration.celery.get_sendgrid_receipt_storage',
            side_effect=RuntimeError(
                'Sensitive detail: api_key=secret-test-value',
            ),
        ), patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(None, None),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring',
        ), patch(
            'opwen_email_server.integration.celery.logger'
        ) as logger:
            result = cleanup_sendgrid_webhook_receipts.run()

        self.assertEqual(
            result,
            {
                'scanned': 0,
                'deleted': 0,
                'skipped': 0,
                'failed': 1,
            },
        )
        logger.error.assert_called_once_with(
            'Unable to clean up SendGrid webhook receipts (exception_type=%s)',
            'RuntimeError',
        )
        logger.exception.assert_not_called()

    def test_task_is_routed_to_ai_delivery_queue(self):
        task_name = cleanup_sendgrid_webhook_receipts.name

        self.assertEqual(
            task_routes[task_name],
            {'queue': config.AI_DELIVERY_QUEUE},
        )

    def test_daily_schedule_is_0330_utc(self):
        self.assertEqual(app.conf.timezone, 'UTC')
        self.assertTrue(app.conf.enable_utc)

        entry = app.conf.beat_schedule[
            'cleanup-sendgrid-webhook-receipts'
        ]
        self.assertEqual(
            entry['task'],
            cleanup_sendgrid_webhook_receipts.name,
        )
        self.assertEqual(
            entry['options']['queue'],
            config.AI_DELIVERY_QUEUE,
        )
        self.assertEqual(entry['schedule'].hour, {3})
        self.assertEqual(entry['schedule'].minute, {30})


class AIWorkerStaleTaskTests(TestCase):

    def test_stale_workers_are_marked_and_success_is_recorded(self):
        task_name = 'mark_stale_ai_workers'
        monitor = object()
        stale_worker_ids = ['worker-1', 'worker-2']
        expected_counts = {
            'marked_stale': 2,
            'failed': 0,
        }

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(monitor, 'run-success'),
        ) as begin, patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring',
        ) as complete, patch(
            'opwen_email_server.integration.celery.get_ai_monitoring_storage',
        ) as storage_factory, patch(
            'opwen_email_server.integration.celery.AIWorkerMonitor',
        ) as worker_monitor_factory, patch(
            'opwen_email_server.integration.celery.logger',
        ) as logger:
            worker_monitor_factory.return_value.mark_stale_workers.return_value = stale_worker_ids

            result = mark_stale_ai_workers.run()

        self.assertEqual(result, expected_counts)
        begin.assert_called_once_with(task_name)
        worker_monitor_factory.assert_called_once_with(
            storage=storage_factory.return_value,
        )
        worker_monitor_factory.return_value.mark_stale_workers.assert_called_once_with()
        logger.info.assert_called_once_with(
            'AI worker stale check: marked_stale=%d failed=%d',
            2,
            0,
        )
        complete.assert_called_once_with(
            monitor,
            task_name,
            'run-success',
            'SUCCESS',
            counts=expected_counts,
        )

    def test_stale_worker_detection_failure_is_logged_and_monitored(self):
        task_name = 'mark_stale_ai_workers'
        monitor = object()
        expected_counts = {
            'marked_stale': 0,
            'failed': 1,
        }

        with patch(
            'opwen_email_server.integration.celery._begin_ai_task_monitoring',
            return_value=(monitor, 'run-failed'),
        ), patch(
            'opwen_email_server.integration.celery._complete_ai_task_monitoring',
        ) as complete, patch(
            'opwen_email_server.integration.celery.get_ai_monitoring_storage',
            side_effect=RuntimeError('sensitive storage detail'),
        ), patch(
            'opwen_email_server.integration.celery.logger',
        ) as logger:
            result = mark_stale_ai_workers.run()

        self.assertEqual(result, expected_counts)
        logger.error.assert_called_once_with(
            'Unable to mark stale AI workers (exception_type=%s)',
            'RuntimeError',
        )
        logger.exception.assert_not_called()
        complete.assert_called_once_with(
            monitor,
            task_name,
            'run-failed',
            'FAILED',
            counts=expected_counts,
        )

    def test_task_is_routed_to_ai_delivery_queue(self):
        self.assertEqual(
            task_routes[mark_stale_ai_workers.name],
            {'queue': config.AI_DELIVERY_QUEUE},
        )

    def test_stale_worker_check_is_scheduled_every_60_seconds(self):
        self.assertEqual(app.conf.timezone, 'UTC')
        self.assertTrue(app.conf.enable_utc)

        entry = app.conf.beat_schedule['mark-stale-ai-workers']

        self.assertEqual(entry['task'], mark_stale_ai_workers.name)
        self.assertEqual(entry['schedule'], 60.0)
        self.assertEqual(
            entry['options']['queue'],
            config.AI_DELIVERY_QUEUE,
        )


class AIWorkerLifecycleTests(TestCase):

    def tearDown(self):
        celery_integration._ai_worker_monitor = None
        celery_integration._ai_worker_id = None
        celery_integration._ai_worker_stop_event = None
        celery_integration._ai_worker_thread = None

    def test_worker_ready_registers_and_starts_heartbeat_thread(self):
        monitor = Mock()
        monitor.start.return_value = 'worker-test-1'
        stop_event = Mock()
        thread = Mock()
        thread.is_alive.return_value = True
        storage = Mock()

        with patch.object(
            celery_integration, 'get_ai_monitoring_storage', return_value=storage,
        ), patch.object(
            celery_integration, 'AIWorkerMonitor', return_value=monitor,
        ), patch.object(
            celery_integration, 'Event', return_value=stop_event,
        ), patch.object(
            celery_integration, 'Thread', return_value=thread,
        ):
            celery_integration._start_ai_worker_monitor()

            monitor.start.assert_called_once_with()
            celery_integration.Thread.assert_called_once_with(
                target=celery_integration._ai_worker_heartbeat_loop,
                args=(monitor, 'worker-test-1', stop_event),
                daemon=True,
                name='lokole-ai-worker-heartbeat',
            )
            thread.start.assert_called_once_with()
            self.assertIs(celery_integration._ai_worker_monitor, monitor)
            self.assertEqual(celery_integration._ai_worker_id, 'worker-test-1')

            celery_integration._stop_ai_worker_monitor()

        stop_event.set.assert_called_once_with()
        thread.join.assert_called_once_with(timeout=5)
        monitor.stop.assert_called_once_with('worker-test-1')

    def test_worker_ready_monitor_storage_failure_is_best_effort(self):
        with patch.object(
            celery_integration, 'get_ai_monitoring_storage',
            side_effect=RuntimeError('sensitive storage detail'),
        ), patch.object(celery_integration, 'logger') as logger:
            celery_integration._start_ai_worker_monitor()

        logger.error.assert_called_once_with(
            'Unable to start AI worker monitoring (exception_type=%s)',
            'RuntimeError',
        )
        self.assertIsNone(celery_integration._ai_worker_monitor)
        self.assertIsNone(celery_integration._ai_worker_id)
        self.assertIsNone(celery_integration._ai_worker_thread)

    def test_worker_startup_failure_marks_registered_worker_offline(self):
        monitor = Mock()
        monitor.start.return_value = 'worker-test-2'
        thread = Mock()
        thread.start.side_effect = RuntimeError('thread startup detail')
        stop_event = Mock()

        with patch.object(
            celery_integration, 'get_ai_monitoring_storage', return_value=Mock(),
        ), patch.object(
            celery_integration, 'AIWorkerMonitor', return_value=monitor,
        ), patch.object(
            celery_integration, 'Event', return_value=stop_event,
        ), patch.object(
            celery_integration, 'Thread', return_value=thread,
        ), patch.object(celery_integration, 'logger') as logger:
            celery_integration._start_ai_worker_monitor()

        monitor.stop.assert_called_once_with('worker-test-2')
        logger.error.assert_called_once_with(
            'Unable to start AI worker monitoring (exception_type=%s)',
            'RuntimeError',
        )
        self.assertIsNone(celery_integration._ai_worker_monitor)
        self.assertIsNone(celery_integration._ai_worker_id)
        self.assertIsNone(celery_integration._ai_worker_thread)

    def test_worker_shutdown_stops_heartbeat_and_marks_worker_offline(self):
        monitor = Mock()
        stop_event = Mock()
        thread = Mock()
        thread.is_alive.return_value = True
        celery_integration._ai_worker_monitor = monitor
        celery_integration._ai_worker_id = 'worker-test-3'
        celery_integration._ai_worker_stop_event = stop_event
        celery_integration._ai_worker_thread = thread

        celery_integration._stop_ai_worker_monitor()

        stop_event.set.assert_called_once_with()
        thread.join.assert_called_once_with(timeout=5)
        monitor.stop.assert_called_once_with('worker-test-3')
        self.assertIsNone(celery_integration._ai_worker_monitor)
        self.assertIsNone(celery_integration._ai_worker_id)
        self.assertIsNone(celery_integration._ai_worker_stop_event)
        self.assertIsNone(celery_integration._ai_worker_thread)
