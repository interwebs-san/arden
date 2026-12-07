"""Entry point: python3.11 server.py — binds 127.0.0.1:8765 only.

The server package lives in ./server/. This file is named server.py,
so on some Pythons ``import server`` could resolve to this file
instead of the package; the guard below detects that and loads the
package by explicit file location instead.
"""

import importlib.util
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _load_app_main():
    spec = importlib.util.find_spec("server")
    if spec is not None and spec.submodule_search_locations is not None:
        from server.app import main

        return main
    # 'server' resolved to this file (not a package): load the
    # package by explicit path and register it in sys.modules.
    project_dir = os.path.dirname(os.path.abspath(__file__))
    pkg_dir = os.path.join(project_dir, "server")
    pkg_spec = importlib.util.spec_from_file_location(
        "server",
        os.path.join(pkg_dir, "__init__.py"),
        submodule_search_locations=[pkg_dir],
    )
    pkg = importlib.util.module_from_spec(pkg_spec)
    sys.modules["server"] = pkg
    pkg_spec.loader.exec_module(pkg)
    from server.app import main

    return main


if __name__ == "__main__":
    _load_app_main()()
