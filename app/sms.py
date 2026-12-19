"""Sending texts through Twilio and checking that incoming webhooks really came from Twilio."""
import logging

from .config import config

log = logging.getLogger(__name__)


class TwilioSMS:
    def __init__(self, cfg=config):
        self.cfg = cfg
        self._client = None

    @property
    def client(self):
        if self._client is None:
            from twilio.rest import Client
            self._client = Client(self.cfg.twilio_account_sid, self.cfg.twilio_auth_token)
        return self._client

    def send(self, to: str, body: str, media_url: str | None = None) -> str | None:
        kwargs = {"to": to, "body": body}
        if self.cfg.twilio_messaging_service_sid:
            kwargs["messaging_service_sid"] = self.cfg.twilio_messaging_service_sid
        else:
            kwargs["from_"] = self.cfg.twilio_from_number
        if media_url:
            kwargs["media_url"] = [media_url]
        msg = self.client.messages.create(**kwargs)
        log.info("sent text to %s sid=%s", to[-4:], msg.sid)
        return msg.sid

    def valid_signature(self, url: str, params: dict, signature: str) -> bool:
        if not self.cfg.validate_twilio_signature:
            return True
        from twilio.request_validator import RequestValidator
        return RequestValidator(self.cfg.twilio_auth_token).validate(url, params, signature or "")
