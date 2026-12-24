"""Anonymous, public-question-only App Service pilot."""

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException


USAGE = Path('/home/data/azure-fde/usage')
_browser = ContextVar('public_fde_browser', default=False)


def public_profile():
    return (os.getenv('FDE_ENABLE_KNOWLEDGE', '0') == '0'
            and os.getenv('FDE_AUTH_MODE', 'local') in ('local', 'public', 'foundry-pilot'))


def require_public_profile():
    if not public_profile():
        raise RuntimeError('Knowledge requires a separate enterprise installation.')


def trace_public_turns():
    return public_profile() and os.getenv('FDE_TRACE_PUBLIC_TURNS') == '1'


def enabled():
    return (public_profile() and os.getenv('FDE_AUTH_MODE') == 'public' and os.getenv('FDE_MANAGED_IDENTITY') == '1'
            and os.getenv('FDE_RUN_LIVE') == '1' and os.getenv('OTEL_SDK_DISABLED') == 'true'
            and os.getenv('FDE_SCOPES') == 'chat' and bool(os.getenv('WEBSITE_HOSTNAME')))


def active():
    return enabled() and _browser.get()


class PublicSite:
    def __init__(self):
        if not enabled():
            raise ValueError('App Service requires explicit public mode, managed identity and chat-only access.')
        self.host = os.environ['WEBSITE_HOSTNAME'].lower()
        if not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)*\.azurewebsites\.net', self.host):
            raise ValueError('Expected the Azure App Service hostname.')
        self.daily_turns = (None if os.getenv('FDE_PUBLIC_UNLIMITED') == '1'
                            else int(os.environ['FDE_PUBLIC_DAILY_TURNS']))
        if self.daily_turns is not None and not 1 <= self.daily_turns <= 100:
            raise ValueError('Set a public limit of 1 to 100 turns per UTC day.')
        self.daily_designs = int(os.getenv('FDE_PUBLIC_DAILY_DESIGNS', '5'))
        if not 0 <= self.daily_designs <= 100:
            raise ValueError('Set a public limit of 0 to 100 full designs per UTC day.')

    @contextmanager
    def request_scope(self):
        marker = _browser.set(True)
        try:
            yield
        finally:
            _browser.reset(marker)

    def reserve(self):
        if self.daily_turns is not None and not self._claim(self.daily_turns, ''):
            raise HTTPException(429, 'The shared daily question limit is reached. Try again after 00:00 UTC.')

    def design_available(self):
        return any(not (self._today() / f'design-{slot}').exists() for slot in range(self.daily_designs))

    def reserve_design(self):
        # A full design costs many normal turns, so it stays capped even when turns are unlimited.
        if not self._claim(self.daily_designs, 'design-'):
            raise HTTPException(429, 'The shared daily limit for full design reviews is reached. Ask a focused '
                                     'question, or try again after 00:00 UTC.')

    def _today(self):
        return USAGE / datetime.now(timezone.utc).date().isoformat()

    def _claim(self, limit, prefix):
        day = self._today()
        try:
            day.mkdir(parents=True, exist_ok=True)
            for slot in range(limit):
                try:
                    (day / f'{prefix}{slot}').touch(exist_ok=False)
                    return True
                except FileExistsError:
                    continue
        except OSError:
            raise HTTPException(503, 'The public usage limit is unavailable. Try later.') from None
        return False


def create_app():
    from fde.model import AzureModel
    from research import solo_web

    site = PublicSite()
    return solo_web.create_app(AzureModel(), app_service=site)