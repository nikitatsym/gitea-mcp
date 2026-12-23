from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    gitea_url: str = ""
    gitea_token: str = ""


# Not an environment variable: only the --allow-public flag controls it.
_allow_public: bool = False


def allow_public() -> bool:
    return _allow_public


def set_allow_public(value: bool) -> None:
    global _allow_public
    _allow_public = value
