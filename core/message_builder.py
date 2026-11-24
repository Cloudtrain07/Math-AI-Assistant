"""构造发送给大模型 API 的消息列表"""

import re

from core.prompts import MODE_ANSWER, build_stage_prompt, build_system_prompt


_ANSWER_ONLY = re.compile(
    r"(?:^|[，,。.!！?？；;：:\n])\s*(?:(?:这(?:一)?(?:道)?题|本题|请|麻烦)\s*)*"
    r"(?:只|仅)\s*(?:需|要)?\s*(?:(?:给(?:出|我)?|写(?:出)?|告诉我|输出)\s*)?"
    r"(?:最终)?(?:答案|结论)(?=$|[\s，,。.!！?？；;：:。和])"
)



def to_api_messages(
    history: list[dict],
    level: str,
    mode: str,
    *,
    opening_prompt: str | None = None,
    stage: str | None = None,
    summary: str | None = None,
    image_data_url: str | None = None,
    max_history_messages: int | None = None,
) -> list[dict]:
    """把界面历史转换为 API 消息列表，并控制上下文长度。

    image_data_url 非空时，最后一条 user 消息以多模态 content 数组发送
    （原生视觉直传）；历史本身始终保持纯文本。
    """
    # 本地模型模板只允许开头一条 system 消息，附加指令并入同一条
    system_content = opening_prompt if opening_prompt is not None else build_system_prompt(level, mode)
    stage_prompt = build_stage_prompt(level, mode, stage)
    if stage_prompt:
        system_content += f"\n\n{stage_prompt}"
    if mode == MODE_ANSWER and history and history[-1].get("role") == "user":
        latest = history[-1].get("content")
        if isinstance(latest, str) and _ANSWER_ONLY.search(latest):
            system_content += "\n\n【本题要求】用户要求本题只给答案时，按其最后的明确要求作答；只给答案时保留必要的单位和范围。"
    if summary:
        system_content += f"\n\n【更早对话摘要】\n{summary}"
    messages: list[dict] = [{"role": "system", "content": system_content}]
    if max_history_messages is not None:
        history = history[-max_history_messages:]
    for item in history:
        if isinstance(item.get("content"), str) and item.get("role") in (
            "user",
            "assistant",
        ):
            messages.append({"role": item["role"], "content": item["content"]})
    if image_data_url and messages[-1]["role"] == "user":
        text_content = messages[-1]["content"]
        messages[-1] = {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": image_data_url}},
                {"type": "text", "text": text_content},
            ],
        }
    return messages
