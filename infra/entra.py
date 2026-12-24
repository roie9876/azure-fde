"""Prepare or verify Entra registrations and bind SPA redirects after workspace deployment."""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid5

import httpx


GRAPH_APP = '00000003-0000-0000-c000-000000000000'
DRIVE_SCOPES = {'sharepoint':'Sites.Selected', 'onedrive':'Files.SelectedOperations.Selected'}


def registration_requests(config, api_id=None, browser_id=None, api_principal_id=None):
    worker = config.get('worker', '')
    if config.get('enableKnowledge') is not True or not re.fullmatch('fde-ingest-[a-z0-9]{13}', worker):
        raise ValueError('Use the original enterprise K02 config output.')
    suffix = worker.removeprefix('fde-ingest-')
    if (config.get('account') != 'ai-fdek-'+suffix or config.get('search') != 'srch-fde-'+suffix
            or config.get('library', {}).get('account') != 'stfdelib'+suffix or config.get('project') != 'fde-enterprise'):
        raise ValueError('Expected the matching isolated K02 services.')
    if 'registrationScope' in config and config['registrationScope'] != workspace_site_id(config).rsplit('/', 4)[0].lower():
        raise ValueError('The registration scope must match the deployed resource group.')
    return _application_requests(config, api_id, browser_id, api_principal_id, suffix=suffix)


def _application_requests(config, api_id=None, browser_id=None, api_principal_id=None, *, suffix=None):
    from infra.release import installation_profile

    profile = installation_profile(enable_knowledge=True, tenant_id=config['tenantId'], admin_id=config['initialAdminId'],
                                   admin_type=config['initialAdminType'])
    settings = profile['settings']
    tenant, admin = settings['FDE_ENTRA_TENANT_ID'], settings['FDE_INITIAL_ADMIN_ID']
    supplied = (api_id, browser_id, api_principal_id)
    count = sum(value is not None for value in supplied)
    if any(value is None for value in supplied[:count]):
        raise ValueError('Supply the API application ID, then browser application ID, then API service principal object ID.')
    ids = [str(UUID(value)) for value in supplied[:count]]
    if len({tenant, admin, *ids}) != count+2 or str(UUID(int=0)) in ids:
        raise ValueError('Expected distinct nonempty identifiers from the new registrations.')
    if 'registrationScope' in config:
        group = config['registrationScope'].lower()
        match = re.fullmatch(r'/subscriptions/([0-9a-f-]{36})/resourcegroups/[\w.()-]{1,90}', group)
        if not match or not UUID(match[1]).int or group.endswith('.'):
            raise ValueError('Use the full Azure resource group ID for the new enterprise installation.')
        namespace = uuid5(UUID(tenant), 'fde-enterprise:'+group)
        label = namespace.hex[:13]
    else:
        legacy_role_seed = f'fde-workspace-{suffix}.azurewebsites.net'
        namespace = uuid5(UUID(tenant), legacy_role_seed)
        label = suffix
    scope = dict(id=str(uuid5(namespace, 'access_as_user')), value='access_as_user', type='Admin', isEnabled=True,
                 adminConsentDisplayName='Access the FDE workspace',
                 adminConsentDescription='Access this FDE installation on behalf of the signed-in user.')
    api = dict(requestedAccessTokenVersion=2, oauth2PermissionScopes=[scope])
    roles = [dict(id=str(uuid5(namespace, value)), value=value, isEnabled=True, allowedMemberTypes=['User'],
                  displayName=label, description=description) for value, label, description in (
        ('FDE.Admin', 'FDE administrator', 'Manage approved locations, policies and usage limits.'),
        ('FDE.KnowledgeManager', 'Knowledge manager', 'Prepare sources for independent publication approval.'),
        ('FDE.User', 'Workspace user', 'Ask questions over authorized sources.')
    )]
    result = dict(mode='review-only', tenantId=tenant, workspaceHost=None, redirectsDeferred=True, requests=[])

    def add(method, route, **body):
        result['requests'].append(dict(method=method, url='https://graph.microsoft.com/v1.0/'+route, body=body))

    if count == 0:
        add('POST', 'applications', displayName='FDE Enterprise API '+label, signInAudience='AzureADMyOrg',
            groupMembershipClaims='ApplicationGroup', api=api, appRoles=roles, requiredResourceAccess=[])
    elif count == 1:
        permission = dict(resourceAppId=ids[0], resourceAccess=[dict(id=scope['id'], type='Scope')])
        implicit = dict(enableAccessTokenIssuance=False, enableIdTokenIssuance=False)
        add('POST', 'applications', displayName='FDE Enterprise Browser '+label, signInAudience='AzureADMyOrg',
            spa=dict(redirectUris=[]),
            web=dict(redirectUris=[], implicitGrantSettings=implicit), publicClient=dict(redirectUris=[]),
            isFallbackPublicClient=False, requiredResourceAccess=[permission])
    elif count == 2 and suffix is None:
        add('PATCH', f"applications(appId='{ids[0]}')", identifierUris=['api://'+ids[0]])
    elif count == 2:
        api['preAuthorizedApplications'] = [dict(appId=ids[1], delegatedPermissionIds=[scope['id']])]
        add('PATCH', f"applications(appId='{ids[0]}')", identifierUris=['api://'+ids[0]], api=api)
        add('POST', 'servicePrincipals', appId=ids[0], accountEnabled=True, appRoleAssignmentRequired=True)
        add('POST', 'servicePrincipals', appId=ids[1], accountEnabled=True)
    else:
        add('POST', f'servicePrincipals/{ids[2]}/appRoleAssignedTo', principalId=admin,
            resourceId=ids[2], appRoleId=roles[0]['id'])
    return result


def workspace_site_id(config):
    suffix = config['worker'].removeprefix('fde-ingest-')
    plan = config['plan']
    match = re.fullmatch(r'(/subscriptions/([0-9a-f-]{36})/resourceGroups/[\w.()-]{1,90}/providers/Microsoft\.Web)'
                         r'/serverfarms/asp-fdek-'+re.escape(suffix), plan, re.IGNORECASE)
    if not match or not UUID(match[2]).int:
        raise ValueError('Expected the original K02 App Service plan ID.')
    return match[1]+'/sites/fde-workspace-'+suffix


def registration_pair(config, targets):
    api_id, api_object = targets['api']
    browser_id, browser_object = targets['browser']
    plan = registration_requests(config)
    identifiers = {str(UUID(value)) for value in (api_id, browser_id, api_object, browser_object,
                                                   plan['tenantId'], config['initialAdminId'])}
    if len(identifiers) != 6 or str(UUID(int=0)) in identifiers:
        raise ValueError('Expected distinct K02 tenant, administrator, client and application object IDs.')
    return plan


def workspace_redirects(host):
    return [f'https://{host}/auth/return', f'https://{host}/']


def registration_updates(config, targets, apps, *, site=None):
    from fde.identity import workspace_hostname

    plan = registration_pair(config, targets)
    api_id = targets['api'][0]
    api = plan['requests'][0]['body']
    browser = registration_requests(config, api_id)['requests'][0]['body']
    plan['requests'] = []
    authorized = []
    if site is not None:
        properties = site['properties']
        if (site['id'].lower() != workspace_site_id(config).lower() or properties['httpsOnly'] is not True
                or properties['serverFarmId'].lower() != config['plan'].lower()):
            raise ValueError('The HTTPS workspace hostname and K02 App Service plan must match before adding redirects.')
        host = workspace_hostname(config['worker'].removeprefix('fde-ingest-'), properties['defaultHostName'])
        plan.update(workspaceHost=host, redirectsDeferred=False)
        browser['spa']['redirectUris'] = workspace_redirects(host)
        scope, = api['api']['oauth2PermissionScopes']
        authorized = [dict(appId=targets['browser'][0], delegatedPermissionIds=[scope['id']])]
    for role, expected in [('api', api), ('browser', browser)]:
        app = apps[role]
        client_id, object_id = targets[role]
        if (app.get('appId') != client_id or app.get('id') != object_id or app.get('displayName') != expected['displayName']
                or app.get('signInAudience') != 'AzureADMyOrg'):
            raise ValueError('Registration does not match the dedicated single-tenant K02 pair.')
        details = app['api']
        web = app['web']
        clients = details.get('preAuthorizedApplications')
        if ((clients != [] and (role != 'api' or clients != authorized))
            or details.get('knownClientApplications', []) != []
                or details.get('acceptMappedClaims') or web.get('redirectUris') != [] or web.get('logoutUrl')
                or web.get('homePageUrl') or web.get('implicitGrantSettings') != browser['web']['implicitGrantSettings']
                or app['publicClient'].get('redirectUris') != [] or app['isFallbackPublicClient'] not in (None, False)):
            raise ValueError('Unexpected sign-in or consent settings. Review the existing applications separately.')
        empty_api = (app['identifierUris'] == [] and app['appRoles'] == [] and app['groupMembershipClaims'] is None
                     and details['oauth2PermissionScopes'] == [] and details['requestedAccessTokenVersion'] is None)
        empty_client = app['requiredResourceAccess'] == [] and app['spa']['redirectUris'] == []
        if role == 'api':
            body = dict(identifierUris=['api://'+api_id], api=api['api'], appRoles=api['appRoles'],
                        groupMembershipClaims=api['groupMembershipClaims'])
            roles = [{key:value for key, value in item.items() if not (key == 'origin' and value == 'Application')}
                     for item in app['appRoles']]
            scopes = [{key:value for key, value in item.items()
                       if not (key in ('userConsentDescription', 'userConsentDisplayName') and value is None)}
                      for item in details['oauth2PermissionScopes']]
            configured = (empty_client and app['identifierUris'] == body['identifierUris']
                          and app['groupMembershipClaims'] == body['groupMembershipClaims']
                          and details['requestedAccessTokenVersion'] == 2
                          and scopes == api['api']['oauth2PermissionScopes']
                          and len(roles) == len(api['appRoles']) and all(item in roles for item in api['appRoles']))
            if configured:
                continue
            if clients or not empty_api or not empty_client:
                raise ValueError('Existing API settings differ from the K02 sign-in plan. No changes prepared.')
        else:
            body = {}
            if not empty_api:
                raise ValueError('Unexpected API settings on the browser registration.')
            if empty_client:
                body.update(isFallbackPublicClient=False, requiredResourceAccess=browser['requiredResourceAccess'])
            elif (plan['requests'] or app['isFallbackPublicClient'] is not False
                  or app['requiredResourceAccess'] != browser['requiredResourceAccess']):
                raise ValueError('Existing browser settings differ from the K02 sign-in plan. No changes prepared.')
            redirects = app['spa']['redirectUris']
            if redirects == [] and site is not None:
                body['spa'] = browser['spa']
            elif redirects != [] and (site is None or sorted(redirects) != sorted(browser['spa']['redirectUris'])):
                raise ValueError('Unexpected or unverified browser redirects.')
            if not body:
                continue
            if apps['api']['api']['preAuthorizedApplications']:
                raise ValueError('Review the existing browser authorization before changing browser settings.')
        plan['requests'].append(dict(method='PATCH', url='https://graph.microsoft.com/v1.0/applications/'+object_id, body=body))
    return plan


def deployment_hostname(record, resource, site_id, config, targets):
    from fde.identity import workspace_hostname

    properties = record['properties']
    if (record['id'].lower() != resource.lower() or properties.get('provisioningState') != 'Succeeded'
            or 'error' in record or properties.get('error')):
        raise ValueError('Wait for the named workspace deployment to succeed before binding redirects.')
    outputs = properties['outputs']
    host = outputs['workspaceHost']['value']
    settings = outputs['workerSettings']['value']
    expected = dict(FDE_ENTRA_TENANT_ID=config['tenantId'].lower(), FDE_ENTRA_API_ID=targets['api'][0],
                    FDE_ENTRA_CLIENT_ID=targets['browser'][0], FDE_INSTALLATION_SUFFIX=config['worker'].removeprefix('fde-ingest-'),
                    FDE_INITIAL_ADMIN_ID=config['initialAdminId'].lower(), FDE_INITIAL_ADMIN_TYPE=config['initialAdminType'],
                    FDE_WORKSPACE_HOST=host)
    if (not host or outputs['gatewayId']['value'].lower() != site_id.lower()
            or any(settings.get(key) != value for key, value in expected.items())):
        raise ValueError('Workspace deployment outputs do not match this installation and registration pair.')
    return workspace_hostname(expected['FDE_INSTALLATION_SUFFIX'], host)


def review_registrations(config, targets, *, deployment=None):
    from azure.identity import AzureCliCredential

    tenant = registration_pair(config, targets)['tenantId']
    site_id = workspace_site_id(config)
    deployment_id = supplied_host = None
    if deployment is not None:
        name = deployment['name'] if isinstance(deployment, dict) else deployment
        if not re.fullmatch(r'[\w.-]{1,64}', name) or name in ('.', '..'):
            raise ValueError('Specify a workspace deployment name, not a URL or resource ID.')
        deployment_id = site_id.rsplit('/', 3)[0]+'/Microsoft.Resources/deployments/'+name
        if isinstance(deployment, dict):
            supplied_host = deployment_hostname(deployment, deployment_id, site_id, config, targets)
    fields = ('id,appId,displayName,signInAudience,groupMembershipClaims,api,appRoles,isFallbackPublicClient,'
              'identifierUris,spa,web,publicClient,requiredResourceAccess')
    apps = {}
    with AzureCliCredential(tenant_id=tenant) as credential, httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        arm = credential.get_token('https://management.azure.com/.default')
        if deployment_id:
            response = client.get('https://management.azure.com'+deployment_id, params={'api-version':'2022-09-01'},
                                  headers={'Authorization':'Bearer '+arm.token})
            response.raise_for_status()
            current = response.json()
            host = deployment_hostname(current, deployment_id, site_id, config, targets)
            if supplied_host is not None and (host != supplied_host or current['properties']['outputs']['config']['value'] != config):
                raise ValueError('The supplied installation no longer matches the deployment.')
        graph = credential.get_token('https://graph.microsoft.com/.default')
        for role in ('api', 'browser'):
            endpoint = f'https://graph.microsoft.com/v1.0/applications/{UUID(targets[role][1])}'
            response = client.get(endpoint, params={'$select':fields}, headers={'Authorization':'Bearer '+graph.token})
            response.raise_for_status()
            app = response.json()
            if not isinstance(app, dict) or 'error' in app or '@odata.nextLink' in app or not set(fields.split(',')) <= app.keys():
                raise ValueError('Incomplete application readback. No changes prepared.')
            apps[role] = app
        response = client.get('https://management.azure.com'+site_id, params={'api-version':'2024-11-01'},
                              headers={'Authorization':'Bearer '+arm.token})
        site = None
        if response.status_code != 404 or response.json().get('error', {}).get('code') != 'ResourceNotFound':
            response.raise_for_status()
            site = response.json()
            if not isinstance(site, dict) or 'error' in site:
                raise ValueError('Incomplete workspace readback. No changes prepared.')
    plan = registration_updates(config, targets, apps, site=site)
    if deployment_id and (plan['redirectsDeferred'] or plan['workspaceHost'] != host):
        raise ValueError('The deployed hostname does not match the current HTTPS workspace site.')
    return plan


def bind_redirects(config, targets, deployment):
    from azure.identity import AzureCliCredential

    if not deployment:
        raise ValueError('A completed workspace deployment is required.')
    plan = review_registrations(config, targets, deployment=deployment)
    host = plan['workspaceHost']
    result = dict(mode='workspace-redirects', workspaceHost=host, updated=False)
    if not plan['requests']:
        return result
    endpoint = f"https://graph.microsoft.com/v1.0/applications/{UUID(targets['browser'][1])}"
    body = dict(spa=dict(redirectUris=workspace_redirects(host)))
    if plan['requests'] != [dict(method='PATCH', url=endpoint, body=body)]:
        raise ValueError('Finish the API and browser definitions before binding redirects.')
    with AzureCliCredential(tenant_id=plan['tenantId']) as credential, httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        graph = credential.get_token('https://graph.microsoft.com/.default')
        response = client.patch(endpoint, json=body, headers={'Authorization':'Bearer '+graph.token})
        if response.status_code != 204:
            raise ValueError(f'Browser redirect update was not confirmed (HTTP {response.status_code}). Review before retrying.')
    verified = review_registrations(config, targets, deployment=deployment)
    if verified['requests'] or verified['workspaceHost'] != host:
        raise ValueError('Could not verify the browser redirects. Do not activate the workspace.')
    return dict(result, updated=True)


def check_registration(profile, host, path):
    try:
        snapshot = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError('Provide a complete Entra registration snapshot, without credentials.') from None
    settings = registration_settings(profile, host, snapshot)
    return dict(mode='offline', settings=dict(settings, FDE_RUN_LIVE='0'),
                pending=['live tenant and consent', 'effective role assignments', 'sign-in and revocation'])


def registration_settings(profile, host, snapshot):
    if profile.get('enableKnowledge') is not True:
        raise ValueError('Entra registration checks require --enable-knowledge.')
    if not host or not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+', host):
        raise ValueError('Provide --workspace-host without a scheme, port or path.')
    settings = profile['settings']
    tenant, admin = settings['FDE_ENTRA_TENANT_ID'], settings['FDE_INITIAL_ADMIN_ID']
    try:
        api, browser = snapshot['api'], snapshot['browser']
        resource, client = snapshot['apiPrincipal'], snapshot['browserPrincipal']
        api_id, client_id = str(UUID(api['appId'])), str(UUID(browser['appId']))
        ids = {tenant, admin, api_id, client_id, str(UUID(resource['id'])), str(UUID(client['id']))}
        if len(ids) != 6 or str(UUID(int=0)) in ids:
            raise ValueError('Use distinct, nonempty tenant, principal and application IDs.')
        for app, principal in ((api, resource), (browser, client)):
            if (app['signInAudience'] != 'AzureADMyOrg' or principal['appOwnerOrganizationId'] != tenant
                    or principal['appId'] != app['appId'] or principal['accountEnabled'] is not True):
                raise ValueError('Both registrations must be enabled in the selected tenant and single-tenant.')
        if (api['identifierUris'] != [f'api://{api_id}'] or api['api']['requestedAccessTokenVersion'] != 2
                or resource['appRoleAssignmentRequired'] is not True):
            raise ValueError('The API requires its own URI, v2 tokens and mandatory role assignment.')
        if settings['FDE_INITIAL_ADMIN_TYPE'] == 'Group' and api.get('groupMembershipClaims') != 'ApplicationGroup':
            raise ValueError('Group administrators require assigned group object IDs in API access tokens.')
        expected = set(workspace_redirects(host))
        implicit = browser['web']['implicitGrantSettings']
        if (browser.get('isFallbackPublicClient') is not False or implicit['enableAccessTokenIssuance'] is not False
                or implicit['enableIdTokenIssuance'] is not False):
            raise ValueError('Disable implicit sign-in and public-client fallback. Use authorization code flow with PKCE.')
        if (set(browser['spa']['redirectUris']) != expected or browser['web']['redirectUris'] != []
                or browser['publicClient']['redirectUris'] != []):
            raise ValueError('Register only the workspace sign-in and sign-out SPA redirects.')
        scopes = [scope for scope in api['api']['oauth2PermissionScopes']
                  if scope['value'] == 'access_as_user' and scope['isEnabled'] is True and scope.get('type') == 'Admin']
        if len(scopes) != 1 or len(api['api']['oauth2PermissionScopes']) != 1:
            raise ValueError('The API must expose only the admin-consent access_as_user scope.')
        scope_id = str(UUID(scopes[0]['id']))
        permissions = browser['requiredResourceAccess']
        if (not UUID(scope_id).int or len(permissions) != 1 or permissions[0]['resourceAppId'] != api_id
                or permissions[0]['resourceAccess'] != [{'id': scope_id, 'type': 'Scope'}]):
            raise ValueError('The browser must request only the delegated FDE API scope.')
        roles = {role['value']: str(UUID(role['id'])) for role in api['appRoles']
                 if role['isEnabled'] is True and role['allowedMemberTypes'] == ['User']}
        if (set(roles) != {'FDE.Admin', 'FDE.KnowledgeManager', 'FDE.User'} or len(api['appRoles']) != 3
                or len({scope_id, *roles.values()}) != 4 or str(UUID(int=0)) in roles.values()):
            raise ValueError('Expected distinct enabled FDE app roles for users and groups.')
        for grant in resource['appRoleAssignedTo']:
            if (grant['appRoleId'] not in roles.values() or grant['principalType'] not in ('User', 'Group')
                    or grant['resourceId'] != resource['id'] or not UUID(grant['principalId']).int):
                raise ValueError('Only the declared user and group roles may be assigned on the FDE API.')
            if grant['principalType'] == 'Group' and api.get('groupMembershipClaims') != 'ApplicationGroup':
                raise ValueError('Shared roles need signed assigned-group membership in API tokens.')
        assignments = [grant for grant in resource['appRoleAssignedTo'] if grant['appRoleId'] == roles['FDE.Admin']]
        if (len(assignments) != 1 or assignments[0]['principalId'] != admin
                or assignments[0]['principalType'] != settings['FDE_INITIAL_ADMIN_TYPE']
                or assignments[0]['resourceId'] != resource['id'] or 'appRoleAssignedTo@odata.nextLink' in resource):
            raise ValueError('Provide complete assignments with only the nominated admin on the API principal.')
    except (KeyError, TypeError, AttributeError):
        raise ValueError('Provide a complete Entra registration snapshot, without credentials.') from None
    return dict(settings, FDE_ENTRA_API_ID=api_id, FDE_ENTRA_CLIENT_ID=client_id, FDE_WORKSPACE_HOST=host)


def verify_delegation(read, settings, snapshot, providers, configuration_principal):
    tenant = settings['FDE_ENTRA_TENANT_ID']
    application = snapshot['api']
    app_object = str(UUID(application['id']))
    api_principal = str(UUID(snapshot['apiPrincipal']['id']))
    service = read(f"servicePrincipals(appId='{GRAPH_APP}')", 'id,appId,accountEnabled,oauth2PermissionScopes')
    graph_principal = str(UUID(service['id']))
    identifiers = [tenant, settings['FDE_INITIAL_ADMIN_ID'], application['appId'], snapshot['browser']['appId'],
                   app_object, api_principal, snapshot['browserPrincipal']['id'], graph_principal, configuration_principal]
    if (service.get('appId') != GRAPH_APP or service.get('accountEnabled') is not True
            or len(set(identifiers)) != len(identifiers) or str(UUID(int=0)) in identifiers):
        raise ValueError('Expected separate API, managed identity and Microsoft Graph principals.')
    required = {DRIVE_SCOPES[name] for name in providers}
    available = [entry for entry in service['oauth2PermissionScopes']
                 if entry.get('isEnabled') is True and entry.get('value') in required]
    scope_ids = {str(UUID(entry['id'])) for entry in available}
    if ({entry['value'] for entry in available} != required or len(available) != len(required)
            or len(scope_ids) != len(required) or str(UUID(int=0)) in scope_ids):
        raise ValueError('Microsoft Graph does not advertise the exact delegated scopes for the selected providers.')
    permissions = application['requiredResourceAccess']
    if len(permissions) != 1 or permissions[0].get('resourceAppId') != GRAPH_APP:
        raise ValueError('Use only the approved Microsoft Graph permissions on this dedicated API.')
    requested = permissions[0]['resourceAccess']
    if (len(requested) != len(required) or any(entry.get('type') != 'Scope' for entry in requested)
            or {str(UUID(entry['id'])) for entry in requested} != scope_ids):
        raise ValueError('The declared Graph permissions must exactly match the approved delegated scopes.')
    federation = read(f'applications/{app_object}/federatedIdentityCredentials', 'issuer,subject,audiences')['value']
    if (len(federation) != 1 or federation[0].get('issuer') != f'https://login.microsoftonline.com/{tenant}/v2.0'
            or federation[0].get('subject') != configuration_principal
            or federation[0].get('audiences') != ['api://AzureADTokenExchange']):
        raise ValueError('Expected one federated credential bound to the gateway configuration identity.')
    if read(f'servicePrincipals/{api_principal}/appRoleAssignments', 'resourceId,appRoleId')['value'] != []:
        raise ValueError('Application permissions are not allowed on the delegated connector API.')
    grants = read(f'servicePrincipals/{api_principal}/oauth2PermissionGrants', 'clientId,resourceId,consentType,principalId,scope')['value']
    if (len(grants) != 1 or grants[0].get('clientId') != api_principal or grants[0].get('resourceId') != graph_principal
            or grants[0].get('consentType') != 'AllPrincipals' or 'principalId' not in grants[0] or grants[0]['principalId'] is not None
            or sorted(grants[0].get('scope', '').split()) != sorted(required)):
        raise ValueError('Expected administrator consent for exactly the approved delegated Graph scopes.')


def verify_resource_grant(provider, target, tenant, api_id, report):
    from pydantic import TypeAdapter
    from fde.external import GRAPH, DriveHost, DriveId

    try:
        if not UUID(tenant).int or not UUID(api_id).int or UUID(tenant) == UUID(api_id):
            raise ValueError
        if provider == 'sharepoint':
            site_id, = target
            host, collection, web = site_id.split(',')
            TypeAdapter(DriveHost).validate_python(host)
            if not all(UUID(value).int and str(UUID(value)) == value for value in (collection, web)):
                raise ValueError
            route = f'sites/{site_id}'
        elif provider == 'onedrive':
            drive, folder = target
            for value in (drive, folder):
                TypeAdapter(DriveId).validate_python(value)
            if folder.lower() == 'root':
                raise ValueError
            route = f'drives/{drive}/items/{folder}'
        else:
            raise ValueError
        permission = report['body']
        grant_id = permission['id']
        if (not isinstance(grant_id, str) or not re.fullmatch(r'[A-Za-z0-9_+!/-]{1,512}={0,2}', grant_id)
                or set(report) != {'tenant', 'request', 'status', 'body'} or report['tenant'] != tenant
                or report['request'] != f'{GRAPH}/{route}/permissions/{quote(grant_id, safe="")}'
                or type(report['status']) is not int or report['status'] != 200 or permission['roles'] != ['read']):
            raise ValueError
        modern = {'grantedToV2', 'grantedToIdentitiesV2'}
        identities = modern | {'grantedTo', 'grantedToIdentities'}
        metadata = {'id', 'roles', '@odata.context', '@deprecated.GrantedTo', '@deprecated.GrantedToIdentities'}
        if not modern.intersection(permission) or set(permission) - identities - metadata:
            raise ValueError
        for field in identities.intersection(permission):
            recipient = permission[field]
            if field.startswith('grantedToIdentities'):
                if not isinstance(recipient, list) or len(recipient) != 1:
                    raise ValueError
                recipient = recipient[0]
            application = recipient['application']
            if (set(recipient) != {'application'} or set(application) - {'id', 'displayName'}
                    or application['id'] != api_id):
                raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError('Expected a matching Graph permission readback for the exact target and only the FDE API read role.') from None


def readback_json(stream, *, description, max_kib):
    def unique(pairs):
        result = dict(pairs)
        if len({key.casefold() for key in result}) != len(pairs):
            raise ValueError
        return result

    def invalid_number(value):
        raise ValueError

    try:
        raw = stream.read(max_kib * 1024 + 1)
        if len(raw) > max_kib * 1024:
            raise ValueError
        return json.loads(raw.decode('utf-8-sig'), object_pairs_hook=unique, parse_constant=invalid_number)
    except (OSError, ValueError, RecursionError):
        raise ValueError(f'Supply one complete {description} as JSON of at most {max_kib} KiB.') from None


def grant_readback(path, *, description='permission readback', max_kib=64):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > max_kib * 1024:
            raise ValueError
        with path.open('rb') as stream:
            return readback_json(stream, description=description, max_kib=max_kib)
    except (OSError, ValueError):
        raise ValueError(f'Supply one complete {description} as a regular JSON file of at most {max_kib} KiB.') from None


def verify_shared_assignments(settings, snapshot, publisher):
    from fde.onboarding import GROUPS

    groups = [str(UUID(value)) for name in GROUPS if (value := os.getenv('FDE_GROUP_'+name.upper()+'_ID'))]
    publisher = str(UUID(str(publisher)))
    reserved = {settings['FDE_INITIAL_ADMIN_ID'], settings['FDE_ENTRA_TENANT_ID'], settings['FDE_ENTRA_API_ID'],
                settings['FDE_ENTRA_CLIENT_ID'], snapshot['apiPrincipal']['id'], snapshot['browserPrincipal']['id'], str(UUID(int=0))}
    if (not groups or len({publisher, *groups}) != len(groups)+1 or reserved.intersection({publisher, *groups})):
        raise ValueError('Provide distinct shared reader groups and a publisher separate from the initial administrator.')
    roles = {role['id']:role['value'] for role in snapshot['api']['appRoles']}
    assignments = snapshot['apiPrincipal']['appRoleAssignedTo']
    if not any(grant['principalType'] == 'User' and grant['principalId'] == publisher
               and roles[grant['appRoleId']] == 'FDE.KnowledgeManager' for grant in assignments):
        raise ValueError('The trial publisher needs a direct FDE.KnowledgeManager assignment.')
    for group in groups:
        granted = [roles[grant['appRoleId']] for grant in assignments if grant['principalId'] == group]
        if granted != ['FDE.User'] or not any(grant['principalType'] == 'Group' and grant['principalId'] == group for grant in assignments):
            raise ValueError('Assign only FDE.User to each mapped shared reader group for this trial.')


def verify_directory(profile, host, api_id, browser_id, client, *, providers=(), configuration_principal=None, shared_publisher=None):
    tenant = profile['settings']['FDE_ENTRA_TENANT_ID']
    api_id, browser_id = str(UUID(api_id)), str(UUID(browser_id))
    if api_id == browser_id:
        raise ValueError('The API and browser registrations must be distinct.')
    if (bool(providers) != (configuration_principal is not None) or not set(providers) <= DRIVE_SCOPES.keys()
            or len(set(providers)) != len(providers)):
        raise ValueError('Specify the selected drive providers and the verified configuration principal together.')
    if providers:
        configuration_principal = str(UUID(configuration_principal))

    def read(route, select):
        result = client.get(route, params={'$select': select})
        if result.status_code != 200:
            raise ValueError(f'Entra readback failed (HTTP {result.status_code}). Check directory access.')
        body = result.json()
        if not isinstance(body, dict) or '@odata.nextLink' in body or 'error' in body:
            raise ValueError('Incomplete directory response. Do not activate the gateway.')
        return body

    snapshot = {}
    for name, app_id, fields in [('api', api_id, 'api,appRoles,identifierUris,groupMembershipClaims'),
                                 ('browser', browser_id, 'web,spa,publicClient,isFallbackPublicClient,requiredResourceAccess')]:
        if name == 'api' and providers:
            fields += ',id,requiredResourceAccess'
        app = read(f"applications(appId='{app_id}')", 'appId,signInAudience,' + fields)
        principal = read(f"servicePrincipals(appId='{app_id}')", 'id,appId,appOwnerOrganizationId,accountEnabled,appRoleAssignmentRequired')
        if app.get('appId') != app_id or principal.get('appOwnerOrganizationId') != tenant:
            raise ValueError('Unexpected tenant or app in directory response.')
        snapshot[name], snapshot[name+'Principal'] = app, principal
    principal = snapshot['apiPrincipal']
    assignments = read(f"servicePrincipals/{UUID(principal['id'])}/appRoleAssignedTo",
                       'appRoleId,principalId,principalType,resourceId')
    principal['appRoleAssignedTo'] = assignments['value']
    settings = registration_settings(profile, host, snapshot)
    api = snapshot['api']['api']
    scope, = [item['id'] for item in api['oauth2PermissionScopes'] if item['value'] == 'access_as_user' and item['isEnabled']]
    clients = api.get('preAuthorizedApplications') or []
    if len(clients) != 1 or clients[0].get('appId') != browser_id or clients[0].get('delegatedPermissionIds') != [scope]:
        raise ValueError('Preauthorize only the delegated FDE scope for this browser.')
    if shared_publisher is not None:
        verify_shared_assignments(settings, snapshot, shared_publisher)
    if providers:
        verify_delegation(read, settings, snapshot, providers, configuration_principal)
    return settings


def main():
    from azure.core.exceptions import AzureError
    from azure.identity import AzureCliCredential
    from infra.release import installation_profile

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--prepare-stack-registration', metavar='RESOURCE_GROUP_ID',
                      help='Prepare new dedicated apps before stack provisioning, without redirects, grants or sign-in')
    mode.add_argument('--prepare-registration', action='store_true', help='Print the next request set for FDE_K02_CONFIG without signing in')
    mode.add_argument('--review-registrations', nargs=2, metavar=('API_OBJECT_ID', 'BROWSER_OBJECT_ID'),
                      help='Read the two K02 applications and workspace host, then print pending settings without applying them')
    mode.add_argument('--bind-redirects', nargs=2, metavar=('API_OBJECT_ID', 'BROWSER_OBJECT_ID'),
                      help='Set only the browser SPA redirects from a completed workspace deployment and verify them')
    parser.add_argument('--workspace-deployment', help='Workspace deployment name, or - to read the full stack deployment JSON from stdin')
    parser.add_argument('--tenant-id')
    parser.add_argument('--initial-admin-id')
    parser.add_argument('--initial-admin-type', choices=['User', 'Group'])
    parser.add_argument('--api-id')
    parser.add_argument('--browser-id')
    parser.add_argument('--api-principal-id', help='For preparation only: API service principal object ID, not application ID')
    parser.add_argument('--workspace-host')
    parser.add_argument('--check-provider', action='append', choices=sorted(DRIVE_SCOPES), default=[],
                        help='Verify an approved delegated connector. Repeat for each enabled provider.')
    parser.add_argument('--check-site-grant', nargs=2, metavar=('SITE_ID','REPORT'), action='append', default=[],
                        help='Compare the approved SharePoint site ID with one owner-supplied permission readback')
    parser.add_argument('--check-folder-grant', nargs=3, metavar=('DRIVE_ID','FOLDER_ID','REPORT'), action='append', default=[],
                        help='Compare the approved OneDrive folder with one owner-supplied permission readback')
    parser.add_argument('--config-principal-id', help='Verified object ID of the K02 configuration managed identity')
    parser.add_argument('--check-shared-publisher', type=UUID,
                        help='Verify the trial publisher user object ID and configured shared reader group assignments')
    args = parser.parse_args()
    objects = args.review_registrations or args.bind_redirects
    if (args.bind_redirects and not args.workspace_deployment) or (args.workspace_deployment is not None and not objects):
        parser.error('Use --workspace-deployment with --bind-redirects or --review-registrations.')
    preparing = args.prepare_registration or args.prepare_stack_registration is not None or objects is not None
    if (bool(args.check_provider) != (args.config_principal_id is not None) or preparing and args.check_provider
            or len(set(args.check_provider)) != len(args.check_provider)):
        parser.error('Use --check-provider and --config-principal-id together only for directory verification.')
    reports = {'sharepoint':args.check_site_grant, 'onedrive':args.check_folder_grant}
    if any(entries and (name not in args.check_provider or len(entries) != 1) for name, entries in reports.items()):
        parser.error('Supply at most one permission readback for each explicitly checked provider.')
    try:
        coordinates = (args.tenant_id, args.initial_admin_id, args.initial_admin_type, args.workspace_host)
        if args.prepare_stack_registration is not None:
            if args.check_shared_publisher is not None or args.workspace_host is not None or args.api_principal_id is not None:
                parser.error('New stack preparation cannot configure a host, service principal or assignment.')
            config = dict(registrationScope=args.prepare_stack_registration, tenantId=args.tenant_id,
                          initialAdminId=args.initial_admin_id, initialAdminType=args.initial_admin_type)
            print(json.dumps(_application_requests(config, args.api_id, args.browser_id), indent=2))
            return
        if preparing:
            if args.check_shared_publisher is not None or any(value is not None for value in coordinates):
                parser.error('Registration preparation takes the host, tenant and nominated administrator from K02 only.')
            deployment = args.workspace_deployment
            if deployment == '-':
                if sys.stdin.isatty():
                    parser.error('Pipe the completed enterprise stack deployment JSON to --workspace-deployment -.')
                deployment = readback_json(sys.stdin.buffer, description='enterprise stack deployment', max_kib=4096)
                config = deployment['properties']['outputs']['config']['value']
            else:
                config = json.loads(os.getenv('FDE_K02_CONFIG') or 'null')
            if not isinstance(config, dict):
                parser.error('Set FDE_K02_CONFIG to the original K02 config output.')
            if objects:
                if not args.api_id or not args.browser_id or args.api_principal_id is not None:
                    parser.error('Registration review needs both client IDs and both application object IDs, not a principal ID.')
                targets = {role:(str(UUID(client_id)), str(UUID(object_id))) for role, client_id, object_id in zip(
                    ('api', 'browser'), (args.api_id, args.browser_id), objects, strict=True)}
                if args.bind_redirects:
                    plan = bind_redirects(config, targets, deployment)
                else:
                    plan = review_registrations(config, targets, deployment=deployment)
            else:
                plan = registration_requests(config, args.api_id, args.browser_id, args.api_principal_id)
            print(json.dumps(plan, indent=2))
            return
        if not all((*coordinates, args.api_id, args.browser_id)) or args.api_principal_id is not None:
            parser.error('Verification requires the tenant, nominated admin ID and type, host, API and browser IDs.')
        if args.check_provider and not UUID(args.config_principal_id).int:
            parser.error('Use a nonempty configuration identity object ID.')
        profile = installation_profile(enable_knowledge=True, tenant_id=args.tenant_id, admin_id=args.initial_admin_id,
                                       admin_type=args.initial_admin_type)
        for provider, entries in reports.items():
            if entries:
                *target, path = entries[0]
                verify_resource_grant(provider, target, profile['settings']['FDE_ENTRA_TENANT_ID'],
                                      str(UUID(args.api_id)), grant_readback(Path(path)))
        with AzureCliCredential(tenant_id=profile['settings']['FDE_ENTRA_TENANT_ID']) as credential:
            token = credential.get_token('https://graph.microsoft.com/.default')
            with httpx.Client(base_url='https://graph.microsoft.com/v1.0/', timeout=15, trust_env=False,
                              headers={'Authorization': 'Bearer ' + token.token}) as client:
                verify_directory(profile, args.workspace_host, args.api_id, args.browser_id, client,
                                 providers=args.check_provider, configuration_principal=args.config_principal_id,
                                 shared_publisher=args.check_shared_publisher)
    except (ValueError, KeyError, TypeError, AttributeError, httpx.HTTPError, AzureError) as error:
        parser.error(str(error) if isinstance(error, ValueError) else 'Entra metadata could not be verified.')
    print('Verified API, SPA, delegated scope, service principals and nominated administrator. Sign-in still required.')
    if args.check_shared_publisher is not None:
        print('Verified trial publisher and reader group assignments. Test signed reader membership and independent approval separately.')
    if args.check_provider:
        print('Verified connector federation and delegated consent. Resource grants and per-reader access still require testing.')
    for provider, entries in reports.items():
        if entries:
            print(f'{provider}: supplied permission metadata matches the target and API read role. No live resource check.')


if __name__ == '__main__':
    main()