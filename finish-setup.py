"""Finish an Azure FDE installation: switch on sign-in, document reading and Azure research.

Run in Azure Cloud Shell after the Deploy to Azure button has finished. Safe to run again.
"""

import argparse
import hashlib
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from uuid import NAMESPACE_URL, uuid4, uuid5


ARM = 'https://management.azure.com'
GRAPH = 'https://graph.microsoft.com/v1.0'
FOUNDRY = 'https://ai.azure.com'
COGNITIVE = 'https://cognitiveservices.azure.com'
AGENT = 'fde-enterprise-research'
PACKAGES = 'https://raw.githubusercontent.com/roie9876/azure-fde/main/packages'
START = 'python -m uvicorn fde.azure_runtime:{} --factory --host 0.0.0.0 --port 8000 --workers 1 {} --no-access-log'
ROLES = {
    'FDE.Admin': ('FDE administrator', 'Manage approved locations and policies.'),
    'FDE.KnowledgeManager': ('Knowledge manager', 'Prepare shared document libraries.'),
    'FDE.User': ('Workspace user', 'Ask questions and add personal documents.'),
}
ANALYZERS = {'prebuilt-analyzer-completion-mini': 'gpt-5.4-mini', 'prebuilt-analyzer-embedding': 'text-embedding-3-large'}


class SetupError(Exception):
    pass


class Denied(SetupError):
    pass


def step(text):
    print(f'\n> {text}', flush=True)


def pause(seconds):
    print('.', end='', flush=True)
    time.sleep(seconds)


def az(*args):
    done = subprocess.run(['az', *args, '--only-show-errors', '-o', 'json'], capture_output=True, text=True)
    if done.returncode:
        raise SetupError(done.stderr.strip()[:600] or 'The Azure command failed.')
    return json.loads(done.stdout) if done.stdout.strip() else None


class Azure:
    """Small REST client using the current Azure CLI sign-in."""

    def __init__(self, tenant):
        self.tenant = tenant
        self.tokens = {}

    def token(self, resource):
        value, expires = self.tokens.get(resource, (None, 0))
        if time.time() > expires - 300:
            record = az('account', 'get-access-token', '--resource', resource, '--tenant', self.tenant)
            value, expires = record['accessToken'], time.time() + 1800
            self.tokens[resource] = value, expires
        return value

    def send(self, method, url, body=None, *, resource, headers=None, missing=False, data=None):
        content = data if data is not None else None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(url, content, method=method, headers={
            'Authorization': 'Bearer ' + self.token(resource), 'Content-Type': 'application/json', **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            detail = error.read().decode('utf-8', 'replace')[:600]
            if error.code == 404 and missing:
                return None
            kind = Denied if error.code in (401, 403) else SetupError
            raise kind(f'{method} {url.split("?")[0]} returned {error.code}: {detail}') from None
        except urllib.error.URLError as error:
            raise SetupError(f'Could not reach {url.split("?")[0]}: {error.reason}') from None
        return json.loads(raw) if raw.strip() else {}

    def graph(self, method, route, body=None, **options):
        return self.send(method, f'{GRAPH}/{route}', body, resource='https://graph.microsoft.com', **options)

    def arm(self, method, route, body=None, *, version, **options):
        return self.send(method, f'{ARM}{route}?api-version={version}', body, resource=ARM, **options)


def retry(action, *, seconds, wait=15, catch=SetupError):
    deadline = time.time() + seconds
    while True:
        try:
            return action()
        except catch:
            if time.time() + wait > deadline:
                raise
            pause(wait)


def installations(azure, subscriptions):
    query = ("resources | where type =~ 'microsoft.web/sites' and name startswith 'fde-workspace-' "
             "and tags.installer == 'deploy-to-azure' | project name, resourceGroup, subscriptionId, location")
    found = azure.arm('POST', '/providers/Microsoft.ResourceGraph/resources', dict(subscriptions=subscriptions, query=query),
                      version='2021-03-01')
    return sorted(found['data'], key=lambda item: (item['resourceGroup'], item['name']))


def choose(found, group):
    if group:
        found = [item for item in found if item['resourceGroup'].lower() == group.lower()]
    if not found:
        raise SetupError('No Azure FDE installation found. Wait for the deployment to finish, or check that you are signed in '
                         'to the right directory.')
    if len(found) == 1:
        return found[0]
    print('More than one installation found:')
    for number, item in enumerate(found, 1):
        print(f'  {number}. resource group {item["resourceGroup"]} ({item["location"]})')
    answer = input('Which one do you want to finish? Type its number: ').strip()
    if not answer.isdigit() or not 1 <= int(answer) <= len(found):
        raise SetupError('No installation selected.')
    return found[int(answer) - 1]


def application(azure, unique, body):
    azure.graph('PATCH', f"applications(uniqueName='{unique}')", body, headers={'Prefer': 'create-if-missing'})
    return retry(lambda: azure.graph('GET', f"applications(uniqueName='{unique}')?$select=id,appId"), seconds=90, wait=5)


def principal(azure, app_id, **body):
    current = azure.graph('GET', f"servicePrincipals(appId='{app_id}')?$select=id", missing=True)
    if current is None:
        return retry(lambda: azure.graph('POST', 'servicePrincipals', dict(body, appId=app_id)), seconds=90, wait=5)['id']
    azure.graph('PATCH', f'servicePrincipals/{current["id"]}', body)
    return current['id']


def sign_in(azure, scope, suffix, host, person):
    seed = uuid5(NAMESPACE_URL, 'azure-fde:' + scope.lower())
    permission = str(uuid5(seed, 'access_as_user'))
    roles = {value: str(uuid5(seed, value)) for value in ROLES}
    interface = dict(requestedAccessTokenVersion=2, oauth2PermissionScopes=[dict(
        id=permission, value='access_as_user', type='Admin', isEnabled=True, adminConsentDisplayName='Use Azure FDE',
        adminConsentDescription='Lets the Azure FDE website act for the signed-in user.')])
    definition = dict(displayName=f'Azure FDE API {suffix}', signInAudience='AzureADMyOrg', groupMembershipClaims='ApplicationGroup',
                      appRoles=[dict(id=roles[value], value=value, displayName=name, description=text, isEnabled=True,
                                     allowedMemberTypes=['User']) for value, (name, text) in ROLES.items()])
    unique = f'azure-fde-api-{suffix}'
    api = application(azure, unique, dict(definition, api=interface))
    browser = application(azure, f'azure-fde-browser-{suffix}', dict(
        displayName=f'Azure FDE {suffix}', signInAudience='AzureADMyOrg',
        spa=dict(redirectUris=[f'https://{host}/auth/return', f'https://{host}/']),
        requiredResourceAccess=[dict(resourceAppId=api['appId'], resourceAccess=[dict(id=permission, type='Scope')])]))
    interface['preAuthorizedApplications'] = [dict(appId=browser['appId'], delegatedPermissionIds=[permission])]
    retry(lambda: azure.graph('PATCH', f'applications/{api["id"]}', dict(identifierUris=[f'api://{api["appId"]}'], api=interface)),
          seconds=90, wait=5)
    service = principal(azure, api['appId'], appRoleAssignmentRequired=True)
    principal(azure, browser['appId'], appRoleAssignmentRequired=False)
    assigned = azure.graph('GET', f'servicePrincipals/{service}/appRoleAssignedTo?$top=999')['value']
    held = {item['appRoleId'] for item in assigned if item['principalId'] == person}
    for value in ROLES:
        if roles[value] not in held:
            retry(lambda: azure.graph('POST', f'servicePrincipals/{service}/appRoleAssignedTo', dict(
                principalId=person, resourceId=service, appRoleId=roles[value])), seconds=90, wait=5)
    return api['appId'], browser['appId']


def grant(azure, scope, principal_id, role, kind):
    subscription = scope.split('/')[2]
    name = uuid5(NAMESPACE_URL, f'{scope.lower()}:{principal_id}:{role}')
    try:
        azure.arm('PUT', f'{scope}/providers/Microsoft.Authorization/roleAssignments/{name}', dict(properties=dict(
            principalId=principal_id, principalType=kind,
            roleDefinitionId=f'/subscriptions/{subscription}/providers/Microsoft.Authorization/roleDefinitions/{role}')),
            version='2022-04-01')
    except SetupError as error:
        if 'RoleAssignmentExists' not in str(error):
            raise


def document_reading(azure, account):
    url = f'https://{account}.services.ai.azure.com/contentunderstanding/defaults?api-version=2025-11-01'
    azure.send('PATCH', url, dict(modelDeployments=ANALYZERS), resource=COGNITIVE,
               headers={'Content-Type': 'application/merge-patch+json'})


def package(source, name):
    location = f'{source}/{name}.zip'
    if location.startswith('https://'):
        with urllib.request.urlopen(location, timeout=120) as response:
            return response.read()
    with open(location, 'rb') as file:
        return file.read()


class App:
    """One App Service app. Only one build may run at a time because both apps share a small plan."""

    def __init__(self, azure, site):
        self.azure, self.site = azure, site
        hosts = azure.arm('GET', site, version='2024-11-01')['properties']['hostNameSslStates']
        host, = [item['name'] for item in hosts if item['hostType'] == 'Repository']
        self.url = f'https://{host}/api'

    def call(self, method, route, **options):
        return self.azure.send(method, self.url + route, resource=ARM, **options)

    def latest(self):
        records = [item for item in self.call('GET', '/deployments') if not item.get('is_temp')]
        return max(records, key=lambda item: item['received_time'], default={})

    def upload(self, content, command):
        self.content = content
        config = f'{self.site}/config/web'
        if self.azure.arm('GET', config, version='2024-11-01')['properties'].get('appCommandLine') != command:
            self.azure.arm('PATCH', config, dict(properties=dict(appCommandLine=command)), version='2024-11-01')
            pause(60)
        self.send()

    def send(self):
        previous = retry(self.latest, seconds=900)
        if previous and not previous['complete']:
            previous = self.finished()
        try:
            self.call('POST', '/publish?type=zip&async=true', data=self.content, headers={'Content-Type': 'application/zip'})
        except SetupError as error:
            print(f'  Checking whether the upload arrived ({str(error)[:90]})')
        deadline = time.time() + 300
        while self.latest_or_none().get('id') in (None, previous.get('id')):
            if time.time() > deadline:
                raise SetupError('The app package did not arrive. Run this command again.')
            pause(10)

    def latest_or_none(self):
        try:
            return self.latest()
        except SetupError:
            return {}

    def wait(self):
        state = self.finished()
        if state['status'] != 4 and 'container restart' in str(state.get('status_text')):
            pause(60)
            self.send()
            state = self.finished()
        if state['status'] != 4:
            raise SetupError('The app could not be built: ' + str(state.get('status_text') or state.get('progress'))[:300])

    def finished(self):
        deadline = time.time() + 1500
        while True:
            state = self.latest_or_none()
            if state.get('complete'):
                return state
            if time.time() > deadline:
                raise SetupError('Building the app is taking too long. Run this command again.')
            pause(10)


def research_agent(azure, account, content, model, record):
    base = f'https://{account}.services.ai.azure.com/api/projects/fde-enterprise/agents'
    settings = dict(FDE_AUTH_MODE='foundry-pilot', FDE_MANAGED_IDENTITY='1', FDE_PILOT_LIVE='1', FDE_RUN_LIVE='1', FDE_SCOPES='chat',
                    FDE_PILOT_ATTACHMENTS='0', FDE_ENABLE_KNOWLEDGE='0', FDE_TRACE_PUBLIC_TURNS='0', FDE_TRACE_ENTERPRISE_TURNS=record,
                    FDE_TRACE_METADATA='1', OTEL_SDK_DISABLED='false', OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT='false',
                    PYTHONNOUSERSITE='1', FDE_ACCOUNT=account, FDE_DEPLOYMENT=model, FDE_DESIGN_V21='1')
    metadata = dict(description='Researches public Azure questions with Microsoft Learn sources.', definition=dict(
        kind='hosted', cpu='1', memory='2Gi', protocol_versions=[dict(protocol='invocations', version='2.0.0')],
        code_configuration=dict(runtime='python_3_13', entry_point=['python', 'main.py'], dependency_resolution='remote_build'),
        environment_variables=settings))
    boundary = uuid4().hex
    data = b''.join([
        f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\nContent-Type: application/json\r\n\r\n'.encode(),
        json.dumps(metadata).encode(),
        f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="code"; filename="{AGENT}.zip"\r\n'
        'Content-Type: application/zip\r\n\r\n'.encode(), content, f'\r\n--{boundary}--\r\n'.encode()])
    headers = {'Content-Type': f'multipart/form-data; boundary={boundary}', 'Accept': 'application/json',
               'x-ms-code-zip-sha256': hashlib.sha256(content).hexdigest()}

    def read(name=''):
        return azure.send('GET', f'{base}/{AGENT}{name}?api-version=v1', resource=FOUNDRY, missing=True)

    current = retry(read, seconds=600, catch=Denied)
    target = f'{base}?api-version=v1' if current is None else f'{base}/{AGENT}?api-version=v1'
    if current is None:
        headers['x-ms-agent-name'] = AGENT
    retry(lambda: azure.send('POST', target, resource=FOUNDRY, headers=headers, data=data), seconds=600, catch=Denied)
    deadline = time.time() + 900
    while True:
        current = read()
        latest = current['versions']['latest'] if current else {}
        if latest.get('status') == 'active':
            return current['instance_identity']['principal_id']
        if latest.get('status') == 'failed' or time.time() > deadline:
            raise SetupError('The research agent did not start: ' + json.dumps(latest.get('error', latest.get('status')))[:400])
        pause(10)


def configure(azure, site, changes, *, remove=()):
    current = azure.arm('POST', f'{site}/config/appsettings/list', version='2024-11-01')['properties']
    settings = {key: value for key, value in {**current, **changes}.items() if key not in remove}
    if settings != current:
        azure.arm('PUT', f'{site}/config/appsettings', dict(properties=settings), version='2024-11-01')


def ready(host):
    with urllib.request.urlopen(f'https://{host}/auth/config', timeout=60) as response:
        if json.loads(response.read()).get('enabled') is not True:
            raise SetupError('Sign-in is not switched on yet.')


def wait_ready(host):
    deadline = time.time() + 900
    while True:
        try:
            return ready(host)
        except (OSError, ValueError, SetupError):
            if time.time() > deadline:
                raise SetupError(f'The website is taking longer than expected to restart. Try https://{host} in a few minutes.') from None
            pause(10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('resource_group', nargs='?', help='Only needed when you have several installations')
    parser.add_argument('--packages', default=PACKAGES, help=argparse.SUPPRESS)
    args = parser.parse_args()

    account = az('account', 'show')
    if account['user']['type'] != 'user':
        raise SetupError('Sign in as a person, not as a service principal.')
    tenant = account['tenantId']
    azure = Azure(tenant)
    subscriptions = [item['id'] for item in az('account', 'list') if item['tenantId'] == tenant and item['state'] == 'Enabled']
    step('Looking for your Azure FDE installation')
    found = choose(installations(azure, subscriptions), args.resource_group)
    suffix = found['name'].removeprefix('fde-workspace-')
    group = f'/subscriptions/{found["subscriptionId"]}/resourceGroups/{found["resourceGroup"]}'
    web = group + '/providers/Microsoft.Web/sites/'
    foundry = f'{group}/providers/Microsoft.CognitiveServices/accounts/ai-fdek-{suffix}'
    host = azure.arm('GET', web + found['name'], version='2024-11-01')['properties']['defaultHostName']
    person = azure.graph('GET', 'me?$select=id')['id']
    print(f'  Found it in resource group {found["resourceGroup"]}.')

    storage = azure.arm('GET', f'{group}/providers/Microsoft.Storage/storageAccounts/stfdelib{suffix}',
                        version='2025-06-01')['properties']
    if storage.get('publicNetworkAccess') == 'Disabled' and not storage.get('privateEndpointConnections'):
        raise SetupError('Your organisation blocks public access to storage, so this installation cannot store documents. Open the '
                         'Deploy to Azure button again, pick the same resource group and region, and choose Private for the '
                         'document storage network. Then run this command again.')

    step('Switching on Microsoft sign-in')
    try:
        api, browser = sign_in(azure, group, suffix, host, person)
    except Denied as error:
        raise SetupError('Your account may not create app registrations or assign access to them. Ask someone with the '
                         'Application Administrator role in Microsoft Entra to run this same command.\n' + str(error)) from None
    print('\n  Done. You are the first administrator.')

    step('Uploading the website (it builds in the background)')
    website, worker = App(azure, web + found['name']), App(azure, web + f'fde-ingest-{suffix}')
    website.upload(package(args.packages, 'workspace'), START.format('create_gateway', '--proxy-headers'))
    print('\n  Done.')

    step('Preparing document reading')
    grant(azure, foundry, person, '53ca6127-db72-4b80-b1b0-d745d6d5456d', 'User')
    retry(lambda: document_reading(azure, f'ai-fdek-{suffix}'), seconds=600, catch=Denied)
    print('\n  Done.')

    step('Installing the Azure research agent (a few minutes)')
    research = '1'
    chosen = azure.arm('POST', f'{web}{found["name"]}/config/appsettings/list', version='2024-11-01')['properties']
    try:
        identity = research_agent(azure, f'ai-fdek-{suffix}', package(args.packages, 'research-agent'),
                                  chosen.get('FDE_INTERACTIVE_DEPLOYMENT', 'gpt-5.4-mini'),
                                  chosen.get('FDE_TRACE_ENTERPRISE_TURNS', '0'))
        grant(azure, foundry, identity, '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd', 'ServicePrincipal')
        grant(azure, f'{group}/providers/Microsoft.Insights/components/appi-fdek-{suffix}', identity,
              '3913510d-42f4-4e42-8a64-420c390055eb', 'ServicePrincipal')
        print('\n  Done.')
    except (SetupError, OSError) as error:
        research = '0'
        print(f'\n  Skipped: {error}\n  Everything else will work. Run this command again later to retry this step.')

    step('Building the website and the document worker (the longest step, often 10 minutes)')
    website.wait()
    worker.upload(package(args.packages, 'worker'), START.format('create_worker', '--no-proxy-headers'))
    worker.wait()
    print('\n  Done.')

    step('Starting Azure FDE')
    settings = dict(FDE_ENTRA_API_ID=api, FDE_ENTRA_CLIENT_ID=browser, FDE_INITIAL_ADMIN_ID=person, FDE_INITIAL_ADMIN_TYPE='User')
    configure(azure, web + f'fde-ingest-{suffix}', settings, remove=('FDE_SETUP_PENDING',))
    configure(azure, web + found['name'], dict(settings, FDE_ENTERPRISE_RESEARCH=research), remove=('FDE_SETUP_PENDING',))
    wait_ready(host)
    print(f'\n\nAzure FDE is ready: https://{host}\n')


if __name__ == '__main__':
    try:
        main()
    except (SetupError, OSError) as failure:
        print(f'\nSetup stopped: {failure}\n\nNothing was deleted. You can run the same command again.', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('\nStopped. You can run the same command again.', file=sys.stderr)
        sys.exit(1)
