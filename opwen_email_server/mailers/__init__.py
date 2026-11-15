from opwen_email_server.mailers.ai import AI_ADDRESS
from opwen_email_server.mailers.ai import AIEmailFormatter
from opwen_email_server.mailers.echo import ECHO_ADDRESS
from opwen_email_server.mailers.echo import EchoEmailFormatter
from opwen_email_server.mailers.wikipedia import WIKIPEDIA_ADDRESS
from opwen_email_server.mailers.wikipedia import WikipediaEmailFormatter

REGISTRY = {
    ECHO_ADDRESS: EchoEmailFormatter(),
    WIKIPEDIA_ADDRESS: WikipediaEmailFormatter(),
    AI_ADDRESS: AIEmailFormatter(),
}
