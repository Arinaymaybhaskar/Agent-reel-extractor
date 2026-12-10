from contextlib import contextmanager
from getpass import GetPassWarning, getpass
import hashlib
import os
from pathlib import Path
import sys
import warnings

from .common import ReelError, integer, read_json, write_json
from .stt import XAI_MODEL


SECRETS = {"GROQ_API_KEY": "Groq", "XAI_API_KEY": "xAI"}
DEFAULTS = {
    "REEL_WORKSPACE": ".reelresearch",
    "REEL_STT_PROVIDER": "auto",
    "REEL_GROQ_MODEL": "whisper-large-v3-turbo",
    "REEL_GROQ_PROMPT": "",
    "REEL_XAI_MODEL": XAI_MODEL,
    "REEL_LOCAL_MODEL": "small",
    "REEL_LOCAL_DEVICE": "cpu",
    "REEL_LOCAL_COMPUTE": None,
    "REEL_OFFLINE": "0",
    "REEL_FRAME_BUDGET": "12",
    "REEL_COMPLEX_FRAME_BUDGET": "30",
    "REEL_FRAME_LIMIT": "300",
    "REEL_COOKIES_FROM_BROWSER": "",
    "REEL_ANALYSIS_PROVIDER": "ollama",
    "REEL_ANALYSIS_MODEL": None,
    "REEL_OLLAMA_HOST": "127.0.0.1",
    "REEL_FFMPEG_DIR": None,
    "HF_HOME": None,
}
VAULTS = {
    "keyring.backends.Windows", "keyring.backends.macOS", "keyring.backends.SecretService",
    "keyring.backends.kwallet", "keyring.backends.libsecret",
}
TRUE_VALUES = {"1", "true", "yes"}


def location(override):
    path = Path(override or os.environ.get("REEL_CONFIG") or ".reelresearch-config.json").expanduser().resolve()
    if path.suffix.lower() != ".json" or path.name.lower().startswith(".env"):
        raise ReelError("invalid_config", "The settings profile must be a separate JSON file.")
    return path


def load(path):
    if not path.is_file():
        return {}
    profile = read_json(path)
    if not isinstance(profile, dict) or any(
        (value is not True if name in SECRETS else name not in DEFAULTS or not isinstance(value, str))
        for name, value in profile.items()
    ):
        raise ReelError("invalid_config", "The settings profile contains unsupported keys or values.")
    return profile


def describe(name, profile):
    if name in SECRETS:
        source = "environment" if os.environ.get(name, "").strip() else "credential_store" if name in profile else "unset"
        return {"name": name, "secret": True, "configured": source != "unset", "source": source}
    if name not in DEFAULTS:
        raise ReelError("unknown_setting", "Unknown setting. Use config list for supported names.")
    if name in os.environ:
        value, source = os.environ[name], "environment"
    elif name in profile:
        value, source = profile[name], "profile"
    else:
        value, source = DEFAULTS[name], "default"
        if name == "REEL_LOCAL_COMPUTE":
            device = os.environ.get("REEL_LOCAL_DEVICE", profile.get("REEL_LOCAL_DEVICE", "cpu"))
            value = "int8_float16" if device == "cuda" else "int8"
    return {"name": name, "value": value, "source": source}


def secure_backend():
    try:
        import keyring
    except ImportError:
        raise ReelError("credential_store_missing", "Install the credentials extra or provide the API key in the environment.") from None
    backend = keyring.get_keyring()
    candidates = backend.backends if type(backend).__module__ == "keyring.backends.chainer" else [backend]
    for candidate in candidates:
        if type(candidate).__module__ in VAULTS:
            return candidate
    raise ReelError("credential_store_unavailable", "Set up an OS credential store or provide the API key in the environment.")


def credential(path, name, operation, value=None):
    service = "reelresearch/" + hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()
    try:
        backend = secure_backend()
        if operation == "get":
            return backend.get_password(service, name)
        if operation == "set":
            return backend.set_password(service, name, value)
        if backend.get_password(service, name) is not None:
            backend.delete_password(service, name)
    except ReelError:
        raise
    except Exception:
        raise ReelError("credential_store_failed", "The OS credential store could not complete the request.") from None


def secret_input(name, stdin):
    if stdin:
        if sys.stdin.isatty():
            raise ReelError("invalid_arguments", "Pipe a key to --stdin or omit the flag for hidden entry.")
        key = sys.stdin.readline().strip()
    else:
        if not sys.stdin.isatty():
            raise ReelError("terminal_required", "Use --stdin with a pipe or run this command in a terminal.")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                key = getpass(f"{SECRETS[name]} API key: ").strip()
        except (EOFError, KeyboardInterrupt, GetPassWarning):
            raise ReelError("credential_input_failed", "Hidden key entry did not complete.") from None
    if not key or any(character.isspace() for character in key):
        raise ReelError("invalid_setting", "Supply a nonempty API key without spaces.")
    return key


def validated_value(name, value):
    choices = {
        "REEL_STT_PROVIDER": {"auto", "groq", "local", "xai"},
        "REEL_LOCAL_DEVICE": {"cpu", "cuda"},
        "REEL_OFFLINE": TRUE_VALUES | {"0", "false", "no"},
        "REEL_ANALYSIS_PROVIDER": {"ollama", "openai"},
        "REEL_OLLAMA_HOST": {"127.0.0.1", "localhost"},
    }
    if name in choices:
        value = value.strip().lower()
        if value not in choices[name]:
            raise ReelError("invalid_setting", f"{name} accepts {', '.join(sorted(choices[name]))}.")
    if name in {"REEL_FRAME_BUDGET", "REEL_COMPLEX_FRAME_BUDGET", "REEL_FRAME_LIMIT"}:
        return str(integer(value, name, 1, 1000))
    if name in {"REEL_WORKSPACE", "REEL_GROQ_MODEL", "REEL_XAI_MODEL", "REEL_LOCAL_MODEL", "REEL_LOCAL_COMPUTE",
                "REEL_FFMPEG_DIR", "HF_HOME", "REEL_ANALYSIS_MODEL"}:
        if not value.strip():
            raise ReelError("invalid_setting", f"{name} needs a value. Use config unset to restore the default.")
    return value


def run(path, profile, args):
    action = args.config_command
    if action == "list":
        return {"profile": str(path), "settings": [describe(name, profile) for name in sorted((*DEFAULTS, *SECRETS))]}
    name = args.name
    if action == "get":
        return {"profile": str(path), **describe(name, profile)}
    if name not in SECRETS and name not in DEFAULTS:
        raise ReelError("unknown_setting", "Unknown setting. Use config list for supported names.")
    if action == "set":
        if name in SECRETS:
            if args.value is not None:
                raise ReelError("invalid_arguments", "Enter the key at the hidden prompt or pipe it with --stdin.")
            value = secret_input(name, args.stdin)
            path.parent.mkdir(parents=True, exist_ok=True)
            credential(path, name, "set", value)
            profile[name] = True
        else:
            if args.stdin or args.value is None:
                raise ReelError("invalid_arguments", "Supply a value after the setting name.")
            profile[name] = validated_value(name, args.value)
    elif name in profile:
        if name in SECRETS:
            credential(path, name, "delete")
        del profile[name]
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, profile)
    return {"profile": str(path), "action": action, "stored": name in profile, **describe(name, profile)}


@contextmanager
def applied(path, profile, *, load_secret=False, offline=False):
    keys = {*profile, "PATH", *SECRETS}
    original = {name: os.environ.get(name) for name in keys}
    try:
        for name, value in profile.items():
            if name not in SECRETS:
                os.environ.setdefault(name, value)
        if directory := os.environ.get("REEL_FFMPEG_DIR"):
            os.environ["PATH"] = str(Path(directory).expanduser().resolve()) + os.pathsep + os.environ.get("PATH", "")
        offline = offline or os.environ.get("REEL_OFFLINE", "").lower() in TRUE_VALUES
        provider = os.environ.get("REEL_STT_PROVIDER", "auto")
        if load_secret and not offline and provider in {"auto", "groq", "xai"}:
            name = "XAI_API_KEY" if provider == "xai" else "GROQ_API_KEY"
            if not os.environ.get(name, "").strip() and name in profile:
                key = credential(path, name, "get")
                if not key and provider != "xai":
                    raise ReelError("credential_missing", f"The stored {SECRETS[name]} key is missing. Use config set {name} or provide it in the environment.")
                if key:
                    os.environ[name] = key
        yield
    finally:
        for name, value in original.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
