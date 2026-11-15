#!/usr/bin/env python3

from applicationinsights.flask.ext import AppInsights
from connexion import App
from flask import Flask
from flask import g
from flask import request
from flask_cors import CORS
from werkzeug.exceptions import BadRequest

from opwen_email_server import config
from opwen_email_server.services.sendgrid_webhook import SendgridWebhookVerifier

_hosts = ['127.0.0.1', '0.0.0.0']  # nosec

_host = _hosts[0]
_port = 8080
_ui = False


def build_app(apis, host=_host, port=_port, ui=_ui):
    app = App(__name__, host=host, port=port, server='flask', options={'swagger_ui': ui})

    for api in apis:
        app.add_api(api)

    _configure_flask(app.app)

    return app


def _configure_flask(app: Flask):
    app.config['APPINSIGHTS_INSTRUMENTATIONKEY'] = config.APPINSIGHTS_KEY
    app.config['APPINSIGHTS_ENDPOINT_URI'] = config.APPINSIGHTS_HOST
    app.config['APPINSIGHTS_DISABLE_TRACE_LOGGING'] = True
    app.config['APPINSIGHTS_DISABLE_REQUEST_LOGGING'] = True
    AppInsights(app)

    CORS(app)

    if config.SENDGRID_INBOUND_SIGNATURE_REQUIRED:
        import logging
        from uuid import uuid4

        from opwen_email_server.integration.azure import get_sendgrid_receipt_storage
        from opwen_email_server.services.sendgrid_receipts import ACCEPTED
        from opwen_email_server.services.sendgrid_receipts import ACQUIRED
        from opwen_email_server.services.sendgrid_receipts import SendgridWebhookReceiptLedger
        from opwen_email_server.services.sendgrid_receipts import webhook_request_fingerprint

        logger = logging.getLogger(__name__)
        verifier = SendgridWebhookVerifier(
            config.SENDGRID_INBOUND_PUBLIC_KEY,
        )
        receipt_ledger = SendgridWebhookReceiptLedger(
            storage=get_sendgrid_receipt_storage(),
        )

        @app.before_request
        def verify_and_claim_sendgrid_service_webhook():
            if request.path != '/api/email/sendgrid/service':
                return None

            raw_body = request.get_data(cache=True)

            if not verifier.verify(request.headers, raw_body):
                return 'Invalid webhook signature', 401

            try:
                receipt_id = webhook_request_fingerprint(
                    request.headers,
                    raw_body,
                )
                status, lease_token = receipt_ledger.claim(
                    receipt_id,
                    str(uuid4()),
                )
            except Exception as ex:
                logger.error(
                    'Unable to claim SendGrid webhook receipt (exception_type=%s)',
                    type(ex).__name__,
                )
                return 'Webhook receipt storage unavailable', 503

            if status == ACCEPTED:
                return 'received', 200
            if status != ACQUIRED:
                return 'Webhook request is already processing', 503

            g.sendgrid_receipt_id = receipt_id
            g.sendgrid_receipt_lease_token = lease_token
            return None

        @app.after_request
        def finalize_sendgrid_service_webhook(response):
            if request.path != '/api/email/sendgrid/service':
                return response

            receipt_id = getattr(g, 'sendgrid_receipt_id', None)
            lease_token = getattr(g, 'sendgrid_receipt_lease_token', None)
            if not receipt_id or not lease_token:
                return response

            try:
                if 200 <= response.status_code < 300:
                    if not receipt_ledger.mark_accepted(receipt_id, lease_token):
                        logger.error('Unable to mark SendGrid webhook receipt accepted')
                        response.status_code = 503
                        response.set_data(b'Unable to confirm webhook receipt')
                elif not receipt_ledger.release(receipt_id, lease_token):
                    logger.error('Unable to release failed SendGrid webhook receipt')
                    response.status_code = 503
                    response.set_data(b'Unable to release webhook receipt')
            except Exception as ex:
                logger.error(
                    'Unable to finalize SendGrid webhook receipt (exception_type=%s)',
                    type(ex).__name__,
                )
                response.status_code = 503
                response.set_data(b'Webhook receipt storage unavailable')

            return response

    event_verifier = None
    if config.SENDGRID_EVENT_SIGNATURE_REQUIRED:
        event_verifier = SendgridWebhookVerifier(
            config.SENDGRID_EVENT_PUBLIC_KEY,
        )

    @app.route('/api/email/sendgrid/events', methods=['POST'])
    def sendgrid_event_webhook():
        raw_body = request.get_data(cache=True)

        if event_verifier and not event_verifier.verify(request.headers, raw_body):
            return 'Invalid webhook signature', 401

        try:
            events = request.get_json(silent=False)
        except BadRequest:
            return 'Invalid JSON payload', 400

        if not isinstance(events, list):
            return 'Expected a JSON event array', 400

        reconciliations = []
        for item in events:
            if not isinstance(item, dict):
                continue

            result_ref = item.get('lokole_ai_result_ref')
            attempt_id = item.get('lokole_ai_attempt_id')
            event = item.get('event')
            timestamp = item.get('timestamp')
            sg_message_id = item.get('sg_message_id')

            if not isinstance(result_ref, str) or not result_ref or len(result_ref) > 1024:
                continue
            if not isinstance(attempt_id, str) or not attempt_id or len(attempt_id) > 128:
                continue
            if not isinstance(event, str):
                continue

            event = event.lower()
            if event not in {'delivered', 'bounce', 'dropped'}:
                continue
            if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
                continue
            if not isinstance(sg_message_id, str) or not sg_message_id or len(sg_message_id) > 512:
                continue

            event_id = item.get('sg_event_id')
            if not isinstance(event_id, str) or not event_id or len(event_id) > 256:
                event_id = None

            reason = item.get('reason') or item.get('response')
            if not isinstance(reason, str):
                reason = None
            elif len(reason) > 2000:
                reason = reason[:2000]

            reconciliations.append((
                result_ref,
                attempt_id,
                event,
                timestamp,
                sg_message_id,
                event_id,
                reason,
            ))

        if reconciliations:
            from opwen_email_server.integration.azure import get_ai_delivery_storage
            from opwen_email_server.services.ai_delivery import AIDeliveryLedger

            ledger = AIDeliveryLedger(storage=get_ai_delivery_storage())
            for reconciliation in reconciliations:
                ledger.apply_provider_event(*reconciliation)

        return '', 204


def _cli():
    from argparse import ArgumentParser
    from argparse import FileType

    parser = ArgumentParser()
    parser.add_argument('--host', choices=_hosts, default=_host)
    parser.add_argument('--port', type=int, default=_port)
    parser.add_argument('--ui', action='store_true', default=_ui)
    parser.add_argument('apis', nargs='+', type=FileType('r'))
    args = parser.parse_args()

    apis = []
    for fobj in args.apis:
        apis.append(fobj.name)
        fobj.close()

    app = build_app(apis, args.host, args.port, args.ui)

    app.run()


if __name__ == '__main__':
    _cli()
