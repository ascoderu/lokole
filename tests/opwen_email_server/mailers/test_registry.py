from unittest import TestCase

from opwen_email_server.mailers import REGISTRY
from opwen_email_server.mailers.ai import AI_ADDRESS
from opwen_email_server.mailers.ai import AIEmailFormatter
from opwen_email_server.mailers.echo import ECHO_ADDRESS
from opwen_email_server.mailers.wikipedia import WIKIPEDIA_ADDRESS


class MailerRegistryTests(TestCase):

    def test_all_mailer_addresses_are_registered(self):
        self.assertIn(ECHO_ADDRESS, REGISTRY)
        self.assertIn(WIKIPEDIA_ADDRESS, REGISTRY)
        self.assertIn(AI_ADDRESS, REGISTRY)

    def test_ai_address_uses_ai_formatter(self):
        self.assertIsInstance(REGISTRY[AI_ADDRESS], AIEmailFormatter)
