"""Verify streamed, stateless OpenAI function-result vision with synthetic pixels."""

import asyncio
from base64 import b64encode
from io import BytesIO
import json
import os
from time import monotonic
from uuid import uuid4

from openai import AsyncOpenAI, OpenAIError, __version__
from PIL import Image, ImageDraw, ImageFont

MODELS = ("gpt-6.1-terra", "gpt-6.2-sol", "gpt-6-luna", "gpt-6.2-astra")


def synthetic_frame(marker: str) -> bytes:
    """Draw a small, dimly lit parcel at the bottom of a doorstep view."""
    image = Image.new("RGB", (1120, 672), (25, 30, 34))
    draw = ImageDraw.Draw(image)
    draw.rectangle(
        (390, 28, 756, 560), fill=(42, 48, 57), outline=(81, 80, 80), width=7
    )
    draw.ellipse((715, 285, 733, 303), fill=(158, 149, 115))
    draw.polygon([(0, 556), (1120, 556), (1120, 672), (0, 672)], fill=(52, 50, 47))
    draw.polygon([(624, 575), (650, 559), (770, 559), (760, 575)], fill=(112, 84, 55))
    draw.rectangle((624, 575, 760, 635), fill=(87, 67, 45))
    draw.rectangle((633, 586, 751, 624), fill=(130, 120, 97))
    draw.text(
        (640, 588), marker, fill=(19, 20, 19), font=ImageFont.load_default(size=25)
    )
    buffer = BytesIO()
    image.save(buffer, "JPEG", quality=86)
    return buffer.getvalue()


async def completed(client: AsyncOpenAI, model: str, items: list, **kwargs):
    async with await client.responses.create(
        input=items,
        model=model,
        stream=True,
        store=False,
        max_output_tokens=1024,
        **kwargs,
    ) as stream:
        async for event in stream:
            if event.type == "response.completed":
                return event.response
            if event.type in {"error", "response.failed", "response.incomplete"}:
                raise RuntimeError(event.type)
    raise RuntimeError("no response.completed")


async def probe(client: AsyncOpenAI, model: str, detail: str) -> bool:
    marker = uuid4().hex[:5].upper()
    frame = synthetic_frame(marker)
    history = [
        {
            "role": "user",
            "content": "Is there a parcel at the front door? Use inspect_camera. "
            "If you can see a parcel, reply PARCEL followed by the five-character "
            "code on its label. If the code is unclear, say so.",
        }
    ]
    first = await completed(
        client,
        model,
        history,
        tools=[
            {
                "type": "function",
                "name": "inspect_camera",
                "description": "Retrieve the latest available front door still.",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "strict": True,
            }
        ],
        tool_choice={"type": "function", "name": "inspect_camera"},
        parallel_tool_calls=False,
        include=["reasoning.encrypted_content"],
    )
    (call,) = [item for item in first.output if item.type == "function_call"]
    history.extend(
        item.model_dump(mode="json", exclude_none=True) for item in first.output
    )
    history.append(
        {
            "type": "function_call_output",
            "call_id": call.call_id,
            "output": [
                {
                    "type": "input_text",
                    "text": "Latest available still. Capture time unknown.",
                },
                {
                    "type": "input_image",
                    "image_url": "data:image/jpeg;base64,"
                    + b64encode(frame).decode("ascii"),
                    "detail": detail,
                },
            ],
        }
    )
    started = monotonic()
    answer = await completed(client, model, history)
    text = answer.output_text.upper()
    verified = "PARCEL" in text and marker in text
    print(
        json.dumps(
            {
                "sdk": __version__,
                "model": model,
                "detail": detail,
                "saw_parcel": "PARCEL" in text,
                "read_image_only_code": marker in text,
                "continuation_ms": round((monotonic() - started) * 1000),
                "input_tokens": answer.usage.input_tokens if answer.usage else None,
            }
        ),
        flush=True,
    )
    return verified


async def main():
    if not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY is required in the live test runner")
    success = True
    async with AsyncOpenAI(
        base_url="https://api.openai.com/v1", max_retries=0, timeout=75
    ) as client:
        for model, detail in [
            *((model, "high") for model in MODELS),
            (MODELS[0], "low"),
        ]:
            try:
                verified = await asyncio.wait_for(
                    probe(client, model, detail), timeout=120
                )
            except OpenAIError as error:
                print(
                    json.dumps(
                        {
                            "sdk": __version__,
                            "model": model,
                            "detail": detail,
                            "error": type(error).__name__,
                            "status": getattr(error, "status_code", None),
                        }
                    ),
                    flush=True,
                )
                verified = False
            except (TimeoutError, RuntimeError, ValueError) as error:
                print(
                    json.dumps(
                        {
                            "sdk": __version__,
                            "model": model,
                            "detail": detail,
                            "error": type(error).__name__,
                        }
                    ),
                    flush=True,
                )
                verified = False
            if detail == "high":
                success &= verified
    if not success:
        raise SystemExit("A high-detail typed continuation did not pass")


if __name__ == "__main__":
    asyncio.run(main())
