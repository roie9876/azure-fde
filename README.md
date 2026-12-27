# Azure FDE

[![Python 3.12](https://img.shields.io/badge/Python-3.12-246b9d)](main.py)
[![Infrastructure: Bicep](https://img.shields.io/badge/Infrastructure-Bicep-0078d4)](infra/azuredeploy.bicep)
[![License: MIT](https://img.shields.io/badge/License-MIT-157354)](LICENSE)

**Azure FDE answers architecture questions with cited evidence and editable diagrams.** Research Microsoft Learn, compare designs, or use FDE Enterprise to check a proposal against your organization's published standards.

[![Azure FDE capabilities: Microsoft Learn research, design skills and pricing; Enterprise adds Entra access, persistent libraries, Foundry IQ on Azure AI Search, full image analysis and combined answers.](docs/fde-capabilities.png)](docs/fde-capabilities.png)

| Edition | What you can ask | Get started |
| --- | --- | --- |
| **Azure FDE** | Compare Azure services, review a design or explain a diagram. Attachments are temporary. | [Examples](#try-these-questions) · [Deploy the public app](#deploy-your-own) |
| **FDE Enterprise** | Ask about a published library, inspect a private diagram or compare a policy with Microsoft Learn. Access requires Entra sign-in. | [Ask a library](#fde-enterprise) · [Preview and Azure setup](#enterprise-setup) |

**Two separate deployments.** The regular installer creates an anonymous, metered app. Never send it private data. Enterprise source is included on `main`, but the public installer does not provision libraries or enable Enterprise. Enterprise is a trusted pilot, not a production approval for customer data.

## FDE Enterprise

1. Sign in to your assigned workspace. Under **Knowledge**, review and publish a file or folder for the intended readers. Wait for **Ready**. A library persists across chats; a temporary attachment does not.
2. In **Ask > Sources**, select a library you can read. Ask *How long does our backup standard require us to retain recovery points? Cite the section.*
3. Add **Microsoft Learn** and ask *Does the proposed Azure Backup design meet that standard? Show the gaps and diagram the recovery path.* Use one question field. No separate research prompt or topic selection is required in the hosted workspace.
4. Open the numbered citations and **Source activity** to inspect the evidence, research, synthesis and any citation repair. Follow up with the same sources or export the answer as HTML and diagrams as Draw.io. Downloaded copies are outside library access controls.

| Selected sources | How the answer is produced |
| --- | --- |
| No library | The [Hosted Agent](hosted/enterprise.py) receives the question directly. Use public wording only. |
| Library only | The [gateway](fde/azure_runtime.py) checks source and reader permissions. It then [picks a search method](#automatic-search-methods) for the question and queries published documents in Azure AI Search. Standalone PNG and JPEG questions use the original images with the private model. No public research runs. |
| Library + Microsoft Learn | The [private workflow](fde/dialogue.py) constructs a public technical brief for the Hosted Agent, then combines the research with authorized evidence and the original question. The agent has no direct Search or storage access and receives neither the raw private question nor the original files. |

**Paste a public article.** Include up to three direct HTTPS links in an Enterprise question. For example: *Based on https://blog.cloudtrooper.net/2026/10/27/hub-and-spoke-limits-are-almost-gone/ what does DisablePeeringRoute do in Azure?* Leave libraries unselected, or select Microsoft Learn alongside a library. The [gateway reader](fde/articles.py) requests each URL from its publisher without your sign-in. It reads bounded HTML or text and cites the articles separately from Learn. Only the link-free question or reconstructed brief goes to the research agent. Links are for this turn only, not library uploads. Use public URLs without credentials, redirects or query strings (Learn `tabs` and `view` are supported). Never submit private or signed URLs. If an article cannot be read, the answer stops.

**Where to find the knowledge:** Each published version has an index, knowledge source and knowledge base in Azure AI Search. These are not project-wide connections in Foundry. The gateway checks access again before releasing an answer. Citation validation checks the references, not the truth of every claim. If one private repair cannot validate a report, the gateway withholds it.

**Pilot status, 27 December 2026:** The Azure pilot uses gateway r49 and ingestion worker r45. One public 33-page PDF was published and questioned in a signed-in workspace, and all five search methods below returned cited answers. That is a small check, not a benchmark: better answers than the earlier single-method search are not proven. [SharePoint, OneDrive and GitHub](fde/external.py) support approval-scoped snapshots, not automatic access. The separate [approved graph releases](fde/graph_reader.py) and Defender scan delivery remain unverified. Document figures use extracted evidence; full-image analysis applies to standalone PNG/JPEG files.

**Privacy:** When explicit recording is enabled, authorized Application Insights readers can see questions and answers independently of library permissions. For mixed answers the gateway span contains the original turn and the Hosted Agent span contains the public research turn. Keep recording off unless approved. Never submit credentials.

### Automatic search methods

You do not choose how to search a library. A short model call picks one method per question, and **Source activity > Search method** shows which one ran.

| Method | Best for | Example |
| --- | --- | --- |
| Keyword | An exact code, identifier or setting name | *a365LoggingEnabled* |
| Semantic hybrid | One direct fact | *Which IP address ranges must I avoid?* |
| Agentic | Comparisons, several parts or uncertain questions | *Compare how MCP tools and Code Interpreter send traffic.* |
| Topic graph | Themes across a whole library | *Give me an overview of the main themes.* |
| Entity graph | How named things depend on or connect to each other | *What does Azure Firewall connect to?* |

Agentic retrieval runs at `medium` effort, the highest level Azure AI Search offers. It is also the fallback when another method is unavailable or finds nothing. Answers from every method cite the original passages.

[Graphs](fde/graphs.py) are built for each published library version and never block publication or ordinary search. Both use the Azure AI Search `2026-11-01-preview` API.

- **Topic graph:** built by default for libraries with at least eight passages, using the vectors already created.
- **Entity graph:** off by default because extraction uses model tokens. Deploy [the graph storage and access](infra/enterprise-runtime/graphs.bicep), then set `FDE_ENTITY_GRAPHS=1` on the gateway and worker. A library is usable while its entity graph is still building.
- **Search capacity:** a library with both graphs uses four indexes. The Basic tier allows 15. Graphs are skipped rather than taking the last free index.
- **Existing libraries:** publish a new version to build their graphs. The other methods work without one.

### Enterprise setup

For an offline preview, use Python 3.12 and Node.js 24 in a clean checkout:

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install packaging -r requirements.txt -r pilot/requirements.txt
npm ci --ignore-scripts
FDE_RUN_LIVE=0 FDE_PILOT_LIVE=0 OTEL_SDK_DISABLED=true python -m fde.preview --port 8137
```

Open [the preview](http://127.0.0.1:8137/), choose **Regular user > Load example libraries**, select **Platform standard**, and ask *What is the Azure Backup retention policy?* Expect 35 days. Select **Archive exception** instead for 90 days. The preview uses simulated identities, SQLite and local examples, not Azure AI Search or live models. Stop with Ctrl+C to discard it.

For **Azure**, plan a new dedicated resource group and review costs, assignments and scanning before provisioning. This is a staged installation, not a one-click production deployment.

1. Prepare single-tenant API and browser registrations with [the Entra helper](infra/entra.py) and [example profile](infra/entra.example.json). Review the proposals, assign the intended roles and bind redirects to the actual HTTPS hostname after provisioning.
2. Review [the Enterprise stack](infra/enterprise-stack.bicep), [foundation](infra/enterprise.bicep) and [workspace](infra/enterprise-runtime/main.bicep). The sites start disabled. Configure Content Understanding, embeddings and Search, verify reader access and test scan delivery before activation. The default is `defender`; `pilot` skips a scan verdict and is only for trusted synthetic files.
3. Build and check the role-specific packages below. Publish the gateway and worker separately to their matching sites. Keep the [Enterprise research manifest](enterprise/azure.yaml) separate from the regular agent. Review the [optional model](infra/enterprise-runtime/research-model.bicep) and [research access and monitoring](infra/enterprise-runtime/research.bicep) before enabling `FDE_ENTERPRISE_RESEARCH` on the gateway.

```sh
mkdir -p .fde
python -m infra.knowledge_check --local gateway --archive .fde/gateway.zip
python -m infra.knowledge_check --local worker --archive .fde/worker.zip
python -m infra.package --agent --enterprise
python -m infra.package --agent --enterprise --check
FDE_RUN_LIVE=0 FDE_PILOT_LIVE=0 OTEL_SDK_DISABLED=true python -m unittest discover -s tests
```

For existing ZIPs, append `--check` to the corresponding build command. These checks do not deploy anything or verify real tenant permissions.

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

The following architecture, attachment limits and installer describe **regular Azure FDE**. For persistent knowledge sources see [FDE Enterprise](#fde-enterprise).

- **Ask normally.** The topic check also chooses depth. Stable explanations can skip research. A reference topology normally gets a practical example, explicit assumptions, configuration, restrictions, cited paths and validation checks without a fixed word target. Reconciling specifications or planning a deployment across domains adds a requirements matrix, dependency checks and up to three review passes by the same model in separate requests. Changing a premise can reopen other decisions. A review is not implementation approval.
- **Check the evidence.** Standard answers count distinct cited documents, not individual passages. No independent review is normal on this route. Open a citation to compare the answer with the original passage. Inspect public searches and tool activity for that turn.
- **Adapt the review.** Edit the [13 built-in skills](fde/research_skills.json) in **Skills & MCP**. On Azure, your edits stay in your browser and travel with your questions, without changing anyone else's settings.
- **Share the result.** Standard answers can include up to four architecture views. Full design reviews can include up to six, such as management groups, network topology, traffic flows and recovery, drawn from the reviewed decisions and redrawn once if they fail validation. Large diagrams scroll within the view, including offline. Copied reports include view titles and connections. Download the offline HTML for rendered views and references, or one editable Draw.io document with a page per view.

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
	Agent -->|PDF bytes| Layout[Foundry Content Understanding]
	Layout -->|Text and table structure| Agent
	Agent -->|Usage and public turns| Traces[Application Insights]
	Agent --> Model[Azure OpenAI Responses]
	Agent --> Learn[Microsoft Learn MCP]
	Agent --> Tools["FDE MCP<br/>in process"]
	Tools --> Skills[Design skills]
	Tools --> Pricing[Azure pricing pages and Retail Prices API]
	Tools --> Compare[AWS documentation]
```

The [hosted worker](hosted/worker.py) runs the [research engine](research/agent.py). Skills guide the investigation. They are not evidence. The [web gateway](pilot/app.py) returns HTTP 202 and keeps the work independent of the browser connection. After acceptance, refreshing the same tab reattaches without starting a second question. Closing the tab can lose the access key.

One web worker runs one research job at a time, with up to ten outstanding jobs. Ordinary jobs have a ten-minute limit; an integrated design can use up to 25 minutes from the same start. Individual services can time out sooner. FDE reserves a final answer before attempting further corrections. A design may still be incomplete. Its report distinguishes the reason review stopped from total token usage and lists open requirements. If a job pauses with a saved evidence checkpoint, **Resume** can request a new scope check and rebuild from those passages once. This can incur charges. No partially generated response is replayed.

| Tool connection | What it does |
| --- | --- |
| [FDE MCP](research/fde_public.py) | Six tools list and load skills, search and read official sources, find Azure billing meters and check retail prices. |
| [Microsoft Learn MCP](fde/learn.py) | Two [reader tools](research/reader.py) search and fetch documentation. Only retrieved passages can become verified references. |

MCP stands for Model Context Protocol. The public agent uses public information, including AWS documentation for Azure comparisons and migrations. It does not inspect your subscriptions or private documents. A citation confirms the passage was retrieved, not that the recommendation is correct.

</details>

## Versions

The page header, copied reports, downloaded HTML and `/healthz` show the release, such as `v1.1.0`. A run from a Git checkout also shows the commit (`v1.1.0 local 1a2b3c4`), plus `modified` when files differ from it, so local and published runs are easy to tell apart. The number is `VERSION` in [fde/version.py](fde/version.py).

**1.2.1**

- When the model is at peak load, FDE now waits and retries up to four times instead of failing at once. If it still cannot continue, the error says so, and a hosted job with saved research offers **Resume**.
- Error reports include the reason.

**1.2.0**

- Diagrams can use 136 Azure icons instead of 45: identity and security (AD DS, Entra Connect, Conditional Access, Sentinel), networking, compute, data, storage, integration, AI, operations, and on-premises or user endpoints.
- Deployment works on Free and Shared App Service plans.

**1.1.0**

- Questions choose their own depth: a short answer, standard research, or a full design review with a requirements register and up to three review passes.
- Designs can take up to 25 minutes and draw up to six diagram views, including management group and subscription layouts.
- PDF answers report how many pages, tables and table rows reached the model.
- Full design reviews on a public site are limited to 5 per UTC day by default.

## Attachments and references

Use the paperclip to select up to **five public or synthetic PDFs, PNGs or JPEGs per question, 10 MiB combined**. Select several together or reopen the picker to add more, then confirm the selection. Name the Azure topic in the question and refer to files by their displayed position. Never upload secrets, private screenshots or customer data. Original file names are not sent. Reattach files for follow-ups that need the originals.

**Hosted PDF processing.** After the topic check, the agent sends each PDF's bytes to the built-in [Azure Content Understanding](https://learn.microsoft.com/azure/ai-services/content-understanding/overview) `prebuilt-layout` analyzer on the Foundry account (GA `2025-11-01`). No custom analyzer, training set, extra model or storage URL is required. The service can retain [inputs and results for up to 24 hours](https://learn.microsoft.com/azure/foundry/responsible-ai/content-understanding/data-privacy). The app accepts at most 500 PDF pages per turn. Encrypted PDFs, protected portfolios, embedded files and protection cover pages are unsupported. Supply an authorized, unprotected public or fictional export; a protection notice is not the underlying document.

The [layout reader](pilot/documents.py) keeps section headings, nearby text, captions, footnotes, page and row numbers, header levels, merged cells and column positions together when supplied by the analyzer. The model receives these records instead of raw PDFs, plus any images in upload order. Only tool-disabled calls can see attachments: a direct lookup, a standard final answer, or design intake and first review. Design research uses approved public product terms reconstructed from the intake, not raw file content. The direct local model path does not use Content Understanding.

**Check what was read.** For each PDF, the answer, copied report and HTML show pages, tables, and how many table rows reached the model, with `partial` when not everything was sent. The receipt counts what was extracted, not whether each value is correct, so compare a few totals with the source. In Foundry traces, `execute_tool prebuilt-layout` records the same page and table counts.

For large reports, ask about a specific table, workload, region or reporting period. The worker divides a 96 KiB layout budget across PDFs and ranks whole row groups and text blocks against the question. A partial-coverage warning means not all details were sent or an analyzer warning was returned. Do not rely on totals from a partial report. Check the page, units and merged headers against the original. OCR and table detection can make mistakes.

Regular FDE accepts up to three public HTTPS Microsoft Learn links directly in a question. For other public articles, use [FDE Enterprise](#fde-enterprise).

The hosted installation enables uploads. The model must support image and PDF inputs. The gateway stores temporary inputs in private Blob Storage and sends Foundry only a job reference and short-lived ticket. It removes inputs and evidence on completion, cancellation or failure. Job records expire after 30 minutes without updates, with a one-hour upper bound; polling does not extend this. An idle cleanup pass and a separate storage lifecycle policy handle abandoned files. Expiration is not an immediate physical deletion guarantee.

## Deploy your own

**Regular Azure FDE only.** This creates a public, paid app. Visitors do not sign in. Use public or synthetic data only. The hosted UI gives notice before submission: authorized trace readers can see the current question and validated answer in clear text, including any quoted file details. New installations allow 10 shared attempts per UTC day by default. See [Enterprise setup](#enterprise-setup) for the signed-in edition.

Use a **dedicated resource group** in a public Azure region that supports Foundry Hosted Agents, [Content Understanding](https://learn.microsoft.com/azure/ai-services/content-understanding/language-region-support), your [model](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability) and Linux B1. Check [Global Standard quota](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota). You need resource deployment and role assignment permissions and permission to publish agents. Sign in to the same tenant with both CLIs.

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

The web UI is anonymous. **Public endpoint does not mean public data.** App Service, Foundry, Blob Storage, Key Vault and monitoring use public HTTPS endpoints. Entra identities authorize the service calls. The `jobs` container has no anonymous access, and account keys are disabled. Key Vault has RBAC, soft delete and purge protection. The web app can write job blobs and invoke the project endpoint. The [role module](infra/modules/role-assignments.bicep) assigns **Cognitive Services Content Understanding Reader** to the agent on the Foundry account, not the project. The agent also has model inference, read access to job blobs and its `agent-monitor` secret, and permission to publish telemetry. The site does not use the Python Application Insights auto-attach extension.

Check effective settings after deployment. An organization policy can rewrite public network access to `Disabled` even when ARM reports success. If the verifier stops, consult your policy administrator about an approved route. Repeated deployments preserve existing vault and storage tags. Do not enable anonymous blob access or add account keys to solve a network restriction.

To verify, reload the UI, submit one **synthetic** question with a small table PDF and check the answer against the headers and rows. In Foundry, open **Agents > fde-background-pilot > Traces**. Select the new trace. **User view** uses `gen_ai.input.messages` and `gen_ai.output.messages` from the application `invoke_agent` span. **Trajectories** shows `execute_tool prebuilt-layout` with page/table counts and `chat` spans with provider-reported input/output token counts, including streamed calls. Match the completed job's `trace_id` to the Application Insights operation ID. Allow several minutes for ingestion. Historical traces are unchanged. Estimated cost in the portal is not an invoice.

`FDE_TRACE_PUBLIC_TURNS=1` enables the hosted data notice and controlled public-turn recording. The updated gateway rejects submissions without `trace_notice: "public-turn-v1"`; API clients should show the notice before sending this value. Automatic SDK capture stays **off**. Only the current question and released answer are eligible, not previous turns, intermediate prompts, files, extracted records, tool arguments or drafts. Failed, blocked and sensitive-looking turns are excluded. Long message attributes can be shortened with a truncation marker. Access and retention follow your Application Insights workspace, independent of job or analyzer expiry. Restrict telemetry readers and review retention before opening the site to visitors.

<details>
<summary>Resources, model choices and cleanup</summary>

The deployment creates a Foundry account, project, model, [Hosted Agent](hosted/worker.py), workspace-backed Application Insights, Key Vault, temporary job storage, a managed identity and a Linux B1 site for the [browser UI](research/solo.html). Python 3.12 runs the gateway. Foundry builds the worker on Python 3.13.

- Choose `gpt-5.4-mini` (default) or `gpt-6.3-astra`. The default allocation is 50 Global Standard capacity units. Your region must support both the selected model and Linux B1 hosting.
- Use `--model`, `--capacity` and `--daily-turns` on both the preview and apply commands to change defaults. The new site allows 10 shared attempts per UTC day unless you select another value (1-100).
- Register `Microsoft.CognitiveServices`, `Microsoft.ManagedIdentity`, `Microsoft.Web`, `Microsoft.Storage`, `Microsoft.KeyVault`, `Microsoft.Insights` and `Microsoft.OperationalInsights` if necessary.
- App Service charges while the plan exists. Hosted compute, inference, Content Understanding pages, telemetry, vault operations and storage can also incur charges. Resuming with PDFs can repeat layout analysis. A standard turn allows 12 model requests, 32 tools and 24,576 output tokens. Designs allow 48 requests including review and 144 tools, increasing to 96 and 288 above 18 requirements. Both design sizes allow 196,608 output tokens. Input tokens are metered separately. Explicit throttling retries and resume can add requests. Rejections and failed attempts can count toward the shared allowance. This is not a spending cap.
- Full design reviews are limited to 5 per UTC day, separately from the question allowance. After that the agent gives a standard answer and says so. Change `dailyDesigns` (0-100) in [app-service.bicep](infra/modules/app-service.bicep) and release again.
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

The checks do not call a model. To run live, sign in with Azure CLI using an identity that can use your Foundry model. Set `FDE_ACCOUNT` (account subdomain), `FDE_DEPLOYMENT` (exact deployment name) and `FDE_SUBSCRIPTION` in the environment. Run `FDE_RUN_LIVE=1 OTEL_SDK_DISABLED=true python main.py` and open [localhost](http://127.0.0.1:8092/). Local requests are metered separately from the public site's allowance. The direct local browser enables Web IQ automatically for Learn discovery, with up to two separately metered model calls. Reconstructed public product queries may leave the Azure compliance boundary. No original question, history or upload is sent to Web IQ. The hosted site and gateway keep Web IQ disabled.

To use the deployed agent from localhost instead, set `FDE_PILOT_GATEWAY` to your site's HTTPS origin (without a trailing slash) and run `FDE_PILOT_ATTACHMENTS=1 python main.py`. This uses the site's shared allowance. Only send public or synthetic information to a site you trust.

Run `az bicep build --file infra/azuredeploy.bicep` to regenerate the [foundation template](infra/azuredeploy.json). Run `python infra/package.py infra/new.zip` to rebuild the [web ZIP](infra/fde.zip) after runtime changes. Publish source and regenerated artifacts together. Never upload a checkout, local settings or test files as a deployment package.

</details>

## License

Independent project. Original code is [MIT licensed](LICENSE). [Third-party notices](THIRD-PARTY-NOTICES.md) cover the libraries and diagram artwork.