from typing import List, Optional

from agents.llm import call_text_llm


def generate_postmortem(event_log: List[str], api_key: Optional[str] = None) -> str:
    """
    Calls the shared Groq LLM chain to generate a single readable postmortem paragraph
    based on the incident's full event log.
    """
    events_str = "\n".join(event_log)
    prompt = (
        "You are Communicator Agent in Aegis AI Incident Response Swarm.\n"
        "Based on the following incident event log:\n"
        "--- EVENT LOG START ---\n"
        f"{events_str}\n"
        "--- EVENT LOG END ---\n\n"
        "Write a single concise, readable postmortem paragraph summarizing: "
        "what happened, what was diagnosed, what action was taken, and whether it resolved the issue."
    )
    return call_text_llm(
        agent_name="Communicator Agent",
        system_prompt="You are an SRE Communicator agent. Write a clear, concise postmortem paragraph.",
        user_prompt=prompt,
        max_tokens=500,
        api_key=api_key,
    )
