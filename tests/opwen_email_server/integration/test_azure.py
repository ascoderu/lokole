from unittest import TestCase
from unittest.mock import patch

from opwen_email_server.integration.azure import get_ai_delivery_storage
from opwen_email_server.integration.azure import get_ai_monitoring_storage
from opwen_email_server.integration.azure import get_sendgrid_receipt_storage


class AIDeliveryStorageTests(TestCase):

    def setUp(self):
        get_ai_delivery_storage.cache_clear()

    def tearDown(self):
        get_ai_delivery_storage.cache_clear()

    @patch('opwen_email_server.integration.azure.AzureConditionalBlobStorage')
    def test_factory_uses_delivery_container_and_blob_settings(
            self, storage_class):
        from opwen_email_server import config

        result = get_ai_delivery_storage()

        storage_class.assert_called_once_with(
            account=config.BLOBS_ACCOUNT,
            key=config.BLOBS_KEY,
            host=config.BLOBS_HOST,
            secure=config.BLOBS_SECURE,
            container=config.CONTAINER_AI_DELIVERY,
            provider=config.STORAGE_PROVIDER,
        )
        self.assertIs(result, storage_class.return_value)

    @patch('opwen_email_server.integration.azure.AzureConditionalBlobStorage')
    def test_factory_returns_singleton(self, storage_class):
        first = get_ai_delivery_storage()
        second = get_ai_delivery_storage()

        self.assertIs(first, second)
        storage_class.assert_called_once()


class SendgridReceiptStorageTests(TestCase):

    def setUp(self):
        get_sendgrid_receipt_storage.cache_clear()

    def tearDown(self):
        get_sendgrid_receipt_storage.cache_clear()

    @patch('opwen_email_server.integration.azure.AzureConditionalBlobStorage')
    def test_factory_uses_receipt_container_and_blob_settings(
            self, storage_class):
        from opwen_email_server import config

        result = get_sendgrid_receipt_storage()

        storage_class.assert_called_once_with(
            account=config.BLOBS_ACCOUNT,
            key=config.BLOBS_KEY,
            host=config.BLOBS_HOST,
            secure=config.BLOBS_SECURE,
            container=config.CONTAINER_SENDGRID_RECEIPTS,
            provider=config.STORAGE_PROVIDER,
        )
        self.assertIs(result, storage_class.return_value)

    @patch('opwen_email_server.integration.azure.AzureConditionalBlobStorage')
    def test_factory_returns_singleton(self, storage_class):
        first = get_sendgrid_receipt_storage()
        second = get_sendgrid_receipt_storage()

        self.assertIs(first, second)
        storage_class.assert_called_once()


class AIMonitoringStorageTests(TestCase):

    def setUp(self):
        get_ai_monitoring_storage.cache_clear()

    def tearDown(self):
        get_ai_monitoring_storage.cache_clear()

    @patch('opwen_email_server.integration.azure.AzureConditionalBlobStorage')
    def test_factory_uses_monitoring_container_and_blob_settings(
            self, storage_class):
        from opwen_email_server import config

        result = get_ai_monitoring_storage()

        storage_class.assert_called_once_with(
            account=config.BLOBS_ACCOUNT,
            key=config.BLOBS_KEY,
            host=config.BLOBS_HOST,
            secure=config.BLOBS_SECURE,
            container=config.CONTAINER_AI_MONITORING,
            provider=config.STORAGE_PROVIDER,
        )
        self.assertIs(result, storage_class.return_value)

    @patch('opwen_email_server.integration.azure.AzureConditionalBlobStorage')
    def test_factory_returns_singleton(self, storage_class):
        first = get_ai_monitoring_storage()
        second = get_ai_monitoring_storage()

        self.assertIs(first, second)
        storage_class.assert_called_once()
