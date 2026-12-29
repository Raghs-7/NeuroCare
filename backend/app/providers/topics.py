"""A local model can only suggest an existing intake question from symptom labels."""

from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict

from app.services.screening.en import SYMPTOMS


class NextTopic(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ask: Literal["course", "episode", "trigger", "impact"]


async def suggest_topic(
    client: httpx.AsyncClient, base_url: str, engine: str, model: str, labels: list[str]
) -> NextTopic:
    if engine not in {"ollama", "llamacpp"} or not labels or any(x not in SYMPTOMS for x in labels):
        raise ValueError("Expected local inference and recognized symptom labels.")
    payload: dict[str, object] = {
        "model": model,
        "stream": False,
        "messages": [
            {
                "role": "system",
                "content": "Choose one useful follow-up topic for an intake interview. Return only the topic.",
            },
            {"role": "user", "content": ", ".join(labels)},
        ],
    }
    schema = NextTopic.model_json_schema()
    if engine == "llamacpp":
        endpoint = "/v1/chat/completions"
        payload.update(
            temperature=0,
            max_tokens=32,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "next_topic", "strict": True, "schema": schema},
            },
        )
    else:
        endpoint = "/api/chat"
        payload.update(format=schema, options={"temperature": 0, "num_predict": 32})
    result = await client.post(
        base_url.rstrip("/") + endpoint, json=payload, follow_redirects=False
    )
    result.raise_for_status()
    data = result.json()
    if engine == "llamacpp":
        data = data["choices"][0]
    return NextTopic.model_validate_json(data["message"]["content"])
