import logging
from email.utils import getaddresses
from email.utils import parseaddr
from threading import Event
from threading import Lock
from threading import Thread
from datetime import datetime
from datetime import timezone
from math import ceil

from celery import Celery
from celery import signals
from celery.schedules import crontab
from kombu import Exchange
from kombu import Queue

from opwen_email_server import config
from opwen_email_server.actions import IndexReceivedEmailForMailbox
from opwen_email_server.actions import IndexSentEmailForMailbox
from opwen_email_server.actions import ProcessServiceEmail
from opwen_email_server.actions import RegisterClient
from opwen_email_server.actions import SendOutboundEmails
from opwen_email_server.actions import StoreInboundEmails
from opwen_email_server.actions import StoreWrittenClientEmails
from opwen_email_server.integration.azure import get_ai_delivery_storage
from opwen_email_server.integration.azure import get_ai_monitoring_storage
from opwen_email_server.integration.azure import get_ai_processing_storage
from opwen_email_server.integration.azure import get_auth
from opwen_email_server.integration.azure import get_client_storage
from opwen_email_server.integration.azure import get_email_storage
from opwen_email_server.integration.azure import get_guid_source
from opwen_email_server.integration.azure import get_mailbox_storage
from opwen_email_server.integration.azure import get_pending_storage
from opwen_email_server.integration.azure import get_raw_email_storage
from opwen_email_server.integration.azure import get_sendgrid_receipt_storage
from opwen_email_server.integration.azure import get_user_storage
from opwen_email_server.mailers import AI_ADDRESS
from opwen_email_server.mailers import REGISTRY
from opwen_email_server.utils.email_parser import parse_mime_email
from opwen_email_server.services.ai_delivery import AIDeliveryLedger
from opwen_email_server.services.ai_delivery import ACCEPTED
from opwen_email_server.services.ai_delivery import DELIVERED
from opwen_email_server.services.ai_monitoring import AIOperationalMonitor
from opwen_email_server.services.ai_monitoring import AIWorkerMonitor
from opwen_email_server.services.ai_processing import AIProcessingLedger
from opwen_email_server.services.ai_processing import FAILURE_NOTIFICATION_PENDING
from opwen_email_server.services.ai_processing import FAILURE_NOTIFICATION_QUEUED
from opwen_email_server.services.ai_processing import FAILURE_NOTIFICATION_SKIPPED
from opwen_email_server.services.ai_processing import FAILED
from opwen_email_server.services.ai_sendgrid import SendAIDeliveryEmail
from opwen_email_server.services.dns import SetupMxRecords
from opwen_email_server.services.sendgrid import SendSendgridEmail
from opwen_email_server.services.sendgrid import SetupSendgridMailbox
from opwen_email_server.services.sendgrid_receipts import SendgridWebhookReceiptLedger

celery = Celery(broker=config.QUEUE_BROKER)


@celery.task(ignore_result=True)
def register_client(domain: str, owner: str) -> None:
    action = RegisterClient(
        auth=get_auth(),
        client_storage=get_client_storage(),
        setup_mailbox=SetupSendgridMailbox(
            key=config.SENDGRID_KEY,
            max_retries=config.SENDGRID_MAX_RETRIES,
            retry_interval_seconds=config.SENDGRID_RETRY_INTERVAL_SECONDS,
            security_policy_id=config.SENDGRID_INBOUND_SECURITY_POLICY_ID,
        ),
        setup_mx_records=SetupMxRecords(
            account=config.DNS_ACCOUNT,
            secret=config.DNS_SECRET,
            provider=config.DNS_PROVIDER,
        ),
        client_id_source=get_guid_source(),
    )

    action(domain, owner)


@celery.task(ignore_result=True)
def index_received_email_for_mailbox(resource_id: str) -> None:
    action = IndexReceivedEmailForMailbox(
        email_storage=get_email_storage(),
        mailbox_storage=get_mailbox_storage(),
    )

    action(resource_id)


@celery.task(ignore_result=True)
def index_sent_email_for_mailbox(resource_id: str) -> None:
    action = IndexSentEmailForMailbox(
        email_storage=get_email_storage(),
        mailbox_storage=get_mailbox_storage(),
    )

    action(resource_id)


def _index_ai_reply_for_mailbox(result_ref: str, folder: str) -> None:
    if folder == 'sent':
        action = IndexSentEmailForMailbox(
            email_storage=get_email_storage(),
            mailbox_storage=get_mailbox_storage(),
        )
    elif folder == 'received':
        action = IndexReceivedEmailForMailbox(
            email_storage=get_email_storage(),
            mailbox_storage=get_mailbox_storage(),
        )
    else:
        raise ValueError('folder must be sent or received')

    result = action(result_ref)
    if not isinstance(result, tuple) or len(result) < 2 or result[1] != 200:
        raise RuntimeError('AI reply mailbox indexing action did not succeed')

    ledger = AIDeliveryLedger(storage=get_ai_delivery_storage())
    if not ledger.mark_indexed(result_ref, folder):
        raise RuntimeError('Unable to record completed AI reply mailbox indexing')


@celery.task(ignore_result=True)
def index_ai_reply_sent_for_mailbox(result_ref: str) -> None:
    _index_ai_reply_for_mailbox(result_ref, 'sent')


@celery.task(ignore_result=True)
def index_ai_reply_received_for_mailbox(result_ref: str) -> None:
    _index_ai_reply_for_mailbox(result_ref, 'received')


@celery.task(ignore_result=True)
def inbound_store(resource_id: str) -> None:
    action = StoreInboundEmails(
        raw_email_storage=get_raw_email_storage(),
        email_storage=get_email_storage(),
        pending_storage=get_pending_storage(),
        next_task=index_received_email_for_mailbox.delay,
    )

    action(resource_id)


def send_and_index_email(resource_id: str) -> None:
    send.delay(resource_id)
    index_sent_email_for_mailbox.delay(resource_id)
    index_received_email_for_mailbox.delay(resource_id)


@celery.task(ignore_result=True)
def written_store(resource_id: str) -> None:
    action = StoreWrittenClientEmails(
        client_storage=get_client_storage(),
        email_storage=get_email_storage(),
        user_storage=get_user_storage(),
        next_task=send_and_index_email,
    )

    action(resource_id)


@celery.task(ignore_result=True)
def send(resource_id: str) -> None:
    action = SendOutboundEmails(
        email_storage=get_email_storage(),
        send_email=SendSendgridEmail(key=config.SENDGRID_KEY),
    )

    action(resource_id)


logger = logging.getLogger(__name__)


_AI_WORKER_HEARTBEAT_INTERVAL_SECONDS = 30
_AI_WORKER_SHUTDOWN_JOIN_SECONDS = 5

_ai_worker_monitor_lock = Lock()
_ai_worker_monitor = None
_ai_worker_id = None
_ai_worker_stop_event = None
_ai_worker_thread = None


def _ai_worker_heartbeat_loop(monitor, worker_id, stop_event):
    while not stop_event.wait(_AI_WORKER_HEARTBEAT_INTERVAL_SECONDS):
        try:
            if not monitor.heartbeat(worker_id):
                logger.error('AI worker heartbeat was not accepted')
                break
        except Exception as ex:
            logger.error(
                'Unable to record AI worker heartbeat (exception_type=%s)',
                type(ex).__name__,
            )


def _start_ai_worker_monitor(sender=None, **kwargs):
    global _ai_worker_monitor
    global _ai_worker_id
    global _ai_worker_stop_event
    global _ai_worker_thread

    with _ai_worker_monitor_lock:
        if _ai_worker_thread is not None and _ai_worker_thread.is_alive():
            return

        monitor = None
        try:
            monitor = AIWorkerMonitor(storage=get_ai_monitoring_storage())
            worker_id = monitor.start()
            if not worker_id:
                logger.error('Unable to register AI worker monitoring')
                return

            stop_event = Event()
            thread = Thread(
                target=_ai_worker_heartbeat_loop,
                args=(monitor, worker_id, stop_event),
                daemon=True,
                name='lokole-ai-worker-heartbeat',
            )

            _ai_worker_monitor = monitor
            _ai_worker_id = worker_id
            _ai_worker_stop_event = stop_event
            _ai_worker_thread = thread
            thread.start()
        except Exception as ex:
            if monitor is not None and 'worker_id' in locals():
                try:
                    monitor.stop(worker_id)
                except Exception as cleanup_ex:
                    logger.error(
                        'Unable to clean up AI worker registration (exception_type=%s)',
                        type(cleanup_ex).__name__,
                    )

            _ai_worker_monitor = None
            _ai_worker_id = None
            _ai_worker_stop_event = None
            _ai_worker_thread = None
            logger.error(
                'Unable to start AI worker monitoring (exception_type=%s)',
                type(ex).__name__,
            )


def _stop_ai_worker_monitor(sender=None, **kwargs):
    global _ai_worker_monitor
    global _ai_worker_id
    global _ai_worker_stop_event
    global _ai_worker_thread

    with _ai_worker_monitor_lock:
        monitor = _ai_worker_monitor
        worker_id = _ai_worker_id
        stop_event = _ai_worker_stop_event
        thread = _ai_worker_thread

        _ai_worker_monitor = None
        _ai_worker_id = None
        _ai_worker_stop_event = None
        _ai_worker_thread = None

    if stop_event is not None:
        stop_event.set()

    if thread is not None and thread.is_alive():
        thread.join(timeout=_AI_WORKER_SHUTDOWN_JOIN_SECONDS)

    if monitor is not None and worker_id is not None:
        try:
            monitor.stop(worker_id)
        except Exception as ex:
            logger.error(
                'Unable to mark AI worker offline (exception_type=%s)',
                type(ex).__name__,
            )


signals.worker_ready.connect(_start_ai_worker_monitor, weak=False)
signals.worker_shutdown.connect(_stop_ai_worker_monitor, weak=False)


def _begin_ai_task_monitoring(task_name):
    try:
        monitor = AIOperationalMonitor(storage=get_ai_monitoring_storage())
        return monitor, monitor.begin(task_name)
    except Exception as ex:
        logger.error(
            'Unable to start AI task monitoring (exception_type=%s)',
            type(ex).__name__,
        )
        return None, None


def _complete_ai_task_monitoring(monitor, task_name, run_token, outcome, counts=None):
    if monitor is None or run_token is None:
        return

    try:
        monitor.complete(
            task_name,
            run_token,
            outcome,
            counts=counts,
        )
    except Exception as ex:
        logger.error(
            'Unable to complete AI task monitoring (exception_type=%s)',
            type(ex).__name__,
        )


def _schedule_ai_processing_retry(resource_id: str, ledger) -> None:
    record = ledger.get(resource_id)
    if record is None:
        return

    state = record.get('state')

    if state in ('RETRY_WAIT', 'REPLY_STORED'):
        deadline = record.get('next_attempt_at')
        if state == 'REPLY_STORED' and not deadline:
            process_service_email.apply_async(
                args=[resource_id],
                countdown=5,
            )
            return
    elif state == 'PROCESSING':
        deadline = record.get('lease_expires_at')
    elif state == 'PENDING':
        process_service_email.apply_async(
            args=[resource_id],
            countdown=5,
        )
        return
    else:
        # FAILED and DELIVERY_QUEUED are terminal for this task.
        return

    if not deadline:
        return

    retry_at = datetime.fromisoformat(deadline)
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)

    countdown = max(
        1,
        ceil((retry_at - datetime.now(timezone.utc)).total_seconds()),
    )
    process_service_email.apply_async(
        args=[resource_id],
        countdown=countdown,
    )


def _schedule_ai_delivery_retry(result_ref: str, record: dict) -> None:
    deadline = record.get('next_attempt_at')
    if not deadline:
        return

    retry_at = datetime.fromisoformat(deadline)
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)

    countdown = max(
        1,
        ceil((retry_at - datetime.now(timezone.utc)).total_seconds()),
    )
    send_ai_reply.apply_async(
        args=[result_ref],
        countdown=countdown,
    )


@celery.task(ignore_result=True)
def send_ai_reply(result_ref: str) -> None:
    ledger = AIDeliveryLedger(storage=get_ai_delivery_storage())

    # Fail before acquiring a lease if AI delivery is not configured.
    sender = SendAIDeliveryEmail(key=config.SENDGRID_KEY)

    lease = ledger.acquire_lease(
        result_ref,
        owner='ai-delivery-worker',
    )
    if lease is None:
        return

    lease_token = lease['lease_token']

    try:
        email = get_email_storage().fetch_object(result_ref)
    except Exception as ex:
        outcome = {
            'outcome': 'RETRYABLE',
            'status_code': None,
            'retry_after_seconds': None,
            'error': 'Unable to fetch stored AI reply: {}'.format(
                type(ex).__name__
            ),
        }
    else:
        try:
            outcome = sender(
                email,
                result_ref=result_ref,
                attempt_id=lease_token,
            )
        except Exception as ex:
            # A failure during the send call may have happened after
            # SendGrid accepted the message. Never retry that blindly.
            outcome = {
                'outcome': 'UNKNOWN',
                'status_code': None,
                'retry_after_seconds': None,
                'error': 'Unexpected AI send error: {}'.format(
                    type(ex).__name__
                ),
            }

    completed = ledger.complete_attempt(
        result_ref,
        lease_token=lease_token,
        outcome=outcome['outcome'],
        status_code=outcome.get('status_code'),
        retry_after_seconds=outcome.get('retry_after_seconds'),
        error=outcome.get('error'),
    )

    if completed is None:
        logger.warning(
            'AI delivery lease was no longer active',
        )
        return

    if completed['state'] == 'RETRY_WAIT':
        _schedule_ai_delivery_retry(result_ref, completed)


@celery.task(ignore_result=True)
def recover_ai_deliveries() -> int:
    monitor, run_token = _begin_ai_task_monitoring('recover_ai_deliveries')
    failures = 0
    scanned = 0
    recovered = 0

    sendgrid_available = bool(config.SENDGRID_KEY)
    if not sendgrid_available:
        logger.warning(
            'SendGrid API key is not configured; checking stale AI delivery leases only'
        )

    try:
        storage = get_ai_delivery_storage()
        ledger = AIDeliveryLedger(storage=storage)
    except Exception as ex:
        failures += 1
        logger.error(
            'Unable to initialize AI delivery recovery (exception_type=%s)',
            type(ex).__name__,
        )
        _complete_ai_task_monitoring(
            monitor,
            'recover_ai_deliveries',
            run_token,
            'FAILED',
            counts={'scanned': scanned, 'recovered': recovered, 'failed': failures},
        )
        return 0

    try:
        for result_ref in storage.iter():
            scanned += 1
            try:
                # Expire abandoned attempts independently of SendGrid.
                # An UNKNOWN provider outcome must never be automatically resent.
                if ledger.expire_stale_lease(result_ref):
                    continue

                if not sendgrid_available:
                    continue

                reserved = ledger.reserve_recovery_enqueue(
                    result_ref,
                    cooldown_seconds=300,
                )
                if not reserved:
                    continue

                send_ai_reply.apply_async(
                    args=[result_ref],
                    queue=config.AI_DELIVERY_QUEUE,
                )
                recovered += 1

            except Exception as ex:
                failures += 1
                logger.error(
                    'Unable to recover AI delivery (exception_type=%s)',
                    type(ex).__name__,
                )
    except Exception as ex:
        failures += 1
        logger.error(
            'Unable to scan AI delivery records (exception_type=%s)',
            type(ex).__name__,
        )

    if recovered:
        logger.info('Queued recovery for %d AI deliveries', recovered)

    outcome = 'FAILED' if failures else 'SUCCESS'
    _complete_ai_task_monitoring(
        monitor,
        'recover_ai_deliveries',
        run_token,
        outcome,
        counts={'scanned': scanned, 'recovered': recovered, 'failed': failures},
    )

    return recovered


@celery.task(ignore_result=True)
def recover_ai_mailbox_indexing() -> int:
    monitor, run_token = _begin_ai_task_monitoring(
        'recover_ai_mailbox_indexing'
    )
    failures = 0
    scanned = 0
    recovered = 0

    folder_tasks = (
        ('sent', index_ai_reply_sent_for_mailbox, config.MAILBOX_SENT_QUEUE),
        (
            'received',
            index_ai_reply_received_for_mailbox,
            config.MAILBOX_RECEIVED_QUEUE,
        ),
    )

    try:
        storage = get_ai_delivery_storage()
        ledger = AIDeliveryLedger(storage=storage)
    except Exception as ex:
        failures += 1
        logger.error(
            'Unable to initialize AI mailbox indexing recovery '
            '(exception_type=%s)',
            type(ex).__name__,
        )
        _complete_ai_task_monitoring(
            monitor,
            'recover_ai_mailbox_indexing',
            run_token,
            'FAILED',
            counts={
                'scanned': scanned,
                'recovered': recovered,
                'failed': failures,
            },
        )
        return 0

    try:
        for result_ref in storage.iter():
            scanned += 1

            # Only index replies that SendGrid has accepted or delivered.
            try:
                record = ledger.get(result_ref)
            except Exception as ex:
                failures += 1
                logger.error(
                    'Unable to read AI mailbox indexing record during recovery '
                    '(exception_type=%s)',
                    type(ex).__name__,
                )
                continue

            if not record or record.get('state') not in (
                ACCEPTED,
                DELIVERED,
            ):
                continue

            # Repair missing indexing metadata before reserving either
            # folder. This also recovers records left incomplete by enqueue.
            try:
                initialized = ledger.ensure_mailbox_indexing(result_ref)
                if initialized is None:
                    raise RuntimeError(
                        'Unable to initialize AI mailbox indexing'
                    )
            except Exception as ex:
                failures += 1
                logger.error(
                    'Unable to initialize AI mailbox indexing during recovery '
                    '(exception_type=%s)',
                    type(ex).__name__,
                )
                continue

            # Each folder is reserved and queued independently.
            for folder, task, queue_name in folder_tasks:
                try:
                    reserved = ledger.reserve_indexing_enqueue(
                        result_ref,
                        folder,
                        cooldown_seconds=300,
                    )
                    if not reserved:
                        continue

                    task.apply_async(
                        args=[result_ref],
                        queue=queue_name,
                    )
                    recovered += 1

                except Exception as ex:
                    failures += 1
                    logger.error(
                        'Unable to recover AI mailbox indexing '
                        '(folder=%s, exception_type=%s)',
                        folder,
                        type(ex).__name__,
                    )

    except Exception as ex:
        failures += 1
        logger.error(
            'Unable to scan AI mailbox indexing records '
            '(exception_type=%s)',
            type(ex).__name__,
        )

    if recovered:
        logger.info(
            'Queued recovery for %d AI mailbox indexing operations',
            recovered,
        )

    outcome = 'FAILED' if failures else 'SUCCESS'
    _complete_ai_task_monitoring(
        monitor,
        'recover_ai_mailbox_indexing',
        run_token,
        outcome,
        counts={
            'scanned': scanned,
            'recovered': recovered,
            'failed': failures,
        },
    )

    return recovered


def _validated_ai_failure_recipient(sender: str):
    if not isinstance(sender, str) or not sender:
        return None

    if any(ord(character) < 32 or ord(character) == 127 for character in sender):
        return None

    addresses = getaddresses([sender])
    if len(addresses) != 1:
        return None

    _, address = addresses[0]
    _, parsed_address = parseaddr(sender)

    if not address or address != parsed_address:
        return None

    if address.count('@') != 1 or any(character.isspace() for character in address):
        return None

    local_part, domain = address.rsplit('@', 1)
    if not local_part or not domain:
        return None

    if address.lower() == AI_ADDRESS.lower():
        return None

    return address


def _recover_ai_failure_notification(
    resource_id: str,
    record: dict,
    ledger: AIProcessingLedger,
    raw_storage,
) -> bool:
    if record.get('state') != FAILED:
        return False

    if record.get('failure_notification_state') != FAILURE_NOTIFICATION_PENDING:
        return False

    if not ledger.reserve_failure_notification_enqueue(
        resource_id,
        cooldown_seconds=300,
    ):
        return False

    raw_email = raw_storage.fetch_text(resource_id)
    original_email = parse_mime_email(raw_email)
    recipient = _validated_ai_failure_recipient(
        original_email.get('from')
    )

    if recipient is None:
        updated = ledger.mark_failure_notification(
            resource_id,
            FAILURE_NOTIFICATION_SKIPPED,
        )
        if updated is None:
            raise RuntimeError(
                'Unable to mark AI failure notification as skipped'
            )
        logger.warning(
            'Skipped AI failure notification because sender was invalid'
        )
        return False

    notification_ref = record.get('failure_notification_ref')
    if not notification_ref:
        updated = ledger.mark_failure_notification(
            resource_id,
            FAILURE_NOTIFICATION_SKIPPED,
        )
        if updated is None:
            raise RuntimeError(
                'Unable to mark AI failure notification as skipped'
            )
        logger.warning(
            'Skipped AI failure notification because its reference was missing'
        )
        return False

    notification = {
        '_uid': notification_ref,
        'to': [recipient],
        'cc': [],
        'bcc': [],
        'from': AI_ADDRESS,
        'sent_at': datetime.now(timezone.utc).isoformat(),
        'subject': 'Lokole AI: Unable to complete your request',
        'body': (
            'Sorry, Lokole AI could not complete your research request '
            'after several attempts. Please try again later. If the problem '
            'continues, contact your Lokole administrator.'
        ),
        'attachments': [],
    }

    get_email_storage().store_object(notification_ref, notification)

    delivery_ledger = AIDeliveryLedger(
        storage=get_ai_delivery_storage(),
    )
    delivery_ledger.ensure_delivery(notification_ref)

    send_ai_reply.apply_async(
        args=[notification_ref],
        queue=config.AI_DELIVERY_QUEUE,
    )

    updated = ledger.mark_failure_notification(
        resource_id,
        FAILURE_NOTIFICATION_QUEUED,
    )
    if updated is None:
        raise RuntimeError('Unable to mark AI failure notification as queued')

    return True


@celery.task(ignore_result=True)
def recover_ai_processing() -> int:
    monitor, run_token = _begin_ai_task_monitoring('recover_ai_processing')
    failures = 0
    scanned = 0
    recovered = 0

    try:
        storage = get_ai_processing_storage()
        raw_storage = get_raw_email_storage()
        ledger = AIProcessingLedger(storage=storage)
    except Exception as ex:
        failures += 1
        logger.error(
            'Unable to initialize AI processing recovery (exception_type=%s)',
            type(ex).__name__,
        )
        _complete_ai_task_monitoring(
            monitor,
            'recover_ai_processing',
            run_token,
            'FAILED',
            counts={'scanned': scanned, 'recovered': recovered, 'failed': failures},
        )
        return 0

    try:
        for resource_id in storage.iter():
            scanned += 1
            try:
                record = ledger.get(resource_id)
                if record is None:
                    continue

                if record.get('state') == FAILED:
                    if _recover_ai_failure_notification(
                        resource_id,
                        record,
                        ledger,
                        raw_storage,
                    ):
                        recovered += 1
                    continue

                reserved = ledger.reserve_recovery_enqueue(
                    resource_id,
                    cooldown_seconds=300,
                )
                if not reserved:
                    continue

                process_service_email.apply_async(
                    args=[resource_id],
                    queue=config.PROCESS_SERVICE_QUEUE,
                )
                recovered += 1

            except Exception as ex:
                failures += 1
                logger.error(
                    'Unable to recover AI processing job (exception_type=%s)',
                    type(ex).__name__,
                )
    except Exception as ex:
        failures += 1
        logger.error(
            'Unable to scan AI processing records (exception_type=%s)',
            type(ex).__name__,
        )

    try:
        for resource_id in raw_storage.iter():
            scanned += 1
            try:
                if ledger.get(resource_id) is not None:
                    continue

                raw_email = raw_storage.fetch_text(resource_id)
                email = parse_mime_email(raw_email)

                if AI_ADDRESS not in email.get('to', []):
                    continue

                _, created = ledger.ensure_job_with_status(resource_id)

                reserved = ledger.reserve_recovery_enqueue(
                    resource_id,
                    cooldown_seconds=300,
                    allow_fresh_pending=created,
                )
                if not reserved:
                    continue

                process_service_email.apply_async(
                    args=[resource_id],
                    queue=config.PROCESS_SERVICE_QUEUE,
                )
                recovered += 1

            except Exception as ex:
                failures += 1
                logger.error(
                    'Unable to recover orphaned AI email (exception_type=%s)',
                    type(ex).__name__,
                )
    except Exception as ex:
        failures += 1
        logger.error(
            'Unable to scan raw inbound emails for AI recovery (exception_type=%s)',
            type(ex).__name__,
        )

    if recovered:
        logger.info('Queued recovery for %d AI processing jobs', recovered)

    outcome = 'FAILED' if failures else 'SUCCESS'
    _complete_ai_task_monitoring(
        monitor,
        'recover_ai_processing',
        run_token,
        outcome,
        counts={'scanned': scanned, 'recovered': recovered, 'failed': failures},
    )

    return recovered


@celery.task(ignore_result=True)
def cleanup_sendgrid_webhook_receipts() -> dict:
    task_name = 'cleanup_sendgrid_webhook_receipts'
    monitor, run_token = _begin_ai_task_monitoring(task_name)

    try:
        storage = get_sendgrid_receipt_storage()
        ledger = SendgridWebhookReceiptLedger(storage=storage)
        counts = ledger.cleanup()
    except Exception as ex:
        logger.error(
            'Unable to clean up SendGrid webhook receipts (exception_type=%s)',
            type(ex).__name__,
        )
        counts = {
            'scanned': 0,
            'deleted': 0,
            'skipped': 0,
            'failed': 1,
        }
        _complete_ai_task_monitoring(
            monitor,
            task_name,
            run_token,
            'FAILED',
            counts=counts,
        )
        return counts

    logger.info(
        'SendGrid webhook receipt cleanup: scanned=%d deleted=%d skipped=%d failed=%d',
        counts['scanned'],
        counts['deleted'],
        counts['skipped'],
        counts['failed'],
    )
    outcome = 'FAILED' if counts['failed'] else 'SUCCESS'
    _complete_ai_task_monitoring(
        monitor,
        task_name,
        run_token,
        outcome,
        counts=counts,
    )
    return counts


@celery.task(ignore_result=True)
def mark_stale_ai_workers() -> dict:
    task_name = 'mark_stale_ai_workers'
    monitor, run_token = _begin_ai_task_monitoring(task_name)

    try:
        worker_monitor = AIWorkerMonitor(storage=get_ai_monitoring_storage())
        stale_worker_ids = worker_monitor.mark_stale_workers()
        counts = {
            'marked_stale': len(stale_worker_ids),
            'failed': 0,
        }
    except Exception as ex:
        logger.error(
            'Unable to mark stale AI workers (exception_type=%s)',
            type(ex).__name__,
        )
        counts = {
            'marked_stale': 0,
            'failed': 1,
        }
        _complete_ai_task_monitoring(
            monitor,
            task_name,
            run_token,
            'FAILED',
            counts=counts,
        )
        return counts

    logger.info(
        'AI worker stale check: marked_stale=%d failed=%d',
        counts['marked_stale'],
        counts['failed'],
    )
    _complete_ai_task_monitoring(
        monitor,
        task_name,
        run_token,
        'SUCCESS',
        counts=counts,
    )
    return counts


def enqueue_ai_reply(result_ref: str) -> None:
    ledger = AIDeliveryLedger(storage=get_ai_delivery_storage())
    ledger.ensure_delivery(result_ref)

    # Preserve normal AI reply delivery independently of mailbox indexing.
    send_ai_reply.delay(result_ref)

    if ledger.ensure_mailbox_indexing(result_ref) is None:
        raise RuntimeError('Unable to initialize AI reply mailbox indexing')

    if ledger.reserve_indexing_enqueue(result_ref, 'sent', cooldown_seconds=300):
        index_ai_reply_sent_for_mailbox.delay(result_ref)

    if ledger.reserve_indexing_enqueue(result_ref, 'received', cooldown_seconds=300):
        index_ai_reply_received_for_mailbox.delay(result_ref)


@celery.task(ignore_result=True)
def process_service_email(resource_id: str) -> None:
    ledger = AIProcessingLedger(
        storage=get_ai_processing_storage(),
    )
    action = ProcessServiceEmail(
        raw_email_storage=get_raw_email_storage(),
        email_storage=get_email_storage(),
        registry=REGISTRY,
        next_task=send_and_index_email,
        ai_processing_ledger=ledger,
        ai_next_task=enqueue_ai_reply,
    )

    try:
        message, status = action(resource_id)
    except Exception:
        try:
            _schedule_ai_processing_retry(resource_id, ledger)
        except Exception as ex:
            logger.error(
                'Unable to schedule AI email retry (exception_type=%s)',
                type(ex).__name__,
            )
        raise

    if message == 'deferred' and status == 202:
        _schedule_ai_processing_retry(resource_id, ledger)


def _fqn(task):
    return f'{__name__}.{task.__name__}'


# RabbitMQ 4.0+ deprecated transient non-exclusive queues
# Explicitly define all queues as durable
default_exchange = Exchange('celery', type='direct', durable=True)

task_queues = (
    Queue(config.REGISTER_CLIENT_QUEUE,
          exchange=default_exchange,
          routing_key=config.REGISTER_CLIENT_QUEUE,
          durable=True),
    Queue(config.MAILBOX_RECEIVED_QUEUE,
          exchange=default_exchange,
          routing_key=config.MAILBOX_RECEIVED_QUEUE,
          durable=True),
    Queue(config.MAILBOX_SENT_QUEUE, exchange=default_exchange, routing_key=config.MAILBOX_SENT_QUEUE, durable=True),
    Queue(config.PROCESS_SERVICE_QUEUE,
          exchange=default_exchange,
          routing_key=config.PROCESS_SERVICE_QUEUE,
          durable=True),
    Queue(config.AI_DELIVERY_QUEUE,
          exchange=default_exchange,
          routing_key=config.AI_DELIVERY_QUEUE,
          durable=True),
    Queue(config.INBOUND_STORE_QUEUE, exchange=default_exchange, routing_key=config.INBOUND_STORE_QUEUE, durable=True),
    Queue(config.WRITTEN_STORE_QUEUE, exchange=default_exchange, routing_key=config.WRITTEN_STORE_QUEUE, durable=True),
    Queue(config.SEND_QUEUE, exchange=default_exchange, routing_key=config.SEND_QUEUE, durable=True),
)

task_routes = {
    _fqn(register_client): {'queue': config.REGISTER_CLIENT_QUEUE},
    _fqn(index_received_email_for_mailbox): {'queue': config.MAILBOX_RECEIVED_QUEUE},
    _fqn(index_sent_email_for_mailbox): {'queue': config.MAILBOX_SENT_QUEUE},
    _fqn(index_ai_reply_received_for_mailbox): {'queue': config.MAILBOX_RECEIVED_QUEUE},
    _fqn(index_ai_reply_sent_for_mailbox): {'queue': config.MAILBOX_SENT_QUEUE},
    _fqn(process_service_email): {'queue': config.PROCESS_SERVICE_QUEUE},
    _fqn(send_ai_reply): {'queue': config.AI_DELIVERY_QUEUE},
    _fqn(recover_ai_deliveries): {'queue': config.AI_DELIVERY_QUEUE},
    _fqn(recover_ai_mailbox_indexing): {'queue': config.AI_DELIVERY_QUEUE},
    _fqn(recover_ai_processing): {'queue': config.PROCESS_SERVICE_QUEUE},
    _fqn(cleanup_sendgrid_webhook_receipts): {'queue': config.AI_DELIVERY_QUEUE},
    _fqn(mark_stale_ai_workers): {'queue': config.AI_DELIVERY_QUEUE},
    _fqn(inbound_store): {'queue': config.INBOUND_STORE_QUEUE},
    _fqn(written_store): {'queue': config.WRITTEN_STORE_QUEUE},
    _fqn(send): {'queue': config.SEND_QUEUE}
}

celery.conf.update(
    task_queues=task_queues,
    task_routes=task_routes,
    timezone='UTC',
    enable_utc=True,
    beat_schedule={
        'recover-ai-deliveries': {
            'task': _fqn(recover_ai_deliveries),
            'schedule': 60.0,
            'options': {'queue': config.AI_DELIVERY_QUEUE},
        },
        'recover-ai-mailbox-indexing': {
            'task': _fqn(recover_ai_mailbox_indexing),
            'schedule': 60.0,
            'options': {'queue': config.AI_DELIVERY_QUEUE},
        },
        'recover-ai-processing': {
            'task': _fqn(recover_ai_processing),
            'schedule': 60.0,
            'options': {'queue': config.PROCESS_SERVICE_QUEUE},
        },
        'cleanup-sendgrid-webhook-receipts': {
            'task': _fqn(cleanup_sendgrid_webhook_receipts),
            'schedule': crontab(hour=3, minute=30),
            'options': {'queue': config.AI_DELIVERY_QUEUE},
        },
        'mark-stale-ai-workers': {
            'task': _fqn(mark_stale_ai_workers),
            'schedule': 60.0,
            'options': {'queue': config.AI_DELIVERY_QUEUE},
        },
    },
    # RabbitMQ 4.0+ deprecated transient non-exclusive queues
    # Disable remote control to avoid creating non-durable pidbox queues
    worker_enable_remote_control=False,
    # RabbitMQ 4.0+ deprecated global_qos feature
    # Use per-consumer prefetch instead of global QoS
    worker_prefetch_multiplier=1,
)

if __name__ == '__main__':
    celery.start()
