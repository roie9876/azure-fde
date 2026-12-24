"""Public tools for the workspace Copilot profile and isolated SDK sessions."""

import asyncio
import inspect
import json
import os
import secrets
from collections import OrderedDict
from contextlib import nullcontext
from functools import wraps
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import yaml
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from fde import learn, policy, references
from fde.runtime import SourceError, public_question
from research import app_service, editor_design, editor_memory


LOOKUPS = frozenset({"consult_learn", "read_official", "search_official", "retail_price", "find_meters"})
EDITOR_TOOLS = LOOKUPS | {"list_skills", "load_skill", "plan_design", "review_design"}
MEMORY_TOOLS = frozenset({"read_engagement", "save_engagement", "forget_engagement"})
EDITOR_BYTES = editor_design.EDITOR_BYTES
SOLO_PROFILE = Path(__file__).resolve().parents[1] / ".github/agents/azure-fde.agent.md"


def solo_instructions(*, shared_only=False):
    start, header, body = SOLO_PROFILE.read_text(encoding="utf-8").split("---\n", 2)
    spec = yaml.safe_load(header)
    shared, marker, workflow = body.partition("## Editor workflow")
    valid_role = spec["name"] == "Azure FDE" and spec["target"] == "github-copilot"
    if start or not marker or not shared.strip() or not valid_role or set(spec["tools"]) != {"fde-public/*", "todo"}:
        raise ValueError("The Solo hosts must agree on the public tool contract.")
    if shared_only:
        return shared.strip()
    return shared.strip() + "\n\n" + workflow.partition("### Optional engagement memory")[0].strip()


def inline_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def inline_pages(result, summary=None, *, overview=False):
    def fits(page):
        payload = dict(page, next_source="more-" + "0" * 24)
        if summary:
            payload["research"] = summary
        return len(inline_text(payload).encode()) <= EDITOR_BYTES

    if fits(result):
        return [result]
    pages = []
    current = {}
    if overview and len(result) > 1:
        for key, document in result.items():
            passages = list(document["passages"].items())
            if not passages:
                continue
            count = 2 if passages[0][1].startswith("|") else 1
            if count == 1 and len(passages) >= 3 and passages[1][1].startswith("|") and passages[2][1].startswith("|"):
                count = 3
            block = dict(document, passages=dict(passages[:count]))
            if len(block["passages"]) == count and fits({**current, key: block}):
                current[key] = block
        if len(current) < 2:
            current = {}
    first = current
    for key, document in result.items():
        metadata = {field: value for field, value in document.items() if field != "passages"}
        for ref, text in document["passages"].items():
            if key in first and ref in first[key]["passages"]:
                continue
            passages = current.get(key, {}).get("passages", {})
            combined = {**current, key: dict(metadata, passages={**passages, ref: text})}
            if fits(combined):
                current = combined
                continue
            if current:
                pages.append(current)
            current = {key: dict(metadata, passages={ref: text})}
            if fits(current):
                continue
            current = {}
            part = 1
            while text:
                size = len(text)
                while size and not fits({key: dict(metadata, passages={ref: text[:size]}, part=part)}):
                    size //= 2
                if not size:
                    return [{"notice": "Source metadata too large. Try a narrower lookup."}]
                pages.append({key: dict(metadata, passages={ref: text[:size]}, part=part)})
                text = text[size:]
                part += 1
    if current:
        pages.append(current)
    return pages or [{"notice": "No passages. Try a narrower lookup."}]


def permitted():
    return (references.research_allowed() and os.getenv("FDE_MANAGED_IDENTITY", "0") == "0"
            and os.getenv("FDE_AUTH_MODE", "local") == "local" and not os.getenv("CONTAINER_APP_NAME")
            and not os.getenv('WEBSITE_HOSTNAME'))


def hosted_worker():
    return (os.getenv('FDE_AUTH_MODE') == 'foundry-pilot' and os.getenv('FDE_MANAGED_IDENTITY') == '1'
            and os.getenv('FDE_PILOT_LIVE') == '1' and os.getenv('FDE_SCOPES') == 'chat'
            and (os.getenv('FOUNDRY_AGENT_NAME') == 'fde-background-pilot' or (
                os.getenv('FOUNDRY_AGENT_NAME') == 'fde-enterprise-research' and os.getenv('FDE_ENABLE_KNOWLEDGE') == '0'
                and os.getenv('FDE_TRACE_PUBLIC_TURNS') == '0' and os.getenv('FDE_PILOT_ATTACHMENTS') == '0'
                and os.getenv('FDE_TRACE_METADATA') == '1'
                and os.getenv('OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT') == 'false')) and bool(os.getenv('FOUNDRY_AGENT_ID'))
            and not os.getenv('WEBSITE_HOSTNAME') and not os.getenv('CONTAINER_APP_NAME'))


def browser_permitted():
    return permitted() or (references.research_allowed() and (app_service.active() or hosted_worker()))


def editor_book(focus):
    return references.EvidenceBook({"question": focus}, lambda message: None, max_tools=1, max_pages=5)


def lookup_receipt(book, result, searches, operations):
    """Report approved search terms and source handles, never raw arguments or passage text."""
    sources = {}
    links = {}
    selected = []
    rereadable = []
    for key, document in result.items():
        if key not in book.pages:
            continue
        source = book.pages[key]
        url = source["url"]
        sources[key] = url.removeprefix(learn.BASE) if key.startswith("MS") else source["kind"]
        links[key] = urlsplit(url)._replace(query="", fragment="").geturl()
        selected.extend(document["passages"])
        if url in book._articles:
            rereadable.append(key)
    return dict(queries=[query for query in searches if query in book.state.get("queries", ())],
                fetches=operations["microsoft_docs_fetch"] + operations["markdown_fetch"],
                sources=sources, links=links, selected=selected, rereadable=rereadable)


def public_server(tools, *, editor=False, skills=True, loaded=None, engagement_store=None, approve_review=None,
                  pricing_question=None, observe_lookup=None, skill_provider=None):
    server = FastMCP("fde-public", log_level="ERROR")
    local = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    external = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
    articles = OrderedDict()
    continuations = OrderedDict()
    access = permitted if editor else browser_permitted

    def catalog():
        if not access() or not skills or os.getenv("FDE_SKILLS", "1") != "1":
            return {}
        return (skill_provider or policy.skill_catalog)()

    if editor:
        memory = None
        if engagement_store is not None:
            memory = editor_memory.EngagementMemory(engagement_store, permitted)
            change = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
            server.add_tool(memory.read_engagement, annotations=local, structured_output=False)
            server.add_tool(memory.save_engagement, annotations=change, structured_output=False)
            server.add_tool(memory.forget_engagement, annotations=change, structured_output=False)
        plans = editor_design.EditorPlans(permitted, catalog, memory, approve_review=approve_review,
                          pricing_question=pricing_question)
        description = inspect.getdoc(plans.plan_design)
        if guides := catalog():
            description += "\nAvailable specialty names: " + ", ".join(guides) + "."
        server.add_tool(plans.plan_design, description=description, annotations=local, structured_output=False)
        server.add_tool(plans.review_design, annotations=external, structured_output=True)

    @server.tool(annotations=local, structured_output=False)
    def list_skills():
        """Discover reviewed Azure guides by name and purpose. Guides are not evidence."""
        return {name: spec["description"] for name, spec in catalog().items()}

    @server.tool(annotations=local, structured_output=False)
    def load_skill(name: str):
        """Load one exact name from list_skills. This grants no tools, files or permissions."""
        spec = catalog().get(name)
        if not spec:
            return {"notice": "No approved guide with that name."}
        if loaded:
            loaded(f"{name}@{spec['version']}")
        return {"name": name, "instructions": spec["instructions"]}

    def bind(entry):
        @wraps(entry.func)
        async def call(**arguments):
            if not access():
                return {"notice": "Public research is disabled."}
            try:
                for value in arguments.values():
                    if not isinstance(value, str) or len(value) > 200:
                        return {"notice": "Use short public product terms."}
                    public_question(value)
            except SourceError:
                return {"notice": "Remove identifiers, URLs and credentials."}
            if not editor:
                return await entry.func(**arguments)

            plan = arguments.pop("plan", "")
            ticket = arguments.pop("ticket", "")
            design = plans.get(plan) if plan else None
            board = plans.for_ticket(ticket) if ticket else None
            if (plan and ticket) or (plan and not design) or (ticket and not board):
                return editor_design.UNAVAILABLE
            scope = plan or ticket
            book = design.book if design else editor_book(" ".join(arguments.values()).strip())
            book.mcp = entry.func.__self__.mcp
            if entry.name == "read_official" and arguments["source"].startswith("more-"):
                saved = continuations.get(arguments["source"])
                if not saved or saved[0] <= monotonic() or (saved[1] and not book.can_consult()) or saved[3] != scope:
                    return {"notice": "Page expired or unavailable. Repeat the public search."}
                if design:
                    design.note_delivery(json.loads(saved[2]))
                return saved[2]
            if not design and entry.name == "consult_learn" and (handle := arguments.get("article")):
                if ticket or handle not in articles:
                    return {"notice": "Use a current section_lookup handle or repeat the search."}
                page, text = articles[handle]
                book.pages["MS1"] = dict(page, passages={})
                book.keep_article(page["url"], text)
                arguments["article"] = "MS1"
            summary = None
            if design:
                searches = []
                with learn.observe_operations(searches=searches) if observe_lookup else nullcontext() as operations:
                    result, summary = await design.lookup(entry.name, arguments)
            elif board:
                book = board.specialist(ticket, entry.name, arguments, book.mcp)
                if book is None:
                    return {"notice": "Specialist lookup limit reached. Report any gaps."}
                result = await book.resolve(entry.name, arguments)
            else:
                result = await getattr(book, entry.name)(**arguments)
            if not permitted() or (plan and plans.get(plan) is not design) or (ticket and plans.for_ticket(ticket) is not board):
                return {"notice": "Public research is disabled."}
            if design and observe_lookup:
                observe_lookup(lookup_receipt(book, result, searches, operations))
            result = {key: dict(value) if key in book.pages else value for key, value in result.items()}
            for key, output in result.items():
                if key not in book.pages:
                    continue
                page = book.pages[key]
                output["url"] = page["url"]
                output.pop("section_lookup", None)
                if not ticket and (text := book._articles.get(page["url"])):
                    if design:
                        output["section_lookup"] = key
                        continue
                    handle = secrets.token_hex(12)
                    articles[handle] = ({field: page[field] for field in ("url", "title", "kind", "date")}, text)
                    output["section_lookup"] = handle
                    if len(articles) > 16:
                        articles.popitem(last=False)
            overview = bool(design and design.solo and entry.name in {"consult_learn", "search_official"}
                            and all(isinstance(page, dict) and page.get("kind") == "Microsoft Learn" for page in result.values()))
            pages = inline_pages(result, summary, overview=overview)
            if design:
                design.note_delivery(pages[0])
                if summary:
                    pages[0] = dict(pages[0], research=summary)
            expires = monotonic() + editor_design.LIFETIME
            while len(pages) > 1:
                handle = "more-" + secrets.token_hex(12)
                continuations[handle] = (expires, entry.name == "consult_learn", inline_text(pages.pop()), scope)
                pages[-1]["next_source"] = handle
                if len(continuations) > 64:
                    continuations.popitem(last=False)
            return inline_text(pages[0])

        if editor:
            signature = inspect.signature(entry.func)
            scope_args = [inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, default="", annotation=str)
                          for name in ("plan", "ticket")]
            call.__signature__ = signature.replace(parameters=[*signature.parameters.values(), *scope_args])
        return call

    for entry in tools:
        if entry.name not in LOOKUPS:
            raise ValueError("Unapproved public research tool")
        description = entry.description
        if editor and entry.name == "consult_learn":
            description = description.replace("its MS ID", "its section_lookup handle")
        if editor:
            description += (" Lead: pass plan on every design call. Repeat a specialist's exact public lookup to reuse its sources. "
                            "Specialist: if assigned a ticket, pass ticket instead of plan. For more inline evidence call "
                            "read_official(source=next_source) with the same plan or ticket.")
        server.add_tool(bind(entry), name=entry.name, description=description, annotations=external, structured_output=False)
    return server


async def main():
    if not permitted():
        raise SystemExit("Local public research is disabled.")
    book = editor_book("")
    await book.discover()
    store = editor_memory.EngagementStore() if os.getenv("FDE_EDITOR_MEMORY") == "1" else None
    await public_server(book.tools(), editor=True, engagement_store=store).run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())