# Azure FDE

**A private website where your team asks questions about Azure, other clouds and your own documents, and gets clear answers that show where they came from.**

Think of it as a careful assistant for people who plan, buy or run things in Azure. You type a question in everyday language. It reads the official documentation, reads the documents you gave it, and writes an answer with numbered sources you can open and check. It can also draw a diagram.

[![Deploy to Azure](https://aka.ms/deploytoazurebutton)](https://portal.azure.com/#create/Microsoft.Template/uri/https%3A%2F%2Fraw.githubusercontent.com%2Froie9876%2Fazure-fde%2Fmain%2Finfra%2Fazuredeploy.json/createUIDefinitionUri/https%3A%2F%2Fraw.githubusercontent.com%2Froie9876%2Fazure-fde%2Fmain%2Finfra%2FcreateUiDefinition.json)

[What can I ask?](#what-can-i-ask) · [Install it](#install-it-in-your-own-azure) · [What gets created](#what-gets-created-in-azure) · [What it costs](#what-it-costs) · [Remove it](#remove-everything) · [Common problems](#common-problems)

![A question about private file access in Azure FDE, with the answer drawn as a diagram](docs/screenshot.png)

*A real answer from a new installation. The name is fictional.*

## What can I ask?

| You want to... | Ask something like |
| --- | --- |
| Understand Azure | *What is the difference between Azure Backup and Azure Site Recovery? Keep it simple.* |
| Find something in your own documents | *How long does our backup standard say we must keep recovery points?* |
| Check a plan against your rules | *Does this design meet our backup standard? List the gaps.* |
| Compare clouds | *Compare Azure Functions and AWS Lambda for an API with sudden peaks. Include price.* |
| Ask about coding assistants | *How is GitHub Copilot Business billed?* |
| See a picture | *Draw how a website can read files from storage without going over the internet.* |

FDE stands for *forward deployed engineer*: someone who sits with a team and helps them get technical decisions right.

## How it works

```mermaid
flowchart LR
    You([You]) -->|ask a question| Site[Azure FDE website]
    Site -->|searches| Docs[(Your documents)]
    Site -->|looks up| Learn[Official vendor documentation]
    Site -->|asks| AI[AI model]
    Site -->|answer with sources| You
```

1. **You sign in** with your Microsoft work account. Only people you choose can get in.
2. **You add documents** if you want to, such as PDFs, Office files or images. Only you can see them, unless your administrator sets up shared libraries.
3. **You ask a question** and choose whether to use your documents, official documentation, or both.
4. **You check the answer.** Every numbered source opens the exact passage it came from. AI can be wrong, so check before you act on it.
5. **You come back to it.** Your chats stay under **History**. You can continue them, delete them, or export an answer or a whole chat to PDF.

It runs in your own Azure subscription. The project's author has no access to it.

### What's new in 1.5.0

For complex designs, the model chooses which official sources to check and when to write the answer. It can search guides it has already opened and retry some interrupted steps without starting over. Detailed investigations can still take several minutes and use more tokens. Check the cited passages before acting on a recommendation.

When research fails, **Source activity** can show the reason and how many queries and guides the agent processed. **Retry** starts a new investigation and can incur additional charges. Administrators can also refresh **All chats** without signing out.

## Install it in your own Azure

There are two steps: a button and one command. You don't need to install anything on your computer. In our tests the button took 5 to 25 minutes and the command about 15, mostly waiting.

**Before you start, you need:**

- An Azure subscription where you are **Owner**.
- Permission to register an app in Microsoft Entra, your company's sign-in system. The **Application Administrator** role is enough. If you don't have it, a colleague who does can run step 2.

### Step 1: Click the button

[![Deploy to Azure](https://aka.ms/deploytoazurebutton)](https://portal.azure.com/#create/Microsoft.Template/uri/https%3A%2F%2Fraw.githubusercontent.com%2Froie9876%2Fazure-fde%2Fmain%2Finfra%2Fazuredeploy.json/createUIDefinitionUri/https%3A%2F%2Fraw.githubusercontent.com%2Froie9876%2Fazure-fde%2Fmain%2Finfra%2FcreateUiDefinition.json)

Azure opens a short wizard:

| Page | What to do |
| --- | --- |
| **Basics** | Pick your subscription. Under *Resource group* choose **Create new** and name it, for example `rg-azure-fde`. Pick the region closest to you. |
| **Options** | Leave everything as it is, unless you have a reason to change it. To pick a different AI model, see [Choose the AI model](#choose-the-ai-model). |
| **Review + create** | Press **Create** and wait until Azure says the deployment is complete. |

### Choose the AI model

The wizard's *AI model for answers* list has four options. The first two price columns are per million tokens in Sweden Central; a token is roughly three quarters of a word. The last column is what one large network design cost in our single test.

| Model | Good for | Text read | Text written | One large design |
| --- | --- | --- | --- | --- |
| **`gpt-6.3-astra`** (default) | Best quality, including architecture and design | $9.60 | $48 | About $5.60 |
| **`gpt-6.1-sol`** | Design questions at about a quarter of the price | $2.40 | $12 | About $0.60 |
| **`gpt-5.4`** | Design questions at about a third of the price, earlier generation | $2.75 | $16.50 | About $1.10 |
| **`gpt-5.4-mini`** | Short questions only. **Not recommended for design** | $0.83 | $4.95 | About $0.25, but incomplete |

To change it later, see [Change the answer model](docs/technical-guide.md#change-the-answer-model).

### See questions and answers

Each person's chats are saved in the app for 90 days after the last answer. As the administrator, open **All chats** to read everyone's questions and answers as they saw them, including sources and diagrams.

**This includes quotes from private documents.** People see a notice before they ask, and each time you open someone's chat it is logged. When a user deletes a chat, it is gone for you too. Check your organization's privacy rules before you invite people.

To keep chats for a different time, or not at all, see [Settings](docs/technical-guide.md#settings). The wizard can also record a second copy in **Application Insights** and the agent traces in Microsoft Foundry. It is off by default, because deleting a chat doesn't remove that copy.

### Step 2: Install the app and switch on sign-in

Azure's button can't create sign-in registrations, so one command does that and installs the app.

1. Open [Azure Cloud Shell](https://shell.azure.com/bash) and sign in with the same account. It is a command window inside your browser. If it asks about storage, choose **No storage account required**.
2. Paste this line and press Enter:

   ```sh
   curl -fsSL https://raw.githubusercontent.com/roie9876/azure-fde/main/finish-setup.py -o finish-setup.py && python3 finish-setup.py
   ```

3. Leave the window open while it works. Dots mean it is still busy. When it prints **Azure FDE is ready**, open the address it shows. You are the first administrator.

The command finds your installation by itself. It is safe to run again if anything stops halfway.

### Try it

1. Press **New chat** and ask *How can a website in Azure App Service read files from Blob Storage without using the public internet? Draw the path.*
2. Scroll down to **Sources**, open one and compare it with the answer. Very simple questions can get a quick answer without sources.
3. Open **Knowledge** and switch on **Allow personal sources**. This is needed once, and lets people add their own documents.
4. In **Knowledge**, choose **Add source** and pick a document of your own, such as a PDF. Follow the steps, wait until it says it is ready, and ask something the document answers.

### Other clouds and skills

Besides Azure, people can ask about AWS, Google Cloud, Oracle Cloud, GitHub Copilot and Claude, alone or in a comparison. Each statement is backed by that vendor's own documentation, and cloud prices come from the vendor's public price list or pricing page.

Open **Skills** to see the short guides the researcher follows, such as what to check for a database or a network. Everyone can read them. The administrator can edit, add, import from GitHub, turn off or remove them, then press **Apply** to make the changes live, and go back to an earlier version. The same page has a switch for each vendor.

### Invite other people

In the Azure portal, open **Microsoft Entra ID > Enterprise applications**, find **Azure FDE API**, and choose **Users and groups > Add user/group**. Give people the role that fits:

| Role | Can do |
| --- | --- |
| **Workspace user** | Ask questions and add documents for themselves |
| **Knowledge manager** | Also prepare shared document libraries, after [groups are set up](docs/technical-guide.md#shared-libraries) |
| **FDE administrator** | Change the settings and read [everyone's chats](#see-questions-and-answers). Only the person who ran step 2 can use this role. |

## What gets created in Azure

Everything goes into the one resource group you picked in the wizard.

| Azure resource | What it is for |
| --- | --- |
| **App Service plan** and two **web apps** | Run the website, and a background worker that reads new documents |
| **Microsoft Foundry** account and project | Hosts the AI: the model you chose for answers (`gpt-6.3-astra` by default), a small model for reading documents and planning searches (`gpt-5.4-mini`), a model that helps search (`text-embedding-3-large`), document reading and the Azure research agent |
| **Azure AI Search** (Basic) | Finds the right passages in your documents |
| **Storage account** | Keeps your documents, their extracted text, saved chats and the list of who may read them |
| **Private network**: virtual network, 3 private endpoints, 3 DNS zones | Keeps the storage account off the public internet. Only with the *Private* option, which is the default. |
| **Key Vault** | A locked store for connection secrets. Empty after installation. |
| **3 managed identities** | Let the parts talk to each other without passwords, each with only the access it needs |
| **Application Insights** and **Log Analytics** | Health records from both web apps and the research agent: timings, steps and errors. [Questions and answers](#see-questions-and-answers) only if you turn that on |

Step 2 also adds two app registrations in Microsoft Entra, *Azure FDE* and *Azure FDE API*, for sign-in.

## What it costs

You pay Microsoft for the Azure resources. Azure FDE itself is free.

| Item | Rough price in USD |
| --- | --- |
| Azure AI Search, Basic | 74 a month |
| App Service, B1 | 13 a month |
| Private network | 24 a month |
| **Fixed total** | **About 111 a month**, or 87 with public storage |
| Asking questions and reading documents | Extra, depends on use and on the [model you choose](#choose-the-ai-model) |

These are list prices for Sweden Central on 28 December 2026, without taxes or discounts. **The fixed part is charged even when nobody uses the site.** Set a [budget alert](https://learn.microsoft.com/azure/cost-management-billing/costs/tutorial-acm-create-budgets) if you plan to keep it.

## Remove everything

1. In the Azure portal, open the resource group you created and choose **Delete resource group**. This permanently deletes the website and every document in it.
2. In **Microsoft Entra ID > App registrations > All applications**, delete *Azure FDE* and *Azure FDE API*.

Azure keeps a deleted Key Vault and Foundry account recoverable for a while. That doesn't cost anything, but [purge the Foundry account](https://learn.microsoft.com/azure/ai-services/recover-purge-resources) if you want to reinstall into a resource group with the same name.

## Before you use it for real work

Azure FDE is a **pilot**, not a finished product.

- **Use trusted test documents.** Uploaded files are not scanned for viruses. Don't upload confidential or customer data.
- **Check important answers.** A source shows where a statement came from. It doesn't prove the advice is right for you.
- **The website address is public**, but nobody gets in without signing in and being given a role.
- It answers and advises. It doesn't read or change your other Azure resources.

## Common problems

| What you see | What to do |
| --- | --- |
| The wizard says **quota** or **not enough capacity** | Go back, pick another region or website size, or lower the *Answer speed limit* and *AI speed limit*. New subscriptions often start with small limits. |
| The website shows an Azure placeholder, or says **One step left** | Step 2 hasn't been run yet, or hasn't finished. |
| Step 2 says your account may not create app registrations | Ask someone with the **Application Administrator** role to run the same command. They also need Owner on the resource group. |
| Step 2 says your organisation blocks public storage | Run the button again with the same resource group and region, and choose **Private**. |
| The site is slow or shows an error right after installing | Wait a few minutes and reload. The first start is slow on the small size. |
| **Connection interrupted... Reconnecting** while a question runs | Leave the page open. The question is still running and the answer appears when the connection returns. |
| **This question stopped before its answer was ready** | The website restarted, for example after a settings change. Your question is still in the box, so send it again. |
| New documents stay in processing for a long time | In the Azure portal, open the web app starting with `fde-ingest`, then **Settings > Configuration**, and check that **Always On** is on. Some companies switch it off automatically to save money. |
| Anything else | [Open an issue](https://github.com/roie9876/azure-fde/issues). Don't include company information. |

## For technical readers

The [technical guide](docs/technical-guide.md) covers the architecture, permissions, search methods, settings, updates and local development. The installer is [plain Bicep](infra/azuredeploy.bicep), and [the setup command](finish-setup.py) is one readable Python file.

Independent project, not a Microsoft product. Original code is [MIT licensed](LICENSE). See also the [third-party notices](THIRD-PARTY-NOTICES.md).
