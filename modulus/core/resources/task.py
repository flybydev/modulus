import json

from modulus.core.resources.agent import Agent


class Task:
    def __init__(self, name: str, flow: list[Agent], input_schema: dict, output_schema: dict,
                 output_intermediate: bool):
        self.name = name
        self.flow = flow
        self.input_schema = input_schema
        self.output_schema = output_schema
        self.output_intermediate = output_intermediate

    def start(self, input_text) -> str:
        # `session_id` isn't part of the task's input: it selects the conversation (for agents
        # with conversation memory), so take it out before the agents see the request
        session_id = None
        if isinstance(input_text, dict) and "session_id" in input_text:
            input_text = dict(input_text)
            session_id = input_text.pop("session_id")
            session_id = str(session_id) if session_id not in (None, "") else None

        query = _plain_text(input_text)
        # Deployments pass the parsed JSON request body; agents need text
        if not isinstance(input_text, str):
            input_text = json.dumps(input_text)
        current_text = input_text
        memory = {"session_id": session_id, "query": query}
        num_agents = len(self.flow)

        return_text = ""

        for i, agent in enumerate(self.flow):
            if i == 0:
                current_text = agent.message(input_text, **memory)

            elif i == num_agents - 1:
                full_text = {
                    "previous_agent_output": current_text,
                    "original_input": input_text
                }

                if self.output_schema:
                    schema_str = json.dumps(self.output_schema, indent=2)
                    injected_prompt = (
                        f"Please structure your output to match the following schema:\n{schema_str}"
                    )
                else:
                    injected_prompt = ""

                current_text = agent.message(json.dumps(full_text), injected_prompt=injected_prompt, **memory)

            else:
                full_text = {
                    "previous_agent_output": current_text,
                    "original_input": input_text
                }
                current_text = agent.message(json.dumps(full_text), **memory)

            if self.output_intermediate:
                return_text += f"AGENT: {agent.name}\n"
                return_text += f"MODEL: {agent.llm.get_model()}\n"
                events = agent.last_memory_events
                return_text += "".join(_memory_line(e) for e in events if e.direction == "recall")
                for record in agent.last_tool_calls:
                    status = "ERROR" if record.is_error else "OK"
                    return_text += (f"TOOL CALL: {record.name}({json.dumps(record.arguments)}) "
                                    f"-> [{status}] {record.result}\n")
                return_text += "".join(_memory_line(e) for e in events if e.direction == "save")
                return_text += "\n"
                return_text += current_text
                return_text += "\n\n"

        if self.output_intermediate:
            return return_text

        return current_text


def _plain_text(body) -> str:
    """The request in plain words, for searching memory: a lone field's value rather than its JSON."""
    if isinstance(body, str):
        return body
    if isinstance(body, dict) and len(body) == 1 and isinstance(next(iter(body.values())), str):
        return next(iter(body.values()))
    return json.dumps(body)


def _memory_line(event) -> str:
    arrow = "->" if event.direction == "recall" else "<-"
    return f"MEMORY: {event.memory} {arrow} {'[ERROR] ' if event.is_error else ''}{event.detail}\n"
