from __future__ import annotations

import os


_SAFE_ENVIRONMENT_NAMES = {
    "appdata",
    "cargo_home",
    "ci",
    "comspec",
    "dotnet_root",
    "gocache",
    "gomodcache",
    "gradle_user_home",
    "home",
    "homedrive",
    "homepath",
    "lang",
    "lc_all",
    "localappdata",
    "node_env",
    "nuget_packages",
    "path",
    "pathext",
    "programdata",
    "pub_cache",
    "pythonhome",
    "pythonpath",
    "rustup_home",
    "systemroot",
    "temp",
    "tmp",
    "tmpdir",
    "userprofile",
    "virtual_env",
    "windir",
}
_GITHUB_AUTH_NAMES = {"gh_token", "gh_enterprise_token", "github_token"}


def subprocess_environment(*, include_github_auth: bool = False) -> dict[str, str]:
    allowed_names = set(_SAFE_ENVIRONMENT_NAMES)
    if include_github_auth:
        allowed_names.update(_GITHUB_AUTH_NAMES)
    environment = {
        name: value
        for name, value in os.environ.items()
        if name.casefold() in allowed_names
    }
    environment["GIT_TERMINAL_PROMPT"] = "0"
    return environment
