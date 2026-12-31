# Technical guide

For the plain-language overview, start with the [README](../README.md).

- [Architecture](#architecture)
- [Installation in detail](#installation-in-detail)
- [Permissions](#permissions)
- [Shared libraries](#shared-libraries)
- [Search methods](#search-methods)
- [Skills and other vendors](#skills-and-other-vendors)
- [Privacy and network](#privacy-and-network)
- [Settings](#settings)
- [Update an installation](#update-an-installation)
- [Develop locally](#develop-locally)

## Architecture

```mermaid
flowchart LR
    Browser -->|Entra sign-in| Web["Website<br/>App Service"]
    Web -->|documents, catalog, queue| Storage[(Storage account)]
    Worker["Document worker<br/>App Service"] -->|reads queue, writes text| Storage
    Worker -->|read documents, embeddings| Foundry[Microsoft Foundry]
    Worker -->|write index| Search[(Azure AI Search)]
    Web -->|query| Search
    Web -->|chat model| Foundry
    Web -->|public questions and earlier public turns| Agent["Research agent<br/>Foundry Hosted Agent"]
    Agent --> Learn[Microsoft Learn]
    Agent -->|public product terms| Vendors["Other vendors' documentation<br/>and public price lists"]
    Agent -->|chat model| Foundry
```

| Part | Code | Role |
| --- | --- | --- |
| Website | [azure_runtime.py](../fde/azure_runtime.py), [enterprise.py](../fde/enterprise.py), [enterprise.html](../fde/enterprise.html) | Sign-in, permissions, chat and the document catalog |
| Document worker | [azure_library.py](../fde/azure_library.py), [ingestion.py](../fde/ingestion.py) | Extracts text with Azure Content Understanding, creates embeddings and the index |
| Research agent | [hosted/enterprise.py](../hosted/enterprise.py), [research/](../research) | Answers public Azure questions from Microsoft Learn |

**How sources are combined.** With no library selected, the question goes directly to the research agent, so use public wording. Follow-ups in that chat also send up to three earlier questions and answers. With a library only, no public research runs. With a library and Microsoft Learn, the website writes a public technical brief for the agent and then combines both results. The agent has no access to storage or search and never receives your files or the original private question.

**Citations.** The website checks that every citation matches a retrieved passage, and withholds the answer if one repair can't fix it. This checks the reference, not whether the advice is right.

## Installation in detail

The button deploys [azuredeploy.bicep](../infra/azuredeploy.bicep), compiled to [azuredeploy.json](../infra/azuredeploy.json), with the [wizard definition](../infra/createUiDefinition.json). It creates infrastructure only. Until setup has finished once, the site shows an Azure placeholder.

[finish-setup.py](../finish-setup.py) then does what an Azure template can't do from the portal:

1. Creates or updates two single-tenant app registrations and assigns you all three roles. The API requires role assignment.
2. Installs the website and document worker from [packages/](../packages), one build at a time.
3. Sets the Content Understanding model defaults.
4. Uploads the research agent, waits until it is active, and grants its identity access to the chat model and Application Insights.
5. Writes the sign-in settings and opens the site.

You need **Owner** (or Contributor plus User Access Administrator) on the resource group and **Application Administrator** in Microsoft Entra. If two people share the work, the person who runs the setup command becomes the FDE administrator and needs both.

To deploy without the portal:

```sh
az group create -n rg-azure-fde -l swedencentral
az deployment group create -g rg-azure-fde -f infra/azuredeploy.bicep
python3 finish-setup.py rg-azure-fde
```

| Parameter | Default | Notes |
| --- | --- | --- |
| `location` | `swedencentral` | Limited to regions that offer Hosted Agents, Content Understanding and all the models |
| `modelProcessing` | `DataZoneStandard` | `GlobalStandard` can process text in any Azure region |
| `storageNetwork` | `Private` | `Public` removes the virtual network and private endpoints and enables entity graphs |
| `appServiceSize` | `B1` | One plan for both apps |
| `answerModel` | `gpt-6.3-astra` | Used by the website chat and the research agent: `gpt-6.3-astra`, `gpt-6.1-sol`, `gpt-5.4` or `gpt-5.4-mini`. `gpt-5.4-mini` is always deployed for documents and search planning |
| `chatHistoryDays` | `90` | Days to keep each chat after its last answer, up to 3650. `0` turns saved chats off |
| `recordConversations` | `No` | `Yes` also records questions and answers in Application Insights and the Foundry agent traces |
| `answerCapacity` | `300` | Thousands of tokens per minute for the answer model, subject to quota |
| `chatCapacity`, `embeddingCapacity` | `200` | Thousands of tokens per minute, subject to quota |

## Permissions

Services call each other with managed identities. Storage, search and Foundry have key access disabled.

| Identity | Access |
| --- | --- |
| Configuration (`id-fde-config-*`) | Write originals, the catalog and saved chats, send queue messages, manage search indexes |
| Reader (`id-fde-read-*`) | Read extracted text, the catalog and indexes, use the chat model, call the research agent |
| Ingestion (`id-fde-ingest-*`) | Read originals, write extracted text, the catalog and indexes, process the queue, use the models |
| Research agent | Use the chat model and publish telemetry. No access to documents or search |
| You | **Foundry User** on the new Foundry account, needed by the setup command. You can remove it afterwards. |

| App role | Meaning |
| --- | --- |
| `FDE.User` | Ask questions and add personal documents when the administrator allows them |
| `FDE.KnowledgeManager` | Prepare shared libraries |
| `FDE.Admin` | Policies, approvals and all saved chats, only for the nominated administrator |

To hand administration to someone else, assign them `FDE.Admin` and set `FDE_INITIAL_ADMIN_ID` to their Entra object ID on both apps.

## Shared libraries

Personal documents work once the administrator switches on **Allow personal sources**. Shared libraries also need Entra security groups:

1. Set `FDE_GROUP_PLATFORM_ID` and, if you want a second group, `FDE_GROUP_OPERATIONS_ID` to the groups' object IDs, on both apps.
2. Assign those groups to **Azure FDE API** under *Enterprise applications* with the `FDE.User` role. Assigning groups needs an Entra ID P1 licence.
3. A knowledge manager prepares a library and a different person, the administrator, approves it.

SharePoint, OneDrive and GitHub connections exist in [external.py](../fde/external.py) but need extra registrations and approvals, and haven't been verified in a fresh installation.

## Search methods

A short model call picks one method per question. **Source activity > Search method** shows which one ran.

| Method | Best for | Example |
| --- | --- | --- |
| Keyword | An exact code or setting name | *a365LoggingEnabled* |
| Semantic hybrid | One direct fact | *Which IP address ranges must I avoid?* |
| Agentic | Comparisons, several parts or unclear questions | *Compare how MCP tools and Code Interpreter send traffic.* |
| Topic graph | Themes across a whole library | *Give me an overview of the main themes.* |
| Entity graph | How named things connect | *What does Azure Firewall connect to?* |

Agentic is also the fallback. [Graphs](../fde/graphs.py) use the Azure AI Search `2026-11-01-preview` API, are built per published version and never block ordinary search. Topic graphs need at least eight passages. Entity graphs use extra model tokens and are on only with public storage, because the search service must read the storage account. A library with both graphs uses four of the 15 indexes in the Basic tier.

## Design research and recovery

The setup script enables `FDE_DESIGN_V21=1` on the hosted research agent. For eligible text-only designs the model directs one investigation. It can search opened guides locally and recall passages from earlier steps. The agent checks references against delivered evidence, not whether every conclusion follows from it. This path has no independent reviewer.

The agent can retry a stalled scope check once and up to two separate stalled design steps once each. Evidence gathering uses a 120-second idle timeout and final writing uses 300 seconds. Both are bounded by the overall deadline. Large investigations can use more time and tokens; monitor usage before expanding access.

On failure, the website can receive a restricted error code and counts of queries, guides and tools instead of a draft answer. A manual retry starts over. These diagnostics do not change the deployment's conversation recording policy.

## Skills and other vendors

A skill is a short text guide that tells the research agent what to check. It can't run code or add tools. The first step of a question picks the vendors involved and up to three skills.

- **Bundled skills** come from [our own guides](../fde/research_skills.json) and from [official repositories](../fde/vendor_skills.json) of Microsoft, AWS, Google, Oracle and Anthropic, at fixed commits.
- **Changes** stay in a draft until the administrator applies them. The last 30 applied versions can be restored. They are kept in the `FdeSources` table, so there is no extra Azure resource.
- **Import from GitHub** reads one public `SKILL.md` at a fixed commit. Read imported text before you apply it, because it influences answers.
- **Vendor switches** decide which vendors people may ask about. Azure is always on.

[vendors.py](../fde/vendors.py) searches and reads each vendor's own documentation, and a citation is accepted only if its address belongs to that vendor. [vendor_prices.py](../fde/vendor_prices.py) reads public list prices:

| Vendor | Source | Limits |
| --- | --- | --- |
| Azure | Azure Retail Prices API | Pay-as-you-go |
| AWS | AWS price list files | On demand |
| Google Cloud | Its pricing pages, per region | Services in the list in that file. Other pages are read as documentation |
| Oracle Cloud | Oracle price list API | One worldwide price list |
| GitHub Copilot, Claude | Their documentation | |

Discounts, taxes and negotiated prices are never included. In diagrams, services of other vendors have a label with the vendor's name instead of an icon. The draw.io file uses draw.io's own AWS shapes where one exists.

## Privacy and network

- The website, search and Foundry have public HTTPS endpoints protected by Entra ID. With private storage, documents are reachable only through the virtual network.
- **Saved chats** are in the `FdeChats` table of the storage account, which only the website's configuration identity can use through the app's permissions. Azure administrators who give themselves a data role can also read it. The FDE administrator can read every chat, including quotes from libraries they can't open, but can't download the original files there. Each opening adds a `review` row to the same table with the administrator, user, chat and time.
- Deleting a chat removes its rows at once; Table Storage has no recycle bin. A user who loses access to a library no longer sees chats that used it. The administrator still does, until the chat expires. Failed questions and answers that couldn't be saved aren't in the history.
- **Application Insights** is on for both web apps and the research agent. It keeps request results by route, service events, timings, steps and errors without the text, file names or user names. With `recordConversations` set to `Yes` it also records questions and answers in clear text, for anyone who can read the resource, regardless of library permissions and even after a chat is deleted. `FDE_TRACE_ENTERPRISE_TURNS` on the website and on the agent must match.
- `FDE_FILE_SCAN_MODE=pilot` means uploads aren't scanned. Only use trusted files.
- Downloaded answers and exported PDFs are ordinary files outside the app's access control.
- Searches in other vendors' documentation contain only words from a [fixed list of public product terms](../fde/vendor_terms.txt), never the question itself. Turn a vendor off on the **Skills** page to stop its use.
- Automatic research reads up to eight distinct eligible public HTTPS links without your sign-in. Microsoft Learn links work without a language prefix. The website checks each redirect and reports pages it could not read, then continues with the remaining evidence. Never paste private or signed links.
- Paste up to four PNG or JPEG screenshots (8 MiB total) into the question box with Cmd+V or Ctrl+V. Select a preview to remove it. Use public or synthetic images only. The gateway model processes the images, but the public researcher does not receive the image bytes. The originals are not saved in Knowledge or chat history. Descriptions in the answer follow normal history and tracing settings.

## Settings

Set these as environment variables on the App Service apps.

| Setting | Purpose |
| --- | --- |
| `FDE_INTERACTIVE_DEPLOYMENT` | Answer model. Must match the name of a deployed model from the `answerModel` list. The setup command gives the research agent the same model |
| `FDE_ENTERPRISE_RESEARCH` | `1` when the research agent is installed |
| `FDE_CHAT_DAYS` | Days to keep saved chats. Website only. Remove it to turn saved chats off; chats already saved then stay in the table until you set it again or delete them |
| `FDE_ENTITY_GRAPHS` | `1` builds entity graphs. Needs public storage |
| `FDE_GROUP_PLATFORM_ID`, `FDE_GROUP_OPERATIONS_ID` | Groups for shared libraries |

## Update an installation

Click the button again with the **same resource group, region and options**, then run the setup command again. Documents are kept. The site shows [a setup page](../fde/setup_page.py) in between, so nobody can use it until the command has finished. Settings you added by hand are replaced and need to be added again.

## Change the answer model

Follow [Update an installation](#update-an-installation) and pick another model in the wizard. The setup command moves the website and the research agent to it. The previous model stays deployed but costs nothing while unused; you can delete it in Microsoft Foundry.

## Develop locally

Use Python 3.12 and Node.js 24:

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install packaging -r requirements.txt -r enterprise/requirements.txt
npm ci --ignore-scripts
FDE_RUN_LIVE=0 FDE_PILOT_LIVE=0 OTEL_SDK_DISABLED=true python -m fde.preview --port 8137
```

Open [the preview](http://127.0.0.1:8137/), choose **Regular user > Load example libraries**, select **Platform standard** and ask *What is the Azure Backup retention policy?* It uses example data, not Azure or live models.

Before publishing changes:

```sh
python infra/build.py
az bicep build --file infra/azuredeploy.bicep
FDE_RUN_LIVE=0 FDE_PILOT_LIVE=0 OTEL_SDK_DISABLED=true python -m unittest discover -s tests
```

[build.py](../infra/build.py) lists exactly which files go into each package. The version number is in [version.py](../fde/version.py).
