# Azure FDE

[![Python 3.12](https://img.shields.io/badge/Python-3.12-246b9d)](main.py)
[![Infrastructure: Bicep](https://img.shields.io/badge/Infrastructure-Bicep-0078d4)](infra/azuredeploy.bicep)
[![License: MIT](https://img.shields.io/badge/License-MIT-157354)](LICENSE)

**An open-source AI agent for Azure architecture reviews.** Compare design options, check the Microsoft Learn passages behind a recommendation, and take an editable network diagram into your next review.

[![Azure FDE connects 13 design skills and eight research tools with Microsoft Learn, Azure pricing and AWS documentation for comparisons.](docs/social-preview.png)](docs/fde-map.png)

[Deploy a Foundry Hosted Agent and web UI with Bicep](#deploy-your-own)

**This creates a public, paid app.** Visitors do not sign in. Your subscription pays for hosting and model calls. New installations allow 10 shared attempts per UTC day by default. [Check prerequisites and costs](#deploy-your-own).

## Try these questions

| Decision | Ask Azure FDE |
| --- | --- |
| Private connectivity | How can App Service read blobs privately without storing account keys? Draw the traffic path. |
| Cost vs. recovery time | We keep 20 TB of logs for a year and need any file back in ten minutes. Which storage tiers fit, and what would change the cost? |
| Regional failure | A queue worker processes payments in two Azure regions. What happens to in-flight messages during failover, and how would we test for duplicates? |

Follow up on the first design with *What changes if a central networking team manages DNS?* FDE uses the conversation for context and checks the new question against fresh evidence.

![Azure FDE showing App Service reaching Blob Storage through a virtual network and a private endpoint](docs/azure-fde.png)

*Synthetic example. The diagram shows a proposal, not a scan of your subscription.*

## How it works

- **Check the evidence.** Open a citation to compare the answer with the original passage. Inspect the public searches and tool activity for that turn.
- **Adapt the review.** Edit the [13 built-in skills](fde/research_skills.json) in **Skills & MCP**. On Azure, your edits stay in your browser and travel with your questions, without changing anyone else's settings.
- **Share the result.** Download an offline HTML answer with its references and diagram, or edit the network diagram in diagrams.net.

[![FDE agent with all 13 skills, the FDE and Microsoft Learn MCP tools, and four public knowledge sources](docs/fde-map.png)](docs/fde-map.png)

<details>
<summary>Architecture, tools and knowledge sources</summary>

```mermaid
flowchart LR
	Browser[Browser] -->|HTTPS| App["App Service<br/>UI and job queue"]
	App <-->|Entra authenticated Invocations| Agent[Foundry Hosted Agent]
	App <-->|Write and expire| Storage[Private job blobs]
	Agent -->|Read by reference| Storage
	Agent --> Vault[Key Vault]
	Agent -->|Metadata only| Traces[Application Insights]
	Agent --> Model[Azure OpenAI Responses]
	Agent --> Learn[Microsoft Learn MCP]
	Agent --> Tools["FDE MCP<br/>in process"]
	Tools --> Skills[Design skills]
	Tools --> Pricing[Azure pricing pages and Retail Prices API]
	Tools --> Compare[AWS documentation]
```

The [hosted worker](hosted/worker.py) runs the [research engine](research/agent.py). Skills guide the investigation. They are not evidence. The [web gateway](pilot/app.py) returns HTTP 202 and keeps the work independent of the browser connection. After acceptance, refreshing the same tab reattaches without starting a second question. Closing the tab can lose the access key.

One web worker runs one research job at a time, with up to ten outstanding jobs. Each execution has a ten-minute budget; individual services can time out sooner. If an interruption leaves a saved evidence checkpoint, **Resume** can request a new scope check and synthesis once. A new attempt can incur charges. There is no automatic replay of partially generated answers or native AgentServer crash recovery.

| Tool connection | What it does |
| --- | --- |
| [FDE MCP](research/fde_public.py) | Six tools list and load skills, search and read official sources, find Azure billing meters and check retail prices. |
| [Microsoft Learn MCP](fde/learn.py) | Two [reader tools](research/reader.py) search and fetch documentation. Only retrieved passages can become verified references. |

MCP stands for Model Context Protocol. The public agent uses public information, including AWS documentation for Azure comparisons and migrations. It does not inspect your subscriptions or private documents. A citation confirms the passage was retrieved, not that the recommendation is correct.

</details>

## Attachments and references

Use the paperclip to select up to **five public or synthetic PDFs, PNGs or JPEGs per question, 10 MiB combined**. Select several together or reopen the picker to add more, then confirm the selection. Name the Azure topic in the question and refer to files by their displayed position. FDE searches from the typed question and sends the files inline, in order, only for the final answer. Original file names are not sent. FDE does not keep files in chat history; reattach them for follow-ups that need them. Never upload secrets, private screenshots, or customer data. Larger PDFs may take longer or hit the turn timeout; use only the relevant pages.

Paste up to three public HTTPS Microsoft Learn links directly into a question. FDE reads those articles and can cite their passages. Links to other sites are not supported.

The hosted installation enables uploads. The model must support image and PDF inputs. The gateway stores temporary inputs in private Blob Storage and sends Foundry only a job reference and short-lived ticket. It removes inputs and evidence on completion, cancellation or failure. Job records expire after 30 minutes without updates, with a one-hour upper bound; polling does not extend this. An idle cleanup pass and a separate storage lifecycle policy handle abandoned files. Expiration is not an immediate physical deletion guarantee.

## Deploy your own

Use a **dedicated resource group** in a public Azure region that supports Foundry Hosted Agents, your [model](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability) and Linux B1. Check [Global Standard quota](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota). You need resource deployment and role assignment permissions and permission to publish agents. Sign in to the same tenant with both CLIs.

From the repository root, use Python 3.12, Node.js 24 LTS, npm, Azure CLI with Bicep and the Azure Developer CLI (`azd`) with the [Foundry extensions](https://learn.microsoft.com/azure/foundry/agents/how-to/install-cli-foundry-extensions). Use Bash or zsh:

```sh
az login
azd auth login
azd extension install microsoft.foundry
azd extension install azure.ai.projects
azd extension install azure.ai.agents
az bicep install
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install packaging httpx
npm ci --ignore-scripts
subscription="$(az account show --query id -o tsv)"
group=rg-my-fde
az group create --subscription "$subscription" -g "$group" -l swedencentral
publisher="$(az ad signed-in-user show --query id -o tsv)"
python infra/release.py --subscription "$subscription" --group "$group" --publisher-id "$publisher"
```

Confirm the subscription, region, quota and preview before deploying. Omit `--publisher-id` when you already have the required Foundry data access. Otherwise the template grants that user **Foundry User** on the new project. To deploy and then check the running site:

```sh
python infra/release.py --subscription "$subscription" --group "$group" --publisher-id "$publisher" --apply
python infra/release.py --subscription "$subscription" --group "$group" --verify
```

The [release command](infra/release.py) runs ARM validation and what-if, deploys the [Bicep foundation](infra/azuredeploy.bicep), and uses [azd](pilot/azure.yaml) to publish the Python code version. Once Foundry returns the agent identity, [gateway Bicep](infra/gateway.bicep) binds permissions and configures App Service. OneDeploy publishes a ZIP built from this checkout. **The ARM template alone is not the full installation**: Hosted Agent code publication uses the Foundry data plane. No Docker registry, GitHub access token, model key or storage key is required.

`--verify` checks the active agent, roles, network settings and live HTTP routes without calling a model. If a build or role assignment is still propagating, check its status before retrying. Once a matching hosted version and foundation are active, `--resume --apply` completes the gateway without publishing a duplicate version. To deploy changed agent code, repeat the original `--apply` command with the same settings. Reuse the same checkout and isolated azd environment.

### Network and tracing

The web UI is anonymous. **Public endpoint does not mean public data.** App Service, Foundry, Blob Storage, Key Vault and monitoring use public HTTPS endpoints. Entra identities authorize the service calls. The `jobs` container has no anonymous access, and account keys are disabled. Key Vault has RBAC, soft delete and purge protection. The web app can write job blobs and invoke the project endpoint; only the agent needs model inference, read access to the job container, access to its `agent-monitor` secret and permission to publish telemetry. The site does not use the Python Application Insights auto-attach extension.

Check effective settings after deployment. An organization policy can rewrite public network access to `Disabled` even when ARM reports success. If the verifier stops, consult your policy administrator about an approved route. Repeated deployments preserve existing vault and storage tags. Do not enable anonymous blob access or add account keys to solve a network restriction.

To verify inference, submit one **synthetic** Azure question and check the completed answer and Learn references. In your Foundry project, open **Tracing** for `fde-background-pilot` or inspect **Transactions** in the connected Application Insights instance. Match the `trace_id` from the completed job to the Application Insights operation ID. Allow several minutes for ingestion. The worker exports request status, timing and model-call metadata, not prompts, answers, tool payloads or uploaded files.

<details>
<summary>Resources, model choices and cleanup</summary>

The deployment creates a Foundry account, project, model, [Hosted Agent](hosted/worker.py), workspace-backed Application Insights, Key Vault, temporary job storage, a managed identity and a Linux B1 site for the [browser UI](research/solo.html). Python 3.12 runs the gateway. Foundry builds the worker on Python 3.13.

- Choose `gpt-5.4-mini` (default) or `gpt-6.3-astra`. The default allocation is 50 Global Standard capacity units. Your region must support both the selected model and Linux B1 hosting.
- Use `--model`, `--capacity` and `--daily-turns` on both the preview and apply commands to change defaults. The new site allows 10 shared attempts per UTC day unless you select another value (1-100).
- Register `Microsoft.CognitiveServices`, `Microsoft.ManagedIdentity`, `Microsoft.Web`, `Microsoft.Storage`, `Microsoft.KeyVault`, `Microsoft.Insights` and `Microsoft.OperationalInsights` if necessary.
- App Service charges while the plan exists. Hosted compute, inference, telemetry, vault operations and storage can also incur charges. A turn can make up to 12 model requests plus bounded retries of explicit rate limits. Rejections and failed attempts can count toward the shared allowance. This is not a spending cap.
- For cleanup, review the resources in the dedicated group before removing it. Vault names remain reserved during soft-delete retention; do not delete a shared project or resource group.

</details>

**Use only public or fictional information.** Questions, selected context and edited guides go to the server and model. Conversation history stays in the browser tab. Never enter credentials, personal information or customer data. Verify recommendations before implementing them.

<details>
<summary>Run locally or rebuild the deployment</summary>

Use Python 3.12, Node.js 24 LTS and npm. From the repository root:

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install packaging -r requirements.txt -r pilot/requirements.txt
npm ci --ignore-scripts
python -m unittest discover -s tests
python -B infra/package.py --agent
python infra/package.py --check infra/fde.zip
```

The checks do not call a model. To run live, sign in with Azure CLI using an identity that can use your Foundry model. Set `FDE_ACCOUNT` (account subdomain), `FDE_DEPLOYMENT` (exact deployment name) and `FDE_SUBSCRIPTION` in the environment. Run `FDE_RUN_LIVE=1 OTEL_SDK_DISABLED=true python main.py` and open [localhost](http://127.0.0.1:8092/). Local requests are metered separately from the public site's allowance.

To use the deployed agent from localhost instead, set `FDE_PILOT_GATEWAY` to your site's HTTPS origin (without a trailing slash) and run `FDE_PILOT_ATTACHMENTS=1 python main.py`. This uses the site's shared allowance. Only send public or synthetic information to a site you trust.

Run `az bicep build --file infra/azuredeploy.bicep` to regenerate the [foundation template](infra/azuredeploy.json). Run `python infra/package.py infra/new.zip` to rebuild the [web ZIP](infra/fde.zip) after runtime changes. Publish source and regenerated artifacts together. Never upload a checkout, local settings or test files as a deployment package.

</details>

## License

Independent project. Original code is [MIT licensed](LICENSE). [Third-party notices](THIRD-PARTY-NOTICES.md) cover the libraries and diagram artwork.