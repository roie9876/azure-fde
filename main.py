"""Run the loopback UI via a hosted gateway or an explicitly selected local model."""

import os

import uvicorn

from fde.model import AzureModel
from research import solo_web


def create_app():
    if os.getenv('FDE_PILOT_GATEWAY'):
        from pilot import app

        return app.create_app()
    if os.getenv('FDE_RUN_LIVE') != '1' or os.getenv('OTEL_SDK_DISABLED') != 'true':
        raise ValueError('Set FDE_RUN_LIVE=1 and OTEL_SDK_DISABLED=true for metered local use.')
    return solo_web.create_app(AzureModel())


if __name__ == '__main__':
    uvicorn.run(create_app(), host='127.0.0.1', port=int(os.getenv('FDE_PORT', '8092')), access_log=False)