"""
Customer Support AI Agent
=========================
Amazon Bedrock AgentCore + Strands SDK customer support agent integrating:
  - AgentCore Gateway (MCP) for order tracking and refund processing
  - Bedrock Knowledge Base (RAG) for product catalog and support policies
  - AgentCore Memory for cross-session customer context and preferences
  - AgentCore Code Interpreter for exact loyalty discount calculations
  - AgentCore Browser Tool for live web page retrieval

Run locally (after filling in config values):
  uv run main.py '{"prompt": "Hello", "customer_id": "CUST-123", "session_id": "s1"}'

Deploy to AgentCore:
  uv run agentcore deploy

Invoke deployed agent:
  uv run agentcore invoke '{"prompt": "Hello", "customer_id": "CUST-123", "session_id": "s1"}'
"""

# ── Imports ───────────────────────────────────────────────────────────────────
# These imports are provided. Do not remove them.
from strands import Agent, tool
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from bedrock_agentcore.memory import MemoryClient
from strands.models import BedrockModel
from strands.tools.mcp.mcp_client import MCPClient
from mcp.client.streamable_http import streamable_http_client
import argparse, json
import os, asyncio, boto3
from strands.hooks import (
    HookProvider, AfterInvocationEvent, HookRegistry, MessageAddedEvent,
)
import logging
import uuid
from typing import Dict, Optional
from bedrock_agentcore.tools.code_interpreter_client import code_session
from strands_tools.browser import AgentCoreBrowser


logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger("CSAI_Agent")

# ── App Initialisation ────────────────────────────────────────────────────────
app = BedrockAgentCoreApp()

# Suppress interactive tool-consent prompts (required in headless deployments).
os.environ["BYPASS_TOOL_CONSENT"] = "true"
if os.name != "nt":
    import shutil
    for _node_candidate in (shutil.which("node"), "/usr/local/bin/node", "/usr/bin/node"):
        if _node_candidate and os.path.exists(_node_candidate):
            os.environ.setdefault("PLAYWRIGHT_NODEJS_PATH", _node_candidate)
            break


# ── Configuration ─────────────────────────────────────────────────────────────
GATEWAY_URL = "https://customersupportgateway-nwjwep04xb.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp"
KB_ID       = "XSTEET3YUB"
REGION      = "us-east-1"
MEMORY_ID   = "CustomerSupportMemory-56RYKX9wiV"


# ── Model and Clients ─────────────────────────────────────────────────────────
model_id = "global.amazon.nova-2-lite-v1:0"

model = BedrockModel(model_id=model_id)
memory_client = MemoryClient(region_name=REGION)
_bedrock_runtime = boto3.client("bedrock-agent-runtime", region_name=REGION)


# ── Namespace Helper ──────────────────────────────────────────────────────────
def get_namespaces(mem_client: MemoryClient, memory_id: str) -> Dict[str, str]:
    """Return a dict mapping strategy type -> namespace template string."""
    strategies = mem_client.get_memory_strategies(memory_id)
    namespaces: Dict[str, str] = {}
    for strategy in strategies:
        templates = strategy.get("namespaceTemplates") or strategy.get("namespaces") or []
        strategy_type = strategy.get("type") or strategy.get("memoryStrategyType")
        if strategy_type and templates:
            namespaces[strategy_type] = templates[0]
    return namespaces


# ── Memory Hook ───────────────────────────────────────────────────────────────
class MemoryHook(HookProvider):
    """Long-term memory hook for the customer support agent."""

    CONTEXT_PREFIX = "Customer Context:\n"

    def __init__(
        self,
        actor_id: str,
        session_id: str,
        memory_client: MemoryClient,
        memory_id: str,
    ):
        self.actor_id = actor_id
        self.session_id = session_id
        self.memory_client = memory_client
        self.memory_id = memory_id
        self.namespaces = get_namespaces(memory_client, memory_id)
        self._last_raw_user_query: str = ""

    @staticmethod
    def _extract_plain_text(message: dict) -> Optional[str]:
        """Extract plain text from a message, returning None for tool results."""
        if not isinstance(message, dict):
            return None
        content = message.get("content", [])
        if isinstance(content, str):
            return content.strip() or None
        if not isinstance(content, list):
            return None

        # Skip tool-result messages so we only operate on human/assistant text turns.
        if any(isinstance(block, dict) and "toolResult" in block for block in content):
            return None

        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])

        joined = "\n".join(p for p in parts if p).strip()
        return joined or None

    def retrieve_customer_context(self, event: MessageAddedEvent) -> None:
        """Retrieve relevant memories and prepend them to the user message."""
        messages = getattr(event.agent, "messages", [])
        last_message = messages[-1] if messages else getattr(event, "message", None)
        if not isinstance(last_message, dict) or last_message.get("role") != "user":
            return

        user_query = self._extract_plain_text(last_message)
        if not user_query:
            return

        # Avoid double-injecting if context was already prepended.
        if user_query.startswith(self.CONTEXT_PREFIX):
            return

        self._last_raw_user_query = user_query
        retrieved_entries = []

        for strategy_type, template in self.namespaces.items():
            namespace = template.format(actorId=self.actor_id)
            try:
                memories = self.memory_client.retrieve_memories(
                    memory_id=self.memory_id,
                    namespace=namespace,
                    query=user_query,
                    top_k=5,
                )
                for memory in memories or []:
                    if isinstance(memory, dict):
                        text = (
                            memory.get("content", {}).get("text")
                            if isinstance(memory.get("content"), dict)
                            else memory.get("text", "")
                        )
                    else:
                        text = str(memory)

                    if text and text.strip():
                        retrieved_entries.append(f"[{strategy_type}] {text.strip()}")
            except Exception as exc:
                logger.warning(
                    "Failed to retrieve memories for strategy %s: %s",
                    strategy_type,
                    exc,
                )

        if retrieved_entries:
            context_text = "\n".join(retrieved_entries)
            enriched_text = f"{self.CONTEXT_PREFIX}{context_text}\n\n{user_query}"
            last_message["content"] = [{"text": enriched_text}]

    def save_support_interaction(self, event: AfterInvocationEvent) -> None:
        """Save the completed turn to memory after the agent responds."""
        messages = getattr(event.agent, "messages", [])
        if not messages:
            return

        customer_query = ""
        agent_response = ""

        for message in reversed(messages):
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            text = self._extract_plain_text(message)
            if not text:
                continue

            if not agent_response and role == "assistant":
                agent_response = text
            elif not customer_query and role == "user":
                customer_query = text

            if customer_query and agent_response:
                break

        if not customer_query or not agent_response:
            return

        # Strip prepended memory context so only the customer's actual message is persisted.
        if customer_query.startswith(self.CONTEXT_PREFIX):
            if self._last_raw_user_query and customer_query.endswith(self._last_raw_user_query):
                customer_query = self._last_raw_user_query
            elif "\n\n" in customer_query:
                customer_query = customer_query.split("\n\n", 1)[1].strip()

        try:
            self.memory_client.create_event(
                memory_id=self.memory_id,
                actor_id=self.actor_id,
                session_id=self.session_id,
                messages=[
                    (customer_query, "USER"),
                    (agent_response, "ASSISTANT"),
                ],
            )
        except Exception as exc:
            logger.warning("Failed to save interaction to memory: %s", exc)

    def register_hooks(self, registry: HookRegistry) -> None:  # type: ignore
        """Register both memory callbacks."""
        registry.add_callback(MessageAddedEvent, self.retrieve_customer_context)
        registry.add_callback(AfterInvocationEvent, self.save_support_interaction)


# ── Knowledge Base Tool ───────────────────────────────────────────────────────
@tool
def search_knowledge_base(query: str) -> str:
    """
    Search the Amazon product catalog and support knowledge base.
    Use this for product specifications, return policies, warranty
    information, loyalty program details, and order status definitions.

    Args:
        query: The question or topic to search for

    Returns:
        Relevant information retrieved from the knowledge base
    """
    if not KB_ID or KB_ID.startswith("<"):
        return "Knowledge base not configured."

    try:
        resp = _bedrock_runtime.retrieve(
            knowledgeBaseId=KB_ID,
            retrievalQuery={"text": query},
        )
        results = resp.get("retrievalResults", [])
        if not results:
            return "No relevant information found in the knowledge base."

        chunks = [
            item["content"]["text"].strip()
            for item in results
            if isinstance(item.get("content"), dict) and item["content"].get("text")
        ]
        if not chunks:
            return "No relevant information found in the knowledge base."

        return "\n---\n".join(chunks)
    except Exception as exc:
        logger.warning("Knowledge base retrieval failed: %s", exc)
        return f"Knowledge base search error: {exc}"


# ── Loyalty Discount Tool (Code Interpreter) ──────────────────────────────────
@tool
def calculate_loyalty_discount(
    loyalty_points: int,
    tier: str,
    order_total: float,
    product_category: str = "standard",
) -> str:
    """
    Calculate the loyalty discount for a customer order using the
    AgentCore Code Interpreter. Runs exact arithmetic in a secure sandbox.

    Args:
        loyalty_points:   Customer's current points balance
        tier:             Customer tier — Silver, Gold, or Platinum
        order_total:      Order total in USD
        product_category: standard, device, or fresh

    Returns:
        Full discount breakdown and final price
    """
    code = f"""
import json

loyalty_points = {int(loyalty_points)}
tier = {str(tier)!r}
order_total = {float(order_total)}
product_category = {str(product_category)!r}

earn_rates = {{"standard": 1, "device": 2, "fresh": 5}}
tier_rates = {{"Silver": 0.00, "Gold": 0.10, "Platinum": 0.15}}

tier_key = next((k for k in tier_rates if k.lower() == tier.strip().lower()), "Silver")
cat_key = product_category.strip().lower() if product_category else "standard"

tier_rate = tier_rates.get(tier_key, 0.00)
earn_rate = earn_rates.get(cat_key, earn_rates["standard"])

# 100 points = $1, redeemed in blocks of 500, capped at 50% of order total.
max_points_by_cap = (int(order_total * 0.50 * 100) // 500) * 500
redeemable_blocks = (max(loyalty_points, 0) // 500) * 500
points_redeemed = min(redeemable_blocks, max_points_by_cap)

points_discount = round(points_redeemed / 100.0, 2)
subtotal_after_points = round(max(order_total - points_discount, 0.0), 2)

tier_discount = round(subtotal_after_points * tier_rate, 2)
final_total = round(subtotal_after_points - tier_discount, 2)
total_savings = round(points_discount + tier_discount, 2)
points_earned = int(final_total * earn_rate)
remaining_points = loyalty_points - points_redeemed

result = {{
    "original_total": round(order_total, 2),
    "points_redeemed": points_redeemed,
    "points_discount": points_discount,
    "subtotal_after_points": subtotal_after_points,
    "tier": tier_key,
    "tier_discount_pct": round(tier_rate * 100, 2),
    "tier_discount": tier_discount,
    "final_total": final_total,
    "total_savings": total_savings,
    "points_earned": points_earned,
    "remaining_points": remaining_points,
    "new_points_balance": remaining_points + points_earned,
}}
print(json.dumps(result))
"""

    try:
        with code_session(REGION) as session:
            response = session.invoke(
                "executeCode",
                {
                    "code": code,
                    "language": "python",
                    "clearContext": True,
                },
            )
            for event in response["stream"]:
                result = event.get("result", {})
                structured = result.get("structuredContent", {})
                if isinstance(structured, dict) and structured.get("stdout"):
                    return structured["stdout"].strip()
                content = result.get("content", [])
                if content and isinstance(content[0], dict) and content[0].get("text"):
                    return content[0]["text"].strip()
                return json.dumps(result)

            raise RuntimeError("No output events returned by Code Interpreter.")

    except Exception as e:
        logger.warning("Code Interpreter unavailable, using tier-only fallback: %s", e)
        tier_rates = {"silver": 0.00, "gold": 0.10, "platinum": 0.15}
        tier_rate = tier_rates.get(str(tier).strip().lower(), 0.00)
        tier_discount = round(float(order_total) * tier_rate, 2)
        final_total = round(float(order_total) - tier_discount, 2)
        fallback_result = {
            "original_total": round(float(order_total), 2),
            "points_redeemed": 0,
            "points_discount": 0.0,
            "tier_discount_pct": round(tier_rate * 100, 2),
            "tier_discount": tier_discount,
            "final_total": final_total,
            "total_savings": tier_discount,
            "points_earned": 0,
            "remaining_points": int(loyalty_points),
            "fallback": True,
            "note": f"Computed tier-only fallback because Code Interpreter failed: {e}",
        }
        return json.dumps(fallback_result)


# ── Agent Entrypoint ──────────────────────────────────────────────────────────
SYSTEM_PROMPT = """You are a helpful, accurate, and polite AI Customer Support Agent for an e-commerce platform.

Follow these guidelines strictly:
1. Order tracking, customer profiles, order history, refunds, and return labels:
   Always use the Gateway tools (order_tracker and refund_processor tools) to fetch live data or process refunds. Never fabricate order statuses, tracking numbers, or refund IDs.
2. Product specifications, warranties, return policies, loyalty tier rules, and order status definitions:
   Always call search_knowledge_base before answering so your response is grounded in the official catalog and policies.
3. Loyalty discount and points calculations:
   Always call calculate_loyalty_discount so exact arithmetic is computed in the sandbox. Report points redeemed, tier discount percentage, final total, and remaining points clearly.
4. Live web pages and external URLs:
   Always use the browser tool to navigate to the URL and retrieve live content when asked to check or inspect a webpage.
5. Customer context and preferences:
   Respect any remembered customer name, facts, and communication preferences provided in the Customer Context section (for example, keep responses concise if requested).
"""


def _normalize_payload(payload) -> dict:
    """Normalize incoming payload from AgentCore Runtime or local CLI."""
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, dict):
                payload = parsed
            else:
                return {"prompt": payload}
        except json.JSONDecodeError:
            return {"prompt": payload}

    if isinstance(payload, dict):
        raw_prompt = payload.get("prompt")
        if isinstance(raw_prompt, str) and raw_prompt.strip().startswith("{"):
            try:
                nested = json.loads(raw_prompt)
                if isinstance(nested, dict) and "prompt" in nested:
                    return nested
            except json.JSONDecodeError:
                logger.debug("Prompt field starts with '{' but is not nested JSON.")
        return payload

    return {"prompt": str(payload)}


@app.entrypoint
async def invoke(payload, context=None):
    """
    Main handler called by AgentCore for every incoming request.

    Expected payload keys:
      prompt      (str, required) — the customer's message
      customer_id (str, optional) — unique customer identifier
      session_id  (str, optional) — session identifier; generated if absent
    """
    try:
        data = _normalize_payload(payload)
        user_input = str(data.get("prompt", "")).strip()
        actor_id = str(data.get("customer_id") or "CUST-DEFAULT")
        session_id = str(data.get("session_id") or uuid.uuid4())

        if not user_input:
            return "Please provide a prompt so I can help you."

        memory_hook = MemoryHook(
            actor_id=actor_id,
            session_id=session_id,
            memory_client=memory_client,
            memory_id=MEMORY_ID,
        )

        agent_core_browser = AgentCoreBrowser(region=REGION)

        tools = [
            search_knowledge_base,
            calculate_loyalty_discount,
            agent_core_browser.browser,
        ]

        with MCPClient(
            lambda: streamable_http_client(GATEWAY_URL)
        ) as mcp_client:
            gateway_tools = mcp_client.list_tools_sync()
            tools.extend(gateway_tools)

            agent = Agent(
                model=model,
                tools=tools,
                hooks=[memory_hook],
                system_prompt=SYSTEM_PROMPT,
            )

            response = await agent.invoke_async(user_input)

            content = response.message.get("content", [])
            if content and isinstance(content[0], dict) and "text" in content[0]:
                return content[0]["text"]
            return str(response)

    except Exception as exc:
        logger.exception("Error during agent invocation: %s", exc)
        return f"I encountered an error while processing your request: {exc}"


# ── CLI entry point (do not modify) ──────────────────────────────────────────
def main():
    """Run one invocation from the command line for local testing."""
    parser = argparse.ArgumentParser()
    parser.add_argument("payload", type=str)
    args = parser.parse_args()
    response = asyncio.run(invoke(json.loads(args.payload)))
    print(response)


if __name__ == "__main__":
    app.run()
    # Uncomment the line below and comment app.run() for local CLI testing:
    # main()
