from colorama import Fore, Style, init as colorama_init

from modulus.core.build import build_providers, ollama_models
from modulus.core.parser import TomlParser

colorama_init()

CONFIG_FILE = "modulus.toml"


def apply_ollama_models(config_data) -> bool:
    """Pull any Ollama models the config references that aren't on the server yet."""
    wanted = ollama_models(config_data)
    if not wanted:
        return True

    providers = build_providers(config_data)
    ok = True
    for provider_name, models in wanted.items():
        provider = providers[provider_name]
        try:
            available = provider.list_models()
        except Exception as e:
            print(f"{Fore.RED}  ! cannot reach Ollama at {provider.host} for provider.{provider_name}: {e}{Style.RESET_ALL}")
            ok = False
            continue

        for model in sorted(models):
            if model in available:
                print(f"  = ollama model {model} (provider.{provider_name}) already present")
                continue

            print(f"{Fore.GREEN}  + pulling ollama model {model} (provider.{provider_name})...{Style.RESET_ALL}")
            try:
                provider.pull(model, progress=_progress_printer())
            except Exception as e:
                print(f"{Fore.RED}  ! failed to pull {model}: {e}{Style.RESET_ALL}")
                ok = False

    return ok


def _progress_printer():
    """Print a pull's progress as it goes: each new step, and every 10% of a download."""
    last = {"status": None, "step": -1}

    def progress(status, completed, total):
        if total:
            step = int(completed * 10 / total) if completed else 0
            if status == last["status"] and step == last["step"]:
                return
            last["status"], last["step"] = status, step
            print(f"    {status}: {step * 10}% of {total / 1e9:.1f} GB", flush=True)
        elif status != last["status"]:
            last["status"] = status
            print(f"    {status}", flush=True)

    return progress


def apply() -> bool:
    """Returns False if anything failed (e.g. a model couldn't be pulled)."""
    parser = TomlParser()
    config_data = parser.parse(CONFIG_FILE)

    # TODO: write .modulus.state.toml so `plan` can diff against applied state
    if apply_ollama_models(config_data):
        print(f"{Fore.GREEN}Apply complete.{Style.RESET_ALL}")
        return True
    print(f"{Fore.RED}Apply finished with errors.{Style.RESET_ALL}")
    return False
