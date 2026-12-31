"""Basic chat & multi-turn example using the official OmniGPT Python SDK."""

import os
from omnigpt_sdk import OmniGPT

client = OmniGPT(
    base_url=os.getenv("OMNIGPT_BASE_URL", "http://127.0.0.1:8000"),
    api_key=os.getenv("OMNIGPT_API_KEY", "sk-omni_your_key_here"),
)

# 1. One-line chat
reply = client.chat("Give me 3 startup ideas using AI in one sentence each.")
print("Reply:", reply.text)
print(f"Worker: {reply.worker} | Latency: {reply.latency_ms}ms | Request ID: {reply.request_id}")

# 2. Streaming
print("\nStreaming:")
for chunk in client.chat_stream("Write a 2-line haiku about servers."):
    print(chunk, end="", flush=True)
print()

# 3. Stateful multi-turn conversation
convo = client.conversation(system="Be concise.")
print("\nTurn 1:", convo.ask("My favorite number is 42.").text)
print("Turn 2:", convo.ask("What is my favorite number doubled?").text)
