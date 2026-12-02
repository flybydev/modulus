import os
import importlib
import importlib.util
import inspect

from typing import Callable

from modulus.core.parser import TomlParser
from modulus.core.build import build_providers, build_llms, build_embeddings, build_memories, sync_memory_sources
from modulus.core.resources.agent import Agent, DEFAULT_MAX_ITER
from modulus.core.resources.task import Task
from modulus.core.resources.memory.tools import MemoryWriteTool, VectorLookupTool
from modulus.core.resources.tool import Function
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.runtime.fastapi_runtime import FastAPIRuntime

STATE_FILE = ".modulus.state.toml"
CONFIG_FILE = "modulus.toml"


def load_prompt(value: str) -> str:
    if value.startswith("@file:"):
        path = value[len("@file:"):]
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    elif os.path.isfile(value):
        return open(value, "r", encoding="utf-8").read()
    return value


def load_function(function_path: str):
    """
    Load a function given a path like 'functions/foo.foofn' relative to current working directory,
    without requiring the directory to be in sys.path or a package.

    - Splits to get module file path and function name.
    - Loads module from file.
    - Returns the function object.
    """
    # Separate the module path and function name
    module_path_str, fn_name = function_path.rsplit('.', 1)
    # Convert dots or slashes to filesystem path
    module_path_parts = module_path_str.replace('.', '/').split('/')
    # Build the .py file path relative to current working directory
    module_file_path = os.path.join(*module_path_parts) + ".py"

    if not os.path.isfile(module_file_path):
        raise FileNotFoundError(f"Module file not found at: {module_file_path}")

    # Create a unique module name for importlib
    module_name = "_modulus_dynamic_module"

    spec = importlib.util.spec_from_file_location(module_name, module_file_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # Load the module

    fn = getattr(module, fn_name, None)
    if fn is None:
        raise AttributeError(f"Function '{fn_name}' not found in module '{module_file_path}'")

    return fn


def get_function_signature(fn: Callable) -> str:
    """
    Return a string representation of the function's signature.
    """
    signature = inspect.signature(fn)
    return str(signature)


def run():
    parser = TomlParser()
    config_data = parser.parse(CONFIG_FILE)

    providers = build_providers(config_data)
    llms = build_llms(config_data, providers)
    embeddings = build_embeddings(config_data, providers)
    memories = build_memories(config_data, embeddings)
    sync_memory_sources(config_data, memories)

    tools = {}
    for tool_name in config_data.get('tool', {}):
        tool_config = config_data['tool'].get(tool_name)

        if tool_config.type == 'function':
            function = tool_config.params.get('function')
            if function.startswith('@builtin:'):
                raise NotImplementedError(f"Tool {tool_name} calling builtin functions, not implemented")
            else:
                fn = load_function(function)
                tools[tool_name] = Function(tool_name, fn, description=tool_config.params.get('description'))
        elif tool_config.type in ('vector_lookup', 'memory_write'):
            tool_class = VectorLookupTool if tool_config.type == 'vector_lookup' else MemoryWriteTool
            memory = memories[tool_config.params.get('memory')]
            tools[tool_name] = tool_class(tool_name, memory, description=tool_config.params.get('description'))
        else:
            raise NotImplementedError(f"Tool {tool_name} of type {tool_config.type} is not supported")

    agents = {}
    for agent_name in config_data.get('agent', {}):
        agent_config = config_data['agent'].get(agent_name)

        # Validate
        llm = llms.get(agent_config.llm)

        prompt = agent_config.prompt

        if prompt.startswith("@file:"):
            filename = prompt[len("@file:"):]
            with open(filename, 'r') as file:
                prompt = file.read()

        agent_tools = {tool_name: tools[tool_name] for tool_name in agent_config.tools}
        max_iter = agent_config.params.get('max_tool_iterations', DEFAULT_MAX_ITER)
        agent_memories = [memories[name] for name in agent_config.memory]
        remember = agent_config.params.get('remember', 'exchanges')

        agents[agent_config.name] = Agent(agent_config.name, llm, prompt, tools=agent_tools, max_iter=max_iter,
                                          memories=agent_memories, remember=remember)

    tasks = {}
    for task_name in config_data.get('task', {}):
        task_config = config_data['task'].get(task_name)

        task_agents_names = task_config.flow

        flow = [agents[agent_name] for agent_name in task_agents_names]

        tasks[task_name] = Task(task_name, flow, task_config.input_schema, task_config.output_schema,
                                task_config.output_intermediate)

    deployments = {}
    for deployment_name in config_data.get('deployment', {}):
        deployment_config = config_data['deployment'].get(deployment_name)

        expose = [tasks[task_name[len("task."):]] for task_name in deployment_config.expose]

        if deployment_config.runtime == 'fastapi':
            runtime = FastAPIRuntime()
        else:
            raise NotImplementedError(f"Unsupported deployment runtime `{deployment_config.runtime}`")

        deployments[deployment_name] = Deployment(deployment_name, expose, deployment_config.port, runtime,
                                                  memories=memories)

    deployments['default'].start()

    import time
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("Shutting down...")