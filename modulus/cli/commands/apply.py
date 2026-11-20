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
                provider.pull(model)
            except Exception as e:
                print(f"{Fore.RED}  ! failed to pull {model}: {e}{Style.RESET_ALL}")
                ok = False

    return ok


def apply():
    parser = TomlParser()
    config_data = parser.parse(CONFIG_FILE)

    # TODO: write .modulus.state.toml so `plan` can diff against applied state
    if apply_ollama_models(config_data):
        print(f"{Fore.GREEN}Apply complete.{Style.RESET_ALL}")
    else:
        print(f"{Fore.RED}Apply finished with errors.{Style.RESET_ALL}")
