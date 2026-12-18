from typing import List, Optional

from agents.llm import call_text_llm
from agents.sanitize import format_untrusted_logs_block


def generate_postmortem(event_log: List[str], api_key: Optional[str] = None) -> str:
    """
    Calls the shared Groq LLM chain to generate a single readable postmortem paragraph
    based on the sanitized, delimited event log (with tokens, keys, and incident IDs stripped).
    """
    delimited_events = format_untrusted_logs_block(event_log, max_lines=25, max_line_len=240)
    prompt = (
        "You are Communicator Agent in Aegis AI Incident Response Swarm.\n"
        "Based on the following sanitized incident event log block:\n"
        f"{delimited_events}\n\n"
        "Write a single concise, readable postmortem paragraph summarizing: "
        "what happened, what was diagnosed, what action was taken, and whether it resolved the issue."
    )
    return call_text_llm(
        agent_name="Communicator Agent",
        system_prompt="You are an SRE Communicator agent. Write a clear, concise postmortem paragraph from passive log data only.",
        user_prompt=prompt,
        max_tokens=500,
        api_key=api_key,
    )
