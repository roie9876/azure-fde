import base64
import os
import re
from typing import TypeVar
from uuid import uuid4

from agent_framework import Agent, AgentFrameworkException
from agent_framework.openai import OpenAIChatClient
from azure.core.exceptions import ClientAuthenticationError
from azure.identity.aio import AzureCliCredential, ManagedIdentityCredential, get_bearer_token_provider
from dotenv import load_dotenv
from openai import AsyncOpenAI, OpenAIError
from pydantic import BaseModel, ValidationError

from .runtime import FOUNDRY_SCOPE, ROOT


Result = TypeVar("Result", bound=BaseModel)


class ModelUnavailable(Exception):
    pass


class ReportUnavailable(ModelUnavailable):
    def __init__(self, code):
        super().__init__('Report generation failed.')
        self.report_code = code


class ModelAccessDenied(ModelUnavailable):
    def __init__(self, status):
        self.status = status
        self.correlation_id = uuid4().hex
        super().__init__(f"Azure model access denied ({status}). Contact the operator with reference {self.correlation_id}.")


class AzureModel:
    def __init__(self, *, deployment=None):
        if os.getenv("FDE_MANAGED_IDENTITY") != "1":
            load_dotenv(ROOT / ".env")
        account = os.getenv("FDE_ACCOUNT", "")
        self.name = deployment or os.getenv("FDE_DEPLOYMENT", "")
        if not re.fullmatch(r"[a-zA-Z0-9-]{2,64}", account) or not self.name:
            raise ValueError("Set FDE_ACCOUNT and FDE_DEPLOYMENT for the Azure OpenAI resource.")
        if os.getenv("FDE_MANAGED_IDENTITY") == "1":
            identity = os.getenv("FDE_IDENTITY_CLIENT_ID")
            self.credential = ManagedIdentityCredential(client_id=identity) if identity else ManagedIdentityCredential()
        else:
            self.credential = AzureCliCredential(subscription=os.environ["FDE_SUBSCRIPTION"])
        provider = get_bearer_token_provider(self.credential, FOUNDRY_SCOPE)
        self.client = AsyncOpenAI(
            base_url=f"https://{account}.openai.azure.com/openai/v1/", api_key=provider,
            timeout=45, max_retries=0,
        )
        self.chat = OpenAIChatClient(model=self.name, async_client=self.client)

    async def generate(self, instructions: str, context: str, schema: type[Result]) -> tuple[Result, int]:
        return await self._generate(self.chat, instructions, context, schema)

    @staticmethod
    def user_input(question, images):
        content = [{'type': 'input_text', 'text': question}]
        for number, (media_type, data) in enumerate(images, 1):
            if media_type not in ('image/png', 'image/jpeg'):
                raise ValueError('Expected a PNG or JPEG image.')
            encoded = base64.b64encode(data).decode('ascii')
            content.extend([{'type': 'input_text', 'text': f'Image {number}'},
                            {'type': 'input_image', 'detail': 'high', 'image_url': f'data:{media_type};base64,{encoded}'}])
        return [{'role': 'user', 'content': content}]

    async def compose(self, instructions, context, images):
        try:
            response = await self.client.responses.create(model=self.name, instructions=instructions, store=False,
                input=self.user_input(context, images), max_output_tokens=16384, timeout=240)
        except OpenAIError as error:
            status = getattr(error, 'status_code', None)
            if status not in (408, 500, 502, 503, 504, None):
                raise
            raise ReportUnavailable(f'model_http_{status}' if status else 'model_transport') from None
        if response.status != 'completed' or not response.output_text:
            raise ReportUnavailable('model_incomplete' if response.status != 'completed' else 'model_empty')
        return response.output_text

    async def vision(self, instructions, question, images, schema):
        response = await self.client.responses.parse(model=self.name, instructions=instructions, store=False,
            input=self.user_input(question, images), text_format=schema, max_output_tokens=6000, timeout=150)
        if response.status != 'completed' or not isinstance(response.output_parsed, schema):
            raise ModelUnavailable('Incomplete image analysis.')
        return response.output_parsed

    async def review(self, deployment: str, instructions: str, context: str, schema: type[Result]) -> tuple[Result, int]:
        client = OpenAIChatClient(model=deployment, async_client=self.client)
        return await self._generate(client, instructions, context, schema)

    async def _generate(self, client, instructions: str, context: str, schema: type[Result]) -> tuple[Result, int]:
        try:
            agent = Agent(client=client, name=f"FDE-{schema.__name__}", instructions=instructions)
            response = await agent.run(context, options={"response_format": schema, "store": False,
                                                         "reasoning": {"effort": "low"}, "max_tokens": 2400})
            result = response.value
        except (AgentFrameworkException, ClientAuthenticationError, OpenAIError, ValidationError) as error:
            cause = error.__cause__ if isinstance(error, AgentFrameworkException) and error.__cause__ else error
            status = getattr(cause, "status_code", None)
            if status in (401, 403) or isinstance(cause, ClientAuthenticationError):
                raise ModelAccessDenied(status or 401) from None
            if status == 429:
                raise ModelUnavailable("Azure model capacity reached. Retry later.") from None
            raise ModelUnavailable(f"Azure inference failed ({status or 'connection'}). Check model access and deployment.") from None
        if response.finish_reason not in (None, "stop") or not isinstance(result, schema):
            raise ModelUnavailable("Incomplete response. Try a narrower question.")
        usage = response.usage_details or {}
        return result, usage.get("total_token_count", 0)

    async def close(self) -> None:
        await self.client.close()
        await self.credential.close()