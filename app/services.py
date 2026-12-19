"""One place that holds the outside services, so tests can swap in fakes."""
from dataclasses import dataclass, field
from typing import Any

from .config import config


@dataclass
class Services:
    sms: Any
    jobtread: Any
    graph: Any
    llm: Any          # anthropic.Anthropic-like client (has .messages.create)
    cfg: Any = field(default_factory=lambda: config)


_services: Services | None = None


def get_services() -> Services:
    global _services
    if _services is None:
        import anthropic

        from .graph import Graph
        from .jobtread import JobTread
        from .sms import TwilioSMS
        _services = Services(sms=TwilioSMS(), jobtread=JobTread(), graph=Graph(),
                             llm=anthropic.Anthropic(api_key=config.anthropic_api_key, max_retries=3))
    return _services


def set_services(s: Services) -> None:
    global _services
    _services = s
