"""Shown between the Azure deployment and the finish command, before sign-in exists."""

from fastapi import FastAPI
from fastapi.responses import HTMLResponse


COMMAND = ('curl -fsSL https://raw.githubusercontent.com/roie9876/azure-fde/main/finish-setup.py '
           '-o finish-setup.py && python3 finish-setup.py')
PAGE = f'''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Finish setting up Azure FDE</title>
<style>
body {{ font: 16px/1.6 "Segoe UI", system-ui, sans-serif; max-width: 42rem; margin: 10vh auto; padding: 0 1.5rem; color: #242424 }}
h1 {{ font-size: 1.75rem }} pre {{ background: #f3f2f1; padding: 1rem; border-radius: 6px; white-space: pre-wrap; word-break: break-all }}
a {{ color: #0f6cbd }}
</style>
<h1>Azure FDE is installed. One step left.</h1>
<p>Sign-in is not switched on yet, so nobody can use this site.</p>
<ol>
<li>Open <a href="https://shell.azure.com/bash" target="_blank" rel="noopener">Azure Cloud Shell</a> with the account that deployed Azure FDE.</li>
<li>Paste this command and press Enter:<pre>{COMMAND}</pre></li>
<li>When it says <b>Azure FDE is ready</b>, reload this page.</li>
</ol>
</html>'''


def create_app():
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get('/healthz')
    def health():
        return {'ready': True, 'setup': 'pending'}

    @app.get('/')
    def page():
        return HTMLResponse(PAGE, headers={
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"})

    return app
