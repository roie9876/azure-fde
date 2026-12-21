"""Server-side Foundry transport, with no direct model fallback."""

import asyncio
import re

import httpx
from httpx_sse import aconnect_sse

from fde.model import FOUNDRY_SCOPE


class RemoteResearch:
    def __init__(self, endpoint, credential, *, transport=None):
        if not re.fullmatch(r'https://[a-z0-9-]+\.services\.ai\.azure\.com/api/projects/[a-zA-Z0-9_-]+'
                            r'/agents/fde-background-pilot/endpoint/protocols/invocations\?api-version=v1', endpoint):
            raise ValueError('Expected the authenticated FDE Hosted Agent endpoint.')
        self.endpoint, self.credential, self.transport = endpoint, credential, transport

    async def __call__(self, ticket, checkpoint, publish):
        token = await asyncio.to_thread(self.credential.get_token, FOUNDRY_SCOPE)
        headers = {'Authorization': 'Bearer ' + token.token}
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=httpx.Timeout(120, connect=12),
                                         follow_redirects=False) as client:
                async with aconnect_sse(client, 'POST', self.endpoint, headers=headers, json=ticket) as source:
                    source.response.raise_for_status()
                    async for chunk in source.aiter_sse():
                        if not chunk.data:
                            continue
                        event = chunk.json()
                        if event['type'] in ('result', 'error'):
                            return event
                        if event['type'] in ('checkpoint', 'progress'):
                            await publish(event)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            return dict(type='error', code='hosted_http_error', message=f'Foundry returned HTTP {status}.')
        except httpx.TransportError:
            pass
        return dict(type='error', code='model_connection', message='The hosted research connection was interrupted.')