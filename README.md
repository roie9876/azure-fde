# Azure FDE

[![Python 3.12](https://img.shields.io/badge/Python-3.12-246b9d)](main.py)
[![Infrastructure: Bicep](https://img.shields.io/badge/Infrastructure-Bicep-0078d4)](infra/azuredeploy.bicep)
[![License: MIT](https://img.shields.io/badge/License-MIT-157354)](LICENSE)

**An open-source AI agent for Azure architecture reviews.** Compare design options, check the Microsoft Learn passages behind a recommendation, and take an editable network diagram into your next review.

[![Azure FDE connects 13 design skills and eight research tools with Microsoft Learn, Azure pricing and AWS documentation for comparisons.](docs/social-preview.png)](docs/fde-map.png)

[![Deploy to Azure](https://aka.ms/deploytoazurebutton)](https://portal.azure.com/#create/Microsoft.Template/uri/https%3A%2F%2Fraw.githubusercontent.com%2Froie9876%2Fazure-fde%2Fmain%2Finfra%2Fazuredeploy.json)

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
	Browser[Browser] -->|HTTPS| App["Azure App Service<br/>FDE agent and UI"]
	App <-->|Managed identity| Model["Microsoft Foundry<br/>Azure OpenAI"]
	App --> Learn[Microsoft Learn MCP]
	App --> Tools["FDE MCP<br/>in process"]
	Tools --> Skills[Design skills]
	Tools --> Pricing[Azure pricing pages and Retail Prices API]
	Tools --> Compare[AWS documentation]
```

The [agent](research/agent.py) chooses which tools to use for each question. Skills guide the investigation. They are not evidence.

| Tool connection | What it does |
| --- | --- |
| [FDE MCP](research/fde_public.py) | Six tools list and load skills, search and read official sources, find Azure billing meters and check retail prices. |
| [Microsoft Learn MCP](fde/learn.py) | Two [reader tools](research/reader.py) search and fetch documentation. Only retrieved passages can become verified references. |

MCP stands for Model Context Protocol. The public agent uses public information, including AWS documentation for Azure comparisons and migrations. It does not inspect your subscriptions or private documents. A citation confirms the passage was retrieved, not that the recommendation is correct.

</details>

## Attachments and references

Use the paperclip to attach one public or synthetic PDF, PNG, or JPEG up to **10 MiB**. Name the Azure topic in your question. FDE searches from the typed question and sends the file inline to Azure OpenAI only for the final answer. FDE does not keep the file in chat history; attach it again for a follow-up that needs it. Never upload secrets, private screenshots, or customer data. Larger PDFs may take longer or hit the turn timeout; use only the relevant pages.

Paste up to three public HTTPS Microsoft Learn links directly into a question. FDE reads those articles and can cite their passages. Links to other sites are not supported.

On a self-hosted instance, enable uploads with the App Service setting `FDE_ATTACHMENTS=1`. The model deployment must support both image and PDF inputs. Microsoft Learn links do not need this setting.

## Deploy your own

1. Select **Deploy to Azure** above. Choose a subscription and a dedicated resource group where you can create resources and assign roles.
2. Pick a [supported region](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability) and model. Check your [Global Standard quota](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota) before accepting the defaults.
3. Select **Review + create**, then **Create**. Open **Outputs > appUrl** when deployment finishes. Allow a few minutes for startup and role propagation.

<details>
<summary>Resources, model choices and cleanup</summary>

The [Bicep template](infra/azuredeploy.bicep) creates a Microsoft Foundry account, project and model deployment. A single Linux B1 App Service runs the [Python agent](research/agent.py) and [browser UI](research/solo.html) together. The app's managed identity gets **Cognitive Services OpenAI User** on that account only. No API keys, separate Hosted Agent, database or developer machine are required.

- Choose `gpt-5.4-mini` (default) or `gpt-6.3-astra`. The default allocation is 50 Global Standard capacity units. Your region must support both the selected model and Linux B1 hosting.
- Register `Microsoft.CognitiveServices`, `Microsoft.ManagedIdentity` and `Microsoft.Web` if necessary.
- App Service charges while the plan exists. A turn can make up to 12 metered model calls. Follow-ups, rejected topics and failed attempts can count toward the daily allowance. This is not a spending cap.
- To stop charges, delete the dedicated resource group, including the App Service plan.

</details>

**Use only public or fictional information.** Questions, selected context and edited guides go to the server and model. Conversation history stays in the browser tab. Never enter credentials, personal information or customer data. Verify recommendations before implementing them.

<details>
<summary>Run locally or rebuild the deployment</summary>

Use Python 3.12, Node.js 24 LTS and npm. From the repository root:

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
npm ci --ignore-scripts
python -m unittest discover -s tests
python infra/package.py --check infra/fde.zip
```

The checks do not call a model. To run live, sign in with Azure CLI using an identity that can use your Foundry model. Set `FDE_ACCOUNT` (account subdomain), `FDE_DEPLOYMENT` (exact deployment name) and `FDE_SUBSCRIPTION` in the environment. Run `FDE_RUN_LIVE=1 OTEL_SDK_DISABLED=true python main.py` and open [localhost](http://127.0.0.1:8092/). Local requests are metered separately from the public site's allowance.

The button reads the [compiled ARM template](infra/azuredeploy.json) from `main`. OneDeploy fetches the [application ZIP](infra/fde.zip) from the same repository. For a fork, change both GitHub paths before building. Run `az bicep build --file infra/azuredeploy.bicep` to regenerate the template. Run `python infra/package.py infra/new.zip` and replace `infra/fde.zip` with the checked archive after runtime changes. Publish source and regenerated artifacts together. Do not use GitHub's source archive as the application ZIP.

</details>

## License

Independent project. Original code is [MIT licensed](LICENSE). [Third-party notices](THIRD-PARTY-NOTICES.md) cover the libraries and diagram artwork.